"""C66: 끄는 중이면 웹 수집 소스가 다음 검색 화면으로 넘어가지 않고, 지연 대기가 바로 깬다."""

from __future__ import annotations

import threading
import time

from nsm.adapters.drivers.base import Link
from nsm.adapters.sources.common import Pacer
from nsm.adapters.sources.web import CommunitySource, NaverSearchSource
from tests.fakes import FakeDriver


def test_pacer_returns_at_once_when_stopping() -> None:  # ⑧
    ev = threading.Event()
    p = Pacer(30, 30, stop_event=ev)
    p.wait()  # 첫 대기는 원래 없다
    ev.set()
    t = time.monotonic()
    p.wait()
    assert time.monotonic() - t < 0.5 and p.is_stopping()


def test_pacer_wakes_when_stopped_mid_wait() -> None:  # ⑧
    ev = threading.Event()
    p = Pacer(30, 30, stop_event=ev)
    p.wait()
    threading.Timer(0.1, ev.set).start()
    t = time.monotonic()
    p.wait()
    assert time.monotonic() - t < 0.5


def test_pacer_without_event_uses_injected_sleep() -> None:
    slept: list[float] = []
    p = Pacer(1, 1, sleep=slept.append)
    p.wait()
    p.wait()
    assert slept == [1] and not p.is_stopping()


def _links(host: str, n: int) -> list[Link]:
    return [
        Link(text=f"제목 {host} {i}", href=f"https://{host}/post/{1000 + i}", context="요약 " * 5)
        for i in range(n)
    ]


def test_naver_stops_after_first_topic(clock) -> None:  # ⑨
    driver = FakeDriver(
        {
            "https://search.naver.com/search.naver?where=blog&query=%EC%B2%AB": [
                Link(
                    text="첫 주제 블로그 글 제목",
                    href="https://blog.naver.com/a/1234",
                    context="요약",
                )
            ]
        }
    )
    stopped = {"v": False}
    calls = {"n": 0}
    orig = driver.links

    def links():
        calls["n"] += 1
        stopped["v"] = True  # 첫 화면을 읽은 뒤 Ctrl+C
        return orig()

    driver.links = links  # type: ignore[method-assign]
    src = NaverSearchSource(
        driver, clock, Pacer(0, 0, sleep=lambda s: None), tabs=("blog",), stop=lambda: stopped["v"]
    )
    items = src.collect(["첫", "둘째"], 10)
    assert len(driver.visited) == 1 and "query=%EC%B2%AB" in driver.visited[0]
    assert [i.title for i in items] == ["첫 주제 블로그 글 제목"]


def test_community_stops_after_first_topic(clock) -> None:  # ⑩
    driver = FakeDriver({"https://cafe.example.com/search?q=": _links("cafe.example.com", 2)})
    stopped = {"v": False}
    orig = driver.goto

    def goto(url):
        orig(url)
        stopped["v"] = True

    driver.goto = goto  # type: ignore[method-assign]
    src = CommunitySource(
        "https://cafe.example.com/search?q={query}",
        driver,
        clock,
        Pacer(0, 0, sleep=lambda s: None),
        stop=lambda: stopped["v"],
    )
    items = src.collect(["첫", "둘째"], 10)
    assert len(driver.visited) == 1
    assert len(items) == 2  # 첫 주제에서 모은 것은 돌려준다


def test_stop_via_pacer_event_also_stops(clock) -> None:
    ev = threading.Event()
    driver = FakeDriver()
    src = NaverSearchSource(driver, clock, Pacer(0, 0, stop_event=ev))
    ev.set()
    assert src.collect(["첫"], 10) == [] and driver.visited == []


def test_fetch_body_none_when_stopping(clock) -> None:  # ⑪
    driver = FakeDriver()
    pacer = Pacer(0, 0, sleep=lambda s: None)
    naver = NaverSearchSource(driver, clock, pacer, stop=lambda: True)
    comm = CommunitySource(
        "https://cafe.example.com/s?q={query}", driver, clock, pacer, stop=lambda: True
    )
    assert naver.fetch_body("https://blog.naver.com/a/1") is None
    assert comm.fetch_body("https://cafe.example.com/post/1234") is None
    assert driver.visited == []  # 브라우저를 열지 않았다
