"""C35: 설정 화면의 API 키 칸. 등록·덮어쓰기·삭제·확인, 값은 어디에도 나오지 않는다(PR #101 S13에서 가져와 고침)."""

from __future__ import annotations

import logging
from concurrent.futures import Future
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from nsm.app.keys import check_key, check_text
from nsm.app.server import AppState, create_app
from nsm.config.secrets import MemorySecretStore
from nsm.store.repo import Repository
from tests.app.test_dashboard import _run_now

# 가짜 값(진짜 키 아님). 페이지·로그·파일에 이 문자열이 나오면 안 된다
KEY = "fake-claude-key-AAAAAAAAAAAAAAAAAAAAAAAA"
KEY2 = "fake-claude-key-BBBBBBBBBBBBBBBBBBBBBBBB"
GEMINI = "fake-gemini-key-CCCCCCCCCCCCCCCCCCCCCC"


@pytest.fixture
def env(db, clock, app_config, tmp_path: Path):
    secrets = MemorySecretStore({"gemini_api_key": GEMINI})
    holder = {"cfg": app_config}
    changed: list[int] = []
    checked: list[tuple[str, str | None]] = []

    def fake_check(name: str, value: str | None):
        checked.append((name, value))
        return ("ok", 200)

    state = AppState(
        repo=Repository(db, clock),
        clock=clock,
        get_config=lambda: holder["cfg"],
        set_config=lambda c: holder.__setitem__("cfg", c),
        submit=_run_now,
        adapters={},
        media_dir=tmp_path / "media",
        secrets=secrets,
        on_secrets_changed=lambda: changed.append(1),
        check_key=fake_check,
    )
    return {
        "client": TestClient(create_app(state)),
        "state": state,
        "secrets": secrets,
        "changed": changed,
        "checked": checked,
        "holder": holder,
    }


def _post(env, url, **data):
    return env["client"].post(
        url, data={"csrf": env["state"].csrf_token, **data}, follow_redirects=False
    )


def _page(env, r=None) -> str:
    url = r.headers["location"] if r is not None else "/settings"
    return env["client"].get(url).text


def test_page_shows_presence_only_in_our_order(env) -> None:
    html = _page(env)
    assert 'id="api-keys"' in html and "등록됨" in html and "없음" in html
    assert GEMINI not in html and GEMINI[-4:] not in html  # 끝 4자리도 안 보인다
    c, g, o = html.index("<b>Claude</b>"), html.index("<b>Gemini</b>"), html.index("<b>OpenAI</b>")
    assert c < g < o
    assert "원고·답글을 씁니다. 필수" in html and "무료 구간" in html and "기본은 꺼짐" in html
    assert "하나면" not in html  # "OpenAI 키 하나면 전부" 같은 문구 없음
    assert 'type="password"' in html and 'autocomplete="off"' in html


def test_register_auto_checks_then_overwrite_and_delete(env) -> None:
    r = _post(env, "/settings/keys/anthropic_api_key", value=KEY)
    assert r.status_code == 303
    assert env["secrets"].get("anthropic_api_key") == KEY and env["changed"] == [1]
    assert env["checked"] == [("anthropic_api_key", KEY)]  # 저장 직후 자동 확인
    html = _page(env, r)
    assert "Claude 키를 저장했습니다" in html and "연결됨" in html
    assert KEY not in html and KEY[-4:] not in html
    _post(env, "/settings/keys/anthropic_api_key", value=KEY2)  # 덮어쓰기
    assert env["secrets"].get("anthropic_api_key") == KEY2 and env["changed"] == [1, 1]
    r = _post(env, "/settings/keys/anthropic_api_key/delete")
    assert env["secrets"].get("anthropic_api_key") is None and env["changed"] == [1, 1, 1]
    assert "Claude 키를 지웠습니다" in _page(env, r)


@pytest.mark.parametrize(
    "value",
    ["short-key", "fake key with spaces AAAAAAAAAAAA", " " * 30],
    ids=["short", "space", "blank"],
)
def test_bad_format_is_rejected(env, value: str) -> None:
    r = _post(env, "/settings/keys/anthropic_api_key", value=value)
    assert "키 형식이 아닙니다" in _page(env, r)
    assert env["secrets"].get("anthropic_api_key") is None and env["changed"] == []


def test_requests_without_csrf_are_rejected(env) -> None:
    c = env["client"]
    assert c.post("/settings/keys/anthropic_api_key", data={"value": KEY}).status_code == 403
    assert c.post("/settings/keys/gemini_api_key/delete").status_code == 403
    assert c.post("/settings/keys/gemini_api_key/check").status_code == 403
    assert env["secrets"].get("anthropic_api_key") is None
    assert env["secrets"].get("gemini_api_key") == GEMINI


def test_unknown_key_name_is_400(env) -> None:
    assert _post(env, "/settings/keys/aws_secret", value=KEY).status_code == 400


def test_env_key_cannot_be_deleted_and_says_so(env) -> None:
    env["secrets"].env["openai_api_key"] = "fake-openai-env-key-DDDDDDDDDDDD"
    assert "환경 변수 키라 여기서는 못 지움" in _page(env)
    r = _post(env, "/settings/keys/openai_api_key/delete")
    assert "환경 변수 키라 여기서는 못 지웁니다" in _page(env, r)
    assert env["secrets"].get("openai_api_key") and env["changed"] == []


def test_check_button_shows_result_on_that_row(env) -> None:
    env["state"].check_key = lambda n, v: ("limit", 429)
    r = _post(env, "/settings/keys/gemini_api_key/check")
    html = _page(env, r)
    assert "키는 맞지만 한도·결제 확인 필요(HTTP 429)" in html
    row = html[html.index("<b>Gemini</b>") : html.index("<b>OpenAI</b>")]
    assert "key-check" in row


def test_key_never_reaches_config_db_logs_or_html(env, caplog, tmp_path: Path) -> None:
    from nsm.config.store import save_config

    caplog.set_level(logging.DEBUG)
    _post(env, "/settings/keys/anthropic_api_key", value=KEY)
    _post(env, "/settings/keys/anthropic_api_key/check")
    cfg_file = tmp_path / "config.yaml"
    save_config(env["holder"]["cfg"], cfg_file)
    assert KEY not in cfg_file.read_text(encoding="utf-8")
    db = env["state"].repo.db
    for (table,) in db.execute("SELECT table_name FROM information_schema.tables"):
        for row in db.execute(f'SELECT * FROM "{table}"'):
            assert KEY not in repr(row), table
    assert KEY not in caplog.text
    assert KEY not in _page(env)


def test_no_secrets_store_hides_section(db, clock, app_config, tmp_path: Path) -> None:
    state = AppState(
        repo=Repository(db, clock),
        clock=clock,
        get_config=lambda: app_config,
        set_config=lambda c: None,
        submit=_run_now,
        adapters={},
        media_dir=tmp_path / "media",
    )
    c = TestClient(create_app(state))
    assert 'id="api-keys"' not in c.get("/settings").text
    r = c.post("/settings/keys/anthropic_api_key", data={"csrf": state.csrf_token, "value": KEY})
    assert r.status_code == 404


# ------------------------------------------------------------------ 키 확인(가짜 HTTP 응답)


def _transport(status: int, body: str, seen: list) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(status, text=body)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    ("name", "status", "body", "expected"),
    [
        ("anthropic_api_key", 200, '{"data": []}', "ok"),
        ("anthropic_api_key", 401, '{"type": "authentication_error"}', "invalid"),
        ("openai_api_key", 403, "{}", "invalid"),
        (
            "gemini_api_key",
            400,
            '{"error": {"details": [{"reason": "API_KEY_INVALID"}]}}',
            "invalid",
        ),
        ("openai_api_key", 429, '{"error": {"code": "insufficient_quota"}}', "limit"),
        ("gemini_api_key", 400, '{"error": {"status": "FAILED_PRECONDITION"}}', "limit"),
        ("anthropic_api_key", 503, "{}", "network"),
        ("openai_api_key", 404, "{}", "unknown"),
    ],
)
def test_check_key_classifies_responses(name, status, body, expected) -> None:
    seen: list[httpx.Request] = []
    assert check_key(name, KEY, transport=_transport(status, body, seen)) == (expected, status)
    req = seen[0]
    assert req.method == "GET" and req.url.path.endswith("/models")  # 생성 없이 목록 조회만
    assert KEY not in str(req.url)  # 키는 주소가 아니라 헤더로


def test_check_key_network_failure_and_missing() -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=req)

    t = httpx.MockTransport(boom)
    assert check_key("openai_api_key", KEY, transport=t) == ("network", None)
    assert check_key("openai_api_key", None) == ("missing", None)


def test_check_text_never_includes_response_body() -> None:
    assert check_text("invalid", 401) == "키가 틀렸거나 만료됨"
    assert check_text("limit", 429) == "키는 맞지만 한도·결제 확인 필요(HTTP 429)"
    assert check_text("network", None) == "연결 실패(네트워크·시간 초과)"


# ------------------------------------------------------------------ 리뷰 반영


def test_invalid_new_key_does_not_replace_working_key(env) -> None:
    """리뷰: 저장 전에 새 키를 확인한다. 틀린 키가 잘 되던 키를 덮어쓰지 않는다."""
    env["secrets"].set("anthropic_api_key", KEY)
    env["state"].check_key = lambda n, v: ("invalid", 401) if v == KEY2 else ("ok", 200)
    r = _post(env, "/settings/keys/anthropic_api_key", value=KEY2)
    html = _page(env, r)
    assert "틀렸거나 만료돼 저장하지 않았습니다" in html
    assert env["secrets"].get("anthropic_api_key") == KEY and env["changed"] == []


@pytest.mark.parametrize("result", [("network", None), ("limit", 429)])
def test_unverifiable_new_key_is_still_saved(env, result) -> None:
    env["state"].check_key = lambda n, v: result
    _post(env, "/settings/keys/openai_api_key", value=KEY)
    assert env["secrets"].get("openai_api_key") == KEY and env["changed"] == [1]


def test_saving_over_env_key_is_refused(env) -> None:
    """리뷰: 환경 변수가 먼저 읽히므로 저장해도 쓰이지 않는다. 저장하지 않고 안내한다."""
    env["secrets"].env["anthropic_api_key"] = "fake-claude-env-key-GGGGGGGGGGGG"
    html = _page(env)
    row = html[html.index("<b>Claude</b>") : html.index("<b>Gemini</b>")]
    assert 'name="value"' not in row and "환경 변수 키가 먼저 쓰여" in row
    r = _post(env, "/settings/keys/anthropic_api_key", value=KEY)
    assert "여기 저장해도 쓰이지 않습니다" in _page(env, r)
    assert env["secrets"].values.get("anthropic_api_key") is None and env["changed"] == []


def test_failed_delete_is_not_reported_as_deleted(env) -> None:
    """리뷰: keyring이 지우기를 못 했으면 지웠다고 말하지 않는다."""
    env["secrets"].delete = lambda name: None  # 지우기가 조용히 실패
    r = _post(env, "/settings/keys/gemini_api_key/delete")
    assert "지우지 못했습니다" in _page(env, r)
    assert env["changed"] == []


# --- C69: 키 저장·확인 뒤 오늘 실패한 원고 만들기 자동 재실행 --------------------------------


def _gen_run(env, ok: bool, message: str = "") -> None:
    repo = env["state"].repo
    repo.finish_run(repo.start_run("generate"), ok, message)


def _rerun_env(env):
    """순서를 한 목록에 적는다: 키 부품 교체(changed) 뒤에 재실행(rerun)이어야 새 키로 돈다."""
    events: list[str] = []
    state = env["state"]
    state.on_secrets_changed = lambda: events.append("changed")

    def rerun():
        events.append("rerun")
        return _run_now(lambda: None)

    state.rerun_generate = rerun
    return events


def test_claude_key_save_reruns_failed_generate_c69(env) -> None:  # (7)
    events = _rerun_env(env)
    _gen_run(
        env, False, "새 원고 없음(상한 4, API 장애로 다음 실행에 계속) · 오류 1건: 생성 실패: 키"
    )
    r = _post(env, "/settings/keys/anthropic_api_key", value=KEY)
    assert events == ["changed", "rerun"]
    html = _page(env, r)
    assert "Claude 키를 저장했습니다" in html and "오늘 원고 만들기를 다시 돌립니다" in html
    run = env["state"].manual_runs[-1]
    assert (run.name, run.detail) == ("generate", "키 갱신 뒤")


def test_success_with_api_outage_message_still_counts_as_success_c69(env) -> None:
    """원고를 1건이라도 만들고 API 장애로 멈춘 실행은 성공(ok)이라 (b)에 걸린다: 다시 돌리지 않는다.
    원고 0건이면 실패(ok=False)로 적혀 (c)의 실패 갈래로 다시 돈다(12-13 건)."""
    from nsm.app.keys import generate_failed_today

    st = env["state"]
    _gen_run(env, True, "새 원고 1건(상한 4, API 장애로 다음 실행에 계속)")
    assert not generate_failed_today(st.repo, st.clock.now(), "Asia/Seoul")
    st.repo.db.execute("UPDATE run_logs SET ok = false")
    assert generate_failed_today(st.repo, st.clock.now(), "Asia/Seoul")


def test_successful_generate_today_means_no_rerun_c69(env) -> None:  # (8)
    events = _rerun_env(env)
    _gen_run(env, False, "생성 실패")
    env["state"].clock.advance(minutes=10)
    _gen_run(env, True, "새 원고 1건")
    env["state"].clock.advance(minutes=10)
    _gen_run(env, False, "생성 실패")
    r = _post(env, "/settings/keys/anthropic_api_key", value=KEY)
    assert events == ["changed"]
    assert "다시 돌립니다" not in _page(env, r)


@pytest.mark.parametrize("yesterday", [False, True])
def test_no_generate_today_means_no_rerun_c69(env, yesterday) -> None:  # (9)
    events = _rerun_env(env)
    clock = env["state"].clock
    if yesterday:
        now = clock.now()
        clock.set(now.replace(hour=0, minute=30) - timedelta(hours=1))  # 어제 23:30(현지)
        _gen_run(env, False, "생성 실패")
        clock.set(now.replace(hour=0, minute=40))  # 오늘 새벽 00:40에 키 저장
    _post(env, "/settings/keys/anthropic_api_key", value=KEY)
    assert events == ["changed"]


def test_gemini_key_save_never_reruns_c69(env) -> None:  # (10)
    events = _rerun_env(env)
    _gen_run(env, False, "생성 실패")
    _post(env, "/settings/keys/gemini_api_key", value=GEMINI + "D")
    _post(env, "/settings/keys/gemini_api_key/check")
    assert "rerun" not in events


def test_save_works_without_rerun_hook_c69(env) -> None:  # (11)
    _gen_run(env, False, "생성 실패")
    assert env["state"].rerun_generate is None
    r = _post(env, "/settings/keys/anthropic_api_key", value=KEY)
    assert r.status_code == 303
    html = _page(env, r)
    assert "Claude 키를 저장했습니다" in html and "다시 돌립니다" not in html
    assert env["secrets"].get("anthropic_api_key") == KEY


def test_check_button_reruns_once_c69(env) -> None:  # (12)
    events = _rerun_env(env)
    env["secrets"].set("anthropic_api_key", KEY)
    _gen_run(env, False, "생성 실패")
    pending: Future = Future()  # 끝나지 않은 실행(작업 스레드에서 도는 중)
    env["state"].rerun_generate = lambda: (events.append("rerun"), pending)[1]
    r = _post(env, "/settings/keys/anthropic_api_key/check")
    assert events == ["rerun"]
    html = _page(env, r)
    assert "Claude 키가 정상입니다. 오늘 원고 만들기를 다시 돌립니다" in html
    # 아직 도는 중: 저장 직후 "확인"을 또 눌러도 두 번 돌지 않는다
    _post(env, "/settings/keys/anthropic_api_key/check")
    assert events == ["rerun"]
    pending.set_result(None)


def test_check_button_invalid_key_never_reruns_c69(env) -> None:
    events = _rerun_env(env)
    env["secrets"].set("anthropic_api_key", KEY)
    _gen_run(env, False, "생성 실패")
    env["state"].check_key = lambda name, value: ("invalid", 401)
    _post(env, "/settings/keys/anthropic_api_key/check")
    assert events == []
