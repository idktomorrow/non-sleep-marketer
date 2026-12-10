"""대시보드 라우트 테스트 (S6 #22). 화면 모양이 아니라 동작(상태 변화)을 검사한다.

배치 I에서 화면을 바꿔도 이 테스트가 통과하면 기능은 그대로다.
"""

from __future__ import annotations

from concurrent.futures import Future
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nsm.app.server import AppState, create_app
from nsm.domain.models import Content, ContentBrief
from nsm.engine.generate import AUTO_PUBLISH_KEY
from nsm.store.repo import Repository
from tests.fakes import (
    FakePlatformAdapter,
    FakeTextGenerator,
    load_comment_cases,
    load_source_items,
)


def _run_now(fn) -> Future:
    f: Future = Future()
    try:
        f.set_result(fn())
    except Exception as e:  # noqa: BLE001
        f.set_exception(e)
    return f


@pytest.fixture
def env(db, clock, app_config, tmp_path: Path):
    repo = Repository(db, clock)
    holder = {"cfg": app_config}
    saved: list = []

    def set_config(c):
        saved.append(c)
        holder["cfg"] = c

    adapters = {"threads": FakePlatformAdapter("threads", clock=clock)}
    state = AppState(
        repo=repo,
        clock=clock,
        get_config=lambda: holder["cfg"],
        set_config=set_config,
        submit=_run_now,
        adapters=adapters,
        media_dir=tmp_path / "media",
        reports_dir=tmp_path / "reports",
        run_job_now=lambda name: _run_now(lambda: name),
        job_names=frozenset({"collect", "publish"}),
    )
    client = TestClient(create_app(state))
    for item in load_source_items():
        repo.insert_source_item(item)
    gen = FakeTextGenerator(inject_text="무조건 좋아요").generate_content(
        ContentBrief(topic="핸드드립", template="info", sources=load_source_items()[:2]),
        app_config.persona,
        app_config.brand,
    )
    repo.insert_content(
        Content(
            id="c1",
            status="pending_review",
            generated=gen,
            relevance_confidence=0.9,
            created_at=clock.now(),
            review_reason="자동 게시가 꺼져 있음",
        )
    )
    repo.create_publications("c1", ["threads", "instagram"])
    return {
        "client": client,
        "repo": repo,
        "state": state,
        "holder": holder,
        "saved": saved,
        "adapters": adapters,
    }


def _clean(env) -> None:
    """픽스처 원고의 금칙어를 고친다(금칙어가 있으면 승인할 수 없으므로)."""
    _post(
        env,
        "/review/c1/edit",
        instagram_caption="캡션",
        threads_text="스레드",
        blog_title="제목",
        blog_markdown="본문",
        cover_title="표지",
    )


def _post(env, url: str, **data):
    return env["client"].post(
        url, data={"csrf": env["state"].csrf_token, **data}, follow_redirects=False
    )


@pytest.mark.parametrize(
    "path", ["/", "/review", "/review/c1", "/comments", "/performance", "/logs", "/healthz"]
)
def test_pages_render(env, path: str) -> None:
    r = env["client"].get(path)
    assert r.status_code == 200


def test_review_page_shows_reason_and_banned_words(env) -> None:
    html = env["client"].get("/review/c1").text
    assert "자동 게시가 꺼져 있음" in html and "무조건" in html


def test_csrf_required(env) -> None:
    r = env["client"].post("/review/c1/approve", data={"csrf": "wrong"})
    assert r.status_code == 403
    assert env["repo"].get_content("c1").status == "pending_review"


def test_approve_by_human_and_requeue(env) -> None:
    repo = env["repo"]
    pubs = repo.publications_for_content("c1")
    repo.db.execute("UPDATE publications SET status = 'abandoned' WHERE id = ?", [pubs[0].id])
    _clean(env)
    r = _post(env, "/review/c1/approve")
    assert r.status_code == 303
    assert repo.get_content("c1").status == "approved"
    assert repo.count_human_approved() == 1
    assert all(p.status == "queued" for p in repo.publications_for_content("c1"))
    assert _post(env, "/review/c1/approve").status_code == 409  # 두 번 승인 불가


def test_discard(env) -> None:
    _post(env, "/review/c1/discard")
    assert env["repo"].get_content("c1").status == "discarded"


def test_edit_updates_text(env, tmp_path: Path) -> None:
    cards = env["state"].media_dir / "cards" / "c1"
    cards.mkdir(parents=True)
    (cards / "slide-01.png").write_bytes(b"x")
    r = _post(
        env,
        "/review/c1/edit",
        instagram_caption="새 캡션",
        threads_text="새 스레드",
        blog_title="새 제목",
        blog_markdown="새 본문",
        cover_title="새 표지",
    )
    assert r.status_code == 303
    g = env["repo"].get_content("c1").generated
    assert g.instagram_caption == "새 캡션" and g.deck.slides[0].title == "새 표지"
    assert not (cards / "slide-01.png").exists()  # 옛 렌더 삭제


def test_card_image_route_blocks_traversal(env) -> None:
    assert env["client"].get("/cards/c1/..%5Cconfig.yaml").status_code == 404
    assert env["client"].get("/cards/c1/slide-99.png").status_code == 404


def test_toggles(env) -> None:
    before = env["holder"]["cfg"].persona.enabled
    _post(env, "/persona/toggle")
    assert env["holder"]["cfg"].persona.enabled is (not before)
    assert env["saved"], "설정 파일 저장이 호출돼야 한다"
    _post(env, "/auto-publish/toggle")
    assert env["repo"].get_setting(AUTO_PUBLISH_KEY) is True


def test_escalated_comment_reply_and_resolve(env) -> None:
    repo = env["repo"]
    comment, _ = load_comment_cases()[2]  # 불만
    comment = comment.model_copy(update={"platform": "threads"})
    repo.insert_comment(comment)
    key = repo.comment_key(comment)
    repo.update_comment(key, status="escalated", reason="불만")
    assert comment.text in env["client"].get("/comments").text
    r = _post(env, f"/comments/{key}/reply", text="불편을 드려 죄송합니다. DM 주세요")
    assert r.status_code == 303
    s = repo.get_comment(key)
    assert s.status == "resolved" and s.handled_by == "human"
    assert env["adapters"]["threads"].replied[0][1].startswith("불편을")

    other, _ = load_comment_cases()[4]
    repo.insert_comment(other)
    _post(env, f"/comments/{repo.comment_key(other)}/resolve")
    assert repo.get_comment(repo.comment_key(other)).status == "resolved"


def test_reply_failure_reports_502(env) -> None:
    repo = env["repo"]
    comment, _ = load_comment_cases()[1]
    repo.insert_comment(comment)
    key = repo.comment_key(comment)
    repo.update_comment(key, status="escalated", reason="x")
    env["adapters"]["threads"] = FakePlatformAdapter("threads", capabilities=set())
    r = _post(env, f"/comments/{key}/reply", text="x")
    assert r.status_code == 502
    assert repo.get_comment(key).status == "escalated"  # 실패하면 다시 사람 확인 목록으로


def test_run_job_now(env) -> None:
    assert _post(env, "/jobs/collect/run").status_code == 303


def test_approve_blocked_when_banned_words(env) -> None:
    r = _post(env, "/review/c1/approve")
    assert r.status_code == 409 and "금칙어" in r.text


def test_approve_after_fixing_banned_words(env) -> None:
    _post(
        env,
        "/review/c1/edit",
        instagram_caption="캡션",
        threads_text="스레드",
        blog_title="제목",
        blog_markdown="본문",
        cover_title="표지",
    )
    assert _post(env, "/review/c1/approve").status_code == 303


def test_unknown_host_rejected(env) -> None:
    r = env["client"].get("/", headers={"host": "evil.example.com"})
    assert r.status_code == 400


def test_javascript_urls_not_linked(env) -> None:
    repo = env["repo"]
    repo.db.execute("UPDATE source_items SET url = 'javascript:alert(1)'")
    html = env["client"].get("/review/c1").text
    assert 'href="javascript:' not in html


def test_unknown_job_404(env) -> None:
    assert _post(env, "/jobs/nope/run").status_code == 404


def test_reply_not_sent_twice(env) -> None:
    repo = env["repo"]
    comment, _ = load_comment_cases()[1]
    repo.insert_comment(comment)
    key = repo.comment_key(comment)
    repo.update_comment(key, status="escalated", reason="x")
    assert _post(env, f"/comments/{key}/reply", text="답").status_code == 303
    assert _post(env, f"/comments/{key}/reply", text="답").status_code == 409
    assert len(env["adapters"]["threads"].replied) == 1


def test_reports_page(env) -> None:
    d = env["state"].reports_dir
    assert "아직 리포트가 없습니다" in env["client"].get("/reports").text
    d.mkdir(parents=True)
    (d / "weekly-2026-10-05.md").write_text("# 주간 리포트 지난주", encoding="utf-8")
    (d / "weekly-2026-10-12.md").write_text("# 주간 리포트 이번주", encoding="utf-8")
    assert "이번주" in env["client"].get("/reports").text  # 최신이 기본
    assert "지난주" in env["client"].get("/reports?name=weekly-2026-10-05.md").text
    assert env["client"].get("/reports?name=..%2Fconfig.yaml").status_code == 404


def test_reports_link_hidden_without_reports_dir(env) -> None:
    assert 'href="/reports"' in env["client"].get("/").text
    env["state"].reports_dir = None
    from fastapi.testclient import TestClient

    from nsm.app.server import create_app

    html = TestClient(create_app(env["state"])).get("/").text
    assert 'href="/reports"' not in html


def test_settings_presets_panel_and_actions(env, tmp_path: Path) -> None:
    """C29: 프리셋 칸은 전환 함수가 있을 때만. 저장은 파일, 전환은 작업 스레드(Future), 삭제는 보호 규칙."""
    from nsm.config.presets import PresetStore

    html = env["client"].get("/settings").text
    assert "프리셋" not in html.split("<h2>페르소나</h2>")[0]
    store = PresetStore(tmp_path / "presets", tmp_path / "data.duckdb")
    switched: list[str] = []

    def switch(name: str) -> Future:
        switched.append(name)
        f: Future = Future()
        f.set_result(name)
        return f

    env["state"].presets = store
    env["state"].switch_preset = switch
    html = env["client"].get("/settings").text
    assert 'id="presets"' in html and "아직 저장 안 됨" in html
    assert _post(env, "/settings/preset/save", name="카페").status_code == 303
    assert store.exists("카페")
    html = env["client"].get("/settings").text
    assert "카페" in html and "전환" in html
    assert _post(env, "/settings/preset/switch", name="카페").status_code == 303
    assert switched == ["카페"]
    assert (
        _post(env, "/settings/preset/switch", name="없는것")
        .headers["location"]
        .startswith("/settings?preset_error=")
    )
    # 빈 이름·점만 있는 이름은 500이 아니라 안내로
    assert "preset_error" in _post(env, "/settings/preset/switch", name="...").headers["location"]
    # 다른 기존 프리셋은 덮어쓰지 않는다
    assert "preset_error" in _post(env, "/settings/preset/save", name="카페").headers["location"]
    assert _post(env, "/settings/preset/delete", name="카페").status_code == 303
    assert not store.exists("카페")
    assert "preset_error" in _post(env, "/settings/preset/delete", name="기본").headers["location"]


def test_footer_shows_running_version(env) -> None:
    """C26: 화면 맨 아래 버전 번호. 사용자가 머지 뒤 다시 켰는지 이 번호로 안다."""
    import re

    html = env["client"].get("/").text
    assert re.search(r"논슬립 마케터 v\d+\.\d+", html)


def test_overview_shows_next_publish_time_when_waiting(env) -> None:
    """C26: 승인된 원고가 있으면 "게시 대기" 칸에 플랫폼별 다음 게시 시각."""
    html = env["client"].get("/").text
    assert "활동 시간에 올라갑니다" in html and "다음 게시" not in html
    _clean(env)
    assert _post(env, "/review/c1/approve").status_code == 303
    html = env["client"].get("/").text
    assert "다음 게시" in html and ("스레드" in html or "인스타그램" in html)
    # C28: 플랫폼+시각은 한 덩어리(span)로 감싸 줄이 단어 중간에서 끊기지 않게 한다
    assert 'class="muted small next-pubs">다음 게시 <span>' in html


@pytest.mark.parametrize("text", ["", "   ", "\t  ", "가" * 501])
def test_reply_rejects_empty_or_too_long_c60(env, text: str) -> None:
    """빈 답글·공백만·501자는 400, 어댑터를 부르지 않고 상태도 그대로(외부 검토 1-10)."""
    repo = env["repo"]
    comment, _ = load_comment_cases()[2]
    comment = comment.model_copy(update={"platform": "threads"})
    repo.insert_comment(comment)
    key = repo.comment_key(comment)
    repo.update_comment(key, status="escalated", reason="불만")
    r = _post(env, f"/comments/{key}/reply", text=text)
    assert r.status_code == 400
    assert env["adapters"]["threads"].replied == []
    assert repo.get_comment(key).status == "escalated"


def test_reply_strips_and_accepts_500_chars_c60(env) -> None:
    repo = env["repo"]
    comment, _ = load_comment_cases()[2]
    comment = comment.model_copy(update={"platform": "threads"})
    repo.insert_comment(comment)
    key = repo.comment_key(comment)
    repo.update_comment(key, status="escalated", reason="불만")
    body = "가" * 500
    assert _post(env, f"/comments/{key}/reply", text=f"  {body}\n").status_code == 303
    assert env["adapters"]["threads"].replied[0][1] == body
    assert repo.get_comment(key).reply_text == body


def test_comments_reply_input_is_required_with_maxlength_c60() -> None:
    from nsm.app.server import HERE, REPLY_MAX_CHARS

    html = (HERE / "templates" / "comments.html").read_text(encoding="utf-8")
    line = next(ln for ln in html.splitlines() if 'name="text"' in ln and "답글" in ln)
    assert " required" in line and f'maxlength="{REPLY_MAX_CHARS}"' in line


# ------------------------------------------------------------ C62


def test_config_warning_banner_until_settings_saved(env) -> None:
    from nsm.app.settings_form import form_values

    env["state"].config_warnings = ["persona.active_hours: 활동 시간 창은 60분 이상이어야 합니다"]
    html = env["client"].get("/").text
    assert "config-warning" in html and "60분 이상" in html
    r = _post(env, "/settings", **form_values(env["holder"]["cfg"]))
    assert r.status_code == 303
    assert env["state"].config_warnings == []
    assert "config-warning" not in env["client"].get("/").text


def test_config_warning_stays_when_settings_save_rejected(env) -> None:
    from nsm.app.settings_form import form_values

    env["state"].config_warnings = ["짧은 창"]
    form = {**form_values(env["holder"]["cfg"]), "active_hours": "09:00-09:30"}
    assert _post(env, "/settings", **form).status_code == 400
    assert env["state"].config_warnings == ["짧은 창"]


def test_run_now_twice_runs_once_while_first_is_running(env) -> None:
    calls: list[str] = []
    pending: Future = Future()  # 끝나지 않은 첫 실행

    def run(name: str) -> Future:
        calls.append(name)
        return pending

    env["state"].run_job_now = run
    for _ in range(2):
        assert _post(env, "/jobs/collect/run").status_code == 303
    assert calls == ["collect"]
    _post(env, "/jobs/publish/run")  # 다른 잡은 따로 돈다
    assert calls == ["collect", "publish"]
    pending.set_result(None)  # 첫 실행이 끝나면 다시 누를 수 있다
    _post(env, "/jobs/collect/run")
    assert calls == ["collect", "publish", "collect"]


def test_discarding_todays_draft_schedules_auto_generate(env) -> None:
    """C62: 자동 원고 만들기는 하루 한 번이라, 오늘 원고를 폐기하면 한 번 더 돌려 대체 원고를 만든다."""
    calls: list[int] = []

    def regen() -> Future:
        calls.append(1)
        return Future()  # 아직 도는 중

    env["state"].regenerate = regen
    assert _post(env, "/review/c1/discard").status_code == 303
    assert calls == [1]
    assert [r.detail for r in env["state"].manual_runs] == ["폐기 대체"]


def test_discard_does_not_regenerate_for_old_draft_or_over_cap(env, clock) -> None:
    from datetime import timedelta

    from nsm.domain.models import Content

    calls: list[int] = []
    env["state"].regenerate = lambda: (calls.append(1), _run_now(lambda: None))[1]
    old = env["repo"].get_content("c1")
    for i, days in enumerate((1, 0, 0, 0)):  # 어제 원고 1건, 오늘 원고 3건
        env["repo"].insert_content(
            Content(
                id=f"x{i}",
                status="pending_review",
                generated=old.generated,
                relevance_confidence=0.9,
                created_at=clock.now() - timedelta(days=days),
            )
        )
    _post(env, "/review/x0/discard")  # 어제 원고: 오늘 목표와 무관
    assert calls == []
    for cid in ("c1", "x1"):
        _post(env, f"/review/{cid}/discard")
    assert calls == [1, 1]
    _post(env, "/review/x2/discard")  # 오늘 폐기 3건째: 상한(2)을 다 씀
    assert calls == [1, 1]


def test_run_now_still_runs_while_discard_replacement_runs(env) -> None:
    """폐기 대체(자동) 실행이 도는 중이어도 사람이 누른 원고 만들기는 1건 더(C62 리뷰, ADR 0030)."""
    calls: list[str] = []
    env["state"].job_names = frozenset({"generate"})
    env["state"].regenerate = lambda: Future()
    env["state"].run_job_now = lambda name: (calls.append(name), Future())[1]
    _post(env, "/review/c1/discard")
    assert [r.detail for r in env["state"].manual_runs] == ["폐기 대체"]
    _post(env, "/jobs/generate/run")
    assert calls == ["generate"]


def test_config_warning_stays_when_merged_config_still_breaks_rule(env) -> None:
    """화면 칸은 통과했지만 합쳐 쓴 결과에 파일의 짧은 창이 들어오면 배너는 남는다(C62 리뷰)."""
    from nsm.app.settings_form import form_values
    from nsm.config.schema import AppConfig

    cfg = env["holder"]["cfg"]
    raw = cfg.model_dump(mode="json")
    raw["persona"]["active_hours"] = [{"start": "09:00:00", "end": "09:30:00"}]
    short = AppConfig.model_validate(raw, context={"lenient_windows": True})

    def merged_set(_new) -> None:  # merge_save가 파일의 손편집 창을 끌어온 것처럼
        env["holder"]["cfg"] = short

    env["state"].set_config = merged_set
    env["state"].config_warnings = ["짧은 창"]
    assert _post(env, "/settings", **form_values(cfg)).status_code == 303
    assert len(env["state"].config_warnings) == 1 and "60분" in env["state"].config_warnings[0]


# ------------------------------------------------------------------ 디스코드 웹훅(C63)

FAKE_HOOK = "https://discord.com/api/webhooks/123/secret-token-xyz"


@pytest.fixture
def hook_env(env):
    from nsm.config.secrets import MemorySecretStore

    env["state"].secrets = MemorySecretStore()
    return env


def test_webhook_save_rejects_non_discord(hook_env) -> None:
    from nsm.config.secrets import WEBHOOK_SECRET

    for bad in ("https://evil.example.com/api/webhooks/1/t", "http://discord.com/api/webhooks/1/t"):
        r = _post(hook_env, "/settings/webhook", value=bad)
        assert r.status_code == 400
        assert "evil.example" not in r.text
    assert hook_env["state"].secrets.get(WEBHOOK_SECRET) is None


def test_webhook_save_shows_registered_but_never_url(hook_env) -> None:
    from nsm.config.secrets import WEBHOOK_SECRET

    html = hook_env["client"].get("/settings").text
    assert 'id="discord"' in html and "디스코드로 테스트 보내기" in html
    r = _post(hook_env, "/settings/webhook", value=f"  {FAKE_HOOK} ")
    assert r.status_code == 303 and r.headers["location"] == "/settings?webhook=saved#alerts"
    assert hook_env["state"].secrets.get(WEBHOOK_SECRET) == FAKE_HOOK
    html = hook_env["client"].get("/settings?webhook=saved").text
    assert "등록됨" in html and "디스코드 설정을 저장했습니다" in html
    assert "secret-token-xyz" not in html and "/api/webhooks/" not in html
    # 설정 저장 폼 안에 다른 form이 중첩되지 않는다
    form_html = html.split('id="settings-form"', 1)[1].split("</form>", 1)[0]
    assert "<form" not in form_html


def test_webhook_delete(hook_env) -> None:
    from nsm.config.secrets import WEBHOOK_SECRET

    _post(hook_env, "/settings/webhook", value=FAKE_HOOK)
    r = _post(hook_env, "/settings/webhook/delete")
    assert r.headers["location"] == "/settings?webhook=deleted#alerts"
    assert hook_env["state"].secrets.get(WEBHOOK_SECRET) is None
    html = hook_env["client"].get("/settings?webhook=deleted").text
    assert "웹훅 주소를 지웠습니다" in html
    assert 'form="webhook-delete-form"' not in html


def test_webhook_checkboxes_saved_only_with_section_mark(hook_env) -> None:
    from nsm.app.settings_form import form_values

    cfg = hook_env["holder"]["cfg"]
    form = {**form_values(cfg), "webhook_section": "1", "webhook_level": "warn"}
    assert _post(hook_env, "/settings", **form).status_code == 303
    assert hook_env["holder"]["cfg"].settings.webhook_level == "warn"
    # 표식 없는 옛 폼은 켜 둔 값을 지킨다
    form = {
        k: v
        for k, v in form_values(hook_env["holder"]["cfg"]).items()
        if not k.startswith("webhook")
    }
    assert _post(hook_env, "/settings", **form).status_code == 303
    assert hook_env["holder"]["cfg"].settings.webhook_level == "warn"


def test_webhook_section_hidden_without_secrets(env) -> None:
    html = env["client"].get("/settings").text
    assert 'id="discord"' not in html and '<form id="webhook-save-form"' not in html


def test_webhook_test_results(hook_env) -> None:
    r = _post(hook_env, "/settings/webhook/test")
    assert r.headers["location"] == "/settings?webhook=missing#alerts"
    _post(hook_env, "/settings/webhook", value=FAKE_HOOK)
    hook_env["state"].webhook_test = lambda: True
    assert (
        _post(hook_env, "/settings/webhook/test").headers["location"]
        == "/settings?webhook=ok#alerts"
    )
    hook_env["state"].webhook_test = lambda: False
    r = _post(hook_env, "/settings/webhook/test")
    assert r.headers["location"] == "/settings?webhook=fail#alerts"
    assert "보내지 못했습니다" in hook_env["client"].get("/settings?webhook=fail").text


def test_webhook_test_default_sender_uses_stored_url(hook_env, monkeypatch) -> None:
    """webhook_test가 없으면 저장된 주소로 바로 보낸다(켜기·정보 여부와 무관)."""
    from nsm.adapters.notify import webhook

    sent: list[tuple[str, dict]] = []

    class R:
        status_code = 204

    monkeypatch.setattr(
        webhook, "_default_post", lambda url, **kw: (sent.append((url, kw)), R())[1]
    )
    _post(hook_env, "/settings/webhook", value=FAKE_HOOK)
    assert (
        _post(hook_env, "/settings/webhook/test").headers["location"]
        == "/settings?webhook=ok#alerts"
    )
    assert sent[0][0] == FAKE_HOOK
    assert "논슬립 마케터 알림 테스트" in sent[0][1]["json"]["content"]


def test_webhook_routes_need_csrf(hook_env) -> None:
    r = hook_env["client"].post("/settings/webhook", data={"csrf": "x", "value": FAKE_HOOK})
    assert r.status_code == 403


def test_webhook_save_backend_error_shows_notice(hook_env) -> None:
    class Broken:
        def get(self, key):
            return None

        def set(self, key, value):
            raise RuntimeError(value)

        def delete(self, key):
            pass

        def is_env(self, key):
            return False

    hook_env["state"].secrets = Broken()
    r = _post(hook_env, "/settings/webhook", value=FAKE_HOOK)
    assert r.headers["location"] == "/settings?webhook=save_error#alerts"
    assert "저장하지 못했습니다" in hook_env["client"].get("/settings?webhook=save_error").text


def test_webhook_delete_failure_is_reported(hook_env) -> None:
    from nsm.config.secrets import WEBHOOK_SECRET, MemorySecretStore

    class Stuck(MemorySecretStore):
        def delete(self, key):  # keyring처럼 실패를 삼킨다
            pass

    hook_env["state"].secrets = Stuck({WEBHOOK_SECRET: FAKE_HOOK})
    r = _post(hook_env, "/settings/webhook/delete")
    assert r.headers["location"] == "/settings?webhook=delete_error#alerts"


# ------------------------------------------------------------------ 디스코드 절 한 번에 저장·HTMX(C64)

HX = {"HX-Request": "true"}


def _hx(env, url: str, **data):
    return env["client"].post(
        url,
        data={"csrf": env["state"].csrf_token, **data},
        headers=HX,
        follow_redirects=False,
    )


def test_discord_save_htmx_returns_panel_else_redirect(hook_env) -> None:
    r = _hx(hook_env, "/settings/webhook", value=FAKE_HOOK)
    assert r.status_code == 200 and 'id="discord-panel"' in r.text
    assert "디스코드 설정을 저장했습니다" in r.text and "등록됨" in r.text
    assert "location" not in r.headers
    r = _post(hook_env, "/settings/webhook", value=FAKE_HOOK)
    assert r.status_code == 303 and r.headers["location"] == "/settings?webhook=saved#alerts"


def test_discord_save_checks_only_keeps_url(hook_env) -> None:
    from nsm.config.secrets import WEBHOOK_SECRET

    hook_env["state"].secrets.set(WEBHOOK_SECRET, FAKE_HOOK)
    r = _hx(
        hook_env,
        "/settings/webhook",
        webhook_section="1",
        webhook_level="info",
        value="",
    )
    assert r.status_code == 200
    assert hook_env["holder"]["cfg"].settings.webhook_level == "info"
    assert hook_env["state"].secrets.get(WEBHOOK_SECRET) == FAKE_HOOK
    # "끔"으로 저장하면 꺼진다(표식은 있음)
    _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="off", value="")
    assert hook_env["holder"]["cfg"].settings.webhook_level == "off"


def test_discord_save_url_and_checks_together(hook_env) -> None:
    from nsm.config.secrets import WEBHOOK_SECRET

    r = _hx(
        hook_env,
        "/settings/webhook",
        webhook_section="1",
        webhook_level="warn",
        value=f" {FAKE_HOOK} ",
    )
    assert r.status_code == 200 and "웹훅 주소가 없어" not in r.text
    assert hook_env["state"].secrets.get(WEBHOOK_SECRET) == FAKE_HOOK
    assert hook_env["holder"]["cfg"].settings.webhook_level == "warn"
    assert 'value="warn" selected' in r.text


def test_discord_save_bad_url_changes_nothing(hook_env) -> None:
    from nsm.config.secrets import WEBHOOK_SECRET

    before = hook_env["holder"]["cfg"]
    bad = "https://evil.example.com/api/webhooks/1/secret-token-xyz"
    r = _post(hook_env, "/settings/webhook", webhook_section="1", webhook_level="warn", value=bad)
    assert r.status_code == 400
    r = _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="warn", value=bad)
    assert r.status_code == 400 and r.headers["content-type"].startswith("text/html")
    assert "디스코드 웹훅 주소가 아닙니다" in r.text and "secret-token-xyz" not in r.text
    assert hook_env["holder"]["cfg"] is before
    assert hook_env["state"].secrets.get(WEBHOOK_SECRET) is None


def test_discord_save_keyring_error_saves_no_checks(hook_env) -> None:
    from nsm.config.secrets import MemorySecretStore

    class Broken(MemorySecretStore):
        def set(self, key, value):
            raise RuntimeError(value)

    hook_env["state"].secrets = Broken()
    before = hook_env["holder"]["cfg"]
    r = _hx(
        hook_env,
        "/settings/webhook",
        webhook_section="1",
        webhook_level="warn",
        value=FAKE_HOOK,
    )
    assert r.status_code == 200 and "저장하지 못했습니다" in r.text
    assert "알림 수준도 저장하지 않았습니다" in r.text
    assert "secret-token-xyz" not in r.text
    assert hook_env["holder"]["cfg"] is before


def test_main_settings_save_keeps_discord_checks(hook_env) -> None:
    """메인 설정 폼에는 이제 디스코드 칸이 없다: 저장해도 켜 둔 값을 지킨다(표식 없음)."""
    from nsm.app.settings_form import form_values

    _hx(
        hook_env,
        "/settings/webhook",
        webhook_section="1",
        webhook_level="info",
        value="",
    )
    html = hook_env["client"].get("/settings").text
    main = html.split('id="settings-form"', 1)[1].split("</form>", 1)[0]
    # 디스코드 칸은 모두 웹훅 저장 폼에 속한다
    for name in ("webhook_section", "webhook_level", "value"):
        tag = main.split(f'name="{name}"', 1)[1].split(">", 1)[0]
        assert 'form="webhook-save-form"' in tag, name
    form = {
        k: v
        for k, v in form_values(hook_env["holder"]["cfg"]).items()
        if not k.startswith("webhook")
    }
    assert _post(hook_env, "/settings", **form).status_code == 303
    assert hook_env["holder"]["cfg"].settings.webhook_level == "info"


def test_discord_panel_never_contains_url(hook_env) -> None:
    hook_env["state"].webhook_test = lambda: True
    for url, data in (
        ("/settings/webhook", {"value": FAKE_HOOK, "webhook_level": "warn"}),
        ("/settings/webhook/test", {}),
        ("/settings/webhook/delete", {}),
    ):
        r = _hx(hook_env, url, **data)
        assert "secret-token-xyz" not in r.text and "/api/webhooks/" not in r.text
    html = hook_env["client"].get("/settings").text
    assert "secret-token-xyz" not in html


def test_discord_save_without_url_says_not_sending(hook_env) -> None:
    r = _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="warn", value="")
    assert "웹훅 주소가 없어 아직 보내지 않습니다" in r.text
    r = _post(hook_env, "/settings/webhook", webhook_section="1", webhook_level="warn", value="")
    assert r.headers["location"] == "/settings?webhook=saved_no_url#alerts"
    html = hook_env["client"].get("/settings?webhook=saved_no_url").text
    assert html.count("웹훅 주소가 없어 아직 보내지 않습니다") == 1


def test_discord_delete_and_test_htmx_or_redirect(hook_env) -> None:
    from nsm.config.secrets import WEBHOOK_SECRET

    r = _hx(hook_env, "/settings/webhook/test")
    assert r.status_code == 200 and "등록된 웹훅 주소가 없습니다" in r.text
    hook_env["state"].secrets.set(WEBHOOK_SECRET, FAKE_HOOK)
    hook_env["state"].webhook_test = lambda: True
    r = _hx(hook_env, "/settings/webhook/test")
    assert r.status_code == 200 and "디스코드로 보냈습니다" in r.text
    assert _post(hook_env, "/settings/webhook/test").headers["location"] == (
        "/settings?webhook=ok#alerts"
    )
    r = _hx(hook_env, "/settings/webhook/delete")
    assert r.status_code == 200 and "웹훅 주소를 지웠습니다" in r.text and "없음" in r.text
    assert 'form="webhook-delete-form"' not in r.text
    hook_env["state"].secrets.set(WEBHOOK_SECRET, FAKE_HOOK)
    assert _post(hook_env, "/settings/webhook/delete").headers["location"] == (
        "/settings?webhook=deleted#alerts"
    )


def test_settings_page_has_single_webhook_banner_and_htmx_forms(hook_env) -> None:
    html = hook_env["client"].get("/settings?webhook=ok").text
    assert html.count("디스코드로 보냈습니다") == 1
    for fid in ("webhook-save-form", "webhook-delete-form", "webhook-test-form"):
        tag = html.split(f'<form id="{fid}"', 1)[1].split(">", 1)[0]
        assert 'hx-target="#discord-panel"' in tag and 'hx-swap="outerHTML"' in tag
    assert 'hx-confirm="디스코드 웹훅 주소를 지울까요?"' in html
    assert "if (e.target.form !== f) return;" in html


def test_discord_save_without_mark_keeps_checks(hook_env) -> None:
    """주소만 보내는 옛 폼(0.4.52 탭)은 켜 둔 체크를 끄지 않는다(C64 리뷰)."""
    from nsm.config.secrets import WEBHOOK_SECRET

    _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="error", value="")
    r = _post(hook_env, "/settings/webhook", value=FAKE_HOOK)
    assert r.headers["location"] == "/settings?webhook=saved#alerts"
    assert hook_env["state"].secrets.get(WEBHOOK_SECRET) == FAKE_HOOK
    assert hook_env["holder"]["cfg"].settings.webhook_level == "error"  # ⑮ 수준 유지


def test_discord_test_and_delete_keep_unsaved_checks(hook_env) -> None:
    """테스트·지우기가 조각을 갈아 끼워도 저장 안 한 체크는 그대로 보이고, 저장은 안 된다(C64 리뷰)."""
    from nsm.config.secrets import WEBHOOK_SECRET

    hook_env["state"].secrets.set(WEBHOOK_SECRET, FAKE_HOOK)
    hook_env["state"].webhook_test = lambda: True
    checked = 'value="info" selected'  # ⑯ 저장 안 한 수준
    r = _hx(hook_env, "/settings/webhook/test", webhook_section="1", webhook_level="info")
    assert checked in r.text
    assert hook_env["holder"]["cfg"].settings.webhook_level == "off"
    r = _hx(hook_env, "/settings/webhook/delete", webhook_section="1", webhook_level="info")
    assert checked in r.text and "웹훅 주소를 지웠습니다" in r.text
    assert hook_env["holder"]["cfg"].settings.webhook_level == "off"
    # 수준이 안 오거나(옛 폼) 모르는 값이면 저장된 값대로
    for data in ({}, {"webhook_section": "1", "webhook_level": "loud"}):
        r = _hx(hook_env, "/settings/webhook/test", **data)
        assert checked not in r.text and 'value="off" selected' in r.text


def test_discord_forms_include_checks_and_delete_confirms_without_htmx(hook_env) -> None:
    html = hook_env["client"].get("/settings").text
    for fid in ("webhook-delete-form", "webhook-test-form"):
        tag = html.split(f'<form id="{fid}"', 1)[1].split(">", 1)[0]
        assert "hx-include=" in tag and "webhook_section" in tag
        assert "select[name=webhook_level]" in tag
    tag = html.split('<form id="webhook-delete-form"', 1)[1].split(">", 1)[0]
    assert "window.htmx ? true : confirm(" in tag
    assert "discordDirty" in html


# ---------------------------------------------------------------- 디스코드 알림 수준(C65)


def test_discord_level_select_saves_and_shows_selected(hook_env) -> None:  # ⑬
    r = _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="error", value="")
    assert r.status_code == 200
    assert hook_env["holder"]["cfg"].settings.webhook_level == "error"
    assert 'value="error" selected' in r.text and r.text.count(" selected") == 1
    for label in ("끔", "오류만", "경고와 오류 (권장)", "전부 (정보 알림까지, 디버깅용)"):
        assert f">{label}</option>" in r.text
    html = hook_env["client"].get("/settings").text
    assert 'value="error" selected' in html


def test_discord_bad_level_changes_nothing(hook_env) -> None:  # ⑭
    from nsm.config.secrets import WEBHOOK_SECRET

    before = hook_env["holder"]["cfg"]
    new_url = "https://discord.com/api/webhooks/456/secret-token-xyz"
    r = _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="loud", value=new_url)
    assert r.status_code == 400 and "디스코드 알림 수준이 맞지 않습니다" in r.text
    assert hook_env["holder"]["cfg"] is before
    assert hook_env["state"].secrets.get(WEBHOOK_SECRET) is None
    r = _post(hook_env, "/settings/webhook", webhook_section="1", webhook_level="", value=new_url)
    assert r.status_code == 400 and hook_env["state"].secrets.get(WEBHOOK_SECRET) is None


def test_discord_saved_no_url_depends_on_level(hook_env) -> None:  # ⑰
    r = _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="warn", value="")
    assert "웹훅 주소가 없어 아직 보내지 않습니다" in r.text
    r = _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="off", value="")
    assert "디스코드 설정을 저장했습니다." in r.text and "웹훅 주소가 없어" not in r.text


def test_main_settings_rejects_bad_level_with_mark(hook_env) -> None:
    from nsm.app.settings_form import form_values

    form = {**form_values(hook_env["holder"]["cfg"]), "webhook_section": "1", "webhook_level": "x"}
    r = _post(hook_env, "/settings", **form)
    assert r.status_code == 400 and "디스코드 알림 수준이 맞지 않습니다" in r.text


def test_discord_save_from_old_tab_maps_checkboxes(hook_env) -> None:
    """업그레이드 전(0.4.53)에 열어 둔 탭: 표식 + 체크 둘만 오고 webhook_level은 없다(C65 리뷰)."""
    from nsm.config.secrets import WEBHOOK_SECRET

    r = _hx(
        hook_env,
        "/settings/webhook",
        webhook_section="1",
        webhook_notifications="on",
        value=FAKE_HOOK,
    )
    assert r.status_code == 200 and "디스코드 설정을 저장했습니다" in r.text
    assert hook_env["state"].secrets.get(WEBHOOK_SECRET) == FAKE_HOOK
    assert hook_env["holder"]["cfg"].settings.webhook_level == "warn"
    _hx(
        hook_env,
        "/settings/webhook",
        webhook_section="1",
        webhook_notifications="on",
        webhook_info="on",
        value="",
    )
    assert hook_env["holder"]["cfg"].settings.webhook_level == "info"
    _hx(hook_env, "/settings/webhook", webhook_section="1", value="")  # 체크 둘 다 끔
    assert hook_env["holder"]["cfg"].settings.webhook_level == "off"


def test_main_settings_from_pre_c64_page_saves_with_checkboxes(hook_env) -> None:
    """C64 전 화면은 표식·체크가 메인 폼 안에 있었다: 다른 칸 저장이 막히지 않는다(C65 리뷰)."""
    from nsm.app.settings_form import form_values

    form = {
        **form_values(hook_env["holder"]["cfg"]),
        "daily_cost_cap_usd": "1.5",
        "webhook_section": "1",
        "webhook_notifications": "on",
    }
    del form["webhook_level"]
    assert _post(hook_env, "/settings", **form).status_code == 303
    s = hook_env["holder"]["cfg"].settings
    assert s.webhook_level == "warn" and s.daily_cost_cap_usd == 1.5


def test_run_now_interrupted_job_does_not_notify(env) -> None:
    """끄는 중 멈춘 "지금 실행"(C66)은 실패 알림을 보내지 않는다. 끝까지 돈 잡은 그대로 알린다."""
    from nsm.engine.context import JobResult

    sent: list[tuple[str, str]] = []
    env["state"].notify = lambda t, b, lv: sent.append((t, lv))
    env["state"].run_job_now = lambda name: _run_now(
        lambda: JobResult(name, ok=False, interrupted=True)
    )
    _post(env, "/jobs/collect/run")
    assert sent == [] and env["state"].manual_runs[-1].ok is False
    env["state"].run_job_now = lambda name: _run_now(lambda: JobResult(name, ok=False))
    _post(env, "/jobs/publish/run")
    assert sent and sent[-1][1] == "warn"


# ---------------------------------------------------------------- 디스코드 정리(C68)

OFF_NOTICE = "웹훅 주소는 저장돼 있지만 알림 수준이 '끔'이라"


def test_settings_revives_discord_dirty_after_rejected_save_c68(hook_env) -> None:
    html = hook_env["client"].get("/settings").text
    line = next(ln for ln in html.splitlines() if "htmx:afterRequest" in ln)
    assert "webhook-save-form" in line and "!e.detail.successful" in line
    assert "discordDirty = true" in line


def test_off_level_with_url_shows_notice_c68(hook_env) -> None:
    from nsm.config.secrets import WEBHOOK_SECRET

    hook_env["state"].secrets.set(WEBHOOK_SECRET, FAKE_HOOK)
    assert hook_env["holder"]["cfg"].settings.webhook_level == "off"
    assert OFF_NOTICE in hook_env["client"].get("/settings").text
    # 저장 뒤 조각에도 같은 안내
    r = _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="off", value="")
    assert OFF_NOTICE in r.text
    r = _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="warn", value="")
    assert OFF_NOTICE not in r.text
    assert OFF_NOTICE not in hook_env["client"].get("/settings").text


def test_off_level_without_url_shows_no_notice_c68(env) -> None:
    assert env["holder"]["cfg"].settings.webhook_level == "off"
    assert OFF_NOTICE not in env["client"].get("/settings").text


def test_off_notice_follows_saved_level_not_unsaved_pick_c68(hook_env) -> None:
    """테스트·지우기 뒤 조각은 저장 안 한 선택을 보여 주지만, 안내는 저장된 수준으로 판단한다(리뷰 반영)."""
    from nsm.config.secrets import WEBHOOK_SECRET

    hook_env["state"].secrets.set(WEBHOOK_SECRET, FAKE_HOOK)
    hook_env["state"].webhook_test = lambda: True
    # 저장은 끔, 화면에서 경고로 바꾸고 테스트: 여전히 아무것도 안 가므로 안내가 있다
    r = _hx(hook_env, "/settings/webhook/test", webhook_section="1", webhook_level="warn")
    assert 'value="warn" selected' in r.text and OFF_NOTICE in r.text
    # 저장은 경고, 화면에서 끔으로 바꾸고 테스트: 알림은 계속 가므로 안내가 없다
    _hx(hook_env, "/settings/webhook", webhook_section="1", webhook_level="warn", value="")
    r = _hx(hook_env, "/settings/webhook/test", webhook_section="1", webhook_level="off")
    assert 'value="off" selected' in r.text and OFF_NOTICE not in r.text
