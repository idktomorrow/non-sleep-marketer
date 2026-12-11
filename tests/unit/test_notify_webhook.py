"""디스코드 웹훅 알림(C63, ADR 0083). 전부 가짜 post와 background=False. 진짜 주소는 쓰지 않는다."""

from __future__ import annotations

import logging

import pytest

from nsm.adapters.notify.fanout import FanoutNotifier
from nsm.adapters.notify.webhook import (
    WebhookLogFilter,
    WebhookNotifier,
    install_log_filter,
    is_discord_webhook,
)

FAKE = "https://discord.com/api/webhooks/123/secret-token-xyz"


class FakeResp:
    def __init__(self, status: int) -> None:
        self.status_code = status


class FakePost:
    def __init__(self, status: int = 204, exc: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.status = status
        self.exc = exc

    def __call__(self, url: str, **kw):
        self.calls.append((url, kw))
        if self.exc:
            raise self.exc
        return FakeResp(self.status)


def _notifier(post: FakePost, url: str | None = FAKE, level="warn", **kw):
    return WebhookNotifier(
        url=lambda: url,
        level=lambda: level,
        post=post,
        background=False,
        **kw,
    )


@pytest.mark.parametrize(
    "url",
    [
        FAKE,
        "https://discordapp.com/api/webhooks/1/abc",
        "https://ptb.discord.com/api/webhooks/1/abc",
        "https://canary.discord.com/api/webhooks/1/abc",
    ],
)
def test_valid_webhook_urls(url: str) -> None:
    assert is_discord_webhook(url)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://discord.com/api/webhooks/123/secret-token-xyz",
        "https://evil.example.com/api/webhooks/123/secret-token-xyz",
        "https://discord.com.evil.example/api/webhooks/123/tok",
        "https://user@discord.com/api/webhooks/123/tok",
        "https://user:pw@discord.com/api/webhooks/123/tok",
        "https://discord.com:8443/api/webhooks/123/tok",
        "https://discord.com/api/channels/123/tok",
        "https://discord.com/api/webhooks/123/",
        "https://discord.com/api/webhooks/123",
        "https://discord.com/api/webhooks//tok",
        "https://discord.com/api/webhooks/123/tok/extra",
        "https://discord.com:abc/api/webhooks/1/t",
        "not a url",
    ],
)
def test_invalid_webhook_urls(url: str) -> None:
    assert not is_discord_webhook(url)


def test_disabled_or_missing_url_sends_nothing() -> None:
    post = FakePost()
    _notifier(post, level="off").notify("게시 실패", "x", "error")
    _notifier(post, url=None).notify("게시 실패", "x", "error")
    _notifier(post, url="").notify("게시 실패", "x", "error")
    assert post.calls == []


def test_info_only_at_info_level() -> None:
    post = FakePost()
    _notifier(post).notify("검토 대기 콘텐츠", "x", "info")
    assert post.calls == []
    _notifier(post).notify("비용 상한", "x", "warn")
    _notifier(post).notify("게시 실패", "x", "error")
    assert len(post.calls) == 2
    _notifier(post, level="info").notify("검토 대기 콘텐츠", "x", "info")
    assert len(post.calls) == 3


def test_same_alert_within_interval_sent_once() -> None:
    post = FakePost()
    n = _notifier(post)
    n.notify("게시 실패", "a", "error")
    n.notify("게시 실패", "a", "error")
    n.notify("로그인 필요", "c", "warn")
    assert len(post.calls) == 2
    # 제목만 같은 다른 알림(설정 경고 두 건 등)은 보낸다(C63 리뷰)
    n.notify("로그인 필요", "d", "warn")
    assert len(post.calls) == 3
    post.calls.clear()
    n0 = _notifier(post, min_interval_s=0)
    n0.notify("게시 실패", "a", "error")
    n0.notify("게시 실패", "a", "error")
    assert len(post.calls) == 2


def test_payload_shape_and_limits() -> None:
    post = FakePost()
    _notifier(post).notify("비용 상한", "오늘 상한에 닿았습니다 @everyone", "warn")
    url, kw = post.calls[0]
    assert url == FAKE and kw["timeout"] > 0
    body = kw["json"]
    assert body["content"] == "**🟠 비용 상한**\n오늘 상한에 닿았습니다 @everyone"
    assert body["allowed_mentions"] == {"parse": []}
    assert body["username"] == "논슬립 마케터"
    assert "127.0.0.1" not in body["content"]
    _notifier(post).notify("긴 오류", "가" * 3000, "error")
    content = post.calls[1][1]["json"]["content"]
    assert len(content) <= 2000 and content.startswith("**🔴 긴 오류**\n")


@pytest.mark.parametrize(
    "post", [FakePost(status=429), FakePost(status=500), FakePost(exc=RuntimeError(FAKE))]
)
def test_failures_never_raise_or_log_url(post: FakePost, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="nsm.notify")
    n = _notifier(post)
    n.notify("게시 실패", "x", "error")
    assert n.send_now("다른 제목", "x", "error") is False
    assert "디스코드 알림 실패" in caplog.text
    assert "secret-token-xyz" not in caplog.text


def test_send_now_results() -> None:
    assert _notifier(FakePost(204)).send_now("t", "b", "info") is True
    assert _notifier(FakePost(200)).send_now("t", "b", "info") is True
    bad = FakePost()
    assert (
        _notifier(bad, url="https://evil.example.com/api/webhooks/1/t").send_now("t", "b", "info")
        is False
    )
    assert bad.calls == []


def test_httpx_filter_hides_only_webhook_lines(caplog) -> None:
    install_log_filter()
    install_log_filter()  # 두 번 불러도 하나
    lg = logging.getLogger("httpx")
    assert sum(isinstance(f, WebhookLogFilter) for f in lg.filters) == 1
    caplog.set_level(logging.INFO, logger="httpx")
    lg.info('HTTP Request: POST %s "HTTP/1.1 204 No Content"', FAKE)
    lg.info('HTTP Request: POST https://api.anthropic.com/v1/messages "HTTP/1.1 200 OK"')
    assert "secret-token-xyz" not in caplog.text
    assert "api.anthropic.com/v1/messages" in caplog.text


def test_fanout_calls_next_after_failure(caplog) -> None:
    got: list[str] = []

    class Boom:
        def notify(self, title, body, level):
            raise RuntimeError("x")

    class Ok:
        def notify(self, title, body, level):
            got.append(title)

    FanoutNotifier(Boom(), Ok()).notify("t", "b", "warn")
    assert got == ["t"]
    assert "알림 실패" in caplog.text


def test_failed_send_frees_the_slot() -> None:
    """못 보낸 알림은 묶음 자리를 돌려줘 다음 같은 알림이 버려지지 않는다(C63 리뷰)."""
    post = FakePost(status=429)
    n = _notifier(post)
    n.notify("게시 실패", "a", "error")
    post.status = 204
    n.notify("게시 실패", "a", "error")
    n.notify("게시 실패", "a", "error")
    assert len(post.calls) == 2


def test_stored_non_discord_url_logs_without_url(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="nsm.notify")
    post = FakePost()
    _notifier(post, url="https://evil.example.com/api/webhooks/1/secret-token-xyz").notify(
        "t", "b", "error"
    )
    assert post.calls == []
    assert "디스코드 웹훅 형식이 아님" in caplog.text and "secret-token-xyz" not in caplog.text


def test_notify_does_not_read_url_on_caller_thread() -> None:
    reads: list[int] = []
    post = FakePost()
    n = WebhookNotifier(
        url=lambda: (reads.append(1), FAKE)[1],
        level=lambda: "warn",
        post=post,
        background=False,
    )
    n.notify("게시 실패", "x", "error")
    assert reads == [1] and len(post.calls) == 1


def test_send_test_ignores_switches() -> None:
    from nsm.adapters.notify.webhook import send_test

    post = FakePost()
    assert send_test(lambda: FAKE, post=post) is True
    assert "논슬립 마케터 알림 테스트" in post.calls[0][1]["json"]["content"]


# ---------------------------------------------------------------- 알림 수준(C65)

LEVELS = ("error", "warn", "info")


def _sent(level: str) -> list[str]:
    """설정 수준 level에서 error·warn·info 알림을 하나씩 보내 실제로 간 알림 수준을 돌려준다."""
    post = FakePost()
    n = _notifier(post, level=level)
    for lv in LEVELS:
        n.notify("알림", f"lv={lv}", lv)
    return [kw["json"]["content"].rsplit("lv=", 1)[1] for _, kw in post.calls]


def test_level_off_sends_nothing() -> None:
    assert _sent("off") == []


def test_level_error_sends_only_errors() -> None:
    assert _sent("error") == ["error"]


def test_level_warn_skips_info() -> None:
    assert _sent("warn") == ["error", "warn"]


def test_level_info_sends_all() -> None:
    assert _sent("info") == ["error", "warn", "info"]


def test_unknown_level_sends_nothing() -> None:
    assert _sent("loud") == []


def test_old_entries_are_pruned_but_grouping_stays_c68(monkeypatch) -> None:
    """묶기 시간이 지난 기록은 지워 _last가 끝없이 자라지 않는다(C68). 60초 안 같은 알림은 그대로 한 번."""
    import nsm.adapters.notify.webhook as wh

    clock = {"t": 1000.0}
    monkeypatch.setattr(wh.time, "monotonic", lambda: clock["t"])
    post = FakePost()
    n = _notifier(post)
    for body in ("a", "b", "c"):
        n.notify("게시 실패", body, "error")
    assert len(n._last) == 3
    clock["t"] += 30
    n.notify("게시 실패", "a", "error")  # 60초 안: 묶임
    assert len(post.calls) == 3
    clock["t"] += n.min_interval_s
    n.notify("게시 실패", "d", "error")
    assert list(n._last) == [("게시 실패", "d")]
    assert len(post.calls) == 4
    n.notify("게시 실패", "d", "error")  # 방금 보낸 것은 여전히 묶임
    assert len(post.calls) == 4
