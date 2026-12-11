"""디스코드 웹훅 알림(C63, ADR 0083). 집 PC를 켜 두고 밖에 있을 때 경고·오류를 휴대폰으로 받는다.

- 웹훅 주소는 그 채널에 글을 쓸 수 있는 비밀값이라 keyring에만 둔다(`WEBHOOK_SECRET`, `KEYS` 밖).
  로그·예외 문구·알림함 어디에도 주소를 찍지 않는다. httpx의 "HTTP Request: POST <주소>" 줄은
  `WebhookLogFilter`로 웹훅 줄만 막는다(다른 호출 줄은 진단에 쓰니 남긴다).
- 기본은 경고·오류만 보낸다. 정보 알림("검토 대기", "지금 실행 완료")은 설정으로 켠다.
- 같은 제목은 `min_interval_s` 안에 한 번만. 재시도는 없다(알림은 잡보다 덜 중요하다).
- 멘션은 막는다(`allowed_mentions.parse = []`): 뉴스 제목의 "@everyone" 같은 글자가 울리지 않게.
- 대시보드 링크(127.0.0.1)는 휴대폰에서 못 여니 넣지 않는다.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger("nsm.notify")

DISCORD_HOSTS = frozenset(
    {"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"}
)
WEBHOOK_PATH = "/api/webhooks/"
USERNAME = "논슬립 마케터"
CONTENT_MAX = 2000  # 디스코드 메시지 상한
BODY_MAX = 1500
TIMEOUT_S = 10.0
PREFIX = {"error": "🔴 ", "warn": "🟠 ", "info": "🔵 "}
# 설정 화면 "디스코드로 테스트 보내기"(제목·내용·수준). 제목은 알림함 링크(/settings)와 같다
WEBHOOK_TEST_MESSAGE = (
    "논슬립 마케터 알림 테스트",
    "이 메시지가 보이면 디스코드 알림이 연결됐습니다",
    "info",
)


def is_discord_webhook(url: str) -> bool:
    """https://discord.com/api/webhooks/{id}/{token} 꼴만 참. 계정 정보·포트가 붙은 주소는 거짓."""
    try:
        u = urlparse((url or "").strip())
        port = u.port
    except ValueError:
        return False
    if u.scheme != "https" or (u.hostname or "") not in DISCORD_HOSTS:
        return False
    if u.username is not None or u.password is not None or port is not None:
        return False
    if not u.path.startswith(WEBHOOK_PATH):
        return False
    parts = u.path[len(WEBHOOK_PATH) :].split("/")
    return len(parts) == 2 and all(p.strip() for p in parts)


def payload(title: str, body: str, level: str) -> dict[str, Any]:
    head = f"**{PREFIX.get(level, '')}{title}**\n"
    text = body if len(body) <= BODY_MAX else body[:BODY_MAX] + "…"
    return {
        "content": (head + text)[:CONTENT_MAX],
        "username": USERNAME,
        "allowed_mentions": {"parse": []},
    }


class WebhookLogFilter(logging.Filter):
    """웹훅 주소가 든 로그 줄을 버린다. httpx 로거에 붙인다(레벨은 그대로)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            return WEBHOOK_PATH not in record.getMessage()
        except Exception:  # noqa: BLE001  형식이 깨진 줄은 다른 필터에 맡긴다
            return True


def install_log_filter(logger_name: str = "httpx") -> None:
    """httpx 로거에 필터를 한 번만 붙인다(여러 번 불려도 하나)."""
    lg = logging.getLogger(logger_name)
    if not any(isinstance(f, WebhookLogFilter) for f in lg.filters):
        lg.addFilter(WebhookLogFilter())


def _default_post(url: str, **kw: Any) -> Any:
    import httpx

    return httpx.post(url, **kw)


_RANK = {"error": 0, "warn": 1, "info": 2}  # 알림 수준 순서(C65). 설정 수준 이하만 보낸다


class WebhookNotifier:
    def __init__(
        self,
        url: Callable[[], str | None],
        level: Callable[[], str],
        min_interval_s: float = 60.0,
        post: Callable[..., Any] | None = None,
        background: bool = True,
    ) -> None:
        self.url = url  # 매번 읽는다: 설정 화면에서 저장하면 바로 쓰인다
        self.level = level  # 설정 webhook_level(C65). 매번 읽어 저장이 바로 반영된다
        self.min_interval_s = min_interval_s
        self.post = post or _default_post
        self.background = background
        self._last: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()

    def notify(self, title: str, body: str, level: str) -> None:
        try:
            lv = self.level()
            if lv == "off":
                return
            # 모르는 수준(설정)은 보내지 않는 쪽으로, 모르는 알림 수준은 info로 본다
            if _RANK.get(level, 2) > _RANK.get(lv, -1):
                return
        except Exception as e:  # noqa: BLE001  설정 오류가 잡을 멈추면 안 된다
            log.warning("디스코드 알림 건너뜀(%s)", type(e).__name__)
            return
        # 제목과 내용이 같은 알림만 묶는다(C63 리뷰): "설정 경고" 두 건처럼 제목만 같은 다른 알림은 보낸다
        key = (title, body)
        now = time.monotonic()
        with self._lock:
            if now - self._last.get(key, -1e9) < self.min_interval_s:
                return
            # 묶기 시간이 지난 항목은 지운다(C68): 본문에 시각·글 주소가 들어가면 키가 매번 달라 몇 달 켜 두면 계속 자란다
            for k in [k for k, t in self._last.items() if now - t >= self.min_interval_s]:
                del self._last[k]
            self._last[key] = now
        # 주소(keyring)는 보내는 스레드에서 한 번만 읽는다: 작업 스레드를 붙잡지 않게
        if self.background:
            threading.Thread(target=self._deliver, args=(key, level), daemon=True).start()
        else:
            self._deliver(key, level)

    def _deliver(self, key: tuple[str, str], level: str) -> None:
        if not self.send_now(key[0], key[1], level):
            with self._lock:  # 못 보냈으면 자리를 돌려준다: 다음 같은 알림이 묶여 버려지지 않게
                self._last.pop(key, None)

    def send_now(self, title: str, body: str, level: str) -> bool:
        """지금 바로 보낸다. 성공(200·204)이면 True. 실패는 경고 한 줄(주소는 안 찍음)."""
        try:
            url = self.url()
            if not url:
                return False  # 주소를 안 넣었음: 설정하지 않은 것이라 로그도 없다
            if not is_discord_webhook(url):
                log.warning("디스코드 알림 건너뜀(저장된 주소가 디스코드 웹훅 형식이 아님)")
                return False
            r = self.post(url, json=payload(title, body, level), timeout=TIMEOUT_S)
        except Exception as e:  # noqa: BLE001  예외 문자열에 주소가 들어가므로 종류만 남긴다
            log.warning("디스코드 알림 실패(%s)", type(e).__name__)
            return False
        status = getattr(r, "status_code", None)
        if status in (200, 204):
            return True
        log.warning("디스코드 알림 실패(코드 %s)", status)
        return False


def send_test(url: Callable[[], str | None], post: Callable[..., Any] | None = None) -> bool:
    """설정 화면 "디스코드로 테스트 보내기": 알림 수준과 상관없이 지금 바로 보낸다."""
    return WebhookNotifier(url=url, level=lambda: "info", post=post, background=False).send_now(
        *WEBHOOK_TEST_MESSAGE
    )
