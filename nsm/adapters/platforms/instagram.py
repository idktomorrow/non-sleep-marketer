"""인스타그램 실계정 어댑터: Aside 브라우저를 `aside repl`로 조작한다 (배치 G2, ADR 0017·0020).

화면 구조는 2026-10 기준 instagram.com 한국어 UI에서 확인했다. 화면이 바뀌면 여기 JS만 고친다.

- 게시: 만들기(예전 "새로운 게시물" → 게시물, 2026-12-22부터 왼쪽 "게시물" 한 번) → 파일 → 자르기 **4:5** → 다음(편집) → 다음(캡션) → "Threads에 공유" 끄기 → 공유하기.
  올린 뒤 글을 열어 이미지 비율이 4:5(0.8)인지 확인한다. 1:1로 잘리면 위쪽 "가상인물" 배지가 사라진다(1일차 검증).
- 댓글 숨기기는 웹에 없다(ADR 0018) → capability에서 빠져 있고, 스팸은 사람 검토로 간다.
- 게시물 ID(external_id)는 URL의 `/p/<code>/` 부분이다.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timedelta
from typing import Any

from nsm.adapters.platforms.aside_common import (
    JS_ASSERT_HANDLE,
    JS_CAPTION,
    AccountMismatchError,
    AsideAdapterBase,
    LoginRequiredError,
    PlatformError,
    RateLimitedError,
    check_upload_paths,
    norm_handle,
    post_probe,
    reply_probe,
)
from nsm.domain.labels import VIRTUAL_PERSON_TEXT
from nsm.domain.models import (
    AccountMetrics,
    Comment,
    HealthStatus,
    PostMetrics,
    PublishResult,
    RenderedPost,
)
from nsm.ports import AdapterError

log = logging.getLogger(__name__)

BASE = "https://www.instagram.com"
COMMENT_BATCH = 4
# 게시 전 멱등 확인 범위(C43에서 6시간 → 72시간). 재시도는 게시 시간·절전·요청 제한 쉬기로 밤을 넘길 수 있다(threads.py 참고)
IDEMPOTENCY_WINDOW = timedelta(hours=72)
CARD_RATIO = 0.8  # 4:5
RATIO_TOLERANCE = 0.03
# 게시 뒤 프로필에서 글을 찾는 최대 시간(3초 간격, C67: 한 번 → 반복, threads.py와 같은 값)
FIND_AFTER_POST_MS = 90_000
# 이 오류로 게시 뒤 확인을 끝냈으면 두 번째 확인을 하지 않는다(다시 열수록 나빠짐, C69 리뷰)
_STOP_CODES = ("ratelimit", "login", "mismatch")

JS_IG = (
    JS_ASSERT_HANDLE
    + r"""
async function readHandle(pg) {
  await nsmUntil(async () => (await pg.locator('img[alt$="님의 프로필 사진"]').count()) > 0, 20000);
  return await pg.evaluate(() => {
    // 왼쪽 메뉴의 "프로필" 링크(내 프로필 사진)가 첫 번째로 나온다
    for (const a of document.querySelectorAll('a[href]')) {
      const img = a.querySelector('img[alt$="님의 프로필 사진"]');
      const href = a.getAttribute('href') || '';
      if (img && /^\/[^/]+\/$/.test(href)) return href.slice(1, -1);
    }
    return '';
  });
}
function nsmNum(s) {
  s = String(s || '').replace(/,/g, '').trim();
  const m = s.match(/([0-9]+(?:\.[0-9]+)?)\s*(천|만|K|M)?/i);
  if (!m) return 0;
  const mult = { '천': 1e3, '만': 1e4, 'k': 1e3, 'm': 1e6 }[(m[2] || '').toLowerCase()] || 1;
  return Math.round(parseFloat(m[1]) * mult);
}
// 대화상자 단계: 스냅샷의 ref로 버튼을 누른다(같은 이름 버튼이 숨은 이전 단계에도 있어 DOM 검색은 빗나감)
async function dialogName(pg) {
  const s = await snapshot(pg, { selector: '[role="dialog"]', interactive: true });
  const k = s.tree.indexOf('dialog "');
  return k < 0 ? '' : s.tree.slice(k + 8).split('"')[0];
}
async function dialogButton(pg, label) {
  const s = await snapshot(pg, { selector: '[role="dialog"]', interactive: true });
  const key = 'button "' + label + '" [ref=';
  const k = s.tree.indexOf(key);
  return k < 0 ? null : pg.locator(s.tree.slice(k + key.length).split(']')[0]);
}
// 처리 중인 버튼은 비활성이다(누르면 "Element is disabled"). 이미지 처리 중이므로 누르지 않고 기다린다.
const nsmDisabled = async (b) => await b.evaluate(e => e.disabled === true || e.getAttribute('aria-disabled') === 'true');
async function clickDialogButton(pg, label) {
  const b = await dialogButton(pg, label);
  if (!b) return false;
  if (await nsmDisabled(b)) return 'busy';
  try { await b.click(); } catch (e) { if (/disabled/i.test(String((e && e.message) || e))) return 'busy'; throw e; }
  return true;
}
// 다음 단계로: 화면이 덜 준비됐을 때 누른 "다음"은 무시되거나(2026-10-14 실패) 버튼이 처리 중(비활성)이 된다.
// 처리 중이면 풀릴 때까지 기다리고, 넘어가지 않았으면 다시 누른다. 최대 60초.
async function nextStep(pg, from) {
  const end = Date.now() + Math.min(60000, nsmLeft() - 30000);
  while (Date.now() < end) {
    await nsmDismissPrompts(pg);
    // 비활성('busy')이면 누르지 않고 짧게 기다렸다 다시 본다
    const r = await clickDialogButton(pg, '다음');
    const moved = await nsmUntil(async () => (await dialogName(pg)) !== from, r === true ? 8000 : 2000, 800);
    if (moved) return true;
  }
  return false;
}
// 글 페이지 정보: 캡션, 시각, 이미지 비율
async function postInfo(pg, code) {
  // 마감 기반 시간 제한: 게시 뒤 반복 확인의 마지막 회차가 120초 강제 종료를 넘기지 않게(C67 리뷰)
  await pg.goto('https://www.instagram.com/p/' + code + '/', { timeout: Math.max(1000, Math.min(30000, nsmLeft() - 10000)) });
  // 멱등 확인용: 글이 안 열렸는데 "내 글 아님"으로 넘어가면 두 번 올린다. 비면 오류(C37)
  await nsmNeed(pg, async () => (await pg.locator('article img, main img').count()) > 0, 20000, '게시물 본문이 20초 안에 열리지 않음');
  await sleep(1500);
  return await pg.evaluate(([code, handle, label]) => {
    const imgs = Array.from(document.querySelectorAll('main img')).filter(i => i.naturalWidth > 300 && !(i.alt || '').endsWith('님의 프로필 사진'));
    const img = imgs[0];
    // 캡션 칸: 댓글 링크(/c/) 밖의 time 중, 같은 칸에 내 프로필 링크가 있는 것
    let capText = '', capAt = null;
    for (const t of document.querySelectorAll('main time')) {
      if (t.closest('a[href*="/c/"]')) continue;
      let box = t.parentElement;
      for (let i = 0; i < 8 && box; i++, box = box.parentElement) {
        if (box.querySelector('a[href*="/c/"]')) break;
        // 핸들·시각 두 줄뿐인 머리 칸이 아니라 본문까지 품은 칸(3줄 이상). 수정된 글의 머리 칸은
        // "핸들 / 수정됨 / · / N분" 4줄이라 줄 수만 보면 머리가 먼저 걸린다(2026-12-18 /p/DhBxQMEI4ak/, C70).
        // 핸들·"수정됨"·"·"·시각 글자를 뺀 줄이 하나 이상 남는 칸만 캡션 칸으로 본다(머리면 바깥 칸으로 올라감)
        const lines = (box.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
        const when = (t.innerText || '').trim();
        // 구분 점(·•)만 있는 줄, "수정됨"/"Edited"(뒤에 점이 붙은 한 줄 포함)도 머리 줄로 본다(리뷰)
        const headLine = (s) => s === handle || s === when || /^[·•]$/.test(s) || /^(수정됨|edited)\s*[·•]?$/i.test(s);
        const rest = lines.filter(s => !headLine(s));
        if (box.querySelector('a[href="/' + handle + '/"]') && lines.length >= 3 && rest.length >= 1) {
          capText = box.innerText.replace(/\s+/g, ' ');
          capAt = t.getAttribute('datetime');
          break;
        }
      }
      if (capText) break;
    }
    // 본문 없는 글(C70)은 캡션 칸이 없어 시각을 못 읽었다: 댓글 링크 밖의 첫 시각을 쓴다(멱등 확인이 since와 비교)
    if (!capAt) {
      const t = Array.from(document.querySelectorAll('main time')).find(t => !t.closest('a[href*="/c/"]'));
      if (t) capAt = t.getAttribute('datetime');
    }
    // 우리 표기 줄(본문 첫 줄)이 글 어디에든 보이나(C70 리뷰). 캡션 칸 찾기 규칙이 빗나가도 본문 있는 우리 글은
    // 이 줄이 있고, 본문 없는 글은 없다: "본문 없는 글" 판정을 캡션 칸 찾기에만 기대지 않는다
    const main = document.querySelector('main');
    const fold = (s) => String(s || '').replace(/\s+/g, ' ');
    const labeled = !!label && fold(main ? main.innerText : '').includes(fold(label));
    return { code, text: capText, at: capAt, ratio: img ? img.naturalWidth / img.naturalHeight : null, labeled };
  }, [code, ARGS.handle, ARGS.label || '']);
}
async function latestCodes(pg, n) {
  // 게시 뒤 반복 확인의 마지막 회차가 마감을 넘기지 않게 마감 기반 시간 제한(스레드 _FIND_MINE과 같은 규칙, C67)
  await pg.goto('https://www.instagram.com/' + ARGS.handle + '/', { timeout: Math.max(1000, Math.min(30000, nsmLeft() - 10000)) });
  const any = await nsmUntil(async () => (await pg.locator('a[href*="/p/"]').count()) > 0, 15000);
  // 글이 정말 없는 계정(프로필 머리는 뜸)만 빈 목록. 프로필도 안 뜨면 오류(C37)
  if (!any) await nsmEnsure(pg, await pg.locator('header').count(), '프로필이 15초 안에 열리지 않음');
  return await pg.evaluate((n) => {
    const out = [];
    for (const a of document.querySelectorAll('a[href*="/p/"]')) {
      const m = (a.getAttribute('href') || '').match(/\/p\/([^/?]+)/);
      if (m && !out.includes(m[1])) out.push(m[1]);
      if (out.length >= n) break;
    }
    return out;
  }, n);
}
// 최근 글 몇 개 중 고유 문구가 있고 since 이후에 올린 글. 끝까지 훑어 그런 글이 있으면 그것(문구 우선).
// 없으면 본문 없는 새 4:5 카드 글을 "내 글일 수 있음"으로 { blank: true }와 함께 돌려준다(C70, ADR 0020 개정 2).
// 2026-12-17 본문 없이 올라간 글을 문구로 못 알아봐 재시도가 같은 카드를 세 번 더 올렸다.
// "본문 없음"은 우리 표기 줄(ARGS.label)이 글 페이지 어디에도 없다는 뜻이다(표기가 없으면 캡션 칸이 빈 것).
// 본문이 늦게 뜬 것일 수 있어 confirm이면 3초 뒤 한 번 더 읽어 그래도 없을 때만 후보로 본다(리뷰)
async function findMine(pg, n, confirm = true) {
  if (!ARGS.probe) return null;
  let blank = null;
  const recent = (info) => !ARGS.since || (info.at && Date.parse(info.at) >= Date.parse(ARGS.since));
  const mine = (info) => info.text.includes(ARGS.probe) && (!ARGS.since || !info.at || recent(info));
  const bare = (info) => (ARGS.label ? !info.labeled : info.text === '');
  for (const code of await latestCodes(pg, n)) {
    const info = await postInfo(pg, code);
    if (mine(info)) return info;
    const card = info.ratio != null && Math.abs(info.ratio - ARGS.card_ratio) <= ARGS.ratio_tol;
    if (!blank && bare(info) && info.at && recent(info) && card) {
      let again = info;
      if (confirm) {
        await sleep(Math.min(3000, nsmLeft()));
        again = await postInfo(pg, code);
        if (mine(again)) return again;
      }
      if (bare(again)) blank = { code: info.code, blank: true, ratio: info.ratio, at: info.at };
    }
  }
  return blank;
}
"""
)

_HEALTH = (
    JS_IG
    + r"""
// 홈 하나만 연다. 로그인이 안 보이면 그 화면 정보로 무엇이 막는지 나눈다(E5). 확인 창은 누르지 않는다
const pg = await nsmOpen('https://www.instagram.com/');
await nsmCheckPage(pg);
const me = ((await readHandle(pg)) || '').toLowerCase();
if (!me) await nsmCheckPage(pg);  // 오류 화면이면 로그인 문제가 아니다(C37)
if (!me && nsmLeft() > 6000) return { me, page: await nsmEvidence({ noShot: !ARGS.shot }) };
return { me };
"""
)

# 게시 뒤 프로필에서 내 글을 찾는 반복(C67). _PUBLISH와 _VERIFY가 같은 문자열을 쓴다(C69).
# 회차 안 예외(글이 안 열림·화면 요소 없음·시간 초과)는 그 회차만 '못 찾음'으로 본다(스레드 makeChecker와 같은 규칙).
# 요청 제한·로그인·계정 불일치는 다시 열수록 나빠지니 삼키지 않고 반복을 끝낸다(C67 리뷰).
# 글 하나를 여는 데 약 10초. 못 찾았을 때 증거를 찍을 25초는 남긴다(120초 강제 종료 전에).
_JS_FIND_LOOP = r"""  // 본문 없는 후보(blank)에서는 멈추지 않는다: 본문이 늦게 뜨는 정상 글일 수 있어, 문구 글을 끝까지 찾고
  // 예산이 끝나도 없을 때만 그 후보를 돌려준다(C70 리뷰). 반복 중에는 다시 읽기(confirm)도 하지 않는다
  let blankSeen = null;
  const findOnce = async () => {
    try {
      const r = await findMine(pg, 2, false);
      if (r && r.blank) { blankSeen = r; return null; }
      return r;
    } catch (e) {
      if (e && ['ratelimit', 'login', 'mismatch'].includes(e.code)) throw e;
      return null;
    }
  };
  const wait = Math.min(ARGS.find_ms, nsmLeft() - 25000);
  const mine = (ARGS.probe && wait > 0 ? await nsmUntil(async () => (nsmLeft() > 25000 ? await findOnce() : null), wait, 3000) : null) || blankSeen;
"""

_PUBLISH = (
    JS_IG
    + JS_CAPTION
    + r"""
const pg = await nsmOpen('https://www.instagram.com/');
await nsmAssertHandle(pg, readHandle);
// 멱등: 지난 시도가 실제로는 올라갔다면 다시 올리지 않는다
const before = await findMine(pg, 2);
if (before) return { code: before.code, ratio: before.ratio, existing: true, blank: !!before.blank };
await pg.goto('https://www.instagram.com/');
const files = await nsmFiles();
if (!files.length) throw new NsmError('ui', '인스타그램 게시에는 이미지가 필요함');
// 만들기 메뉴(C72, incidents/0019): 예전 화면은 "새로운 게시물" → "게시물" 두 번 누르기. 2026-12-22부터는
// 왼쪽 메뉴 "게시물" 한 번에 "새 게시물 만들기" 창이 뜬다. 한 번의 기다림에서 둘을 함께 찾고, 예전 것을 먼저 본다.
// nsmMarkIcon은 svg의 aria-label·<title>만 맞추므로 피드 글의 "게시물" 글자는 누르지 않는다
const createMenu = await nsmNeed(pg, async () => {
  const older = await nsmMarkIcon(pg, null, '새로운 게시물', 0);
  if (older) return { el: older, twoStep: true };
  const post = await nsmMarkIcon(pg, null, '게시물', 0);
  return post ? { el: post, twoStep: false } : null;
}, 20000, '"새로운 게시물"·"게시물" 메뉴 없음', 'ui');
// 누르기 전에 이미 있던 "게시물" 아이콘 수: 예전 갈래에서 하위 메뉴가 아니라 왼쪽 "게시물"을 누르지 않게(리뷰)
const postIcons = await pg.evaluate(() => Array.from(document.querySelectorAll('svg')).filter(s => {
  const t = s.querySelector('title');
  return s.getAttribute('aria-label') === '게시물' || (t && t.textContent === '게시물');
}).map(s => s.closest('[role="button"], button, a')).filter(Boolean).length);
await createMenu.el.click();
if (createMenu.twoStep) {
  // 새로 생긴 "게시물"(하위 메뉴)만. 예전 화면은 누르기 전 0개라 예전과 같다
  const postItem = await nsmUntil(() => nsmMarkIcon(pg, null, '게시물', postIcons), 10000);
  if (postItem) await postItem.click();
} else {
  // 한 번 누르기는 창이 떠야 맞게 누른 것. 엉뚱한 "게시물"을 눌렀으면 시간 초과가 아니라 화면 변경으로(리뷰)
  await nsmNeed(pg, async () => (await pg.locator('[role="dialog"]').count()) > 0, 10000, '"게시물"을 눌렀으나 만들기 창이 뜨지 않음', 'ui');
}
// "알림 설정" 안내가 업로드 창 앞에 겹치면 닫는다(2026-10-18부터 뜸)
await nsmDismissPrompts(pg);
const fi = pg.locator('[role="dialog"] input[type="file"]').first();
await fi.waitFor({ state: 'attached', timeout: Math.max(1000, Math.min(20000, nsmLeft())) });
await fi.setInputFiles(files);
// 자르기: 반드시 4:5. 안내 창이 뒤늦게 떠도 닫고 찾는다
const crop = await nsmUntil(async () => { await nsmDismissPrompts(pg); return nsmMarkIcon(pg, '[role="dialog"]', '자르기 선택', 0); }, 30000);
if (!crop) throw new NsmError('ui', '자르기 단계가 나오지 않음');
await crop.click();
await sleep(800);
if (!(await nsmClickText(pg.locator('[role="dialog"]'), '4:5'))) throw new NsmError('ui', '4:5 자르기 버튼 없음');
await sleep(800);
if (!(await nextStep(pg, '자르기'))) throw new NsmError('ui', '자르기 다음 단계로 못 감');
await sleep(2500);
if (!(await nextStep(pg, '편집'))) throw new NsmError('ui', '편집 다음 단계로 못 감');
await nsmWait(pg.locator('[role="dialog"] [contenteditable="true"]'), 20000);
// 본문 칸: 이름(aria-label·aria-placeholder·placeholder)에 "문구"·"caption"이 든 칸, 없으면 첫 칸(C70).
// 2026-12-17 첫 칸에 넣은 본문이 안 들어간 채 공유됐다(글쓰기 창이 바뀐 것으로 봄, incidents/0018)
const captionBox = async () => {
  const i = await pg.evaluate(() => {
    const es = Array.from(document.querySelectorAll('[role="dialog"] [contenteditable="true"]'));
    const name = (e) => [e.getAttribute('aria-label'), e.getAttribute('aria-placeholder'), e.getAttribute('placeholder')].join(' ');
    // 2026-12-18 바뀐 창의 본문 칸 이름은 "캡션 추가..."(운영 수정 창에서 확인)
    return Math.max(0, es.findIndex(e => /문구|캡션|caption/i.test(name(e))));
  });
  return pg.locator('[role="dialog"] [contenteditable="true"]').nth(i);
};
const cap = await captionBox();
await cap.click();
// 줄 단위로 넣는다: 여러 줄을 insertText 한 번에 넣으면 첫 줄만 남는다(2026-12-18 확인, incidents/0018)
await nsmTypeLines(pg, ARGS.text);
// 읽어서 확인(앞 문구 + 마지막 줄): 안 들어갔으면 한 번 다시, 그래도 없으면 Threads 스위치·공유하기를 건드리기 전에 멈춘다
await nsmEnsureCaption(pg, captionBox, nsmTypeLines);
// "Threads에 공유" 스위치는 끈다(스레드는 따로 올린다. 켜져 있으면 두 번 올라감)
const threadsSwitch = async (turnOff) => await pg.evaluate((turnOff) => {
  const isOn = (sw) => sw.getAttribute('aria-checked') === 'true' || sw.checked === true;
  const out = [];
  for (const sw of document.querySelectorAll('[role="dialog"] [role="switch"]')) {
    // 스위치에서 위로 올라가며 "Threads" 문구가 처음 나오는 칸 = 그 스위치의 행(다른 스위치를 품으면 멈춤)
    let row = sw.parentElement, label = '';
    for (let i = 0; i < 6 && row; i++, row = row.parentElement) {
      if (row.querySelectorAll('[role="switch"]').length > 1) break;
      if (/Threads/.test(row.innerText || '')) { label = row.innerText; break; }
    }
    if (!label) continue;
    if (turnOff && isOn(sw)) sw.click();
    out.push(isOn(sw));
  }
  return out;
}, turnOff);
await threadsSwitch(true);
await sleep(600);
const thrState = await threadsSwitch(false);
if (thrState.some(Boolean)) throw new NsmError('ui', '"Threads에 공유" 스위치를 끄지 못함(중복 게시 위험)');
// 공유하기도 처리 중이면 비활성이다. 실제로 누를 때까지 기다린다('busy'는 누른 게 아님).
const shareClicked = await nsmUntil(async () => (await clickDialogButton(pg, '공유하기')) === true, 20000, 1000);
if (!shareClicked) throw new NsmError('ui', '공유하기 버튼 없음 또는 계속 비활성');
// 여기부터는 올라갔을 수 있으니 던지지 않고 결과로 돌려준다. 글을 못 찾으면 Python이 "확인 실패"로 재시도하고,
// 재시도는 게시 전 findMine으로 같은 글을 먼저 찾아 중복을 막는다(C43, ADR 0020 개정 1).
// 못 찾았을 때는 탭이 닫히기 전에 화면을 증거로 담는다
const evidence = async () => (ARGS.probe && nsmLeft() > 6000 ? await nsmEvidence().catch(() => null) : null);
try {
  const shared = await nsmUntil(async () => /공유되었습니다|게시물이 공유/.test(await pg.evaluate(() => document.body.innerText)), 60000, 1500);
  if (!shared) return { code: '', posted: 'unknown', page: await evidence() };
  await pg.keyboard.press('Escape');
  await sleep(Math.min(2000, nsmLeft()));
  // 게시 직후 프로필 격자는 바로 안 바뀔 수 있다(12-03·12-08: 머리만 뜨고 글 격자가 없어 한 번 보고 포기).
  // find_ms 예산 안에서 3초 간격으로 다시 찾는다(C67, ADR 0078 개정 1). "공유되었습니다" 뒤에는 업로드가 끝나 있어
  // 같은 탭을 프로필로 옮겨도 된다(스레드와 달리 확인 탭을 따로 열지 않음).
  // 회차 규칙은 _JS_FIND_LOOP. 여기서 못 찾으면 Python이 _VERIFY로 한 번 더 확인한다(C69)
"""
    + _JS_FIND_LOOP
    + r"""  if (mine) return { code: mine.code, ratio: mine.ratio, posted: true, blank: !!mine.blank };
  return { code: '', posted: true, page: await evidence() };
} catch (e) {
  // 반복을 끝낸 오류 종류(요청 제한·로그인·계정 불일치)를 알려 Python이 두 번째 확인을 건너뛰게 한다(C69 리뷰)
  return { code: '', posted: 'unknown', stop: (e && e.code) || '', note: String((e && e.message) || e).slice(0, 200), page: await evidence() };
}
"""
)

# 게시 확인 2차 호출(C69, ADR 0078 개정 2). Aside repl 한 번은 120초 제한이라 업로드·"공유되었습니다" 대기가 길면
# _PUBLISH 안의 반복 확인에 몇 초만 남는다(12-14: 증거가 시작 약 107초째). 확인만 하는 새 호출로 자기 예산을 다시 받는다.
# 여는 방식은 _PUBLISH와 같다(로그인·핸들 확인). 요청 제한·로그인·계정 불일치는 그대로 던진다(Python이 그 오류로 올림).
_VERIFY = (
    JS_IG
    + r"""
const pg = await nsmOpen('https://www.instagram.com/');
await nsmAssertHandle(pg, readHandle);
"""
    + _JS_FIND_LOOP
    + r"""if (mine) return { code: mine.code, ratio: mine.ratio, blank: !!mine.blank };
return { code: '', page: (nsmLeft() > 6000 ? await nsmEvidence().catch(() => null) : null) };
"""
)

_DELETE = (
    JS_IG
    + r"""
const pg = await nsmOpen('https://www.instagram.com/p/' + ARGS.code + '/');
await nsmAssertHandle(pg, readHandle);
const more = await nsmNeed(pg, () => nsmMarkIcon(pg, 'main', '옵션 더 보기', 0), 20000, '글 메뉴(옵션 더 보기) 없음', 'ui');
await more.click();
await sleep(1000);
if (!(await nsmClickText(pg.locator('[role="dialog"]'), '삭제'))) throw new NsmError('ui', '삭제 메뉴 없음');
await sleep(1000);
if (!(await nsmClickText(pg.locator('[role="dialog"]'), '삭제'))) throw new NsmError('ui', '삭제 확인 버튼 없음');
await sleep(2500);
return { deleted: true };
"""
)

# 글 페이지의 댓글: 각 댓글은 작성자 링크 + 본문 + time. 캡션(내 글 본문)도 같은 모양이라 내 핸들은 뺀다.
_COMMENTS = (
    JS_IG
    + r"""
const out = [];
const failed = [];  // 본문이 안 열려 건너뛴 글(C37)
let firstErr = null;
let checked = false;
for (const code of ARGS.codes) {
  const pg = await nsmOpen('https://www.instagram.com/p/' + code + '/');
  // 둘째 글부터 막혀도(429) 알아보게 글마다 페이지를 검사한다. 핸들은 처음 한 번만
  try {
    if (!checked) { await nsmAssertHandle(pg, readHandle); checked = true; } else { await nsmCheckPage(pg); }
    // 글 시각(main time)이 본문이 떴다는 표시다. 안 뜨면 빈 목록이 아니라 오류(C37). 댓글이 0개인 글도 본문 시각은 있다
    await nsmNeed(pg, async () => (await pg.locator('main time').count()) > 0, 20000, '게시물 본문이 20초 안에 열리지 않음');
    await sleep(2000);
    // 댓글의 시각은 /p/<글>/c/<댓글ID>/ 링크 안에 있다. 거기서 위로 올라가 작성자 링크가 있는 칸을 찾는다.
    const rows = await pg.evaluate(() => {
      const res = [];
      for (const a of document.querySelectorAll('main a[href*="/c/"]')) {
        const t = a.querySelector('time');
        const cid = ((a.getAttribute('href') || '').match(/\/c\/([^/?]+)/) || [])[1];
        if (!t || !cid) continue;
        let box = a.parentElement, author = null;
        for (let i = 0; i < 8 && box; i++, box = box.parentElement) {
          author = Array.from(box.querySelectorAll('a[href]')).find(x => /^\/[^/]+\/$/.test(x.getAttribute('href')) && (x.innerText || '').trim());
          if (author) break;
        }
        if (!author) continue;
        const handle = author.getAttribute('href').slice(1, -1);
        const tt = (t.innerText || '').trim();
        const bodyOf = (el) => {
          const lines = (el.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
          const ti = lines.indexOf(tt);
          return lines.slice(ti >= 0 ? ti + 1 : 1).filter(l => !/^(답글 달기|좋아요 [0-9]+개|번역 보기|숨겨진 답글 보기.*|답글 보기.*)$/.test(l)).join('\n');
        };
        // 본문이 보일 때까지 더 올라가되, 다른 댓글까지 품는 칸(댓글 링크 2개 이상)은 넘지 않는다
        let body = bodyOf(box);
        for (let up = box.parentElement, i = 0; !body && up && i < 4; up = up.parentElement, i++) {
          if (up.querySelectorAll('a[href*="/c/"]').length > 1) break;
          body = bodyOf(up);
        }
        res.push({ handle, cid, text: body, at: t.getAttribute('datetime') });
      }
      return res;
    });
    for (const r of rows) if (r.at && r.handle) out.push({ ...r, parent: code });
  } catch (e) {
    // 로그인·요청 제한·화면 변경은 그대로 던진다. 글이 안 열린 것(page)만 그 글을 건너뛴다
    if (!e || e.code !== 'page') throw e;
    failed.push(code);
    firstErr = firstErr || e;
    if (failed.length === ARGS.codes.length) throw firstErr;  // 모두 안 열림: 탭을 남겨 증거로
  }
  await closeTab(pg); __opened.splice(__opened.indexOf(pg), 1);
}
return { rows: out, failed };
"""
)

_REPLY = (
    JS_IG
    + r"""
const pg = await nsmOpen('https://www.instagram.com/p/' + ARGS.parent + '/');
await nsmAssertHandle(pg, readHandle);
await nsmNeed(pg, async () => (await pg.locator('main time').count()) > 0, 20000, '게시물 본문이 20초 안에 열리지 않음');
await sleep(1500);
// 그 댓글(/c/<댓글ID>/ 링크가 있는 칸)의 "답글 달기"를 누른다
const key = 'q' + Math.random().toString(36).slice(2);
const ok = await pg.evaluate(([author, cid, key]) => {
  const a = document.querySelector('main a[href*="/c/' + cid + '/"]');
  let box = a && a.parentElement;
  for (let i = 0; i < 8 && box; i++, box = box.parentElement) {
    if (!box.querySelector('a[href="/' + author + '/"]')) continue;
    const b = Array.from(box.querySelectorAll('[role="button"], button')).find(e => (e.innerText || '').trim() === '답글 달기');
    if (b) { b.setAttribute('data-nsm-mark', key); return true; }
  }
  return false;
}, [ARGS.author, ARGS.cid, key]);
if (!ok) throw new NsmError('ui', '댓글의 "답글 달기" 없음');
await pg.locator('[data-nsm-mark="' + key + '"]').click();
// "답글 달기"를 누르면 입력창에 "@작성자 "가 채워지고 초점이 거기 간다. 그 상태가 "이 댓글의 답글"이라는 표시다.
// 여기서 입력창을 다시 클릭하면 인스타그램이 답글 대상을 잊어 새 댓글로 올라간다(2026-10-19 실험으로 확인).
// 그래서 클릭하지 않고, 채워진 뒤 그대로 이어서 쓴다.
const box = await nsmWait(pg.locator('main textarea, main [contenteditable="true"]'), 15000);
const readBox = async () => await box.evaluate(e => e.value !== undefined ? e.value : (e.innerText || ''));
const prefilled = await nsmUntil(async () => (await readBox()).startsWith('@' + ARGS.author), 8000, 300);
if (!prefilled) throw new NsmError('ui', '답글 입력창에 "@' + ARGS.author + '"가 채워지지 않음');
const focused = await box.evaluate(e => document.activeElement === e);
if (!focused) await box.evaluate(e => e.focus());  // 마우스 클릭이 아니라 focus()만(답글 대상 유지)
await pg.keyboard.insertText(ARGS.text);
await sleep(500);
// 전송은 Enter로(C25). "게시"를 마우스로 누르면 그 순간 입력창이 초점을 잃고(blur), 인스타그램이 답글 대상을
// 지우는 것과 경쟁해 가끔 새 댓글로 올라갔다(2026-10-19 21:05, 같은 코드로 다른 때는 답글로 달림).
// Enter는 입력창 안에서 보내므로 초점이 옮겨 가지 않는다. Enter가 안 먹으면(글이 남아 있으면) "게시"를 누른다.
await pg.keyboard.press('Enter');
const posted = await nsmUntil(async () => (await readBox()) === '', 6000, 300);
if (!posted) {
  // Enter로 이미 보냈을 수 있다(전송 중에는 '게시'가 비활성). nsmClickText는 비활성을 건너뛰므로(C58) 그 사이
  // 입력창이 비면 보낸 것으로 보고, 버튼이 있는데 계속 비활성이어도 던지지 않고 아래 확인으로 넘어간다.
  // 던지면 재시도·사람 답글이 중복이 된다. 버튼 자체가 없을 때만 화면 변경으로 본다.
  const sent = await nsmUntil(async () => (await readBox()) === '' || (await nsmClickText(pg.locator('main'), '게시')), 5000, 300);
  const hasBtn = async () => (await pg.locator('main').locator('[role="button"], button').filter({ hasText: /^\s*게시\s*$/ }).count().catch(() => 0)) > 0;
  if (!sent && !(await hasBtn())) throw new NsmError('ui', '답글 게시 버튼 없음');
}
// 여기부터는 답글이 나갔을 수 있으니 오류로 돌리지 않는다
// 답글은 보통 "답글 N개 모두 보기"로 접혀 보인다. 내 문구가 보이거나 그 댓글 칸에 답글 수가 생기면 확인된 것으로 본다.
const seen = await nsmUntil(async () => await pg.evaluate((args) => {
  const main = document.querySelector('main');
  if ((main.innerText || '').replace(/\s+/g, ' ').includes(args.probe)) return true;
  const a = main.querySelector('a[href*="/c/' + args.cid + '/"]');
  let box = a && a.parentElement;
  for (let i = 0; i < 10 && box; i++, box = box.parentElement) {
    if (box.querySelectorAll('a[href*="/c/"]').length > 1) break;
    if (/답글 [0-9]+개/.test(box.innerText || '')) return true;
  }
  return false;
}, { probe: ARGS.probe, cid: ARGS.cid }), 30000, 2000);
return { ok: !!seen };
"""
)

_POST_METRICS = (
    JS_IG
    + r"""
const pg = await nsmOpen('https://www.instagram.com/p/' + ARGS.code + '/');
await nsmAssertHandle(pg, readHandle);
await nsmNeed(pg, async () => (await pg.locator('main time').count()) > 0, 20000, '게시물 본문이 20초 안에 열리지 않음');
await sleep(1500);
const comments = await pg.evaluate(() => document.querySelectorAll('main a[href*="/c/"] time').length);
// 인사이트 화면 글은 원문 그대로 돌려주고 파이썬 parse_insights가 해석한다(C44, ADR 0069).
// 2026-11 화면은 "이름 숫자" 순서다: "조회수 / 조회수 / 10 / … / 조회한 사람 / 4 / … / 좋아요 / 0 / 댓글 / 0 …"
const k = 'i' + Math.random().toString(36).slice(2);
const has = await pg.evaluate((k) => {
  const e = Array.from(document.querySelectorAll('main a, main [role="button"], main div')).find(x => (x.innerText || '').trim() === '인사이트 보기');
  if (e) e.setAttribute('data-nsm-mark', k);
  return !!e;
}, k);
let t2 = '';
let page = null;
if (has) {
  await pg.locator('[data-nsm-mark="' + k + '"]').click();
  // 인사이트 화면(대화상자면 그 안, /insights/ 페이지면 main)의 글만 읽는다. 캡션·댓글 문장과 섞이지 않게.
  const read = () => pg.evaluate(() => {
    const d = Array.from(document.querySelectorAll('[role="dialog"]')).find(x => /조회수/.test(x.innerText || ''));
    const el = d || (location.pathname.startsWith('/insights/') ? document.querySelector('main') || document.body : null);
    return el ? el.innerText : '';
  });
  // "조회수" 줄 바로 뒤(같은 줄 또는 다음 줄)에 숫자가 보일 때까지. 맨 앞 "0 / 조회수"(제목 앞 숫자)는 준비가 아니다
  const ready = await nsmUntil(async () => { const t = await read(); return /(^|\n)[ \t]*조회수[ \t]*(\n[ \t]*)?[0-9]/.test(t) ? t : ''; }, 20000) || '';
  // 여는 중에는 "0"만 먼저 보인다(C44 1번에서 확인): 0.5초 간격으로 읽어 두 번 연속 같을 때까지(1초 동안 그대로, 최대 10초)
  // 20초 안에 숫자가 안 보이면 빈 글 대신 지금 화면 글을 돌려준다. 집계 전("조회수 / --")인지는 파이썬이
  // 가른다(C67, ADR 0069 개정 1: 빈 글이면 '없음'과 '아직'을 가를 수 없었다)
  t2 = ready || (await read());
  let same = 0;
  const until = Date.now() + 10000;
  while (ready && same < 2 && Date.now() < until) {
    await sleep(500);
    const t = await read();
    same = t === t2 ? same + 1 : 0;
    t2 = t;
  }
  // 조회수가 이름 바로 뒤에 0이 아닌 숫자로 보이지 않으면 증거(화면)를 함께 보낸다. 파이썬이 실패로 판단하면 남긴다
  if (!/(^|\n)조회수\s*\n\s*[1-9]/.test(t2)) page = await nsmEvidence();
}
return { text: t2, insights: has, comments, page };
"""
)

_ACCOUNT_METRICS = (
    JS_IG
    + r"""
const pg = await nsmOpen('https://www.instagram.com/' + ARGS.handle + '/');
await nsmAssertHandle(pg, readHandle);
const t = await nsmNeed(pg, async () => {
  const s = await pg.evaluate(() => (document.querySelector('header') || document.body).innerText.replace(/\s+/g, ' '));
  return /팔로워/.test(s) ? s : '';
}, 20000, '프로필이 20초 안에 열리지 않음');
const m = (t || '').match(/팔로워\s*([0-9.,]+\s*(?:천|만)?)/);
return { followers: m ? nsmNum(m[1]) : null };
"""
)


# 인사이트 항목: 결과 키 → 화면 이름(줄 하나가 이 이름과 똑같아야 한다)
INSIGHT_LABELS = {
    "views": "조회수",
    "reach": "조회한 사람",
    "likes": "좋아요",
    "comments": "댓글",
    "saves": "저장",
    "shares": "공유",
}
VIEWS_MISSING = "인사이트 글에서 조회수를 못 찾음"
# 단위(천·만·K·M)는 뒤에 글자가 이어지면 단위가 아니다("4 만들기", "3 천천히")
_NUM_TOKEN = re.compile(r"[0-9][0-9.,]*(?:\s*(?:천|만|[KkMm])(?![가-힣A-Za-z]))?%?")
_NUM_PARTS = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(천|만|K|M)?", re.IGNORECASE)
_MULT = {"천": 1e3, "만": 1e4, "k": 1e3, "m": 1e6}


def ig_number(s: str) -> int | None:
    """화면 숫자 → 정수. "1,234"·"1.2천"·"3만"·"1.5K". 예전 JS nsmNum 규칙과 같다(반올림은 0.5 올림)."""
    m = _NUM_PARTS.search(str(s or "").replace(",", "").strip())
    if not m:
        return None
    mult = _MULT.get((m.group(2) or "").lower(), 1)
    return math.floor(float(m.group(1)) * mult + 0.5)


_NO_VALUE = {"--", "-", "—", "–"}  # 화면의 "값 없음" 표시


def _tokens(text: str) -> list[tuple[str, Any]]:
    """줄마다 숫자 조각과 글 조각으로 나눈다. ("num", 값) / ("none", None) / ("pct", 글) / ("text", 글).
    비율(%)은 숫자가 아니다. "--"는 그 자리에 값이 없다는 표시다(자리는 차지한다)."""
    out: list[tuple[str, Any]] = []
    for line in (text or "").splitlines():
        pos = 0
        for m in _NUM_TOKEN.finditer(line):
            head = line[pos : m.start()].strip()
            if head:
                out.append(("text", head))
            tok = m.group(0).strip()
            if tok.endswith("%"):
                out.append(("pct", tok))
            else:
                out.append(("num", ig_number(tok)))
            pos = m.end()
        tail = line[pos:].strip()
        if tail:
            out.append(("text", tail))
    return [("none", None) if k == "text" and v in _NO_VALUE else (k, v) for k, v in out]


def _assign(
    toks: list[tuple[str, Any]], first: int, second: int
) -> tuple[dict[str, int | None], int]:
    """항목마다 이름 옆 숫자를 고른다. first 방향(+1 = 이름 뒤, -1 = 이름 앞)을 먼저 모두 보고, 못 찾은
    항목만 second 방향을 본다. 한 숫자는 한 항목에만 쓴다(앞 항목이 쓴 숫자를 다음 항목이 다시 집지 않게).
    "--"도 자리로 친다(값은 None). 돌려주는 둘째 값은 자리를 찾은 항목 수."""
    used: set[int] = set()
    out: dict[str, int | None] = dict.fromkeys(INSIGHT_LABELS)
    found: set[str] = set()
    for step in (first, second):
        for key, label in INSIGHT_LABELS.items():
            if key in found:
                continue
            for i, (kind, val) in enumerate(toks):
                if kind != "text" or val != label:
                    continue
                j = i + step
                if 0 <= j < len(toks) and toks[j][0] in ("num", "none") and j not in used:
                    used.add(j)
                    found.add(key)
                    out[key] = toks[j][1]
                    break
    return out, len(found)


def parse_insights(text: str) -> dict[str, int | None]:
    """인사이트 화면 글 → {views, reach, likes, comments, saves, shares}. 이름을 못 찾은 항목은 None(0이 아님).

    "이름 바로 뒤 숫자"를 먼저 보고, 없으면 "이름 바로 앞 숫자"를 본다(C44, ADR 0069). 다만 화면 전체가 예전처럼
    "숫자 이름" 순서면 뒤 우선으로는 다음 항목 숫자를 집게 된다. 그래서 앞 우선으로도 풀어 보고, 더 많은 항목을
    채우는 쪽을 쓴다(같으면 뒤 우선). 이름은 줄 하나와 똑같아야 한다("공유하기"·"댓글 달기"는 다른 이름).
    "--"(값 없음)도 자리를 채운 것으로 센다. 그래야 지금 화면에서 한 칸이 "--"여도 앞 우선으로 뒤집혀 모든 값이
    한 칸씩 밀리지 않는다. 남은 위험: 지금 화면에서 숫자 자리가 아예 빠지면 앞 우선이 이길 수 있다. 그때는 대개
    맨 앞 "0"이 조회수가 되어 아래 불가능 조합 검사(`impossible_zero`)에 걸린다.
    """
    toks = _tokens(text)
    after, n_after = _assign(toks, +1, -1)
    before, n_before = _assign(toks, -1, +1)
    return before if n_before > n_after else after


def impossible_zero(got: dict[str, int | None]) -> str:
    """있을 수 없는 값이면 이유(아니면 빈 문자열). 조회수 없음, 또는 조회 0인데 조회한 사람·반응이 있음."""
    views = got.get("views")
    if views is None:
        return VIEWS_MISSING
    if views == 0:
        for key, name in (
            ("reach", "조회한 사람"),
            ("likes", "좋아요"),
            ("comments", "댓글"),
            ("saves", "저장"),
            ("shares", "공유"),
        ):
            v = got.get(key)
            if v is not None and v >= 1:
                return f"{VIEWS_MISSING}({name} {v}인데 조회수 0)"
    return ""


_REACTIONS = ("reach", "likes", "comments", "saves", "shares")
_COUNTED = ("likes", "comments", "saves", "shares")  # 집계 전 화면에서도 0으로 보이는 칸


def views_pending(text: str, got: dict[str, int | None]) -> bool:
    """조회수가 아직 집계 전("--")인 정상 화면인지(C67, ADR 0069 개정 1). 셋 다 맞을 때만 참이다.

    1. 조회수 값이 없다(`got["views"] is None`).
    2. 인사이트 화면이 실제로 열렸다: "조회수" 이름 바로 뒤가 "--" 자리이고 "조회한 사람" 이름도 있다.
       빈 글, "조회수"가 없는 글, 여는 중 "0"만 있는 글은 아니다.
    3. 다른 반응(조회한 사람·좋아요·댓글·저장·공유)에 1 이상이 없다. 반응이 있는데 조회수가 "--"면 비정상이다.
       좋아요·댓글·저장·공유는 실제 숫자(0)로 보여야 한다. 전부 "--"면 아직 덜 열린 화면일 수 있다(C67 리뷰).
    """
    if got.get("views") is not None:
        return False
    toks = _tokens(text)
    labels = {v for k, v in toks if k == "text"}
    if INSIGHT_LABELS["reach"] not in labels:
        return False
    dash_after_views = any(
        tok == ("text", INSIGHT_LABELS["views"])
        and i + 1 < len(toks)
        and toks[i + 1] == ("none", None)
        for i, tok in enumerate(toks)
    )
    if not dash_after_views:
        return False
    if any(got.get(k) is None for k in _COUNTED):
        return False
    return not any((got.get(k) or 0) >= 1 for k in _REACTIONS)


_probe = post_probe  # 규칙은 aside_common.post_probe 한 곳(스레드와 같음)


def _blank_post(data: dict) -> PlatformError:
    """본문 없는 내 글(일 수 있는 글)이 이미 있다(C70, ADR 0020 개정 2). 다시 올리면 같은 카드가 또 생기고,
    기다려도 본문이 생기지 않으니 재시도 없는 `ui_changed`로 끝낸다: 원고는 검토로, 알림은 error.
    새 오류 종류는 만들지 않는다(ADR 0054 표 유지). 사람이 글을 지우거나 본문을 넣은 뒤 다시 승인한다."""
    code = data.get("code", "")
    log.error("인스타그램: 본문 없는 내 글을 찾아 다시 올리지 않음(%s)", code)
    return PlatformError(
        f"본문 없는 내 글이 이미 올라가 있음(직접 본문을 넣거나 지우세요): {BASE}/p/{code}/",
        "ui_changed",
    )


def _split_comment_id(external_id: str) -> tuple[str, str]:
    """댓글 ID는 "작성자:댓글ID"(글 페이지의 /c/<댓글ID>/ 링크). "/"는 대시보드 경로를 깨므로 쓰지 않는다."""
    author, _, cid = external_id.partition(":")
    if not author or not cid:
        raise PlatformError(f"인스타그램 댓글 ID 형식이 아님: {external_id}", "config_or_bug")
    return author, cid


class InstagramAdapter(AsideAdapterBase):
    platform = "instagram"

    def health(self) -> HealthStatus:
        return self._health(_HEALTH, "인스타그램")

    def publish(self, post: RenderedPost) -> PublishResult:
        self._need("publish")
        if not post.images:
            raise PlatformError("인스타그램 게시에는 이미지가 필요합니다", "config_or_bug")
        images = check_upload_paths(post.images, self.media_dir)
        since = (self._now() - IDEMPOTENCY_WINDOW).isoformat()
        args = {
            "text": post.text,
            "probe": _probe(post.text),
            "since": since,
            "find_ms": FIND_AFTER_POST_MS,
            # 멱등 확인의 "본문 없는 4:5 카드 글" 판정(C70). JS에 숫자를 다시 적지 않는다
            "card_ratio": CARD_RATIO,
            "ratio_tol": RATIO_TOLERANCE,
            "label": VIRTUAL_PERSON_TEXT,  # 본문 있는 우리 글이면 글 페이지에 보이는 표기 줄(리뷰)
        }
        data = self._run(_PUBLISH, args, images) or {}
        if data.get("blank"):
            raise _blank_post(data)  # 게시 전이면 올리지 않았고, 게시 뒤면 다시 올리지 않는다
        code = data.get("code", "")
        if data.get("existing"):
            log.warning(
                "인스타그램: 지난 시도에서 이미 올라간 글을 찾아 다시 올리지 않음(%s)", code
            )
        if (
            not code
            and args["probe"]
            and data.get("posted") in (True, "unknown")
            and data.get("stop") not in _STOP_CODES
        ):
            # 게시 버튼은 눌렀는데 120초 안에 글을 못 찾음: 확인만 하는 호출을 한 번 더 한다(C69, ADR 0078 개정 2).
            # 첫 호출이 요청 제한·로그인·계정 불일치로 끝났으면 다시 열수록 나빠지니 하지 않는다(리뷰)
            v = self._verify(args, data)
            if v.get("blank"):
                raise _blank_post(v)
            if v.get("code"):
                code = v["code"]
                log.info("인스타그램: 게시 뒤 두 번째 확인에서 글을 찾음(%s)", code)
                data = v
            else:
                # 두 번째 호출이 화면을 못 담았으면 첫 호출의 증거를 남긴다
                raise self._unverified(v if isinstance(v.get("page"), dict) else data)
        if not code:
            if args["probe"]:
                # 프로필에서 글을 못 찾음: 재시도로 돌린다. 재시도는 게시 전 멱등 확인이 중복을 막는다(C43)
                raise self._unverified(data)
            # 짧은 글(고유 문구 없음)은 다시 올리면 중복을 막을 수 없어 예전처럼 성공으로 기록한다
            log.warning(
                "인스타그램: 게시는 됐지만 글 주소를 찾지 못함, 짧은 글이라 확인 생략(%s)",
                post.content_id,
            )
            return PublishResult(external_id="", url=f"{BASE}/{self.handle}/")
        ratio = data.get("ratio")
        if ratio is not None and abs(float(ratio) - CARD_RATIO) > RATIO_TOLERANCE:
            # 표기 배지가 잘렸을 수 있다. 글은 이미 올라갔으므로 기록은 하되 크게 알린다.
            log.error(
                "인스타그램: 카드 비율이 4:5가 아님(%.3f). 가상인물 배지가 잘렸는지 확인 필요: %s",
                ratio,
                code,
            )
        return PublishResult(external_id=code, url=f"{BASE}/p/{code}/")

    def _verify(self, args: dict, first: dict) -> dict:
        """게시 확인 2차 호출. 요청 제한·로그인·계정 불일치는 그대로 올린다(재시도가 처리).

        그 밖의 오류(화면 요소 없음 등)는 '확인 실패'(일시적)로 바꾼다. 글은 이미 올라갔을 수 있어
        `ui_changed`로 게시를 포기하면 안 된다: 재시도의 멱등 확인이 글을 찾는다(리뷰). 증거는 첫 호출 화면."""
        keys = ("probe", "since", "card_ratio", "ratio_tol", "label")
        try:
            v = self._run(_VERIFY, {**{k: args[k] for k in keys}, "find_ms": FIND_AFTER_POST_MS})
        except (RateLimitedError, LoginRequiredError, AccountMismatchError):
            raise
        except AdapterError as e:
            log.warning("인스타그램: 게시 뒤 두 번째 확인이 실패함(%s)", type(e).__name__)
            raise self._unverified(first) from e
        return v if isinstance(v, dict) else {}

    def delete_post(self, external_id: str) -> None:
        """포트에 없는 보조 동작: 계약 테스트가 남긴 글을 지운다."""
        self._run(_DELETE, {"code": external_id})

    def fetch_new_comments(
        self, post_external_ids: list[str], since: datetime | None
    ) -> list[Comment]:
        """내 글에 달린 남의 댓글. 글 화면에 처음 보이는 댓글까지만 읽는다."""
        self._need("fetch_comments")
        rows: list[dict] = []
        errors: list[Exception] = []
        skipped: list[str] = []
        read = 0  # 읽은 묶음 수. 댓글이 0개여도 읽은 것이다(C37: "0개"와 "못 읽음"을 가른다)
        ids = list(post_external_ids)
        for i in range(0, len(ids), COMMENT_BATCH):
            try:
                data = self._run(_COMMENTS, {"codes": ids[i : i + COMMENT_BATCH]}) or []
                if isinstance(data, dict):  # {rows, failed}: 본문이 안 열린 글은 건너뜀(C37)
                    rows += data.get("rows") or []
                    skipped += list(data.get("failed") or [])
                else:
                    rows += data
                read += 1
            except RateLimitedError:
                raise  # 남은 묶음도 막힌다. 읽은 것도 버려 since를 앞당기지 않는다(다음에 다시 읽음)
            except AdapterError as e:
                errors.append(e)
        if errors and not read:
            raise errors[0]
        if skipped:
            log.warning(
                "%s 댓글: 본문이 열리지 않은 글 %d개를 건너뜀: %s",
                self.platform,
                len(skipped),
                skipped[:4],
            )
        if errors:
            # 일부 글을 못 읽으면 그 글의 새 댓글을 다음 실행에서 놓칠 수 있다(since가 앞당겨짐)
            log.warning(
                "%s 댓글: 글 묶음 %d개를 읽지 못함: %s", self.platform, len(errors), errors[0]
            )
        out: list[Comment] = []
        for r in rows:
            if norm_handle(r["handle"]) == self.handle or not r.get("text"):
                continue  # 내 캡션·내 답글
            at = datetime.fromisoformat(r["at"].replace("Z", "+00:00"))
            if since is not None and at <= since:
                continue
            out.append(
                Comment(
                    platform="instagram",
                    external_id=f"{r['handle']}:{r['cid']}",
                    post_external_id=r["parent"],
                    author_id=r["handle"],
                    author_name=r["handle"],
                    text=r["text"],
                    created_at=at,
                )
            )
        return out

    def reply(self, comment: Comment, text: str) -> str:
        self._need("reply")
        author, cid = _split_comment_id(comment.external_id)
        args = {
            "parent": comment.post_external_id,
            "author": author,
            "cid": cid,
            "text": text,
            "probe": reply_probe(text),
        }
        d = self._run(_REPLY, args) or {}
        if not d.get("ok"):
            log.warning("인스타그램: 답글은 보냈지만 확인하지 못함(%s)", comment.external_id)
            return ""  # 빈 값 = 확인 못 함. 엔진이 사람에게 넘긴다(C23)
        # 웹 화면에서 답글 ID를 안정적으로 얻을 수 없다. "화면에서 확인됨"을 뜻하는 표지만 돌려준다
        return f"seen:{comment.external_id}"

    def hide_comment(self, comment: Comment) -> None:
        self._need("hide_comment")  # 미지원(ADR 0018) → NotSupportedError

    def read_post_metrics(self, post_external_id: str) -> PostMetrics:
        self._need("post_metrics")
        d = self._run(_POST_METRICS, {"code": post_external_id}) or {}
        text = str(d.get("text") or "")
        got = parse_insights(text)
        if views_pending(text, got):
            # 집계 전(--)은 장애가 아니다. 가짜 0도 저장하지 않고 비워 둔다. 최근 글은 다음 밤 다시 읽어 채운다(C67)
            log.info(
                "인스타그램: 인사이트 조회수 집계 전(--), 다음 실행에 다시 읽음: %s",
                post_external_id,
            )
        # 있을 수 없는 값은 0으로 저장하지 않고 실패로 남긴다(C44: 틀린 0이 한 달 동안 "성공"으로 쌓였다)
        elif why := impossible_zero(got):
            err = PlatformError(f"인스타그램: {why}: {post_external_id}", "ui_changed")
            page = d.get("page")
            ev = self._save_evidence(
                "ui_changed", page if isinstance(page, dict) else None, str(err)
            )
            if ev is not None:
                err.evidence_dir = str(ev)
                err.args = (f"{err.args[0]} (증거: {ev.name})",)
            raise err
        comments = got["comments"]
        if comments is None and isinstance(d.get("comments"), int):
            comments = d["comments"]  # 인사이트에 댓글 항목이 없으면 화면의 댓글 개수
        return PostMetrics(
            platform="instagram",
            post_external_id=post_external_id,
            captured_at=self._now(),
            views=got["views"],
            reach=got["reach"],
            likes=got["likes"],
            comments=comments,
            saves=got["saves"],
            shares=got["shares"],
        )

    def read_account_metrics(self) -> AccountMetrics:
        self._need("account_metrics")
        d = self._run(_ACCOUNT_METRICS, {}) or {}
        return AccountMetrics(
            platform="instagram", captured_at=self._now(), followers=d.get("followers")
        )
