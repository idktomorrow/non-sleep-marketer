"""C70: 인스타그램 본문 없는 중복 게시(incidents/0018). 새로 넣은 JS 함수만 node에서 가짜 탭·가짜 칸에 대고 돌린다.

- `nsmEnsureCaption`(aside_common.JS_CAPTION): 공유 전 본문 칸을 읽어 확인, 한 번 다시 넣기, 그래도 없으면 'ui'.
- `findMine`·`postInfo`(instagram.JS_IG): 문구 글 우선, 본문 없는 새 4:5 카드 글은 `blank` 후보, 본문 없는 글의 시각.

실계정·브라우저 없음. 시간은 가짜(sleep이 바로 끝남). node가 없으면 건너뛴다.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

import pytest

from nsm.adapters.drivers.aside import AsideError, build_script, parse_output
from nsm.adapters.platforms import instagram as IG
from nsm.adapters.platforms.aside_common import JS_CAPTION
from nsm.domain.labels import VIRTUAL_PERSON_TEXT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node 없음")

TEXT = (
    "AI 가상인물 포함 게시물\n\n가을 원두 고르는 법 다섯 가지를 정리했어요\n\n"
    "출처: 커피 협회 안내문\n#홈카페"
)
FIRST_LINE = "AI 가상인물 포함 게시물"


def _probe(text: str = TEXT) -> str:
    from nsm.adapters.platforms.aside_common import post_probe

    return post_probe(text)


PROBE = _probe()


def _run(body: str, args: dict[str, Any]) -> Any:
    src = "globalThis.sleep = async () => {};\n" + build_script(body, {**args, "__files": []})
    proc = subprocess.run(  # noqa: S603  고정된 node + 표준 입력 스크립트
        [NODE, "--input-type=module", "-"],
        input=src,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    res = parse_output(proc.stdout, proc.stderr, proc.returncode)
    if not res.get("ok"):
        raise AsideError(res.get("error", ""), code=res.get("code") or "script")
    return res.get("data")


# --- 공유 전 본문 확인 ------------------------------------------------------------------

# 가짜 본문 칸과 키보드.
# SCN.keys: 'lines'(여러 줄 insertText도 다 들어감, 스레드처럼) | 'first'(여러 줄을 한 번에 넣으면 첫 줄만,
#           2026-12-18 바뀐 인스타그램 편집기) | 'none'(아무것도 안 들어감)
# SCN.fill: 'ok' | 'first'(첫 줄만) | 'drop'(안 들어감) | 'throw'(편집기가 거절)
_BOX = r"""
const SCN = __SCN__;
const log = [];
let content = SCN.start || '';
const keys = SCN.keys || 'lines';
const box = {
  evaluate: async (fn) => fn({ innerText: content }),
  click: async () => { log.push('click'); },
  fill: async (t) => {
    log.push('fill');
    if (SCN.fill === 'throw') throw new Error('Element is not an <input>');
    if (SCN.fill === 'ok') content = t;
    if (SCN.fill === 'first') content = t.split('\n')[0];
  },
};
const pg = {
  keyboard: {
    press: async (k) => {
      log.push(k);
      if (k === 'Backspace') content = '';
      if (k === 'Enter' && keys !== 'none') content += '\n';
    },
    insertText: async (t) => {
      log.push('insertText');
      if (keys === 'lines') content += t;
      if (keys === 'first') content += t.split('\n')[0];
    },
  },
  evaluate: async () => '입력 칸 2개: -/-, 캡션 추가.../-',
};
let finds = 0;
const findBox = async () => { finds += 1; return box; };
try {
  await nsmEnsureCaption(pg, findBox, __TYPE__);
  return { ok: true, log, finds, content };
} catch (e) {
  return { ok: false, code: e.code, msg: e.message, log };
}
"""


def _caption(scn: dict[str, Any], probe: str = PROBE, lines: bool = False, text: str = TEXT):
    body = JS_CAPTION + _BOX.replace("__SCN__", json.dumps(scn)).replace(
        "__TYPE__", "nsmTypeLines" if lines else "undefined"
    )
    return _run(body, {"text": text, "probe": probe})


def test_caption_already_in_box_passes_without_retyping() -> None:
    r = _caption({"start": TEXT})
    assert r["ok"] and r["log"] == [] and r["finds"] == 1


def test_whitespace_is_folded_before_comparing() -> None:
    start = TEXT.replace("가을 원두 고르는 법 ", "가을  원두 고르는 법\n").replace(
        "출처: ", "출처:\t"
    )
    r = _caption({"start": start})
    assert r["ok"] and r["log"] == []


def test_empty_box_is_retyped_once_with_fill() -> None:
    r = _caption({"start": "", "fill": "ok"})
    assert r["ok"]
    assert r["log"] == ["click", "Control+A", "Backspace", "fill"]
    # 처음 읽기 · 다시 넣을 칸 · 다시 읽기(화면이 다시 그려졌을 수 있어 매번 찾음)
    assert r["finds"] == 3


def test_fill_error_falls_back_to_insert_text_for_threads() -> None:
    r = _caption({"start": "", "fill": "throw", "keys": "lines"})
    assert r["ok"]
    assert r["log"] == ["click", "Control+A", "Backspace", "fill", "insertText"]


def test_instagram_retype_skips_fill_and_types_lines() -> None:
    """리뷰: fill은 contenteditable에서 오류 없이 insertText 한 번으로 넣어 첫 줄만 남긴다. 인스타그램은
    다시 넣을 때 fill을 건너뛰고 바로 줄 단위로 넣는다(바뀐 편집기: 여러 줄 한 번 넣기는 첫 줄만)."""
    r = _caption({"start": FIRST_LINE, "fill": "first", "keys": "first"}, lines=True)
    assert r["ok"] and r["content"] == TEXT
    assert "fill" not in r["log"] and r["log"][:3] == ["click", "Control+A", "Backspace"]
    assert r["log"].count("Enter") == TEXT.count("\n")


def test_only_the_first_line_in_the_box_fails_the_check() -> None:
    """2026-12-18 운영 수정 창 재현: 표기 줄만 남은 칸. 앞 문구·마지막 줄이 없어 공유하지 않는다."""
    r = _caption({"start": FIRST_LINE, "fill": "first"})
    assert not r["ok"] and r["code"] == "ui"
    assert "본문 칸에 글자가 들어가지 않아 공유하지 않음" in r["msg"]
    assert "캡션 추가" in r["msg"]  # dialog 안 입력 칸 이름 요약


def test_missing_last_line_is_retyped() -> None:
    """앞 문구는 있는데 마지막 줄("출처: …")이 없으면 끝까지 안 들어간 것이다."""
    cut = TEXT[: TEXT.index("출처")]
    assert PROBE[:10] in cut.replace("\n", " ")
    r = _caption({"start": cut, "fill": "ok"})
    assert r["ok"] and r["log"].count("fill") == 1


def test_still_empty_stops_with_ui_error_and_field_summary() -> None:
    r = _caption({"start": "", "fill": "drop", "keys": "none"})
    assert not r["ok"] and r["code"] == "ui"
    assert "입력 칸 2개" in r["msg"]
    assert r["log"].count("fill") == 1  # 다시 넣기는 한 번만


def test_without_probe_the_first_ten_characters_and_last_line_are_expected() -> None:
    assert _caption({"start": TEXT}, probe="")["ok"]
    assert not _caption({"start": FIRST_LINE, "fill": "drop"}, probe="")["ok"]


def test_single_line_text_passes_with_the_same_line_twice() -> None:
    one = "AI 가상인물 포함 게시물 한 줄짜리 본문입니다"
    assert _caption({"start": one}, probe=_probe(one), text=one)["ok"]


# 줄 단위 넣기: insertText → Enter → insertText …, 빈 줄은 Enter만, CRLF는 줄 하나로
_TYPE = r"""
const log = [];
const pg = { keyboard: {
  press: async (k) => { log.push(k); },
  insertText: async (t) => { log.push('insertText:' + t); },
} };
await nsmTypeLines(pg, ARGS.text);
return log;
"""


def test_type_lines_presses_enter_between_lines_and_for_blank_lines() -> None:
    log = _run(JS_CAPTION + _TYPE, {"text": "첫 줄\r\n둘째 줄\n\n셋째 줄"})
    assert log == [
        "insertText:첫 줄",
        "Enter",
        "insertText:둘째 줄",
        "Enter",
        "Enter",  # 빈 줄 = Enter 두 번(insertText는 건너뜀)
        "insertText:셋째 줄",
    ]


def test_hashtag_line_inside_the_body_does_not_break_the_check() -> None:
    """리뷰: probe는 해시태그 줄을 뺀 본문이다. 화면 글도 같은 규칙으로 접어 비교해야 맞는다."""
    from nsm.adapters.platforms.aside_common import post_probe

    text = f"{VIRTUAL_PERSON_TEXT}\n짧은 소개\n#태그\n나머지 문장이 여기에 이어집니다\n#홈카페"
    probe = post_probe(text)
    assert probe == "짧은 소개 나머지 문장이 여기에 이어집니다"
    r = _caption({"start": text}, probe=probe, text=text)
    assert r["ok"] and r["log"] == []


# --- 멱등 확인: 문구 글 우선, 본문 없는 새 카드 글 -----------------------------------------

SINCE = "2026-12-14T00:00:00+00:00"
NEW = "2026-12-17T00:00:00.000Z"
OLD = "2026-12-13T00:00:00.000Z"

# postInfo·latestCodes를 가짜로 바꿔 findMine만 돌린다. READS[code]가 있으면 두 번째 읽기부터 그 값
_FIND = r"""
const POSTS = __POSTS__;
const READS = __READS__;
const seen = {};
latestCodes = async (pg, n) => POSTS.map(p => p.code).slice(0, n);
postInfo = async (pg, code) => {
  seen[code] = (seen[code] || 0) + 1;
  return seen[code] > 1 && READS[code] ? READS[code] : POSTS.find(p => p.code === code);
};
const r = await findMine({}, 2, __CONFIRM__);
return { r, seen };
"""


def _find(posts, probe: str = PROBE, reads=None, confirm: bool = True, label=True) -> Any:
    # JS_IG의 함수 선언은 다시 대입할 수 있다(function 선언)
    body = IG.JS_IG + (
        _FIND.replace("__POSTS__", json.dumps(posts))
        .replace("__READS__", json.dumps(reads or {}))
        .replace("__CONFIRM__", "true" if confirm else "false")
    )
    args = {
        "probe": probe,
        "since": SINCE,
        "card_ratio": IG.CARD_RATIO,
        "ratio_tol": IG.RATIO_TOLERANCE,
        "label": VIRTUAL_PERSON_TEXT if label else "",
    }
    out = _run(body, args)
    return out["r"], out["seen"]


def _post(code, text="", at=NEW, ratio=0.8, labeled=None) -> dict:
    # labeled: 글 페이지에 우리 표기 줄이 보이나. 기본은 "본문이 있으면 보임"
    return {
        "code": code,
        "text": text,
        "at": at,
        "ratio": ratio,
        "labeled": bool(text) if labeled is None else labeled,
    }


def test_blank_new_card_post_is_a_candidate_after_a_second_read() -> None:
    r, seen = _find([_post("B1"), _post("OLD1", "다른 글", at=OLD)])
    assert r == {"code": "B1", "blank": True, "ratio": 0.8, "at": NEW}
    assert seen["B1"] == 2  # 본문이 늦게 뜬 것일 수 있어 한 번 더 읽었다(리뷰)


def test_caption_that_appears_on_the_second_read_is_mine() -> None:
    late = _post("B1", f"nonsleepmarketer {VIRTUAL_PERSON_TEXT} {PROBE}")
    r, _ = _find([_post("B1")], reads={"B1": late})
    assert r["code"] == "B1" and not r.get("blank")


def test_without_confirm_there_is_no_second_read() -> None:
    r, seen = _find([_post("B1")], confirm=False)
    assert r["blank"] and seen["B1"] == 1


def test_probe_post_wins_over_an_earlier_blank_post() -> None:
    r, _ = _find([_post("B1"), _post("P2", f"nonsleepmarketer {PROBE} #홈카페")])
    assert r["code"] == "P2" and not r.get("blank")


def test_blank_is_judged_by_the_label_not_only_the_caption_box() -> None:
    """리뷰: 캡션 칸 찾기가 빗나가 다른 칸 글을 읽어도(본문 없는 글) 표기 줄이 없으면 본문 없음이다."""
    r, _ = _find([_post("B1", text="nonsleepmarketer 좋아요 3개 1일", labeled=False)])
    assert r["blank"]


@pytest.mark.parametrize(
    "post",
    [
        _post("B1", at=OLD),  # since 이전
        _post("B1", at=None),  # 시각 없음
        _post("B1", ratio=1.0),  # 4:5 카드가 아님
        _post("B1", ratio=None),  # 이미지 비율 모름
        _post("B1", text="우리 다른 원고", labeled=True),  # 표기 있는 다른 우리 글
        _post("B1", text="", labeled=True),  # 캡션 칸을 못 찾았지만 표기가 보임(리뷰: 본문 있는 글)
    ],
)
def test_blank_rules_ignore_other_posts(post) -> None:
    assert _find([post])[0] is None


def test_without_label_arg_falls_back_to_empty_caption() -> None:
    assert _find([_post("B1", text="다른 글", labeled=False)], label=False)[0] is None
    assert _find([_post("B1")], label=False)[0]["blank"]


def test_no_probe_means_no_idempotency_check_as_before() -> None:
    assert _find([_post("B1")], probe="")[0] is None


# postInfo 안의 화면 읽기를 가짜 document로: 캡션 칸이 없는(본문 없는) 글도 시각을 읽는다
_INFO = r"""
const SCN = __SCN__;
const time = (dt, inComment) => ({
  getAttribute: (n) => (n === 'datetime' ? dt : null),
  closest: (s) => (inComment && s.includes('/c/') ? {} : null),
  parentElement: null,
});
globalThis.document = {
  querySelectorAll(sel) {
    if (sel === 'main img') return [{ naturalWidth: 1080, naturalHeight: 1350, alt: '' }];
    if (sel === 'main time') return SCN.times.map(t => time(t[0], t[1]));
    return [];
  },
  querySelector(sel) { return sel === 'main' ? { innerText: SCN.main || '' } : null; },
};
const pg = {
  goto: async () => {},
  locator: () => ({ count: async () => 1 }),
  evaluate: async (fn, arg) => fn(arg),
  url: () => 'https://www.instagram.com/p/B1/',
};
return await postInfo(pg, 'B1');
"""


def _info(times: list[list[Any]], main: str = "nonsleepmarketer\n아직 댓글이 없습니다.") -> dict:
    body = IG.JS_IG + _INFO.replace("__SCN__", json.dumps({"times": times, "main": main}))
    return _run(body, {"handle": "nonsleepmarketer", "label": VIRTUAL_PERSON_TEXT})


def test_post_without_caption_still_reports_its_time() -> None:
    r = _info([[NEW, False]])
    assert r["text"] == "" and r["at"] == NEW and r["ratio"] == pytest.approx(0.8)
    assert r["labeled"] is False


def test_label_anywhere_on_the_post_page_counts() -> None:
    r = _info([[NEW, False]], main=f"nonsleepmarketer\n{VIRTUAL_PERSON_TEXT}\n\n본문")
    assert r["labeled"] is True


def test_post_time_skips_comment_times() -> None:
    assert _info([[OLD, True], [NEW, False]])["at"] == NEW
    assert _info([[OLD, True]])["at"] is None


# --- 수정된 글(2026-12-18 /p/DhBxQMEI4ak/): 머리 칸 4줄을 캡션 칸으로 읽지 않는다 -------------------

_EDITED = r"""
const H = 'nonsleepmarketer';
const link = { href: '/' + H + '/' };
const mk = (text, parent, hasHandle) => ({
  innerText: text,
  parentElement: parent,
  querySelector: (sel) => (sel.includes('/c/') ? null : sel.includes('href="/' + H + '/"') && hasHandle ? link : null),
});
const outer = mk(__OUTER__, null, true);
const head = mk(__HEAD__, outer, true);
const t = { innerText: '5분', parentElement: head, closest: () => null,
  getAttribute: (n) => (n === 'datetime' ? '2026-12-18T02:35:00.000Z' : null) };
globalThis.document = {
  querySelectorAll(sel) {
    if (sel === 'main img') return [{ naturalWidth: 1080, naturalHeight: 1350, alt: '' }];
    if (sel === 'main time') return [t];
    return [];
  },
  querySelector(sel) { return sel === 'main' ? { innerText: __OUTER__ } : null; },
};
const pg = { goto: async () => {}, locator: () => ({ count: async () => 1 }), evaluate: async (fn, arg) => fn(arg) };
return await postInfo(pg, 'DhBxQMEI4ak');
"""


def _edited(head: str, outer: str) -> str:
    return IG.JS_IG + _EDITED.replace("__OUTER__", json.dumps(outer)).replace(
        "__HEAD__", json.dumps(head)
    )


@pytest.mark.parametrize(
    "head",
    [
        "nonsleepmarketer\n수정됨\n·\n5분",  # 2026-12-18 실제 모양(4줄)
        "nonsleepmarketer\n수정됨 •\n5분",  # 점이 붙은 한 줄(리뷰)
        "nonsleepmarketer\nEdited\n•\n5분",  # 영어 화면(리뷰)
    ],
)
def test_edited_post_header_is_skipped_for_the_caption_box(head) -> None:
    body = _edited(head, head + "\n" + TEXT)
    r = _run(body, {"handle": "nonsleepmarketer", "label": VIRTUAL_PERSON_TEXT})
    assert (
        PROBE in r["text"] and "출처: 커피 협회 안내문" in r["text"]
    )  # 머리 4줄(길이 26)이 아니라 바깥 칸
    assert r["at"] == "2026-12-18T02:35:00.000Z" and r["labeled"] is True


def test_header_only_page_has_no_caption_text() -> None:
    outer = "nonsleepmarketer\n수정됨\n·\n5분"  # 본문 없는 수정 글: 바깥 칸도 머리 줄뿐
    body = _edited(outer, outer)
    r = _run(body, {"handle": "nonsleepmarketer", "label": VIRTUAL_PERSON_TEXT})
    assert r["text"] == "" and r["labeled"] is False


# --- 인스타그램 본문 칸 고르기: "캡션 추가..." -------------------------------------------------

_PICK = r"""
const FIELDS = __FIELDS__;
globalThis.document = { querySelectorAll: () => FIELDS.map(f => ({ getAttribute: (n) => f[n] ?? null })) };
const pg = { evaluate: async (fn) => fn(), locator: () => ({ nth: (i) => ({ picked: i }) }) };
__CAPTIONBOX__
return (await captionBox()).picked;
"""


def _pick(fields: list[dict[str, str]]) -> int:
    js = IG._PUBLISH
    code = js[js.index("const captionBox") : js.index("const cap = await captionBox();")]
    body = _PICK.replace("__FIELDS__", json.dumps(fields)).replace("__CAPTIONBOX__", code)
    return _run(body, {})


@pytest.mark.parametrize(
    ("fields", "want"),
    [
        ([{"aria-label": "검색"}, {"aria-label": "캡션 추가..."}], 1),  # 2026-12-18 실제 이름
        ([{"aria-label": "검색"}, {"aria-placeholder": "문구 입력..."}], 1),
        ([{"aria-label": "x"}, {"placeholder": "Write a caption..."}], 1),
        ([{"aria-label": "x"}, {"aria-label": "y"}], 0),  # 이름으로 못 고르면 첫 칸
    ],
)
def test_caption_box_is_picked_by_name(fields, want) -> None:
    assert _pick(fields) == want
