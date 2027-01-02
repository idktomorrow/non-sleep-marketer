"""대시보드용 읽기 전용 집계 쿼리. 쓰기는 Repository만 한다."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from nsm.store.db import Database, from_db, to_db


def _rows(db: Database, sql: str, params: list | None = None) -> list[dict[str, Any]]:
    # 커서 생성부터 fetch까지 lock 안에서(프리셋 전환 중 옛 연결의 커서를 잡지 않게, C29)
    rows, cols = db.query(sql, params or [])
    return [dict(zip(cols, r, strict=True)) for r in rows]


USABLE_SOURCE = (  # 원고 재료가 될 수 있는 자료(material.pick_material과 같은 조건, C31)
    "used_in_content_id IS NULL AND relevance >= ? AND length(text) >= ? "
    "AND coalesce(facts, '') != 'none'"
)


def overview(
    db: Database, day_start: datetime, day_end: datetime, min_source_chars: int = 0
) -> dict[str, Any]:
    one = lambda sql, p=None: db.execute(sql, p or [])[0][0]  # noqa: E731
    published_today = _rows(
        db,
        "SELECT platform, count(*) AS n FROM publications WHERE status = 'published' "
        "AND published_at >= ? AND published_at < ? GROUP BY platform",
        [to_db(day_start), to_db(day_end)],
    )
    return {
        "pending_review": one("SELECT count(*) FROM contents WHERE status = 'pending_review'"),
        "approved_waiting": one("SELECT count(*) FROM contents WHERE status = 'approved'"),
        "escalated_comments": one("SELECT count(*) FROM comments WHERE status = 'escalated'"),
        "published_today": {r["platform"]: r["n"] for r in published_today},
        "cost_today": float(
            one(
                "SELECT coalesce(sum(usd), 0) FROM costs WHERE occurred_at >= ? AND occurred_at < ?",
                [to_db(day_start), to_db(day_end)],
            )
        ),
        "sources_unused": one(
            f"SELECT count(*) FROM source_items WHERE {USABLE_SOURCE}", [0.8, min_source_chars]
        ),
    }


def _offset_seconds(tz: str, at: datetime) -> int:
    """UTC로 저장된 시각을 현지 날짜로 묶기 위한 오프셋(초)."""
    off = at.astimezone(ZoneInfo(tz)).utcoffset()
    return int(off.total_seconds()) if off else 0


def costs_by_day(db: Database, since: datetime, tz: str = "Asia/Seoul") -> list[dict[str, Any]]:
    return _rows(
        db,
        "SELECT CAST(occurred_at + to_seconds(?) AS DATE) AS day, kind, round(sum(usd), 4) AS usd "
        "FROM costs WHERE occurred_at >= ? GROUP BY 1, 2 ORDER BY 1 DESC, 2",
        [_offset_seconds(tz, since), to_db(since)],
    )


def post_performance(db: Database, limit: int = 50) -> list[dict[str, Any]]:
    """게시물별 최신 지표 + 콘텐츠 정보."""
    rows = _rows(
        db,
        "WITH latest AS ("
        "  SELECT *, row_number() OVER (PARTITION BY platform, post_external_id ORDER BY captured_at DESC) AS rn"
        "  FROM metrics_posts) "
        "SELECT p.platform, p.url, p.published_at, c.topic, c.template, c.is_ad, "
        "  m.views, m.reach, m.impressions, m.likes, m.comments, m.saves, m.shares "
        "FROM publications p JOIN contents c ON c.id = p.content_id "
        "LEFT JOIN latest m ON m.platform = p.platform AND m.post_external_id = p.external_id AND m.rn = 1 "
        "WHERE p.status = 'published' ORDER BY p.published_at DESC LIMIT ?",
        [limit],
    )
    for r in rows:
        r["published_at"] = from_db(r["published_at"])
    return rows


def follower_series(db: Database, since: datetime, tz: str = "Asia/Seoul") -> list[dict[str, Any]]:
    return _rows(
        db,
        "SELECT platform, CAST(captured_at + to_seconds(?) AS DATE) AS day, max(followers) AS followers "
        "FROM metrics_account WHERE captured_at >= ? GROUP BY 1, 2 ORDER BY 2, 1",
        [_offset_seconds(tz, since), to_db(since)],
    )


def comment_stats(db: Database, since: datetime) -> dict[str, Any]:
    by_status = _rows(
        db,
        "SELECT status, count(*) AS n FROM comments WHERE fetched_at >= ? GROUP BY 1",
        [to_db(since)],
    )
    by_category = _rows(
        db,
        "SELECT coalesce(category, '미분류') AS category, count(*) AS n FROM comments "
        "WHERE fetched_at >= ? GROUP BY 1 ORDER BY 2 DESC",
        [to_db(since)],
    )
    avg = db.execute(
        "SELECT avg(epoch(handled_at) - epoch(created_at)) / 60.0 FROM comments "
        "WHERE status = 'auto_replied' AND fetched_at >= ?",
        [to_db(since)],
    )[0][0]
    return {
        "by_status": {r["status"]: r["n"] for r in by_status},
        "by_category": by_category,
        "avg_response_minutes": round(float(avg), 1) if avg is not None else None,
    }


def default_since(now: datetime, days: int = 30) -> datetime:
    return now - timedelta(days=days)


# 글마다 가장 최근에 읽은 지표 한 행(rn = 1). 주간 리포트와 문서 질문(R5)이 같은 방식으로 읽는다
LATEST_METRICS_CTE = (
    "WITH latest AS ("
    "  SELECT *, row_number() OVER (PARTITION BY platform, post_external_id ORDER BY captured_at DESC) AS rn"
    "  FROM metrics_posts) "
)


def posts_between(db: Database, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """기간 [start, end) 에 게시된 글과 최신 지표. 주간 리포트용, 문서 질문의 성과 요약(R5)도 쓴다."""
    rows = _rows(
        db,
        LATEST_METRICS_CTE
        + "SELECT p.platform, p.url, p.published_at, c.topic, c.template, c.is_ad, c.persona_topic, "
        "  m.views, m.likes, m.comments, m.saves, m.shares, p.content_id, c.generated, m.captured_at "
        "FROM publications p JOIN contents c ON c.id = p.content_id "
        "LEFT JOIN latest m ON m.platform = p.platform AND m.post_external_id = p.external_id AND m.rn = 1 "
        "WHERE p.status = 'published' AND p.published_at >= ? AND p.published_at < ?",
        [to_db(start), to_db(end)],
    )
    for r in rows:
        r["published_at"] = from_db(r["published_at"])
        r["captured_at"] = from_db(r["captured_at"]) if r["captured_at"] else None
    return rows


HOOK_BUCKETS = ("20자 이하", "21~40자", "41자 이상")
HOOK_FIELD = {"instagram": "instagram_caption", "threads": "threads_text"}


def hook_bucket(platform: str, generated: Any) -> str:
    """원고 JSON에서 그 플랫폼 글의 첫 줄(훅) 길이 구간. JSON이 깨졌거나 글이 비면 "(없음)"."""
    from nsm.engine.feedback import NO_HOOK, hook_of  # 늦은 import: feedback이 이 모듈을 쓴다

    try:
        data = json.loads(generated) if isinstance(generated, str) else generated
        text = data.get(HOOK_FIELD.get(platform, ""), "") if isinstance(data, dict) else ""
    except ValueError:
        return NO_HOOK
    hook = hook_of(text if isinstance(text, str) else "")
    if not hook:
        return NO_HOOK
    n = len(hook)
    return HOOK_BUCKETS[0] if n <= 20 else HOOK_BUCKETS[1] if n <= 40 else HOOK_BUCKETS[2]


def performance_breakdown(db: Database, start: datetime, end: datetime) -> dict[str, list[dict]]:
    """기간 [start, end) 게시물의 최신 지표를 플랫폼별로 주제·형식·훅 길이로 묶는다(C73).

    행: platform, key, posts, avg_views, avg_interactions, engagement(합계 반응/합계 조회, 조회 0이면 None).
    조회가 NULL인 글(플랫폼이 안 알려 줬거나 아직 안 읽음)은 뺀다. 게시 수 많은 순, 훅은 구간 순.
    """
    posts = [p for p in posts_between(db, start, end) if p["views"] is not None]
    keyers = {
        "by_topic": lambda p: p["persona_topic"] or "(주제 없음)",
        "by_template": lambda p: p["template"] or "-",
        "by_hook": lambda p: hook_bucket(p["platform"], p["generated"]),
    }
    out: dict[str, list[dict]] = {}
    for name, key_of in keyers.items():
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for p in posts:
            groups.setdefault((p["platform"], key_of(p)), []).append(p)
        rows = []
        for (platform, key), ps in groups.items():
            acts = [
                sum(int(p[k] or 0) for k in ("likes", "comments", "saves", "shares")) for p in ps
            ]
            seen = sum(int(p["views"]) for p in ps)
            rows.append(
                {
                    "platform": platform,
                    "key": key,
                    "posts": len(ps),
                    "avg_views": seen / len(ps),
                    "avg_interactions": sum(acts) / len(ps),
                    "engagement": sum(acts) / seen if seen > 0 else None,
                }
            )
        if name == "by_hook":
            order = {k: i for i, k in enumerate(HOOK_BUCKETS)}
            rows.sort(key=lambda r: (r["platform"], order.get(r["key"], len(order))))
        else:
            rows.sort(key=lambda r: (r["platform"], -r["posts"], r["key"]))
        out[name] = rows
    return out


def follower_change(db: Database, start: datetime, end: datetime) -> dict[str, tuple[int, int]]:
    """플랫폼별 (기간 첫 팔로워 수, 마지막 팔로워 수). 읽지 못한(NULL) 기록은 뺀다."""
    rows = db.execute(
        "SELECT platform, arg_min(followers, captured_at), arg_max(followers, captured_at) "
        "FROM metrics_account WHERE followers IS NOT NULL AND captured_at >= ? AND captured_at < ? "
        "GROUP BY platform",
        [to_db(start), to_db(end)],
    )
    return {r[0]: (int(r[1]), int(r[2])) for r in rows}


def cost_by_kind(db: Database, start: datetime, end: datetime) -> dict[str, float]:
    rows = db.execute(
        "SELECT kind, round(sum(usd), 2) FROM costs WHERE occurred_at >= ? AND occurred_at < ? GROUP BY 1",
        [to_db(start), to_db(end)],
    )
    return {r[0]: float(r[1]) for r in rows}


def unused_counts_by_topic(
    db: Database, threshold: float, min_source_chars: int = 0
) -> dict[str, int]:
    """원고 재료가 될 수 있는 자료 수(주제별, 상한 없이 전부). material.pick_material과 같은 조건(C31)."""
    rows = db.execute(
        f"SELECT topic, count(*) FROM source_items WHERE {USABLE_SOURCE} "
        "AND topic IS NOT NULL GROUP BY topic",
        [threshold, min_source_chars],
    )
    return {r[0]: int(r[1]) for r in rows}
