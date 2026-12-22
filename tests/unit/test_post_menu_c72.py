"""C72: 인스타그램 만들기 메뉴 두 갈래(incidents/0019). `_PUBLISH`의 메뉴 찾기 조각만 node에서 가짜 화면에 대고 돌린다.

- 예전 화면: "새로운 게시물"을 누르면 하위 메뉴 "게시물"이 생긴다 → 두 번 누른다.
- 2026-12-22 화면: 왼쪽 메뉴에 "게시물"만 있고 한 번 누르면 "새 게시물 만들기" 창이 뜬다 → 한 번만.
- 둘 다 없음 → 'ui' 오류(화면 변경).

실계정·브라우저 없음. 시간은 가짜(sleep이 시계를 앞으로 돌린다). node가 없으면 건너뛴다.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

import pytest

from nsm.adapters.drivers.aside import AsideError, build_script, parse_output
from nsm.adapters.platforms import instagram as IG

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node 없음")

START = "// 만들기 메뉴(C72"
END = '// "알림 설정" 안내가'


def _menu_chunk() -> str:
    src = IG._PUBLISH
    a, b = src.index(START), src.index(END)
    assert a < b
    return src[a:b]


# 가짜 화면: svg 아이콘(aria-label)과 그것을 감싼 버튼. 누른 버튼의 id(이름#번호)를 log에 남긴다.
# SCN.icons: 처음 보이는 아이콘 이름들. SCN.submenu: "새로운 게시물"을 누르면 생기는 아이콘(예전 화면)
# SCN.opens: 누르면 대화상자가 뜨는 아이콘 id(기본: 처음 아이콘 중 "게시물")
_SCREEN = r"""
let now = 0;
Date.now = () => now;
globalThis.sleep = async (ms) => { now += ms || 0; };
const SCN = __SCN__;
const log = [];
const icons = [];
let dialogs = 0;
const addIcon = (name) => {
  const btn = { id: name + '#' + icons.length, name, mark: null, setAttribute(k, v) { this.mark = v; } };
  icons.push({ getAttribute: (n) => (n === 'aria-label' ? name : null), querySelector: () => null, closest: () => btn });
};
(SCN.icons || []).forEach(addIcon);
const opens = SCN.opens || icons.map(s => s.closest()).filter(b => b.name === '게시물').map(b => b.id);
globalThis.document = {
  querySelectorAll: (sel) => (sel === 'svg' ? icons : []),
  body: { innerText: SCN.body || '' },
};
const pg = {
  url: () => 'https://www.instagram.com/',
  evaluate: async (fn, arg) => fn(arg),
  locator: (sel) => ({
    count: async () => (sel === '[role="dialog"]' ? dialogs : 0),
    click: async () => {
      const key = (sel.match(/data-nsm-mark="([^"]+)"/) || [])[1];
      const hit = icons.map(s => s.closest()).find(b => b.mark === key);
      log.push(hit ? hit.id : '?');
      if (!hit) return;
      if (hit.name === '새로운 게시물') (SCN.submenu || []).forEach(addIcon);
      if (opens.includes(hit.id)) dialogs += 1;
    },
  }),
};
__CHUNK__
return log;
"""


def _run(scn: dict[str, Any]) -> Any:
    body = IG.JS_IG + _SCREEN.replace("__SCN__", json.dumps(scn, ensure_ascii=False)).replace(
        "__CHUNK__", _menu_chunk()
    )
    src = build_script(body, {"handle": "nonsleepmarketer", "__files": []})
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


def test_old_screen_clicks_new_post_then_post() -> None:
    log = _run({"icons": ["홈", "검색", "새로운 게시물", "프로필"], "submenu": ["게시물"]})
    assert log == ["새로운 게시물#2", "게시물#4"]


def test_new_screen_clicks_the_left_post_menu_once() -> None:
    # 2026-12-22 증거의 왼쪽 메뉴 이름 그대로. "게시물"을 누른 뒤에도 그 아이콘은 남지만 다시 누르지 않는다
    left = [
        "홈",
        "릴스",
        "메시지",
        "검색",
        "알림",
        "프로페셔널 대시보드",
        "게시물",
        "라이브 방송",
        "광고",
        "설정",
    ]
    assert _run({"icons": left}) == ["게시물#6"]


def test_old_menu_wins_when_both_are_on_screen() -> None:
    # 리뷰: 두 번째 누르기는 이미 있던 왼쪽 "게시물"(#0)이 아니라 새로 생긴 하위 메뉴(#2)
    log = _run({"icons": ["게시물", "새로운 게시물"], "submenu": ["게시물"]})
    assert log == ["새로운 게시물#1", "게시물#2"]


def test_old_screen_without_submenu_still_goes_on_after_ten_seconds() -> None:
    # 예전처럼: 하위 메뉴가 안 떠도 실패로 끝내지 않는다(다음 단계의 파일 입력 칸 기다리기가 판단)
    assert _run({"icons": ["새로운 게시물"]}) == ["새로운 게시물#0"]


def test_no_menu_is_a_ui_error_with_both_names() -> None:
    with pytest.raises(AsideError) as ei:
        _run({"icons": ["홈", "검색", "프로필"]})
    assert ei.value.code == "ui"
    assert '"새로운 게시물"·"게시물" 메뉴 없음' in str(ei.value)


def test_feed_text_saying_post_is_not_a_menu() -> None:
    # 피드 글 본문의 "게시물" 글자는 svg 이름이 아니라 누르지 않는다
    with pytest.raises(AsideError) as ei:
        _run({"icons": ["홈"], "body": "새 게시물 3개\n게시물"})
    assert ei.value.code == "ui"


def test_one_click_that_opens_no_dialog_is_a_ui_error() -> None:
    # 리뷰: 엉뚱한 "게시물"을 눌러 창이 안 뜨면 시간 초과가 아니라 화면 변경으로
    with pytest.raises(AsideError) as ei:
        _run({"icons": ["홈", "게시물"], "opens": []})
    assert ei.value.code == "ui"
    assert "만들기 창이 뜨지 않음" in str(ei.value)
