"""성과 → 자료 고르기 피드백(C73, ADR 0085): 반응이 문턱을 넘을 때만 켜진다.

게시물 반응이 아주 적을 때(2027-01 기준 게시물당 좋아요 평균 0~0.3) 주제별 참여율 차이는 좋아요 한두 개로
뒤집힌다. 그때 순서를 바꾸면 우연을 배워 주제가 좁아지고 자료 부족이 심해진다. 그래서
- 기간 안 반응 합계가 `feedback_min_interactions` 이상이고,
- 게시 수가 `feedback_min_posts_per_topic` 이상인 주제가 `MIN_TOPICS`개 이상일 때만 켠다.
켜지면 `material.pick_material`이 공정성 키(주간 상한·오늘 쓴 주제) **뒤에** 성과 등급을 끼운다.
형식(template)과 훅(첫 줄)은 화면에만 보여 주고 자동 반영하지 않는다. 전부 규칙 계산이라 비용이 없다.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from nsm.config.schema import Settings
from nsm.engine.context import JobContext
from nsm.store import queries
from nsm.store.db import Database

MIN_TOPICS = 2  # 비교할 상대가 없으면 순서를 바꿀 의미가 없다
INTERACTION_KEYS = ("likes", "comments", "saves", "shares")
NO_HOOK = "(없음)"


def hook_of(text: str | None) -> str:
    """글의 첫 번째 비어 있지 않은 줄(훅). 없으면 빈 문자열."""
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def interactions(p: dict[str, Any]) -> int:
    return sum(int(p.get(k) or 0) for k in INTERACTION_KEYS)


def pooled_rate(posts: Iterable[dict[str, Any]]) -> float | None:
    """합계 반응 / 합계 조회(조회 NULL 글은 뺀다). 조회 합계가 0이면 None."""
    rated = [p for p in posts if p.get("views") is not None]
    seen = sum(int(p["views"]) for p in rated)
    if seen <= 0:
        return None
    return sum(interactions(p) for p in rated) / seen


@dataclass
class FeedbackStatus:
    on: bool
    reason: str  # 사람이 읽는 한 줄("꺼짐: 최근 28일 반응 12건 < 50")
    topic_rate: dict[str, float] = field(default_factory=dict)  # 표본 충분한 주제만, 플랫폼 합산
    avg_rate: float = 0.0
    interactions: int = 0  # 기간 안 반응 합계(화면의 "현재 값")
    # 주제별 표본 수(두 플랫폼 합산, 조회가 기록된 글). 화면의 "표본 부족"도 이 수로 판단한다(생성과 같게)
    topic_posts: dict[str, int] = field(default_factory=dict)
    days: int = 28
    min_interactions: int = 50
    min_posts: int = 5
    min_topics: int = MIN_TOPICS

    @property
    def qualified_topics(self) -> int:
        return len(self.topic_rate)

    def grade(self, topic: str) -> int:
        """자료 고르기 순서 키: 0이 먼저. 꺼졌거나 표본 부족(새 주제에 기회)이거나 평균 이상이면 0."""
        if not self.on or topic not in self.topic_rate:
            return 0
        return 0 if self.topic_rate[topic] >= self.avg_rate else 1


def evaluate(posts: list[dict[str, Any]], s: Settings) -> FeedbackStatus:
    """기간 안 게시물(`queries.posts_between` 행)로 피드백 상태를 정한다. 순수 계산."""
    total = sum(interactions(p) for p in posts)
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for p in posts:
        if p.get("views") is not None and p.get("persona_topic"):
            by_topic.setdefault(p["persona_topic"], []).append(p)
    topic_rate = {
        t: rate
        for t, rows in by_topic.items()
        if len(rows) >= s.feedback_min_posts_per_topic and (rate := pooled_rate(rows)) is not None
    }
    avg = pooled_rate(posts) or 0.0
    st = FeedbackStatus(
        on=False,
        reason="",
        topic_rate=topic_rate,
        avg_rate=avg,
        interactions=total,
        topic_posts={t: len(rows) for t, rows in by_topic.items()},
        days=s.feedback_days,
        min_interactions=s.feedback_min_interactions,
        min_posts=s.feedback_min_posts_per_topic,
    )
    if not s.feedback_enabled:
        st.reason = "꺼짐: 설정에서 껐음(feedback_enabled)"
    elif total < s.feedback_min_interactions:
        st.reason = f"꺼짐: 최근 {s.feedback_days}일 반응 {total}건 < {s.feedback_min_interactions}"
    elif len(topic_rate) < MIN_TOPICS:
        st.reason = (
            f"꺼짐: 표본 {s.feedback_min_posts_per_topic}건 이상 주제 {len(topic_rate)}개 "
            f"< {MIN_TOPICS}"
        )
    else:
        st.on = True
        st.reason = f"켜짐: 반응 {total}건, 주제 {len(topic_rate)}개 반영"
    return st


def status_for(db: Database, s: Settings, now: datetime) -> FeedbackStatus:
    """최근 `feedback_days`일 게시물로 상태를 계산한다(대시보드·주간 리포트·생성이 같은 값을 본다)."""
    posts = queries.posts_between(db, now - timedelta(days=s.feedback_days), now)
    return evaluate(posts, s)


def feedback_status(ctx: JobContext) -> FeedbackStatus:
    return status_for(ctx.repo.db, ctx.config.settings, ctx.clock.now())
