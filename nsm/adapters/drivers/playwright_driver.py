"""Playwright 영구 프로필 드라이버. 사람이 한 번 로그인한 상태가 프로필 폴더에 남는다."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from nsm.adapters.drivers.base import DriverDisconnectedError, DriverUnavailableError, Link
from nsm.pw_launch import spawn_ignoring_ctrl_c

# 드라이버(node)·브라우저가 죽었을 때 Playwright가 내는 문구(C66). 2026-11-27 운영 로그:
# "Page.goto: Target page, context or browser has been closed", "Connection closed while reading from the driver"
_DEAD_MARKS = ("Connection closed", "has been closed")

_LINKS_JS = """
() => Array.from(document.querySelectorAll('a[href]')).map(a => {
  let block = a.closest('li, article, section, div');
  let ctx = block ? block.innerText : a.innerText;
  return {text: (a.innerText || '').trim(), href: a.href, context: (ctx || '').trim().slice(0, 400)};
})
"""


# 본문 칸: 알려진 본문 선택자 → article/main → 문단이 가장 많은 칸. innerText만 돌려준다.
_ARTICLE_JS = """
() => {
  const known = ['#dic_area', '#newsct_article', '.se-main-container', '#postViewArea',
                 '.post_ct', '#viewTypeSelector', 'article', 'main', '[role="main"]'];
  for (const sel of known) {
    const el = document.querySelector(sel);
    if (el && (el.innerText || '').trim().length > 200) return el.innerText;
  }
  let best = null, score = 0;
  for (const el of document.querySelectorAll('div, section')) {
    const ps = el.querySelectorAll(':scope > p, :scope > div > p').length;
    if (ps > score) { score = ps; best = el; }
  }
  return (best || document.body).innerText;
}
"""


class PlaywrightDriver:
    def __init__(self, profile_dir: Path, headless: bool = True, timeout_ms: int = 20000) -> None:
        self.profile_dir = profile_dir
        self.headless = headless
        self.timeout_ms = timeout_ms
        self._pw: Any = None
        self._ctx: Any = None
        self._page: Any = None
        self._dead = False  # 드라이버가 끊겼음(C66): 닫기 때 죽은 연결에 닫기를 보내지 않는다

    def _ensure(self) -> Any:
        if self._page is not None:
            return self._page
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:  # pragma: no cover
            raise DriverUnavailableError("playwright가 설치돼 있지 않습니다") from e
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._dead = False  # 끊긴 뒤 다음 잡에서 다시 띄운다
        # 드라이버(node)와 Chromium이 콘솔 Ctrl+C를 받지 않게 띄운다(C66, ADR 0084). 끌 때는 close()가 닫는다
        self._pw = spawn_ignoring_ctrl_c(lambda: sync_playwright().start())
        try:
            self._ctx = spawn_ignoring_ctrl_c(
                lambda: self._pw.chromium.launch_persistent_context(
                    str(self.profile_dir),
                    headless=self.headless,
                    locale="ko-KR",
                    handle_sigint=False,
                )
            )
        except Exception as e:
            self._pw.stop()
            self._pw = None
            raise DriverUnavailableError(
                f"Chromium을 띄우지 못했습니다. `uv run playwright install chromium`을 확인하세요: {e}"
            ) from e
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._page.set_default_timeout(self.timeout_ms)
        return self._page

    def _call[T](self, fn: Callable[[Any], T]) -> T:
        """페이지 동작. 드라이버·브라우저가 죽은 예외면 끊김으로 바꾼다(C66): 죽은 브라우저를 계속 붙잡지 않고,
        다음 _ensure가 새로 띄운다. 그 밖의 예외(타임아웃 등)는 그대로."""
        page = self._ensure()
        try:
            return fn(page)
        except Exception as e:
            if not any(m in str(e) for m in _DEAD_MARKS):
                raise
            self._dead = True
            self.close()
            raise DriverDisconnectedError("브라우저가 끊겼습니다") from e

    def goto(self, url: str) -> None:
        self._call(lambda page: page.goto(url, wait_until="domcontentloaded"))

    def links(self) -> list[Link]:
        return [Link(**d) for d in self._call(lambda page: page.evaluate(_LINKS_JS))]

    def page_text(self) -> str:
        return str(self._call(lambda page: page.inner_text("body")))

    def article_text(self) -> str:
        """본문으로 보이는 칸의 글(메뉴·댓글·추천 글을 덜 섞음)."""
        return str(self._call(lambda page: page.evaluate(_ARTICLE_JS)))

    def close(self) -> None:
        try:
            # 죽은 연결에는 닫기를 보내지 않는다(응답을 기다리며 멈추지 않게, C66). Playwright 멈춤만 최선으로
            if self._ctx is not None and not self._dead:
                self._ctx.close()
        except Exception:  # noqa: BLE001  브라우저가 이미 죽었어도 Playwright는 멈춘다
            pass
        finally:
            try:
                if self._pw is not None:
                    self._pw.stop()
            except Exception:  # noqa: BLE001  종료 시점(다른 스레드일 수 있음)에는 최선만 다한다
                pass
            finally:
                self._ctx = self._pw = self._page = None
