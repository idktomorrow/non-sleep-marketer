"""generate 잡: 모은 자료로 콘텐츠를 만들고, 정책으로 자동 게시/검토를 판정한다.

하루 목표(플랫폼 쿼터 중 최댓값)만큼만 만든다. n번째 콘텐츠는 쿼터가 남은 플랫폼에만 배정한다.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from nsm.domain.clock import new_id
from nsm.domain.models import Content, ContentBrief, GeneratedContent, SourceItem
from nsm.domain.policy import (
    TEMPLATES,
    assign_platforms,
    choose_template,
    daily_content_target,
    decide_publish,
    find_banned,
    local,
    local_day_bounds,
    should_act,
    under_cost_cap,
)
from nsm.domain.quality import FUTURE_AS_PAST, fact_count, normalize_bullets, rule_violations
from nsm.engine.context import JobContext, JobResult
from nsm.engine.feedback import FeedbackStatus, feedback_status
from nsm.engine.key_watch import note_key_error
from nsm.engine.material import pick_material
from nsm.ports import AdapterError

log = logging.getLogger(__name__)

SOURCES_PER_CONTENT = 3
AUTO_PUBLISH_KEY = "auto_publish_enabled"
GENERATION_FAILED = "generation_failed"  # source_items.used_in_content_id 표시값
_RETRY_LATER = "__retry_later__"


def network_error_text(e: Exception) -> str:
    """API·네트워크 장애를 사람이 알아들을 말로. 자료는 그대로 두고 다음에 다시 만든다."""
    name = type(e).__name__
    if "Timeout" in name or "Connection" in name:
        return "Claude API 연결이 끊겼습니다(인터넷 연결이 잠깐 불안정했을 수 있음). 자료는 그대로이니 잠시 뒤 다시 시도하세요"
    if "RateLimit" in name or "Overloaded" in name or getattr(e, "status_code", None) in (429, 529):
        return "Claude API가 바쁩니다(요청 한도·과부하). 잠시 뒤 다시 시도하세요"
    if getattr(e, "status_code", None) in (401, 403):
        return "Claude API 키가 맞지 않거나 권한이 없습니다(`nsm init`으로 키 확인)"
    return f"{name}: {e}"


_SKIP_MATERIAL = "__skip_material__"


def _strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _strings(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in _strings(v)]
    return []


def all_texts(gen: GeneratedContent) -> list[str]:
    deck = gen.deck.model_dump(exclude={"brand", "persona", "labels"})
    return [
        gen.instagram_caption,
        gen.threads_text,
        gen.blog_title,
        gen.blog_markdown,
        *_strings(deck),
    ]


def _pick_material(
    ctx: JobContext, feedback: FeedbackStatus | None = None
) -> tuple[str, list[tuple[SourceItem, float]]] | None:
    """쓸 자료 묶음(C31: 빈약한 자료·이미 올린 소식·소재 쏠림을 거른다, nsm/engine/material.py)."""
    return pick_material(ctx, SOURCES_PER_CONTENT, feedback)


def _feedback(ctx: JobContext) -> FeedbackStatus | None:
    """실행마다 성과 피드백 상태를 한 번 계산해 로그에 남긴다(C73). 계산이 실패하면 꺼진 것으로 본다."""
    try:
        status = feedback_status(ctx)
    except Exception as e:  # noqa: BLE001  성과 집계가 원고 생성을 막지 않게
        log.warning("성과 피드백: 꺼짐(계산 실패: %s)", e)
        return None
    log.info("성과 피드백: %s", status.reason)
    return status


def _add_background(ctx: JobContext, gen: GeneratedContent, result: JobResult) -> GeneratedContent:
    if ctx.image_generator is None:
        return gen
    # 이미지도 돈이 든다: 텍스트 생성 후 상한을 넘었으면 배경 없이 간다
    start, end = local_day_bounds(ctx.clock.now(), ctx.tz)
    if not under_cost_cap(
        ctx.repo.cost_between(start, end), ctx.config.settings.daily_cost_cap_usd
    ):
        result.errors.append("비용 상한에 도달해 배경 이미지를 건너뜀")
        return gen
    b = ctx.config.brand
    try:
        bg = ctx.image_generator.generate_background(
            f"{gen.topic}. Color palette based on {b.primary_color} and {b.accent_color}.",
            1080,
            1350,
        )
    except Exception as e:  # noqa: BLE001  배경이 없어도 템플릿 배경으로 진행
        result.errors.append(f"배경 이미지 생성 실패: {e}")
        return gen
    if bg is None:
        return gen
    slides = list(gen.deck.slides)
    slides[0] = slides[0].model_copy(update={"background": str(bg)})
    deck = gen.deck.model_copy(
        update={
            "slides": slides,
            "labels": gen.deck.labels.model_copy(update={"ai_generated_image": True}),
        }
    )
    return gen.model_copy(update={"deck": deck})


def _check_rules(
    ctx: JobContext, brief: ContentBrief, gen: GeneratedContent, result: JobResult
) -> tuple[GeneratedContent, list[str]]:
    """프롬프트에만 있던 규칙(이모지 수, 딱딱한 표현, 미래 일정의 시제)을 검사하고, 어기면 한 번 다시 만든다."""
    persona = ctx.config.persona
    # 시제 검사 기준일(C36): 시계에서 받는다(테스트가 고정할 수 있게)
    today = local(ctx.clock.now(), ctx.tz).date()
    violations = rule_violations(gen, persona, today)
    if not violations:
        return gen, []
    log.info("페르소나 규칙 위반, 한 번 다시 생성: %s", violations)
    start, end = local_day_bounds(ctx.clock.now(), ctx.tz)
    if not under_cost_cap(
        ctx.repo.cost_between(start, end), ctx.config.settings.daily_cost_cap_usd
    ):
        return gen, violations  # 비용 상한: 다시 만들지 않고 검토로
    try:
        again = normalize_bullets(
            ctx.text_generator.generate_content(brief, persona, ctx.config.brand)  # type: ignore[union-attr]
        )
    except Exception as e:  # noqa: BLE001  다시 만들기가 실패하면 처음 것을 검토로 보낸다
        result.errors.append(f"규칙 위반 재생성 실패: {e}")
        note_key_error(ctx, e, title="Claude API 키 오류")
        return gen, violations
    result.counts["regenerated"] = result.counts.get("regenerated", 0) + 1
    v2 = rule_violations(again, persona, today)
    return (again, v2) if len(v2) <= len(violations) else (gen, violations)


# 폐기한 원고를 대신할 원고를 하루에 몇 건까지 더 만들지(C62, ADR 0082). 폐기만큼 목표를 올리되 이 수까지.
# 상한이 없으면 폐기를 반복할 때마다 비용이 든다(비용 상한이 마지막 울타리지만 그 전에 멈춘다)
REGEN_PER_DAY = 2


def run_generate(ctx: JobContext, manual: bool = False) -> JobResult:
    """자동 실행은 하루 목표(플랫폼 쿼터 중 최대)까지 만든다. 사람이 "지금 실행"으로 부르면(manual)
    목표와 상관없이 1건을 더 만든다(비용 상한·쓸 자료는 그대로 지킨다, ADR 0030)."""
    result = JobResult("generate")
    now = ctx.clock.now()
    ok, why = should_act(now, ctx.config.persona, ctx.tz)
    if not ok:
        result.skipped = why
        return result
    s = ctx.config.settings
    if ctx.text_generator is None:
        result.skipped = "Claude API 키가 없어 생성할 수 없음 (`nsm init`)"
        return result

    start, end = local_day_bounds(now, ctx.tz)
    target = daily_content_target(s.enabled_platforms, s.quotas)
    if manual:
        target = ctx.repo.count_contents_between(start, end) + 1
    else:
        # 오늘 폐기한 원고만큼 목표를 올린다(하루 REGEN_PER_DAY까지, C62). made_today는 상태 무관 누계라
        # 폐기분도 세므로, 올리지 않으면 아침 원고를 폐기한 날은 대체 원고가 안 나왔다
        discarded = ctx.repo.count_contents_between(start, end, status="discarded")
        allowance = min(discarded, REGEN_PER_DAY)
        target += allowance
        result.counts["regen_allowance"] = allowance
    created: list[str] = []
    # 그날 목표와 멈춘 이유(C46): 목표에 못 미쳐 끝나도 실행 기록에서 이유를 알 수 있게
    result.counts["target"] = target
    feedback = _feedback(ctx)
    while True:
        made_today = ctx.repo.count_contents_between(start, end)
        if made_today >= target:
            result.skipped = "" if created else "오늘 생성 목표 달성"
            result.counts["stopped"] = "target_met"
            break
        spent = ctx.repo.cost_between(start, end)
        if not under_cost_cap(spent, s.daily_cost_cap_usd):
            msg = f"오늘 비용 ${spent:.2f}가 상한 ${s.daily_cost_cap_usd:.2f}에 도달해 생성을 멈춥니다"
            ctx.notifier.notify("비용 상한 도달", msg, "warn")
            result.skipped = "" if created else "비용 상한"
            result.counts["cost_cap_hit"] = True
            result.counts["stopped"] = "cost_cap"
            break
        material = _pick_material(ctx, feedback)
        if material is None:
            result.skipped = "" if created else "쓸 자료 없음(관련 자료 수집 필요)"
            result.counts["stopped"] = "no_material"
            break
        cid = _make_one(ctx, material, made_today, now, result, manual=manual)
        if cid == _RETRY_LATER:
            result.counts["stopped"] = "retry_later"
            break  # 네트워크·API 장애: 자료는 그대로 두고 다음 실행에 다시
        if cid == _SKIP_MATERIAL:
            # 이 자료 묶음은 버리고 다음 자료로. 그러다 자료가 떨어지면 생성 실패로 버린 것도 같이 말한다(C46 리뷰)
            result.counts["material_skipped"] = result.counts.get("material_skipped", 0) + 1
            continue
        created.append(cid)

    result.counts["created"] = len(created)
    # 하루 누계(C46 리뷰): 같은 날 앞선 실행이 만든 것까지. 목표와 견줄 값은 이번 실행 수가 아니라 이것
    result.counts["made_today"] = made_today
    pending = [
        c for c in created if (x := ctx.repo.get_content(c)) and x.status == "pending_review"
    ]
    result.counts["pending_review"] = len(pending)
    result.counts["approved"] = len(created) - len(pending)
    if pending:
        ctx.notifier.notify(
            "검토 대기 콘텐츠", f"새 콘텐츠 {len(pending)}건이 검토를 기다립니다", "info"
        )
    result.ok = not (result.errors and not created)
    return result


def _make_one(
    ctx: JobContext,
    material: tuple[str, list[tuple[SourceItem, float]]],
    index_today: int,
    now: datetime,
    result: JobResult,
    manual: bool = False,
) -> str:
    s = ctx.config.settings
    persona, brand = ctx.config.persona, ctx.config.brand
    persona_topic, chosen = material
    items = [i for i, _ in chosen]
    template = choose_template(ctx.repo.recent_templates(len(TEMPLATES)))
    if template == "compare" and len(items) < 2:
        template = "info"  # 비교할 대상이 둘 없으면 억지 비교를 만들지 않는다(C31)
    brief = ContentBrief(
        topic=f"{persona_topic}: {items[0].title}",
        template=template,
        sources=items,
        is_ad=persona.ad_label,
    )
    try:
        gen = ctx.text_generator.generate_content(brief, persona, brand)  # type: ignore[union-attr]
    except AdapterError as e:
        # 거절·잘림·형식 오류: 이 자료 묶음이 문제일 가능성이 높다. 표시해 두고 다음 자료로.
        log.warning("콘텐츠 생성 실패(자료 건너뜀): %s", e)
        result.errors.append(f"생성 실패: {e}")
        ctx.repo.mark_items_used([i.id for i in items], GENERATION_FAILED)
        return _SKIP_MATERIAL
    except Exception as e:  # noqa: BLE001  네트워크·API 장애
        log.warning("콘텐츠 생성 실패(다음에 재시도): %s", e)
        result.errors.append(f"생성 실패: {network_error_text(e)}")
        note_key_error(
            ctx, e, title="Claude API 키 오류"
        )  # 키 거절: 조용히 실패하지 않게 바로(C53)
        return _RETRY_LATER
    gen, violations = _check_rules(ctx, brief, normalize_bullets(gen), result)
    gen = _add_background(ctx, gen, result)

    claim_ids = [c.source_item_id for c in gen.claims]
    brief_ids = {i.id for i in items}
    # 출처는 "DB 어딘가에 있음"이 아니라 "이번에 준 자료 중 하나"여야 한다
    verified = ctx.repo.existing_source_ids([i for i in claim_ids if i in brief_ids])
    rel_by_id = {i.id: r for i, r in chosen}
    cited_rel = [rel_by_id[i] for i in claim_ids if i in rel_by_id]
    relevance = min(cited_rel) if cited_rel else 0.0
    decision = decide_publish(
        claim_source_ids=claim_ids,
        existing_source_ids=verified,
        relevance=relevance,
        threshold=s.relevance_threshold,
        banned_hits=find_banned(all_texts(gen), persona),
        auto_publish_enabled=bool(ctx.repo.get_setting(AUTO_PUBLISH_KEY, False)),
        human_approved=ctx.repo.count_human_approved(),
        protect_count=s.protect_count,
    )
    reason = decision.reason_text
    approved = decision.status == "approved"
    if violations:
        # 다시 만들어도 규칙을 어기면 자동 게시하지 않고 사람에게 넘긴다
        approved = False
        # 시제 위반은 자기 이름으로 따로 적는다("미래 일정을 지난 일로 씀: <문장>", C36)
        tense = [v for v in violations if v.startswith(FUTURE_AS_PAST)]
        rest = [v for v in violations if v not in tense]
        parts = [*tense, f"페르소나 규칙 위반: {', '.join(rest)}" if rest else "", reason]
        reason = "; ".join(filter(None, parts))
    facts = fact_count(gen)
    if facts < s.min_facts:
        # 구체 사실이 없는 원고("검색해 보세요"류)는 자동 게시하지 않는다(C31)
        approved = False
        reason = "; ".join(
            filter(None, [f"구체 사실 부족({facts}개, 최소 {s.min_facts}개)", reason])
        )
        result.counts["thin"] = result.counts.get("thin", 0) + 1
    content = Content(
        id=new_id(),
        status="draft" if approved else "pending_review",
        generated=gen,
        relevance_confidence=relevance,
        is_ad=brief.is_ad,
        created_at=now,
        review_reason=reason,
    )
    ctx.repo.save_generated(
        content,
        persona_topic=persona_topic,
        approved_by_policy=approved,
        item_ids=[i.id for i in items],
        # 하루 쿼터를 넘겨 사람이 더 만든 원고는 모든 플랫폼에 배정한다(쿼터가 남는 날 차례로 올라감)
        platforms=assign_platforms(index_today, s.enabled_platforms, s.quotas)
        or (list(s.enabled_platforms) if manual else []),
    )
    result.counts.setdefault("templates", []).append(template)
    return content.id
