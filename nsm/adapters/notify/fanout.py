"""알림 하나를 여러 곳에 보낸다(C63). 한 곳이 실패해도 다음 곳은 부른다."""

from __future__ import annotations

import logging

from nsm.ports import Notifier

log = logging.getLogger("nsm.notify")


class FanoutNotifier:
    def __init__(self, *notifiers: Notifier) -> None:
        self.notifiers = notifiers

    def notify(self, title: str, body: str, level: str) -> None:
        for n in self.notifiers:
            try:
                n.notify(title, body, level)  # type: ignore[arg-type]
            except Exception as e:  # noqa: BLE001  알림 하나의 실패가 다른 알림·잡을 막으면 안 된다
                log.warning("알림 실패(%s): %s", type(n).__name__, type(e).__name__)
