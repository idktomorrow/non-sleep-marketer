"""작업 결과 요약 문장 (배치 C10): 실행 기록·지금 실행 알림·로그가 같은 한국어 문장을 쓴다."""

from __future__ import annotations

import pytest

from nsm.engine.context import JobResult
from nsm.engine.summary import describe, readable

WAIT = "인스타그램 요청 제한으로 쉬는 중(02:56 이후 다시)"


@pytest.mark.parametrize(
    ("job", "counts", "text"),
    [
        (
            "reply",
            {
                "new": 0,
                "auto_replied": 0,
                "hidden": 0,
                "escalated": 0,
                "ignored": 0,
                "rate_limited": [WAIT],
            },
            f"새 댓글 없음 · {WAIT}",
        ),
        (
            "reply",
            {"new": 3, "auto_replied": 2, "hidden": 0, "escalated": 1, "ignored": 0},
            "새 댓글 3개 · 자동 답글 2개, 사람 확인으로 넘김 1개",
        ),
        ("health", {"paused": []}, "로그인 정상"),
        ("health", {"paused": ["instagram"]}, "자동 게시·답글 멈춘 곳: 인스타그램(이유 미기록)"),
        (
            "health",
            {"paused": ["instagram"], "paused_why": {"instagram": "로그인 필요"}},
            "자동 게시·답글 멈춘 곳: 인스타그램(로그인 필요)",
        ),
        (
            "health",
            {"paused": [], "health_retry": ["스레드 1/2회"]},
            "로그인 정상 · 상태 확인 실패(일시적), 다음 점검에서 다시 확인: 스레드 1/2회",
        ),
        (
            "publish",
            {"published": 0, "failed": 0, "waits": ["스레드 3시간 간격 대기(14:00 이후)"]},
            "올린 글 없음 · 이유: 스레드 3시간 간격 대기(14:00 이후)",
        ),
        ("publish", {"published": 1, "failed": 1}, "1건 올림, 1건 실패"),
        (
            "collect",
            {"new": 30, "duplicate": 12, "classified": 30, "relevant": 4, "bodies": 3},
            "새 자료 30개(이미 본 자료 12개 뺌) · 30개를 살펴 관련 자료 4개 · 원문 3개 읽음",
        ),
        (
            "generate",
            {"created": 1, "pending_review": 1, "approved": 0, "templates": ["list"]},
            "원고 1개 만듦(검토 대기 1개) · 형식: 리스트형",
        ),
        ("metrics", {"posts": 5, "accounts": 2}, "게시물 지표 5개, 계정 지표 2개 읽음"),
        (
            "metrics",
            {"posts": 9, "accounts": 2, "reread": "인스타그램 지표 다시 읽기 7/63"},
            "게시물 지표 9개, 계정 지표 2개 읽음 · 인스타그램 지표 다시 읽기 7/63",
        ),
        (
            "weekly_report",
            {"posts": 9, "file": "weekly-2026-10-12.md"},
            "지난 7일 게시물 9개 정리 · 파일 weekly-2026-10-12.md",
        ),
    ],
)
def test_each_job_reads_as_a_sentence(job: str, counts: dict, text: str) -> None:
    assert describe(job, counts=counts) == text
    assert JobResult(job, counts=counts).summary() == text
    assert "=" not in text and "[" not in text  # 내부 값 표기가 새지 않는다


def test_skipped_and_errors() -> None:
    assert JobResult("publish", skipped="게시 시간 밖").summary() == "건너뜀: 게시 시간 밖"
    s = JobResult("reply", counts={"new": 0}, errors=["instagram 댓글 조회 실패: x", "y"]).summary()
    assert s == "새 댓글 없음 · 오류 2건: instagram 댓글 조회 실패: x · y"  # C69: 오류 전부


@pytest.mark.parametrize(
    ("job", "old", "new"),
    [
        (
            "reply",
            "reply: new=0, auto_replied=0, hidden=0, escalated=0, ignored=0, rate_limited=['인스타그램 요청 제한으로 쉬는 중(02:56 이후 다시)']",
            f"새 댓글 없음 · {WAIT}",
        ),
        (
            "reply",
            "reply: new=0, auto_replied=0, hidden=0, escalated=0, ignored=0 / 오류 1건: instagram 댓글 조회 실패: instagram 로그인 필요: 로그인돼 있지 않음",
            "새 댓글 없음 · 오류 1건: 인스타그램 댓글 조회 실패: instagram 로그인 필요: 로그인돼 있지 않음",
        ),
        ("health", "health: paused=[]", "로그인 정상"),
        ("publish", "publish: 건너뜀 (게시 시간 밖)", "건너뜀: 게시 시간 밖"),
        (
            "publish",
            "publish: published=0, failed=0, waits=['인스타그램 오늘 1건 다 올림(내일 다시)', '스레드 3시간 간격 대기(14:00 이후)']",
            "올린 글 없음 · 이유: 인스타그램 오늘 1건 다 올림(내일 다시), 스레드 3시간 간격 대기(14:00 이후)",
        ),
        ("generate", "generate: 변화 없음", "새 원고 없음"),
    ],
)
def test_old_log_rows_are_shown_as_sentences(job: str, old: str, new: str) -> None:
    assert readable(job, old) == new


def test_unknown_messages_are_left_alone() -> None:
    assert readable("generate", "RuntimeError: boom") == "RuntimeError: boom"
    assert readable("reply", "새 댓글 없음") == "새 댓글 없음"  # 이미 새 형식
    assert readable("reply", None) == ""


def test_publish_failure_only() -> None:
    c = {"published": 0, "failed": 1, "waits": ["스레드 3시간 간격 대기(23:24 이후)"]}
    assert (
        describe("publish", counts=c) == "1건 실패 · 안 올린 곳: 스레드 3시간 간격 대기(23:24 이후)"
    )


def test_tricky_old_rows() -> None:
    # 따옴표 없는 글자 값(예전 f"{k}={v}")
    assert readable("weekly_report", "weekly_report: posts=9, file=weekly-2026-10-12.md") == (
        "지난 7일 게시물 9개 정리 · 파일 weekly-2026-10-12.md"
    )
    # 목록 글자 안의 ", x="
    old = "publish: published=1, failed=0, waits=['스레드 a, b=c', '인스타그램 d']"
    assert readable("publish", old) == "1건 올림 · 안 올린 곳: 스레드 a, b=c, 인스타그램 d"


def test_leftover_comments_handled_without_new_ones() -> None:
    """지난번 처리하다 멈춘 댓글을 이번에 처리: "새 댓글 없음 · 자동 답글 2개"로 헷갈리게 쓰지 않는다."""
    assert describe("reply", counts={"new": 0, "auto_replied": 2}) == (
        "새 댓글 없음, 지난번 남은 댓글 처리 · 자동 답글 2개"
    )


def test_every_job_has_a_sentence() -> None:
    from nsm.engine.runner import JOBS
    from nsm.engine.summary import _JOBS

    assert set(JOBS) <= set(_JOBS)  # 새 잡을 더하면 문장도 더한다
    assert describe("new_job", counts={"waits": ["a", "b"], "n": 1}) == "waits a, b · n 1"


_MADE = {"created": 2, "approved": 2, "pending_review": 0, "templates": ["info", "info"]}


@pytest.mark.parametrize(
    ("extra", "text"),
    [
        (
            {"target": 3, "stopped": "no_material"},
            "원고 2개 만듦(바로 승인 2개 · 상한 3, 쓸 자료가 없어 멈춤) · 형식: 정보형, 정보형",
        ),
        (
            {"target": 3, "stopped": "cost_cap", "cost_cap_hit": True},
            "원고 2개 만듦(바로 승인 2개 · 상한 3, 비용 상한) · 형식: 정보형, 정보형",
        ),
        (
            {"target": 3, "stopped": "retry_later"},
            "원고 2개 만듦(바로 승인 2개 · 상한 3, API 장애로 다음 실행에 계속) · 형식: 정보형, 정보형",
        ),
        # 목표 달성·예전 기록(target 없음)은 지금 문장 그대로
        (
            {"target": 2, "stopped": "target_met"},
            "원고 2개 만듦(바로 승인 2개) · 형식: 정보형, 정보형",
        ),
        ({}, "원고 2개 만듦(바로 승인 2개) · 형식: 정보형, 정보형"),
        (
            {"cost_cap_hit": True},
            "원고 2개 만듦(바로 승인 2개) · 형식: 정보형, 정보형 · 오늘 비용 상한에 닿아 멈춤",
        ),
    ],
)
def test_generate_shortfall_sentence(extra: dict, text: str) -> None:
    """C46: 목표에 못 미치면 승인 상태 뒤에 상한과 멈춘 이유를 붙인다."""
    assert describe("generate", counts={**_MADE, **extra}) == text


def test_generate_shortfall_with_review_and_no_status() -> None:
    c = {"created": 1, "pending_review": 1, "target": 3, "stopped": "no_material"}
    assert (
        describe("generate", counts=c)
        == "원고 1개 만듦(검토 대기 1개 · 상한 3, 쓸 자료가 없어 멈춤)"
    )
    c = {"created": 1, "target": 3, "stopped": "no_material"}  # 승인 상태 수가 없을 때
    assert describe("generate", counts=c) == "원고 1개 만듦(상한 3, 쓸 자료가 없어 멈춤)"


def test_generate_shortfall_uses_day_total_and_zero_made_outage() -> None:
    """C46 리뷰: 목표와는 하루 누계를 견주고, 하나도 못 만든 API 장애도 이유를 보인다."""
    c = {"created": 1, "approved": 1, "made_today": 2, "target": 3, "stopped": "no_material"}
    assert (
        describe("generate", counts=c)
        == "원고 1개 만듦(바로 승인 1개 · 오늘 모두 2개/상한 3, 쓸 자료가 없어 멈춤)"
    )
    met = {"created": 1, "approved": 1, "made_today": 3, "target": 3, "stopped": "no_material"}
    assert describe("generate", counts=met) == "원고 1개 만듦(바로 승인 1개)"
    outage = {"created": 0, "made_today": 0, "target": 3, "stopped": "retry_later"}
    assert (
        describe("generate", counts=outage, errors=["생성 실패: Claude API가 바쁩니다"])
        == "새 원고 없음(상한 3, API 장애로 다음 실행에 계속) · 오류 1건: 생성 실패: Claude API가 바쁩니다"
    )
    assert describe("generate", counts={"created": 0}) == "새 원고 없음"  # 예전 기록


# --- C69: 실행 기록 요약에 오류 전부 ------------------------------------------------------


def test_all_errors_are_listed_and_each_is_tidied_c69() -> None:  # (13)
    from nsm.engine.summary import readable_error_tail

    errors = [
        "instagram 게시 실패: PlatformError: instagram: 게시를 확인하지 못함(프로필에서 글을 못 찾음)"
        " (증거: instagram-20261214-144801)",
        "threads 게시 실패: PlatformError: threads: 게시 버튼 없음",
    ]
    s = JobResult("publish", counts={"published": 0}, errors=errors).summary()
    assert s.endswith(f"오류 2건: {errors[0]} · {errors[1]}")  # 둘 다 보인다(12-14 건)
    tidy = readable_error_tail(s)
    assert tidy.endswith(
        "오류 2건: 인스타그램 게시 실패: 게시를 확인하지 못함(프로필에서 글을 못 찾음)"
        " · 스레드 게시 실패: 게시 버튼 없음"
    )
    assert "PlatformError" not in tidy and "threads" not in tidy and "instagram" not in tidy
    assert readable("publish", s) == tidy


def test_errors_beyond_four_are_counted_c69() -> None:  # (14)
    from nsm.engine.summary import readable_error_tail

    errors = [f"threads 게시 실패: PlatformError: threads: 오류{i}" for i in range(1, 7)]
    s = describe("reply", counts={"new": 0}, errors=errors)
    assert s.endswith(" · ".join(errors[:4]) + " · 외 2건")
    assert "오류5" not in s and "오류6" not in s
    tidy = readable_error_tail(s)
    assert tidy.startswith("새 댓글 없음 · 오류 6건: 스레드 게시 실패: 오류1 · ")
    assert tidy.endswith("스레드 게시 실패: 오류4 · 외 2건")
