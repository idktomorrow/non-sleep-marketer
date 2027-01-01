"""사용자 설정 파일(config.yaml) 스키마. 설정 마법사(`nsm init`)가 이 형식으로 저장한다.

API 키는 여기 두지 않는다. keyring(Windows 자격 증명 관리자)에 둔다(nsm/config/secrets.py).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, get_args
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from nsm.domain.models import ActiveWindow, Brand, Persona, Platform

# 디스코드로 보낼 알림 수준(C65). 화면 문구는 app/settings_form.WEBHOOK_LEVELS
WebhookLevel = Literal["off", "error", "warn", "info"]
WEBHOOK_LEVEL_VALUES: tuple[str, ...] = get_args(WebhookLevel)
OLD_WEBHOOK_KEYS = ("webhook_notifications", "webhook_info")  # C63·C64의 체크 둘


def _old_switch(v: object) -> bool:
    """옛 체크 값. 예전처럼 pydantic 규칙으로 읽는다(따옴표 친 "false"·"no"는 거짓, C65 리뷰).
    그 규칙으로도 못 읽는 값만 bool()로 본다."""
    try:
        return TypeAdapter(bool).validate_python(v)
    except ValidationError:
        return bool(v)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# 활동 시간 창 하나의 최소 길이(분). 수집·원고 만들기가 창 시작 +20분·+50분에 돌아서(engine.catch_up.at_offset)
# 이보다 짧으면 매일 창 밖으로 판정돼 건너뛴다(C61, 외부 검토 1-6). 오프셋은 고치지 않고 입력만 막는다
MIN_WINDOW_MINUTES = 60
WINDOW_TOO_SHORT = (
    "활동 시간 창은 60분 이상이어야 합니다(수집·생성이 창 안에서 돌아야 해서): {window}"
)


def window_minutes(w: ActiveWindow) -> int:
    """창 길이(분). end가 start보다 이르면 자정을 넘는 창(22:00-02:00 = 240분). 같으면 0."""
    a = w.start.hour * 60 + w.start.minute
    b = w.end.hour * 60 + w.end.minute
    return (b - a) % (24 * 60)


def check_windows(
    windows: list[ActiveWindow], min_minutes: int = MIN_WINDOW_MINUTES
) -> list[ActiveWindow]:
    """시작 시각 순으로 정렬하고, 길이 0이거나 min_minutes보다 짧은 창은 ValueError(C61).

    정렬하는 까닭: 첫 창(windows[0])의 시작이 수집·원고 시각이 된다. "18:00-22:00, 09:00-12:00"처럼
    적으면 원고가 18:50에 잡혔다. 설정 화면·마법사·config.yaml 읽기·프리셋이 모두 이 함수를 지난다.
    """
    out = sorted(windows, key=lambda w: (w.start, w.end))
    if min_minutes <= 0:  # 관대하게 읽기(LENIENT): 정렬만
        return out
    for w in out:
        n = window_minutes(w)
        label = f"{w.start:%H:%M}-{w.end:%H:%M}"
        if n == 0:
            raise ValueError(f"시작과 끝이 같은 창은 쓸 수 없습니다: {label}")
        if n < min_minutes:
            raise ValueError(WINDOW_TOO_SHORT.format(window=label))
    return out


# 검사 문맥 {"lenient": True}: 마법사가 예전 설정을 기본값으로 쓰려고 읽을 때(C61 리뷰). 0.4.49까지 받던
# 짧은 창·틀린 시간대 때문에 설정 전체를 버리지 않게, 창은 정렬만 하고 시간대는 기본값으로 둔다.
# 마법사가 활동 시간을 다시 물어(parse_windows) 규칙에 맞는 값으로 저장한다
LENIENT = {"lenient": True}
# 검사 문맥 {"lenient_windows": True}: 켤 때 읽기(C62, load_config_tolerant). 60분 하한(과 길이 0 거절)만
# 풀고 시간대 오타는 그대로 거절한다. C61 전에 저장한 30분 창은 원고가 안 나오는 창일 뿐 위험하지 않아서
# 켜기를 막지 않고 경고한다. 저장할 때(설정 화면·마법사)는 여전히 엄격하다
LENIENT_WINDOWS = {"lenient_windows": True}
DEFAULT_TIMEZONE = "Asia/Seoul"


def _lenient(info: ValidationInfo) -> bool:
    """마법사 문맥: 창도 시간대도 관대하게."""
    return bool(info.context and info.context.get("lenient"))


def _lenient_windows(info: ValidationInfo) -> bool:
    """창 길이만 관대하게(마법사 문맥이거나 켤 때 읽기 문맥)."""
    return _lenient(info) or bool(info.context and info.context.get("lenient_windows"))


def check_timezone(name: str) -> str:
    """ZoneInfo로 열리는 이름만. 오타면 켤 때 스케줄러가 트레이스로 죽었다(C61, 외부 검토 1-18)."""
    try:
        ZoneInfo(name)
    except Exception as e:  # noqa: BLE001  ZoneInfoNotFoundError·ValueError(빈 값, 경로 문자)
        raise ValueError("시간대 이름이 잘못됐습니다(예: Asia/Seoul)") from e
    return name


# 카드 디자인 스타일(S8, ADR 0036). clean은 기존 스타일. 세 스타일 모두 배경을 코드(CSS·SVG)로 그린다.
CardStyle = Literal["clean", "photo", "illust"]
CatchUpJob = Literal["collect", "generate", "maintenance", "metrics", "index", "weekly_report"]
CATCH_UP_CHOICES: tuple[str, ...] = get_args(
    CatchUpJob
)  # 따라잡기 실행 순서와 같다(engine.catch_up)
CARD_STYLES: tuple[str, ...] = get_args(CardStyle)


# 일러스트형 카드 캐릭터(C17·C20, ADR 0046): 없음(기본), 직접 올린 그림, 코드로 그린 캐릭터
CharacterChoice = Literal["none", "custom", "drawn"]


class BrandSettings(Brand):
    """설정 파일의 brand. 도메인 Brand(동결)에 카드 모양 설정만 더한다. 덱 JSON 계약은 그대로다."""

    card_style: CardStyle = "clean"
    character: CharacterChoice = "none"
    character_cover: str | None = None  # custom일 때 표지 그림(<NSM_HOME>/brand/에 저장한 투명 PNG)
    character_outro: str | None = None  # custom일 때 마지막 장 그림. 비우면 표지 그림
    # 캐릭터가 있는 장에 "AI 생성 이미지" 표기(ADR 0046). AI로 만든 그림이라도 실제 사람·사진처럼 보이지 않는
    # 만화 캐릭터면 표기하지 않는다(C19, 선웅제 결정). 실제처럼 보이는 그림을 올리면 켠다
    character_ai_made: bool = False

    @field_validator("character", mode="before")
    @classmethod
    def _old_bundled(cls, v: object) -> object:
        # C17의 기본 캐릭터(앵무새·햄스터)는 C20에서 뺐다. 예전 설정 파일은 "없음"으로 읽는다
        return "none" if v in ("parrot", "hamster") else v


# 대시보드·마법사가 다시 저장할 때 지켜야 하는 카드 모양 설정
CARD_LOOK_FIELDS = (
    "card_style",
    "character",
    "character_cover",
    "character_outro",
    "character_ai_made",
)


class CollectSettings(_Model):
    naver: bool = True
    google_trends: bool = True
    google_news: bool = True  # 구글 뉴스 RSS 검색(주제별 최신 기사, C30 ADR 0050). 끄면 롤백과 같다
    community: bool = False
    community_urls: list[str] = Field(default_factory=list)  # {query} 자리표시자 포함 검색 URL
    upload_dir: str | None = None  # 기본: <NSM_HOME>/uploads
    # 네이버 검색 기간: 최신순으로 최근 1d/1w/1m만, all은 기간 없이 정확도순(ADR 0032)
    recent_period: Literal["1d", "1w", "1m", "all"] = "1w"
    per_source_limit: int = 30  # 소스마다 한 번에 모을 최대 건수(주제×탭으로 나눔)
    # 제목·본문에 이 낱말이 든 글은 모으지 않고, 이미 모은 것도 원고에 쓰지 않는다(C15, ADR 0044)
    exclude_words: list[str] = Field(default_factory=list)
    min_delay_seconds: float = 3.0
    max_delay_seconds: float = 9.0

    @field_validator("community_urls")
    @classmethod
    def _has_query(cls, v: list[str]) -> list[str]:
        bad = [u for u in v if "{query}" not in u]
        if bad:
            raise ValueError(f"커뮤니티 검색 URL에는 {{query}} 자리표시자가 필요합니다: {bad}")
        return v


class ModelSettings(_Model):
    generation: str = "claude-sonnet-5-5"
    classifier: str = "claude-haiku-5-5"
    # 문서 질문 답변(R3, ADR 0058). 찾은 조각만 근거로 짧게 답하므로 생성 모델보다 싼 haiku
    qa: str = "claude-haiku-5-5"
    gemini: str = "gemini-3.5-flash-lite"  # 무료 구간에서 되는 것을 확인한 모델(ADR 0048)
    image: str = "gpt-image-2.5-flare"


class RagSettings(_Model):
    """문서 색인(R1, ADR 0056). 값은 2026-10-30 Gemini 공식 문서 기준."""

    # 조각 크기·겹침(글자). 300·500·800 비교 뒤 500/80(devlog R1)
    chunk_chars: int = Field(default=500, ge=100, le=4000)
    chunk_overlap: int = Field(default=80, ge=0, le=1000)
    # docs 기준 경로. "폴더/"는 그 아래 전부, 나머지는 파일 패턴
    include: list[str] = Field(
        default_factory=lambda: [
            "adr/",
            "devlog/",
            "incidents/",
            "user-guide.md",
            "architecture.md",
            "contracts.md",
            "glossary.md",
        ]
    )
    exclude: list[str] = Field(
        default_factory=lambda: [
            "presentation/",
            "learning/",
            "samples/",
            "adr/0000-template.md",
            "incidents/0000-template.md",
        ]
    )
    # Gemini 임베딩: 최신 모델 gemini-embedding-2(기본 3072차원, 권장 768·1536·3072, 768은 자동 정규화)
    embedding_model: str = "gemini-embedding-2"
    embedding_dim: int = Field(default=768, ge=128, le=3072)
    # 한 번에 묶는 조각 수. 공식 문서에 상한이 없고 예전 API는 100이 상한이라 100
    embed_batch_size: int = Field(default=100, ge=1, le=100)
    # 분당 보낼 수 있는 건수. 무료 구간은 "모델별 분당 100건"이고 묶음 안의 조각 하나하나를 1건으로 센다
    # (2026-10-30 429 응답의 quotaId EmbedContentRequestsPerMinutePerUserPerProjectPerModel-FreeTier, 값 100으로 확인).
    # 직전 1분에 보낸 건수 + 이번 건수가 이 값을 넘을 때만 기다린다(R3b). 유료면 늘려도 된다
    embed_per_minute: int = Field(default=100, ge=1, le=100000)
    # 예전 설정(묶음마다 무조건 61초 대기). R3b부터 쓰지 않는다. 이미 저장된 config.yaml이 깨지지 않게 받기만 하고 무시한다
    embed_interval_seconds: float = Field(default=61.0, ge=0, le=600)
    # 한 번 실행에 임베딩할 최대 조각 수. 무료 구간 하루 한도가 1,000조각이고 막힌 시도도 세어져서, 넘기기 전에 스스로 멈춘다.
    # 남은 조각은 다음 날 실행이 이어서 한다. 유료면 늘려도 된다
    embed_max_per_run: int = Field(default=900, ge=1, le=100000)
    # 하루에 보낼 수 있는 총 건수(색인 + 질문, 태평양 날짜 기준 장부). 무료 구간 1,000. 실행당 900이면 질문 몫 100이 남는다
    embed_daily_limit: int = Field(default=1000, ge=1, le=1000000)
    # 입력 100만 토큰당 달러. 무료 구간은 0원, 유료(Standard)는 0.20(2026-10-30 가격표)
    embedding_usd_per_mtok: float = Field(default=0.0, ge=0, le=10)

    # 색인 잡(R2): 하루 한 번, 이 시각(HH:MM, 현지). 무료 구간 하루 한도는 태평양 시간 자정(한국 오후 4~5시)에 풀린다
    index_time: str = "20:00"
    # 검색(R2): 상위 몇 개, 이 점수(코사인 유사도) 아래는 "근거 없음". 값은 실제 질문 20개로 고름(ADR 0057)
    search_k: int = Field(default=5, ge=1, le=20)
    min_score: float = Field(default=0.65, ge=0.0, le=1.0)
    # 같은 원고·같은 수집 기사·같은 문서 파일이 상위 k에 차지할 최대 자리(R4d, ADR 0067). 값은 측정으로 고름
    per_doc: int = Field(default=1, ge=1, le=5)
    # 문서 질문(R3): 질문 길이(길면 임베딩이 흐려져 검색이 나빠짐)와 하루 질문 수 상한
    qa_max_chars: int = Field(default=200, ge=20, le=1000)
    qa_daily_limit: int = Field(default=50, ge=1, le=1000)
    # 색인할 출처와 순서(R4, ADR 0065). 하루 임베딩 상한은 앞 출처부터 쓰고 남은 만큼 다음 출처로 간다
    sources: list[Literal["docs", "collected", "posts"]] = Field(
        default_factory=lambda: ["docs", "collected", "posts"]
    )
    # 수집 자료: 관련성 이 값 이상(settings.relevance_threshold 기본값과 같음), 최근 이 일수 안에 모은 것만
    collected_min_relevance: float = Field(default=0.8, ge=0.0, le=1.0)
    collected_days: int = Field(default=180, ge=1, le=3650)

    @field_validator("index_time")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        try:
            h, m = (int(x) for x in v.split(":"))
        except ValueError:
            raise ValueError("rag.index_time은 HH:MM 형식이어야 합니다") from None
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError("rag.index_time은 00:00~23:59여야 합니다")
        return f"{h:02d}:{m:02d}"

    @model_validator(mode="after")
    def _overlap_below_size(self) -> RagSettings:
        if self.chunk_overlap >= self.chunk_chars:
            raise ValueError("rag.chunk_overlap은 rag.chunk_chars보다 작아야 합니다")
        return self


class Settings(_Model):
    dry_run: bool = True
    timezone: str = "Asia/Seoul"
    # 네이버 블로그는 MVP 게시 대상에서 뺐다(ADR 0016). "naver_blog" 값은 동결 계약이라 남아 있다.
    enabled_platforms: list[Platform] = Field(default_factory=lambda: ["instagram", "threads"])
    quotas: dict[Platform, int] = Field(default_factory=lambda: {"instagram": 1, "threads": 2})
    daily_cost_cap_usd: float = 3.0
    # 화면에 달러 비용 옆에 원화를 함께 보일 때 쓰는 환율(원/달러, R3c). 표시용이라 대략이면 된다
    krw_per_usd: float = Field(default=1400.0, gt=0, le=100000)
    protect_count: int = 20
    retry_delays_minutes: list[int] = Field(default_factory=lambda: [15, 60, 240])
    min_hours_between_posts: float = 3.0  # 같은 플랫폼 게시 사이 최소 간격
    # 게시만 이 시간에(ADR 0027). 비우면 페르소나 활동 시간과 같다. 수집·생성·답글은 활동 시간을 따른다.
    posting_hours: list[ActiveWindow] | None = None
    relevance_threshold: float = 0.8
    reply_daily_limit_per_author: int = 3
    topic_cooldown_days: int = 14
    # 원고 품질 하한(C31, ADR 0051)
    min_source_chars: int = Field(
        default=800, ge=0
    )  # 본문이 이보다 짧은 자료(요약문만)는 원고 재료로 안 씀
    min_facts: int = Field(
        default=2, ge=0
    )  # 원고의 구체 사실(날짜·수량·가격·장소) 수가 이보다 적으면 검토로
    topic_weekly_limit: int = Field(
        default=2, ge=0
    )  # 주제(소재 묶음)마다 최근 7일 원고 수 상한. 0이면 없음
    # 성과 → 자료 고르기 피드백(C73, ADR 0085). 반응이 문턱을 넘을 때만 켜져, 참여율이 평균 아래인 주제를
    # 같은 조건의 다른 주제 뒤로 미룬다. 주간 상한·오늘 쓴 주제 규칙이 늘 먼저다. 끄면 예전 순서와 같다
    feedback_enabled: bool = True
    feedback_days: int = Field(default=28, ge=7, le=90)  # 성과를 볼 최근 일수
    # 기간 안 모든 게시물의 좋아요+댓글+저장+공유 합계가 이보다 적으면 꺼진다(우연 학습 방지)
    feedback_min_interactions: int = Field(default=50, ge=0)
    # 주제별 참여율을 믿을 최소 게시 수. 이보다 적은 주제는 비교에서 빼고 새 주제처럼 기회를 준다
    feedback_min_posts_per_topic: int = Field(default=5, ge=1)
    max_bodies_per_run: int = Field(default=24, ge=1, le=100)  # 수집 한 번에 원문을 읽는 자료 수
    # 댓글을 볼 최근 일수(스레드 등). 14일 전 글까지 5분마다 열면 하루 수천 번 페이지를 연다(C37, ADR 0062)
    comment_lookback_days: int = Field(default=7, ge=1, le=30)
    # 댓글 확인 간격(분). 너무 짧으면 플랫폼이 자동화로 의심할 수 있어 3분 아래로는 두지 않는다(ADR 0029).
    reply_interval_minutes: int = Field(default=5, ge=3, le=60)
    # 예정 시각에 꺼져 있었거나 절전이면 켤 때·30분마다 따라잡는 잡(C40·C41, ADR 0066). 빈 목록이면 따라잡지 않는다.
    # 원고 만들기는 오늘 목표를 채웠으면 잡이 스스로 건너뛰어 늦게 돌려도 하루 비용이 같다(C41에서 대상에 넣음)
    catch_up_jobs: list[CatchUpJob] = Field(default_factory=lambda: list(CATCH_UP_CHOICES))
    # 설정 화면에 보여 준 따라잡기 칸(C41). 이 값이 없는 예전 설정 파일(0.4.26)은 그때 없던 칸(수집·생성)을
    # 켠 채로 더한다. 사용자가 끈 적 없는 새 칸이라서다. 따라잡기를 모두 꺼 둔 파일은 그대로 둔다
    catch_up_offered: list[CatchUpJob] = Field(default_factory=lambda: list(CATCH_UP_CHOICES))

    @model_validator(mode="before")
    @classmethod
    def _old_webhook_switches(cls, data: Any) -> Any:
        """C63·C64의 체크 둘(webhook_notifications·webhook_info) → webhook_level(C65).
        extra=forbid라 옛 키를 남기면 읽기가 실패하므로 꼭 지운다. 호출자 dict는 바꾸지 않는다.
        파일의 옛 키는 다음 대시보드 저장(merge_save가 통째로 다시 씀) 때 새 키로 바뀐다."""
        if not isinstance(data, dict) or not any(k in data for k in OLD_WEBHOOK_KEYS):
            return data
        d = dict(data)
        on = _old_switch(d.pop("webhook_notifications", False))
        info = _old_switch(d.pop("webhook_info", False))
        if "webhook_level" not in d:
            d["webhook_level"] = ("info" if info else "warn") if on else "off"
        return d

    @model_validator(mode="before")
    @classmethod
    def _offer_new_catch_up_jobs(cls, data: Any) -> Any:
        if not isinstance(data, dict) or "catch_up_offered" in data or "catch_up_jobs" not in data:
            return data
        jobs = list(data.get("catch_up_jobs") or [])
        if jobs:
            jobs = [*(j for j in ("collect", "generate") if j not in jobs), *jobs]
        return {**data, "catch_up_jobs": jobs, "catch_up_offered": list(CATCH_UP_CHOICES)}

    # 인스타그램은 댓글을 보려면 글 페이지를 하나씩 열어야 해서 요청 제한(HTTP 429)에 걸리기 쉽다.
    # 위 간격과 따로, 이 간격(분)보다 자주 보지 않고 최근 며칠 글만 본다(ADR 0038).
    instagram_comment_interval_minutes: int = Field(default=30, ge=10, le=180)
    instagram_comment_lookback_days: int = Field(default=3, ge=1, le=14)
    # 스레드도 글 페이지를 하나씩 연다. 잡 간격(reply_interval_minutes)과 따로 이보다 자주 보지 않는다(C37)
    threads_comment_interval_minutes: int = Field(default=15, ge=5, le=180)
    # 안정화(C12): 수집 관련 자료·게시가 이 일수 동안 0건이면 알림(화면 구조 변경 등으로 조용히 멈춘 경우)
    stall_alert_days: int = Field(default=2, ge=1, le=14)
    backup_keep: int = Field(default=7, ge=1, le=60)  # 하루 한 번 데이터 백업, 최근 몇 개를 남길지
    # 백업을 한 부 더 둘 폴더(C49, ADR 0074). 구글 드라이브·OneDrive 동기화 폴더 아래면 클라우드에도 남는다. 빈값이면 끔
    backup_copy_dir: str = ""
    run_log_keep_days: int = Field(default=90, ge=7, le=3650)  # 실행 기록 보관 일수
    # 자료 정리(C33): 관련 없음·원고에 안 쓰인 자료의 본문은 며칠 뒤 비우고(지문·제목은 남김), 더 지나면 판정 기록을 지운다
    source_body_keep_days: int = Field(default=7, ge=1, le=365)
    source_keep_days: int = Field(default=60, ge=7, le=3650)
    # 실패 증거 폴더(<NSM_HOME>/logs/shots) 보관 일수(E1, ADR 0054)
    evidence_keep_days: int = Field(default=14, ge=1, le=365)
    # 상태 확인(health)이 일시적 오류로 연속 몇 번 실패하면 자동 게시·답글을 멈출지(E4, ADR 0054 개정). 로그인 풀림은 바로 멈춘다
    health_pause_after_failures: int = Field(default=2, ge=1, le=10)
    desktop_notifications: bool = True  # Windows 알림. 꺼도 대시보드 안 표시와 로그는 그대로
    # 디스코드 웹훅(C63, ADR 0083 개정 1). 주소는 keyring(WEBHOOK_SECRET). 보낼 알림 수준(C65):
    # off=안 보냄, error=오류만, warn=경고와 오류(권장), info=정보까지 전부(검토 대기·"지금 실행" 완료도
    # 와서 하루 몇 번 울릴 수 있음, 디버깅용)
    webhook_level: WebhookLevel = "off"
    # auto: Gemini 키 → gemini(무료 구간), Anthropic 키 → claude, 둘 다 없으면 keyword (ADR 0048)
    classifier: Literal["auto", "gemini", "claude", "keyword"] = "auto"
    # off(기본): AI 배경을 만들지 않고 코드로 그린 배경만(유료라서 꺼 둠, ADR 0036).
    # auto: OpenAI 키가 있으면 생성, 없으면 템플릿 배경. on: 항상 생성(키 없으면 경고 후 템플릿 배경)
    image_generation: Literal["auto", "on", "off"] = "off"
    # ADR 0017: 1일차 검증에서 Aside 무인 게시 확인. 구현 전(배치 G)에는 Playwright로 대신 동작
    browser_driver: Literal["aside", "playwright"] = "aside"
    # 게시 계정 핸들(예: {"threads": "@nonsleepmarketer"}). 실계정 어댑터(배치 G)는 로그인된
    # 계정이 여기 적힌 핸들과 다르면 게시하지 않는다. 비어 있으면 실계정 게시를 하지 않는다.
    accounts: dict[Platform, str] = Field(default_factory=dict)
    browser_profile_dir: str | None = None  # 기본: <NSM_HOME>/browser-profile
    collect_profile_dir: str | None = (
        None  # 수집 전용 계정 프로필. 기본: <NSM_HOME>/collect-profile
    )
    headless_collect: bool = True
    dashboard_port: int = 8765
    preset: str = "기본"  # 지금 쓰는 프리셋(페르소나+브랜드+DB 묶음, C29 ADR 0049)
    collect: CollectSettings = Field(default_factory=CollectSettings)
    models: ModelSettings = Field(default_factory=ModelSettings)
    rag: RagSettings = Field(default_factory=RagSettings)

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, v: str, info: ValidationInfo) -> str:
        try:
            return check_timezone(v)
        except ValueError:
            if _lenient(info):
                return DEFAULT_TIMEZONE
            raise

    @field_validator("posting_hours")
    @classmethod
    def _posting_hours(
        cls, v: list[ActiveWindow] | None, info: ValidationInfo
    ) -> list[ActiveWindow] | None:
        # 게시 시간은 수집·생성 오프셋과 무관해 60분 규칙은 두지 않는다. 정렬과 길이 0 거절만
        if not v:
            return v
        return check_windows(v, min_minutes=0 if _lenient_windows(info) else 1)

    @field_validator("classifier", mode="before")
    @classmethod
    def _old_jev(cls, v: object) -> object:
        return "auto" if v == "jev" else v  # jev(MotherDuck)는 C27에서 뺐다. 예전 설정은 auto로


class AppConfig(_Model):
    version: int = 1
    risk_accepted_at: datetime | None = None
    brand: BrandSettings
    persona: Persona
    settings: Settings = Field(default_factory=Settings)

    @field_validator("persona")
    @classmethod
    def _active_hours(cls, v: Persona, info: ValidationInfo) -> Persona:
        # 동결 계약(domain.models.Persona)은 그대로 두고 설정 쪽에서 검사한다(C61)
        floor = 0 if _lenient_windows(info) else MIN_WINDOW_MINUTES
        return v.model_copy(update={"active_hours": check_windows(v.active_hours, floor)})

    @field_validator("brand", mode="before")
    @classmethod
    def _brand_from_domain(cls, v: object) -> object:
        # 마법사·테스트가 도메인 Brand를 넘겨도 받는다(card_style은 기본값)
        return v.model_dump() if isinstance(v, Brand) and not isinstance(v, BrandSettings) else v
