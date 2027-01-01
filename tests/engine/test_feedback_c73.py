"""C73: 성과 → 자료 고르기 피드백 문턱(nsm/engine/feedback.py)과 비교 집계(queries.performance_breakdown)."""

from __future__ import annotations

from datetime import timedelta

from nsm.domain.models import Content, ContentBrief, PostMetrics
from nsm.engine.feedback import evaluate, feedback_status, hook_of
from nsm.store import queries
from nsm.store.repo import Repository
from tests.fakes import FakeNotifier, FakeTextGenerator, load_source_items


def publish(
    repo: Repository,
    app_config,
    cid: str,
    persona_topic: str | None,
    platform: str = "threads",
    views: int | None = 100,
    likes: int = 0,
    template: str = "info",
    text: str | None = None,
    comments: int = 0,
) -> None:
    """게시된 글 하나와 최신 지표 한 행. text는 그 플랫폼 글(첫 줄이 훅)."""
    gen = FakeTextGenerator().generate_content(
        ContentBrief(topic="t", template=template, sources=load_source_items()[:1]),
        app_config.persona,
        app_config.brand,
    )
    if text is not None:
        gen = gen.model_copy(update={"instagram_caption": text, "threads_text": text})
    repo.insert_content(
        Content(
            id=cid,
            status="approved",
            generated=gen,
            relevance_confidence=0.9,
            created_at=repo.clock.now(),
        ),
        persona_topic=persona_topic,
    )
    pid = repo.create_publications(cid, [platform])[0]
    repo.transition_publication(pid, "publishing")
    repo.transition_publication(pid, "published", external_id=f"x-{cid}", url=f"https://x/{cid}")
    repo.insert_post_metrics(
        PostMetrics(
            platform=platform,
            post_external_id=f"x-{cid}",
            captured_at=repo.clock.now(),
            views=views,
            likes=likes,
            comments=comments,
            saves=0,
            shares=0,
        )
    )


def _settings(app_config, **over):
    return app_config.settings.model_copy(update=over)


def _row(views, likes, topic, platform="threads"):
    return {
        "platform": platform,
        "persona_topic": topic,
        "views": views,
        "likes": likes,
        "comments": 0,
        "saves": 0,
        "shares": 0,
    }


# ---------------------------------------------------------------- hook_of


def test_hook_of_takes_first_non_blank_line() -> None:
    assert hook_of("첫 줄\n둘째 줄") == "첫 줄"
    assert hook_of("\n  \n  훅입니다  \n본문") == "훅입니다"
    assert hook_of("") == "" and hook_of(None) == "" and hook_of(" \n\n") == ""


# ---------------------------------------------------------------- 문턱


def test_below_interaction_threshold_is_off_with_reason(app_config) -> None:
    s = _settings(app_config)
    posts = [_row(10, 1, "핸드드립") for _ in range(6)] + [_row(10, 1, "원두") for _ in range(6)]
    st = evaluate(posts, s)
    assert not st.on
    assert st.reason == "꺼짐: 최근 28일 반응 12건 < 50"
    assert st.interactions == 12
    assert st.grade("원두") == 0  # 꺼져 있으면 모두 같은 등급


def test_above_threshold_rates_topics_and_skips_thin_ones(app_config) -> None:
    s = _settings(app_config)
    posts = (
        [_row(100, 10, "핸드드립") for _ in range(5)]  # 10%
        + [_row(100, 2, "원두") for _ in range(5)]  # 2%
        + [_row(100, 20, "홈카페") for _ in range(4)]  # 표본 부족(4건)
        + [_row(None, 3, "원두")]  # 조회 모름: 반응 합계엔 들어가고 참여율에선 빠진다
    )
    st = evaluate(posts, s)
    assert st.on and st.reason == "켜짐: 반응 143건, 주제 2개 반영"
    assert st.topic_rate == {"핸드드립": 0.1, "원두": 0.02}
    assert abs(st.avg_rate - 140 / 1400) < 1e-9
    assert st.grade("핸드드립") == 0 and st.grade("원두") == 1
    assert st.grade("홈카페") == 0  # 표본 부족은 새 주제처럼 기회를 준다


def test_fewer_than_two_qualified_topics_is_off(app_config) -> None:
    s = _settings(app_config)
    posts = [_row(100, 20, "핸드드립") for _ in range(5)] + [_row(100, 20, "원두")]
    st = evaluate(posts, s)
    assert not st.on and st.reason == "꺼짐: 표본 5건 이상 주제 1개 < 2"
    assert st.qualified_topics == 1


def test_disabled_setting_is_off(app_config) -> None:
    s = _settings(app_config, feedback_enabled=False)
    posts = [_row(100, 20, "핸드드립") for _ in range(5)] + [
        _row(100, 20, "원두") for _ in range(5)
    ]
    st = evaluate(posts, s)
    assert not st.on and st.reason.startswith("꺼짐: 설정에서 껐음")
    assert st.grade("원두") == 0


def test_feedback_status_reads_only_the_window(db, clock, app_config) -> None:
    from nsm.engine.context import JobContext

    repo = Repository(db, clock)
    cfg = app_config.model_copy(
        update={"settings": _settings(app_config, feedback_min_interactions=10)}
    )
    publish(repo, app_config, "old", "핸드드립", likes=100)
    clock.advance(days=29)  # 28일 창 밖으로
    publish(repo, app_config, "new", "핸드드립", likes=3)
    clock.advance(minutes=1)  # 창은 [now-28일, now)
    ctx = JobContext(config=cfg, repo=repo, clock=clock, notifier=FakeNotifier())
    st = feedback_status(ctx)
    assert st.interactions == 3 and st.reason == "꺼짐: 최근 28일 반응 3건 < 10"


# ---------------------------------------------------------------- 비교 집계


def test_performance_breakdown_groups_and_rates(db, clock, app_config) -> None:
    repo = Repository(db, clock)
    start = clock.now() - timedelta(days=1)
    publish(repo, app_config, "a", "핸드드립", "threads", 100, 5, "info", "짧은 훅\n본문")
    publish(repo, app_config, "b", "핸드드립", "threads", 300, 11, "list", "가" * 30, comments=1)
    publish(repo, app_config, "c", None, "instagram", 50, 0, "compare", "나" * 45)
    publish(repo, app_config, "d", "원두", "threads", None, 9, "info", "조회 모름")  # 빠진다
    publish(repo, app_config, "e", "원두", "instagram", 0, 0, "info", "")  # 조회 0
    db.execute("UPDATE contents SET generated = '{broken' WHERE id = 'e'")
    out = queries.performance_breakdown(db, start, clock.now() + timedelta(seconds=1))
    assert set(out) == {"by_topic", "by_template", "by_hook"}

    topic = {(r["platform"], r["key"]): r for r in out["by_topic"]}
    assert set(topic) == {
        ("threads", "핸드드립"),
        ("instagram", "(주제 없음)"),
        ("instagram", "원두"),
    }
    drip = topic[("threads", "핸드드립")]
    assert drip["posts"] == 2 and drip["avg_views"] == 200
    assert drip["avg_interactions"] == 8.5 and drip["engagement"] == 17 / 400
    assert topic[("instagram", "원두")]["engagement"] is None  # 조회 0

    tpl = {(r["platform"], r["key"]): r["posts"] for r in out["by_template"]}
    assert tpl == {
        ("threads", "info"): 1,
        ("threads", "list"): 1,
        ("instagram", "compare"): 1,
        ("instagram", "info"): 1,
    }

    hook = [(r["platform"], r["key"]) for r in out["by_hook"]]
    assert hook == [
        ("instagram", "41자 이상"),
        ("instagram", "(없음)"),  # JSON이 깨진 글
        ("threads", "20자 이하"),
        ("threads", "21~40자"),
    ]
