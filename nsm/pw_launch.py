"""Playwright 드라이버·브라우저를 콘솔 Ctrl+C를 받지 않는 자식으로 띄운다(C66, ADR 0084).

Windows 콘솔의 Ctrl+C는 같은 콘솔에 붙은 모든 프로세스에 간다. 그래서 `nsm run`을 끌 때 Playwright가 띄운
node 드라이버와 Chromium이 먼저 죽고, 돌던 수집이 죽은 브라우저를 붙잡은 채 끝내기가 멈췄다.
Playwright 파이썬 패키지는 드라이버를 띄울 때 creationflags를 열어 주지 않는다. 대신 Windows API
`SetConsoleCtrlHandler(NULL, TRUE)`가 켜는 "Ctrl+C 무시" 속성은 그 뒤 만든 자식 프로세스에 상속된다
(node → Chromium). 띄우는 순간만 켰다가 바로 끄면 파이썬은 Ctrl+C를 계속 받고 자식들은 받지 않는다.
자식은 우리 close()가 닫는다.

render(카드 렌더러)와 adapters(수집 드라이버)가 둘 다 쓰므로 어느 쪽에도 속하지 않는 이 작은 모듈에 둔다.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable

log = logging.getLogger(__name__)


# 프로세스 전역 속성이라, 수집 스레드와 카드 렌더 스레드가 동시에 켜고 끄며 엇갈리지 않게 한다
_lock = threading.Lock()


def _kernel32():  # pragma: no cover - 테스트는 이 함수를 바꿔 끼운다
    import ctypes

    return ctypes.windll.kernel32  # type: ignore[attr-defined]


def spawn_ignoring_ctrl_c[T](fn: Callable[[], T]) -> T:
    """fn(드라이버·브라우저 띄우기)을 "Ctrl+C 무시" 속성을 켠 채 실행하고 바로 되돌린다.

    속성을 켜지 못하는 환경이면 경고 한 줄만 남기고 fn은 그대로 실행한다(수집은 돼야 한다).
    한계(ADR 0084)
    - 속성을 켠 동안(띄우는 시간, 보통 1~2초, 첫 실행·백신 검사면 더 길 수 있음) 누른 Ctrl+C는 무시된다.
    - 끝나면 무조건 "받음"으로 되돌린다. Windows에는 이 속성을 읽는 API가 없어, nsm은 처음부터 Ctrl+C를
      받는 프로세스로 켠다고 가정한다(일부러 Ctrl+C를 무시하게 띄운 래퍼 아래면 그 무시가 풀린다)."""
    if sys.platform != "win32":
        return fn()
    with _lock:
        try:
            k32 = _kernel32()
            on = bool(k32.SetConsoleCtrlHandler(None, True))
        except Exception as e:  # noqa: BLE001  ctypes가 없는 환경 등
            log.warning("Ctrl+C 무시 속성을 켜지 못했습니다(%s). 브라우저는 그대로 띄웁니다", e)
            return fn()
        if not on:
            log.warning("Ctrl+C 무시 속성을 켜지 못했습니다. 브라우저는 그대로 띄웁니다")
        try:
            return fn()
        finally:
            if on:
                k32.SetConsoleCtrlHandler(None, False)
