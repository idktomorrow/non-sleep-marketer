"""Aside 고정 스크립트(JS 템플릿)의 구조 검사 (배치 C21).

브라우저 없이 돌릴 수 있는 범위: 안내 대화상자 닫기가 들어 있고, 업로드 흐름이 그것을 올바른 순서로 부르는지.
실제 화면 확인은 운영 계정에 올리는 계약 테스트(-m contract)와 수동 진단으로 한다.
"""

from __future__ import annotations

import re

from nsm.adapters.platforms import aside_common, instagram, threads


def _between(js: str, start: str, end: str) -> str:
    i = js.index(start)
    return js[i : js.index(end, i)]


def test_common_helpers_define_prompt_dismissal() -> None:
    js = aside_common.JS_ASSERT_HANDLE
    body = _between(js, "async function nsmDismissPrompts", "async function nsmUntil")
    assert "나중에 하기" in js and "Not Now" in js
    # 알림 안내 대화상자만 닫는다(업로드 창의 "취소" 같은 버튼은 건드리지 않음). 제목 요소가 없어도 첫 줄로 본다
    assert re.search(r"/알림\|Notification[^/]*/i\.test\(heading\)", body)
    assert '[role="heading"]' in body and "split(" in body


def test_mark_icon_searches_every_matching_scope_once() -> None:
    body = _between(
        aside_common.JS_ASSERT_HANDLE, "async function nsmMarkIcon", "nsmDismissPrompts"
    )
    assert "document.querySelectorAll(scopeSel)" in body
    assert "document.querySelector(scopeSel)" not in body
    assert (
        "new Set(" in body
    )  # 겹치는 scope에서 같은 아이콘이 두 번 세어지면 nth가 밀린다(스레드 답글 대상)


def test_instagram_publish_order_and_dismissal() -> None:
    js = instagram._PUBLISH
    # 계정 확인 → 멱등 확인(이미 올라갔나) → 파일 받기 → 안내 창 닫기 → 파일 넣기 → 자르기
    order = [
        "await nsmAssertHandle(pg, readHandle)",
        "findMine(pg, 2)",
        "await nsmFiles()",
        "await nsmDismissPrompts(pg)",
        "setInputFiles(files)",
        "'자르기 선택'",
    ]
    # 앞 단계 뒤에서부터 찾는다(nsmDismissPrompts는 도우미 nextStep 안에도 먼저 나오므로)
    pos = -1
    for s in order:
        pos = js.index(s, pos + 1)
    # 자르기 아이콘을 기다리는 동안에도 닫는다(안내 창이 늦게 떠도 됨)
    crop_wait = _between(js, "const crop = await nsmUntil(", "30000)")
    assert "nsmDismissPrompts(pg)" in crop_wait and "'자르기 선택'" in crop_wait
    # 다음 단계로 넘어갈 때도 닫는다
    next_step = _between(js, "async function nextStep", "return false;")
    assert "nsmDismissPrompts(pg)" in next_step
    assert next_step.index("nsmDismissPrompts(pg)") < next_step.index(
        "clickDialogButton(pg, '다음')"
    )


def test_instagram_reply_does_not_click_the_box_after_reply_button() -> None:
    """C22: "답글 달기" 뒤에 입력창을 마우스로 클릭하면 답글 대상이 풀려 새 댓글이 된다(2026-10-19 실험)."""
    js = instagram._REPLY
    seg = _between(js, "'답글 달기'", "insertText(ARGS.text)")
    assert ".click();" in seg.split("nsmWait(")[0]  # 답글 달기 버튼은 누른다
    after_box = seg.split("nsmWait(")[1]
    assert "box.click()" not in after_box and "press('End')" not in after_box
    assert (
        "startsWith('@' + ARGS.author)" in after_box
    )  # 채워진 "@작성자"로 답글 상태를 확인한 뒤 쓴다
    assert "e.focus()" in after_box


def test_instagram_reply_sends_with_enter_before_clicking() -> None:
    """C25: 전송은 Enter(초점 유지). 마우스로 "게시"를 누르는 건 Enter가 안 먹었을 때만."""
    js = instagram._REPLY
    seg = _between(js, "insertText(ARGS.text)", "여기부터는 답글이 나갔을 수 있으니")
    assert "press('Enter')" in seg
    assert seg.index("press('Enter')") < seg.index("'게시'")
    assert "readBox()) === ''" in seg  # 글이 비워졌는지로 전송을 확인한 뒤에만 버튼으로 간다


def test_threads_publish_still_asserts_handle_before_upload() -> None:
    js = threads._PUBLISH
    assert js.index("await nsmAssertHandle(pg, readHandle)") < js.index("await nsmFiles()")


def test_instagram_publish_retries_find_after_share_c67() -> None:  # (1)
    js = instagram._PUBLISH
    # "공유되었습니다" 확인 → Escape → 예산(find_ms, 25초 여유) 안에서 3초 간격 반복
    order = [
        "/공유되었습니다|게시물이 공유/",
        "await pg.keyboard.press('Escape')",
        "await nsmUntil(",
    ]
    pos = -1
    for s in order:
        pos = js.index(s, pos + 1)
    loop = js[js.index("const wait = Math.min(ARGS.find_ms") : js.index("if (mine) return")]
    assert "nsmLeft() - 25000" in loop and "ARGS.probe && wait > 0" in loop
    assert re.search(
        r"nsmUntil\(async \(\) => \(nsmLeft\(\) > 25000 \? await findOnce\(\) : null\), wait, 3000\)",
        loop,
    )
    # 회차 안 예외는 그 회차만 '못 찾음'(바깥 catch로 빠져 반복이 끝나지 않게)
    find_once = _between(js, "const findOnce", "\n  };")
    # C70: 본문 없는 후보에서는 멈추지 않고(blankSeen) 끝까지 찾는다
    assert "const r = await findMine(pg, 2, false);" in find_once and "return null" in find_once
    # 요청 제한·로그인·계정 불일치는 삼키지 않는다(다시 열수록 나빠짐, 리뷰 반영)
    assert "['ratelimit', 'login', 'mismatch'].includes(e.code)) throw e" in find_once
    # 옛 한 번짜리 확인은 없다
    assert "nsmLeft() > 25000 ? await findMine(pg, 2) : null" not in js


def test_instagram_idempotency_check_stays_before_files_c67() -> None:  # (2)
    js = instagram._PUBLISH
    before = js.index("const before = await findMine(pg, 2);")
    assert before < js.index("await nsmFiles()")


def test_instagram_profile_goto_has_deadline_timeout_c67() -> None:  # (3)
    deadline = "{ timeout: Math.max(1000, Math.min(30000, nsmLeft() - 10000)) }"
    body = _between(instagram.JS_IG, "async function latestCodes", "return await pg.evaluate")
    assert deadline in body
    assert body.index("pg.goto(") < body.index("nsmLeft() - 10000")
    # 글 페이지(postInfo)도 같은 규칙(반복의 마지막 회차가 마감을 넘기지 않게, 리뷰 반영)
    info = _between(instagram.JS_IG, "async function postInfo", "await nsmNeed(")
    assert "pg.goto(" in info and deadline in info


def test_instagram_post_metrics_returns_screen_text_when_no_number_c67() -> None:  # (4)
    js = instagram._POST_METRICS
    assert "t2 = ready || (await read());" in js
    # 숫자를 기다리는 20초 대기는 그대로(느린 로딩에서 진짜 숫자를 놓치지 않게)
    assert js.index("const ready = await nsmUntil(") < js.index("t2 = ready || (await read());")


def test_instagram_verify_script_reuses_find_loop_c69() -> None:
    js = instagram._VERIFY
    # _PUBLISH처럼 로그인·핸들 확인 뒤 프로필에서 찾는다(업로드·게시 단계는 없다)
    assert js.index("nsmAssertHandle(pg, readHandle)") < js.index("const findOnce")
    assert "setInputFiles" not in js and "'공유하기'" not in js
    loop = js[js.index("const wait = Math.min(ARGS.find_ms") : js.index("if (mine) return")]
    assert "Math.min(ARGS.find_ms, nsmLeft() - 25000)" in loop
    assert "nsmLeft() > 25000 ? await findOnce() : null" in loop  # 회차 가드
    find_once = _between(js, "const findOnce", "\n  };")
    assert "['ratelimit', 'login', 'mismatch'].includes(e.code)) throw e" in find_once
    # 프로필·글 페이지 goto는 마감 기반 시간 제한(JS_IG 공통)
    assert "{ timeout: Math.max(1000, Math.min(30000, nsmLeft() - 10000)) }" in js
    assert "return { code: mine.code, ratio: mine.ratio, blank: !!mine.blank }" in js  # C70: blank
    assert "return { code: '', page:" in js and "nsmEvidence()" in js
    # 같은 문자열을 _PUBLISH와 나눠 쓴다
    assert instagram._JS_FIND_LOOP in js and instagram._JS_FIND_LOOP in instagram._PUBLISH


def test_instagram_publish_reports_stop_code_c69() -> None:
    """리뷰: 바깥 catch가 반복을 끝낸 오류 종류를 돌려줘 Python이 두 번째 확인을 건너뛸 수 있다."""
    js = instagram._PUBLISH
    tail = js[js.rindex("} catch (e) {") :]
    assert "posted: 'unknown', stop: (e && e.code) || ''" in tail


# --- C70: 본문 없는 중복 게시 막기(incidents/0018) ---------------------------------------


def test_instagram_caption_is_checked_before_threads_switch_and_share_c70() -> None:
    js = instagram._PUBLISH
    order = [
        "await nsmTypeLines(pg, ARGS.text);",  # 줄 단위 넣기(2026-12-18 확인)
        "await nsmEnsureCaption(pg, captionBox, nsmTypeLines);",
        "await threadsSwitch(true);",
        "clickDialogButton(pg, '공유하기')",
    ]
    pos = [js.index(s) for s in order]
    assert pos == sorted(pos)
    assert "async function nsmEnsureCaption" in js  # JS_CAPTION을 붙였다


def test_instagram_caption_box_prefers_named_field_c70() -> None:
    box = _between(instagram._PUBLISH, "const captionBox", "const cap = await captionBox();")
    assert "/문구|캡션|caption/i" in box  # "캡션 추가..."(2026-12-18 실제 이름)
    assert "aria-label" in box and "aria-placeholder" in box and "'placeholder'" in box
    assert "Math.max(0, es.findIndex(" in box  # 없으면 첫 칸


def test_caption_retype_and_stop_c70() -> None:
    js = aside_common.JS_CAPTION
    retry = _between(js, "async function nsmEnsureCaption", "\n}")
    seq = [
        "await box.click();",
        "press('Control+A')",
        "press('Backspace')",
        # 인스타그램(type=nsmTypeLines)은 fill 없이 줄 단위로, 스레드는 fill(거절되면 insertText 한 번)
        "if (type) await type(pg, ARGS.text);",
        "try { await box.fill(ARGS.text); } catch (e) { await pg.keyboard.insertText(ARGS.text); }",
        "throw new NsmError('ui', '본문 칸에 글자가 들어가지 않아 공유하지 않음(' + (await nsmEditableInfo(pg))",
    ]
    pos = [retry.index(s) for s in seq]
    assert pos == sorted(pos)
    assert (
        retry.count("nsmCaptionHas(await findBox())") == 2
    )  # 처음 읽기 + 다시 넣은 뒤 읽기(칸을 다시 찾음)
    assert "ARGS.probe || nsmBodyFold(ARGS.text).slice(0, 10)" in js
    # post_probe와 같은 규칙: 해시태그 줄을 빼고 공백 접기(리뷰)
    assert "!x.startsWith('#')" in js and "replace(/\\s+/g, ' ')" in js


def test_threads_caption_is_checked_after_images_before_post_button_c70() -> None:
    js = threads._PUBLISH
    order = [
        "await pg.keyboard.insertText(ARGS.text);",
        "setInputFiles(files)",
        "'이미지 미리보기가 나타나지 않음'",
        "await nsmEnsureCaption(pg, async () => dlg.locator('[contenteditable=\"true\"]').first());",
        "nsmClickText(dlg, '게시')",
    ]
    pos = [js.index(s) for s in order]
    assert pos == sorted(pos)
    assert "async function nsmEnsureCaption" in js


def test_instagram_find_mine_blank_candidate_c70() -> None:
    fm = _between(instagram.JS_IG, "async function findMine", "\n  return blank;")
    assert "Math.abs(info.ratio - ARGS.card_ratio) <= ARGS.ratio_tol" in fm
    assert "0.8" not in fm and "0.03" not in fm  # 숫자는 Python이 넘긴다
    # 본문 없음 = 표기 줄이 글 페이지에 없음(표기 인자가 없으면 캡션 칸이 빔)
    assert "(ARGS.label ? !info.labeled : info.text === '')" in fm
    assert "bare(info) && info.at && recent(info) && card" in fm
    # 문구 글은 바로 돌려주고(우선), 본문 없는 글은 다시 읽어 확인한 첫 후보만 끝에 돌려준다
    assert fm.index("if (mine(info)) return info;") < fm.index(
        "blank = { code: info.code, blank: true"
    )
    assert "if (confirm) {" in fm and "again = await postInfo(pg, code);" in fm


def test_find_loop_does_not_stop_on_a_blank_candidate_c70() -> None:
    loop = instagram._JS_FIND_LOOP
    assert "if (r && r.blank) { blankSeen = r; return null; }" in loop
    assert ": null) || blankSeen;" in loop


def test_instagram_post_info_reads_time_without_caption_c70() -> None:
    info = _between(instagram.JS_IG, "async function postInfo", "async function latestCodes")
    fallback = info[info.index("if (!capAt)") :]
    assert "main time" in fallback and "!t.closest('a[href*=\"/c/\"]')" in fallback


def test_instagram_scripts_pass_blank_flag_c70() -> None:
    assert "existing: true, blank: !!before.blank" in instagram._PUBLISH
    assert "posted: true, blank: !!mine.blank" in instagram._PUBLISH
    assert "{ code: mine.code, ratio: mine.ratio, blank: !!mine.blank }" in instagram._VERIFY


def test_instagram_types_caption_line_by_line_c70() -> None:
    js = instagram._PUBLISH
    share = js[js.index("const cap = await captionBox();") : js.index("await threadsSwitch(true);")]
    assert "insertText(ARGS.text)" not in share  # 여러 줄 한 번 넣기는 첫 줄만 남는다
    lines = _between(aside_common.JS_CAPTION, "async function nsmTypeLines", "\n}")
    assert "replace(/\\r\\n/g, '\\n').split('\\n')" in lines
    assert "if (i > 0) await pg.keyboard.press('Enter');" in lines
    assert "if (lines[i]) await pg.keyboard.insertText(lines[i]);" in lines


def test_threads_keeps_single_insert_text_c70() -> None:
    """스레드는 기존 insertText로 정상 동작한다: 1차 입력은 그대로, 본문 확인(앞+끝 줄)만 받는다."""
    js = threads._PUBLISH
    assert "await pg.keyboard.insertText(ARGS.text);" in js
    assert "await nsmTypeLines(" not in js
    assert (
        "await nsmEnsureCaption(pg, async () => dlg.locator('[contenteditable=\"true\"]').first());"
        in js
    )


def test_caption_check_reads_the_last_line_too_c70() -> None:
    js = aside_common.JS_CAPTION
    has = _between(js, "async function nsmCaptionHas", "\n}")
    assert "t.includes(nsmCaptionWant()) && t.includes(nsmCaptionTail())" in has
    tail = _between(js, "function nsmCaptionTail", "\n}")
    assert "!x.startsWith('#')" in tail and "slice(0, 40)" in tail and "ls[ls.length - 1]" in tail


def test_instagram_create_menu_has_old_and_new_paths_c72() -> None:
    """C72(incidents/0019): "새로운 게시물" → "게시물"(예전)과 왼쪽 "게시물" 한 번(2026-12-22) 둘 다."""
    js = instagram._PUBLISH
    menu = _between(js, "// 만들기 메뉴(C72", "await nsmDismissPrompts(pg);")
    # 한 번의 기다림 안에서 예전 이름을 먼저, 그다음 새 이름을 svg 이름으로만 찾는다
    find = _between(menu, "const createMenu", "const postIcons")
    assert find.count("nsmNeed(") == 1
    assert find.index("nsmMarkIcon(pg, null, '새로운 게시물', 0)") < find.index(
        "nsmMarkIcon(pg, null, '게시물', 0)"
    )
    assert "'\"새로운 게시물\"·\"게시물\" 메뉴 없음', 'ui'" in find
    assert '"새로운 게시물" 메뉴 없음\'' not in js  # 예전 문구는 없다
    # 두 번째 "게시물" 누르기는 예전 화면에서만, 누르기 전에 있던 "게시물"은 건너뛴다(리뷰)
    two = _between(menu, "if (createMenu.twoStep) {", "} else {")
    assert "nsmMarkIcon(pg, null, '게시물', postIcons)" in two
    assert menu.index("const postIcons") < menu.index("await createMenu.el.click()")
    # 한 번 누르기는 창이 떠야 한다. 안 뜨면 화면 변경(리뷰)
    one = menu[menu.index("} else {") :]
    assert "'\"게시물\"을 눌렀으나 만들기 창이 뜨지 않음', 'ui'" in one
    # 이 뒤의 업로드 흐름은 그대로: 파일 칸은 메뉴 다음
    assert js.index("// 만들기 메뉴(C72") < js.index('input[type="file"]')
