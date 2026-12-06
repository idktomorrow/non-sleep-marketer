"""C66: Playwright 드라이버가 콘솔 Ctrl+C를 안 받게 띄우고, 죽은 드라이버를 끊김으로 바꾼다(ADR 0084).

진짜 브라우저는 띄우지 않는다. 가짜 _pw·_ctx·_page를 꽂고, Windows API는 가짜로 바꿔 끼운다.
"""

from __future__ import annotations

import inspect
import logging
from pathlib import Path

import pytest

from nsm import pw_launch
from nsm.adapters.drivers.base import DriverUnavailableError
from nsm.adapters.drivers.playwright_driver import PlaywrightDriver


class FakePage:
    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc
        self.gone: list[str] = []

    def goto(self, url: str, **kw) -> None:
        if self.exc:
            raise self.exc
        self.gone.append(url)

    def evaluate(self, js: str):
        if self.exc:
            raise self.exc
        return []

    def inner_text(self, sel: str) -> str:
        if self.exc:
            raise self.exc
        return "본문"

    def set_default_timeout(self, ms: int) -> None:
        pass


class FakeCtx:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class FakePw:
    def __init__(self) -> None:
        self.stopped = 0

    def stop(self) -> None:
        self.stopped += 1


def _driver(tmp_path: Path, exc: Exception | None = None):
    d = PlaywrightDriver(tmp_path / "profile")
    d._pw, d._ctx, d._page = FakePw(), FakeCtx(), FakePage(exc)
    return d, d._pw, d._ctx


@pytest.mark.parametrize(
    "msg",
    [
        "Connection closed while reading from the driver",
        "Page.goto: Target page, context or browser has been closed",
    ],
)
@pytest.mark.parametrize("call", ["goto", "links", "page_text", "article_text"])
def test_dead_driver_becomes_unavailable(tmp_path, msg: str, call: str) -> None:  # ①
    d, pw, ctx = _driver(tmp_path, Exception(msg))
    with pytest.raises(DriverUnavailableError, match="브라우저가 끊겼습니다"):
        getattr(d, call)(*(["https://example.com"] if call == "goto" else []))
    assert d._dead is True
    assert d._pw is None and d._ctx is None and d._page is None
    # ② 죽은 연결에는 닫기를 보내지 않고 Playwright 멈춤만
    assert ctx.closed == 0 and pw.stopped == 1
    d.close()  # 다시 불러도 아무 일 없다
    assert ctx.closed == 0


def test_other_errors_propagate_and_driver_stays(tmp_path) -> None:  # ③
    d, pw, ctx = _driver(tmp_path, TimeoutError("Timeout 20000ms exceeded"))
    with pytest.raises(TimeoutError):
        d.goto("https://example.com")
    assert d._dead is False and d._page is not None
    d.close()
    assert ctx.closed == 1 and pw.stopped == 1  # 살아 있으면 평소대로 닫는다


def test_live_driver_works(tmp_path) -> None:
    d, _, _ = _driver(tmp_path)
    d.goto("https://example.com")
    assert d.links() == [] and d.page_text() == "본문"


# ------------------------------------------------------------------ spawn_ignoring_ctrl_c


class FakeK32:
    def __init__(self, calls: list, ret: int = 1) -> None:
        self.calls = calls
        self.ret = ret

    def SetConsoleCtrlHandler(self, handler, add):  # noqa: N802  Windows API 이름 그대로
        self.calls.append(("api", handler, add))
        return self.ret


@pytest.fixture
def win(monkeypatch):
    calls: list = []
    monkeypatch.setattr(pw_launch.sys, "platform", "win32")
    k32 = FakeK32(calls)
    monkeypatch.setattr(pw_launch, "_kernel32", lambda: k32)
    return calls, k32


def test_spawn_sets_and_restores_in_order(win) -> None:  # ④
    calls, _ = win
    assert pw_launch.spawn_ignoring_ctrl_c(lambda: calls.append("fn") or "ok") == "ok"
    assert calls == [("api", None, True), "fn", ("api", None, False)]


def test_spawn_restores_even_when_fn_fails(win) -> None:  # ④
    calls, _ = win

    def boom():
        calls.append("fn")
        raise RuntimeError("launch failed")

    with pytest.raises(RuntimeError):
        pw_launch.spawn_ignoring_ctrl_c(boom)
    assert calls == [("api", None, True), "fn", ("api", None, False)]


def test_spawn_warns_once_and_runs_when_api_fails(win, caplog) -> None:  # ⑤
    calls, k32 = win
    k32.ret = 0
    with caplog.at_level(logging.WARNING, logger="nsm.pw_launch"):
        assert pw_launch.spawn_ignoring_ctrl_c(lambda: calls.append("fn") or 1) == 1
    assert "fn" in calls
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_spawn_skips_api_off_windows(monkeypatch) -> None:  # ⑥
    calls: list = []
    monkeypatch.setattr(pw_launch.sys, "platform", "linux")
    monkeypatch.setattr(pw_launch, "_kernel32", lambda: FakeK32(calls))
    assert pw_launch.spawn_ignoring_ctrl_c(lambda: 7) == 7
    assert calls == []


# ------------------------------------------------------------------ ⑦ 두 곳이 헬퍼를 쓴다


def test_driver_ensure_uses_helper_and_no_sigint(tmp_path, monkeypatch) -> None:
    import sys
    import types

    seen: list = []

    class Chromium:
        def launch_persistent_context(self, path, **kw):
            seen.append(("launch", kw))
            ctx = FakeCtx()
            ctx.pages = [FakePage()]
            return ctx

    class Pw(FakePw):
        chromium = Chromium()

    class Starter:
        def start(self):
            seen.append("start")
            return Pw()

    fake = types.ModuleType("playwright.sync_api")
    fake.sync_playwright = lambda: Starter()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake)
    wrapped: list[int] = []

    def spy(fn):
        wrapped.append(1)
        return fn()

    import nsm.adapters.drivers.playwright_driver as mod

    monkeypatch.setattr(mod, "spawn_ignoring_ctrl_c", spy)
    d = PlaywrightDriver(tmp_path / "profile")
    d._ensure()
    assert len(wrapped) == 2  # 드라이버 시작과 브라우저 띄우기 둘 다
    assert seen[0] == "start" and seen[1][1]["handle_sigint"] is False


def test_renderer_ensure_browser_uses_helper_and_no_sigint() -> None:
    from nsm.render.html_renderer import HtmlCardRenderer

    src = inspect.getsource(HtmlCardRenderer._ensure_browser)
    assert "spawn_ignoring_ctrl_c" in src and "handle_sigint=False" in src
    assert "sync_playwright().start()" in src


def test_disconnect_is_a_driver_unavailable_subclass(tmp_path) -> None:
    from nsm.adapters.drivers.base import DriverDisconnectedError

    d, _, _ = _driver(tmp_path, Exception("Connection closed while reading from the driver"))
    with pytest.raises(DriverDisconnectedError):
        d.goto("https://example.com")
    assert issubclass(DriverDisconnectedError, DriverUnavailableError)


def test_renderer_launch_failure_stops_driver(monkeypatch) -> None:
    """카드 렌더러가 브라우저를 못 띄우면 드라이버를 남기지 않는다(C66 리뷰)."""
    import sys
    import types

    from nsm.render import html_renderer

    stopped: list[int] = []

    class Chromium:
        def launch(self, **kw):
            assert kw["handle_sigint"] is False
            raise RuntimeError("Executable doesn't exist")

    class Pw:
        chromium = Chromium()

        def stop(self):
            stopped.append(1)

    fake = types.ModuleType("playwright.sync_api")
    fake.sync_playwright = lambda: types.SimpleNamespace(start=lambda: Pw())  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake)
    monkeypatch.setattr(pw_launch.sys, "platform", "linux")
    r = html_renderer.HtmlCardRenderer.__new__(html_renderer.HtmlCardRenderer)
    r._pw = r._browser = None
    with pytest.raises(RuntimeError):
        r._ensure_browser()
    assert stopped == [1] and r._pw is None and r._browser is None
