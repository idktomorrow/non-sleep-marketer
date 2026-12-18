"""실제 어댑터로 JobContext를 조립하고 잡을 실행한다 (`nsm run`).

조립(wiring)은 여기 한 곳에만 있다. 엔진·정책은 무엇이 끼워졌는지 모른다.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from nsm.adapters.notify.webhook import install_log_filter
from nsm.config import paths
from nsm.config.presets import PresetStore, workspace_db_path
from nsm.config.schema import AppConfig
from nsm.config.secrets import KeyringSecretStore, SecretStore
from nsm.config.store import load_config_tolerant
from nsm.domain.clock import SystemClock
from nsm.engine.context import JobContext
from nsm.store.db import Database
from nsm.store.repo import Repository

log = logging.getLogger(__name__)

# 끌 때 브라우저 닫기를 기다리는 시간(C47). 돌던 잡이 Aside repl 한 번(120초 상한)을 마칠 때까지는 기다린다
CLOSE_WAIT_S = 150


def close_on_worker(scheduler, drivers: ExitStack, wait_s: float = CLOSE_WAIT_S) -> None:
    """끌 때 브라우저를 작업 스레드에서 닫고 스케줄러를 멈춘다(C47).

    순서가 중요하다: `submit()`은 APScheduler `add_job`이라 스케줄러를 먼저 멈추면 닫기가 돌지 않는다.
    그래서 닫기를 먼저 넣고 기다린 뒤 멈춘다. 줄 서 있던 잡은 끄는 중이라 시작하지 않고 바로 지나가므로
    (JobScheduler._run), 기다림은 그 순간 돌던 잡 하나가 끝나는 시간이다. 그 안에 안 끝나도 실패가 아니다:
    닫기는 이미 작업 스레드 대기열에 있어 `shutdown(wait=True)`가 끝까지 기다려 마무리한다.
    """
    if not scheduler.scheduler.running:
        # 켜는 중에 실패해 스케줄러가 시작도 안 했다(C47 리뷰): 작업 스레드가 없으니 여기서 닫는다
        drivers.close()
        return
    fut = scheduler.submit(drivers.close)
    try:
        fut.result(timeout=wait_s)
    except Exception:  # noqa: BLE001
        # 3.12에서 Future 시간 초과는 내장 TimeoutError다. 닫기 자체가 낸 TimeoutError와는 끝났는지로 가른다
        if fut.done():
            log.exception("브라우저 종료 실패")  # 닫다가 난 진짜 오류는 그대로 남긴다
        else:
            log.warning("브라우저 닫기가 %d초 안에 끝나지 않아 기다리지 않고 종료", wait_s)
    late = not fut.done()
    scheduler.shutdown()  # 돌던 잡과 대기열의 닫기가 끝날 때까지 기다린다(wait=True)
    if late:
        if not fut.done():
            log.warning("브라우저 닫기가 끝나지 않은 채 종료")
        elif (err := fut.exception()) is not None:
            log.error("브라우저 종료 실패(종료 대기 뒤)", exc_info=err)
        else:
            log.info("브라우저 닫기 끝(돌던 작업이 끝난 뒤)")


class LogNotifier:
    def notify(self, title: str, body: str, level: str) -> None:
        getattr(log, "error" if level == "error" else "warning" if level == "warn" else "info")(
            "%s: %s", title, body
        )


def _web_sources(
    cfg: AppConfig, clock: SystemClock, stack: ExitStack, stopping: threading.Event | None = None
) -> list:
    """stopping(C66): 끄는 중 표시. 지연 대기가 바로 깨고 다음 검색 화면으로 넘어가지 않는다(--once는 None)."""
    from nsm.adapters.drivers import DriverUnavailableError, make_driver
    from nsm.adapters.sources.common import Pacer
    from nsm.adapters.sources.google_news import GoogleNewsSource
    from nsm.adapters.sources.web import CommunitySource, NaverSearchSource, fetch_article

    s = cfg.settings
    c = s.collect
    pacer = Pacer(c.min_delay_seconds, c.max_delay_seconds, stop_event=stopping)
    stop = stopping.is_set if stopping is not None else (lambda: False)

    def gnews(body_fetcher=None):
        src = GoogleNewsSource(
            clock, body_fetcher=body_fetcher, pacer=pacer, recent=c.recent_period
        )
        stack.callback(src.close)
        return src

    if not (c.naver or c.community):
        # 브라우저 없이도 구글 뉴스는 된다(원문은 HTTP로 읽는다)
        return [gnews()] if c.google_news else []
    profile = (
        Path(s.collect_profile_dir)
        if s.collect_profile_dir
        else paths.nsm_home() / "collect-profile"
    )
    try:
        driver = make_driver(s.browser_driver, profile, headless=s.headless_collect)
    except DriverUnavailableError as e:
        log.warning("웹 수집을 건너뜁니다: %s", e)
        return [gnews()] if c.google_news else []
    stack.callback(driver.close)
    out: list = []
    if c.google_news:
        # 원문은 네이버와 같은 브라우저 읽기로(기사 본문 추출기 공유, ADR 0022)
        out.append(gnews(lambda url: fetch_article(driver, pacer, url)))
    if c.naver:
        out.append(NaverSearchSource(driver, clock, pacer, recent=c.recent_period, stop=stop))
    if c.community:
        out += [CommunitySource(u, driver, clock, pacer, stop=stop) for u in c.community_urls]
    return out


def make_platform_adapters(cfg: AppConfig, clock: SystemClock) -> dict:
    """드라이런이면 미리보기 어댑터, 아니면 실계정 어댑터(배치 G)."""
    if cfg.settings.dry_run:
        from nsm.adapters.platforms.dryrun import DryRunAdapter

        return {
            p: DryRunAdapter(p, paths.preview_dir(), clock, tz=cfg.settings.timezone)
            for p in cfg.settings.enabled_platforms
        }
    return make_live_adapters(cfg, clock)


def make_live_adapters(cfg: AppConfig, clock: SystemClock) -> dict:
    """실계정 어댑터(배치 G). settings.accounts에 핸들이 없는 플랫폼은 만들지 않는다(게시 안 함)."""
    from nsm.adapters.platforms.instagram import InstagramAdapter
    from nsm.adapters.platforms.threads import ThreadsAdapter

    live = {"threads": ThreadsAdapter, "instagram": InstagramAdapter}
    out = {}
    for p in cfg.settings.enabled_platforms:
        cls = live.get(p)
        handle = cfg.settings.accounts.get(p)
        if cls is None:
            log.warning("%s 실계정 어댑터는 아직 없습니다. 이 플랫폼은 게시하지 않습니다.", p)
        elif not handle:
            log.warning("%s 게시 계정이 settings.accounts에 없어 실계정 게시를 하지 않습니다.", p)
        else:
            out[p] = cls(handle, clock, media_dir=paths.media_dir())
    return out


def make_secret_parts(cfg: AppConfig, secrets: SecretStore, repo: Repository) -> dict:
    """API 키를 쓰는 부품을 한 번에 만든다. 처음 켤 때(build_context)와 키를 바꿀 때(refresh) 같은 길(C35)."""
    from nsm.adapters.classifier import make_classifiers
    from nsm.adapters.diagnosis import make_diagnoser
    from nsm.adapters.generator import make_image_generator, make_text_generator
    from nsm.adapters.sources.image_reader import make_image_reader
    from nsm.rag.answer import make_answerer
    from nsm.rag.gemini import make_embedder

    return {
        "classifiers": make_classifiers(cfg, secrets, repo),
        "text_generator": make_text_generator(cfg, secrets, repo),
        "image_generator": make_image_generator(cfg, secrets, repo, paths.media_dir()),
        "diagnoser": make_diagnoser(cfg, secrets, repo),
        "read_image": make_image_reader(cfg, secrets, repo, paths.upload_text_dir()),
        "embedder": make_embedder(cfg, secrets, repo),  # 문서 색인·검색(R2)
        "answerer": make_answerer(cfg, secrets, repo),  # 문서 질문 답변(R3)
    }


CLASSIFIER_KEYS = {"gemini": "gemini_api_key", "claude": "anthropic_api_key"}


def _on_classifier_switch(ctx: JobContext, a: str, b: str, e: Exception) -> None:
    """분류기가 실패해 다음 것으로 넘어갈 때 알림. 키 거절(401/403·API_KEY_INVALID)이면 키 오류 알림도(C53)."""
    from nsm.engine.key_watch import note_key_error

    text = str(e)
    reason = text[:120] + ("…" if len(text) > 120 else "")  # 실제로 잘랐을 때만 말줄임표(C71)
    ctx.notifier.notify("분류기 대체", f"{a} 분류기가 실패해 {b}로 분류합니다: {reason}", "warn")
    if a in CLASSIFIER_KEYS:
        note_key_error(ctx, e, CLASSIFIER_KEYS[a])


def _install_secret_parts(ctx: JobContext, parts: dict) -> None:
    """만든 부품을 ctx에 끼운다. 다 만든 뒤에 한꺼번에(반쯤 바뀐 상태가 남지 않게)."""
    classifiers = parts["classifiers"]
    # 고른 분류기가 실패해 다음 것으로 넘어가면 알린다(2026-10-20 MotherDuck 체험 종료 같은 조용한 실패 방지, C27)
    classifiers.set_on_switch(lambda a, b, e: _on_classifier_switch(ctx, a, b, e))
    ctx.relevance_classifier = classifiers.relevance
    ctx.topic_classifier = classifiers.topic
    ctx.comment_classifier = classifiers.comment
    ctx.classifier_name = classifiers.name
    ctx.text_generator = parts["text_generator"]
    ctx.image_generator = parts["image_generator"]
    ctx.diagnoser = parts["diagnoser"]
    from nsm.rag.budget import close_embedder

    if ctx.embedder is not parts["embedder"]:
        close_embedder(ctx.embedder)  # 옛 HTTP 연결을 닫는다(키를 여러 번 바꿔도 새지 않게)
    ctx.embedder = parts["embedder"]
    if ctx.embedder is not None:
        ctx.embedder.should_stop = lambda: ctx.shutting_down()  # 끄는 중이면 질문의 기다림도 끊는다
    if ctx.answerer is not parts["answerer"]:
        old = getattr(getattr(ctx.answerer, "client", None), "close", None)
        if old:
            old()  # 옛 Claude 연결도 닫는다
    ctx.answerer = parts["answerer"]
    for src in ctx.sources:
        if src.name == "upload":
            src.read_image = parts["read_image"]


def build_context(
    cfg: AppConfig,
    db: Database,
    stack: ExitStack,
    secrets: SecretStore | None = None,
    notifier=None,
    stopping: threading.Event | None = None,
) -> JobContext:
    from nsm.adapters.sources.google_trends import GoogleTrendsSource
    from nsm.adapters.sources.upload import UploadSource

    secrets = secrets or KeyringSecretStore()
    clock = SystemClock()
    repo = Repository(db, clock)
    c = cfg.settings.collect
    sources: list = [
        UploadSource(
            Path(c.upload_dir) if c.upload_dir else paths.uploads_dir(),
            clock,
            is_known=repo.has_url_hash,
        )
    ]
    if c.google_trends:
        sources.append(GoogleTrendsSource(clock, tz=cfg.settings.timezone))
    sources += _web_sources(cfg, clock, stack, stopping)
    from nsm.render import get_renderer

    ctx = JobContext(
        config=cfg,
        repo=repo,
        clock=clock,
        notifier=notifier or LogNotifier(),
        sources=sources,
        adapters=make_platform_adapters(cfg, clock),
        media_dir=paths.media_dir(),
        preview_dir=paths.preview_dir(),
        reports_dir=paths.reports_dir(),
        backups_dir=paths.backups_dir(),
    )
    from nsm.app.keys import check_key

    ctx.secrets, ctx.check_key = secrets, check_key  # health의 하루 한 번 자동 키 확인(C53)
    _install_secret_parts(ctx, make_secret_parts(cfg, secrets, repo))
    # 카드 스타일은 렌더할 때마다 현재 설정에서 읽는다: 대시보드 설정 저장이 재시작 없이 반영(S8)
    from nsm.render.character import character_art

    ctx.renderer = get_renderer(
        style=lambda: ctx.config.brand.card_style,
        character=lambda: character_art(
            ctx.config.brand
        ),  # 설정 화면에서 바꾸면 다음 렌더부터(C17)
    )
    return ctx


def refresh_secret_parts(ctx: JobContext, secrets: SecretStore) -> Callable | None:
    """API 키가 바뀐 뒤 키를 쓰는 부품만 새로 만든다(C35). 작업 스레드에서 부른다(돌던 잡과 겹치지 않게).

    플랫폼 어댑터·수집기는 키를 안 쓰므로 그대로. 다 만든 뒤 한꺼번에 끼우므로, 만들다 실패하면 예전 부품이 그대로 남는다.
    새 이미지 읽기 함수를 돌려줘 대시보드 상태도 맞춘다.
    """
    parts = make_secret_parts(ctx.config, secrets, ctx.repo)
    _install_secret_parts(ctx, parts)
    log.info(
        "API 키가 바뀌어 분류기·생성기·진단을 새로 만들었습니다(분류기: %s)", ctx.classifier_name
    )
    return parts["read_image"]


def switch_preset(
    ctx: JobContext,
    db: Database,
    name: str,
    save: Callable[[AppConfig], None],
    store: PresetStore | None = None,
) -> str:
    """프리셋 전환(C29). 작업 스레드에서 부른다(다른 잡과 겹치지 않게).

    1) 지금 프리셋을 그 이름으로 저장해 두고(바꾼 설정이 사라지지 않게)
    2) 대상 프리셋의 페르소나·브랜드를 입힌 설정을 저장·반영한 뒤
    3) DB를 그 프리셋 파일로 갈아끼운다. 실패하면 설정을 되돌려 설정과 DB가 어긋나지 않게 한다.
    4) 새 DB에 남은 중단 작업을 복구한다.
    """
    from nsm.engine.publish import recover_interrupted
    from nsm.engine.reply import recover_interrupted_replies

    store = store or PresetStore()
    old = ctx.config
    cur = old.settings.preset
    if store.exists(name) and store.stored_name(name) == cur:
        return cur
    store.save(old, cur)
    new = store.load_into(old, name)
    save(new)
    try:
        db.switch(store.db_path(new.settings.preset))
    except Exception:
        save(old)  # DB는 그대로이므로 설정도 원래대로
        raise
    recover_interrupted(ctx)
    recover_interrupted_replies(ctx)
    log.info("프리셋 전환: %s → %s (DB %s)", cur, new.settings.preset, db.path)
    ctx.notifier.notify(
        "프리셋 전환",
        f"'{new.settings.preset}'으로 바꿨습니다. 다음 작업부터 이 페르소나로 돕니다",
        "info",
    )
    return new.settings.preset


class AlreadyRunningError(Exception):
    """다른 nsm run이 DB 파일이나 대시보드 포트를 쥐고 있음(C61, 외부 검토 1-16). CLI가 한 줄로 보여 준다."""


def already_running(port: int) -> str:
    return (
        f"논슬립 마케터가 이미 켜져 있는 것 같습니다(대시보드 http://127.0.0.1:{port}). "
        "먼저 그 창을 끄세요"
    )


def open_workspace_db(cfg: AppConfig) -> Database:
    """지금 프리셋의 DB(C29). 다른 프로세스가 쥐고 있으면 생 DuckDB 트레이스 대신 AlreadyRunningError."""
    from nsm.rag.command import is_lock_error

    try:
        return Database(workspace_db_path(cfg))
    except Exception as e:
        if is_lock_error(e):
            raise AlreadyRunningError(already_running(cfg.settings.dashboard_port)) from e
        raise


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """대시보드 포트를 누가 쓰고 있나. uvicorn은 묶기 실패를 로그 한 줄과 sys.exit으로 끝내서 미리 본다."""
    import errno
    import os
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name != "nt":  # uvicorn처럼: 방금 끈 소켓(TIME_WAIT)은 쓰는 중으로 보지 않는다
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError as e:
            # "이미 쓰는 주소"만 켜져 있다고 본다. 권한·예약 범위(WSAEACCES) 같은 다른 이유는 uvicorn이
            # 진짜 오류를 보이게 둔다(잘못된 "이미 켜짐" 안내를 하지 않게, C61 리뷰)
            return e.errno in (errno.EADDRINUSE, 10048) or getattr(e, "winerror", None) == 10048
    return False


def run_job_once(job: str, arg: str | None = None) -> None:
    from nsm.engine.runner import run_job

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # 이 프로세스는 디스코드로 보내지 않지만(알림은 로그만), 웹훅 주소가 든 httpx 줄이 생기면 막는다(C63)
    install_log_filter()
    cfg, warnings = load_config_tolerant()  # 짧은 창은 경고만(C62)
    for w in warnings:
        log.warning("설정 경고: %s", w)
    db = open_workspace_db(cfg)  # 전환해 둔 프리셋의 DB(C29). nsm run이 켜져 있으면 잠겨 있다
    try:
        with ExitStack() as stack:
            ctx = build_context(cfg, db, stack)
            from nsm.engine.publish import recover_interrupted
            from nsm.engine.reply import recover_interrupted_replies

            # 이 프로세스가 DB를 연 유일한 프로세스이므로(DuckDB 잠금), 남은 publishing은 중단된 것이다
            recover_interrupted(ctx)
            recover_interrupted_replies(ctx)
            result = run_job(job, ctx, arg=arg)
            print(f"{result.job}: {result.summary()}")
            if not result.ok:
                raise SystemExit(1)
    finally:
        db.close()


def _setup_logging() -> None:
    paths.logs_dir().mkdir(parents=True, exist_ok=True)
    fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    from logging.handlers import RotatingFileHandler

    handlers.append(
        RotatingFileHandler(
            paths.logs_dir() / "nsm.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
        )
    )
    logging.basicConfig(level=logging.INFO, format=fmt, handlers=handlers, force=True)
    # httpx는 INFO로 "HTTP Request: POST <전체 주소>"를 찍는다. 다른 호출 줄은 진단에 쓰니 두고,
    # 주소가 곧 비밀값인 디스코드 웹훅 줄만 막는다(C63, ADR 0083)
    install_log_filter()


def run_forever() -> None:
    """한 프로세스에서 스케줄러(작업 스레드 1개)와 대시보드(uvicorn)를 함께 띄운다 (ADR 0006)."""
    import uvicorn

    from nsm.adapters.notify.fanout import FanoutNotifier
    from nsm.adapters.notify.webhook import WebhookNotifier, send_test
    from nsm.adapters.notify.windows import DesktopNotifier
    from nsm.app.folder_picker import cancel_picker
    from nsm.app.server import AppState, create_app
    from nsm.config.secrets import WEBHOOK_SECRET
    from nsm.config.store import live_config, merge_save
    from nsm.engine.publish import recover_interrupted
    from nsm.engine.reply import recover_interrupted_replies
    from nsm.engine.runner import JOBS
    from nsm.scheduler.app import JobScheduler

    _setup_logging()
    # 읽을 때는 관대하게, 저장할 때는 엄격하게(C62, ADR 0082): C61 전에 저장한 30분 창 때문에 켜기가 막히지 않게
    cfg, config_warnings = load_config_tolerant()
    for w in config_warnings:
        log.warning("설정 경고: %s", w)
    port = cfg.settings.dashboard_port
    stopping = threading.Event()  # 끄는 중 표시(C33): 그 순간 돌던 잡의 오류는 "중단"으로 적는다
    url = f"http://127.0.0.1:{port}"
    if port_in_use(port):  # DB를 열고 잡을 예약하기 전에(C61)
        raise AlreadyRunningError(already_running(port))
    db = open_workspace_db(cfg)  # 전환해 둔 프리셋의 DB(C29)
    stack = ExitStack()
    drivers = ExitStack()  # 브라우저는 작업 스레드에서 열리므로 닫기도 작업 스레드에서
    scheduler = None
    try:
        notifier = DesktopNotifier(url)
        secrets = KeyringSecretStore()
        ctx = build_context(cfg, db, drivers, secrets=secrets, notifier=notifier, stopping=stopping)
        ctx.shutting_down = stopping.is_set
        notifier.enabled = lambda: ctx.config.settings.desktop_notifications
        # 모든 알림을 대시보드 알림함(종 모양)에도 남긴다(데스크톱 알림을 꺼도 남음, N2)
        from nsm.adapters.notify.recording import RecordingNotifier

        # 데스크톱 알림과 디스코드 웹훅(C63)에 같이 보낸다. 알림함 기록이 먼저인 순서는 그대로
        webhook = WebhookNotifier(
            url=lambda: secrets.get(WEBHOOK_SECRET),
            level=lambda: ctx.config.settings.webhook_level,
        )
        ctx.notifier = RecordingNotifier(ctx.repo, FanoutNotifier(notifier, webhook))
        for w in config_warnings:  # 자동 시작이면 창이 안 보이므로 알림으로도 한 번(C62)
            ctx.notifier.notify("설정 경고", f"설정 경고: {w}", "warn")
        recover_interrupted(ctx)
        recover_interrupted_replies(ctx)
        scheduler = JobScheduler(lambda: ctx, set(JOBS))
        installed = scheduler.install(cfg)
        # 하루·주 한 번 잡 따라잡기(C40): 켠 뒤 90초에 한 번, 그 뒤 30분마다
        installed += scheduler.install_catch_up()
        scheduler.start()
        log.info("잡 %s 예약됨. 대시보드: %s", ", ".join(installed), url)

        def set_config(new: AppConfig) -> None:
            # 바뀐 항목만 지금 파일 위에 합쳐 쓴다(C62, 외부 검토 1-12): 손으로 고친 다른 칸을 지킨다.
            # 메모리 설정도 합친 결과로 바꾼다. 켤 때만 쓰는 칸(dry_run·계정·시간대 등)은 메모리 값을 지킨다
            # (부품은 옛 값으로 도므로). 다음 저장도 메모리와 견주므로 파일의 손편집 값은 덮이지 않는다
            new = live_config(merge_save(ctx.config, new), ctx.config, new)
            old, ctx.config = ctx.config, new
            # 문서 색인 시각(rag.index_time)도 예약을 다시 건다(C40). 따라잡기는 점검마다 ctx.config를 읽는다
            if (
                new.persona.active_hours,
                new.settings.reply_interval_minutes,
                new.settings.rag.index_time,
            ) != (
                old.persona.active_hours,
                old.settings.reply_interval_minutes,
                old.settings.rag.index_time,
            ):
                log.info(
                    "활동 시간이 바뀌어 예약을 다시 겁니다: %s",
                    ", ".join(scheduler.reschedule(new)),
                )

        presets = PresetStore()
        state = AppState(
            repo=ctx.repo,
            clock=ctx.clock,
            get_config=lambda: ctx.config,
            set_config=set_config,
            submit=scheduler.submit,
            adapters=ctx.adapters,
            media_dir=ctx.media_dir,
            uploads_dir=Path(cfg.settings.collect.upload_dir)
            if cfg.settings.collect.upload_dir
            else paths.uploads_dir(),
            reports_dir=ctx.reports_dir,
            backups_dir=ctx.backups_dir,
            run_job_now=scheduler.run_now,
            run_keyword_now=lambda kw: scheduler.run_now("keyword", kw),
            read_image=next((s.read_image for s in ctx.sources if s.name == "upload"), None),
            brand_dir=paths.brand_dir(),
            job_names=frozenset(JOBS),
            renderer=ctx.renderer,
            notify=ctx.notifier.notify,
            presets=presets,
            switch_preset=lambda name: scheduler.submit(
                lambda: switch_preset(ctx, db, name, set_config, presets)
            ),
            secrets=secrets,
            get_rag=lambda: (ctx.embedder, ctx.answerer),  # 문서 질문(R3): 키를 바꾸면 새 것
            config_warnings=list(config_warnings),  # "오늘" 화면 배너(C62)
            regenerate=lambda: scheduler.run_auto("generate", prefix="폐기 대체 · "),
            rerun_generate=lambda: scheduler.run_auto("generate", prefix="키 갱신 뒤 · "),
            # 설정 화면 "디스코드로 테스트 보내기"(C63): 켜기·정보 여부와 상관없이 지금 바로 보낸다
            webhook_test=lambda: send_test(lambda: secrets.get(WEBHOOK_SECRET)),
        )

        def on_secrets_changed() -> None:
            # 작업 스레드에서 다시 만든다: 돌던 잡은 옛 부품으로 끝나고 다음 작업부터 새 키(C35)
            def _refresh() -> None:
                state.read_image = refresh_secret_parts(ctx, secrets)

            def _done(f) -> None:  # 실패를 삼키지 않는다(리뷰): 예전 부품이 그대로 남았다고 알린다
                if (e := f.exception()) is not None:
                    log.error("API 키 반영 실패: %s", type(e).__name__)
                    ctx.notifier.notify(
                        "API 키 반영 실패",
                        f"새 키로 바꾸지 못해 예전 설정으로 계속합니다. nsm run을 다시 켜 주세요({type(e).__name__})",
                        "error",
                    )

            scheduler.submit(_refresh).add_done_callback(_done)

        state.on_secrets_changed = on_secrets_changed
        print(f"논슬립 마케터 실행 중. 대시보드: {url}  (끄려면 Ctrl+C)")
        server = uvicorn.Server(
            uvicorn.Config(create_app(state), host="127.0.0.1", port=port, log_level="warning")
        )
        _orig_exit = server.handle_exit

        def _handle_exit(
            sig, frame
        ):  # Ctrl+C를 받는 즉시 "끄는 중"을 켠다(작업 스레드가 바로 알게, C33)
            stopping.set()
            cancel_picker()  # 폴더 선택 창이 떠 있으면 닫는다(요청이 창을 기다리며 종료를 붙잡지 않게, C50)
            _orig_exit(sig, frame)

        server.handle_exit = _handle_exit
        try:
            server.run()
        except SystemExit:
            # 미리 본 뒤에 다른 프로그램이 포트를 잡으면 uvicorn이 로그 한 줄 뒤 sys.exit한다(C61)
            if not server.started and not stopping.is_set() and port_in_use(port):
                raise AlreadyRunningError(already_running(port)) from None
            raise
    finally:
        stopping.set()
        if scheduler is not None:
            close_on_worker(scheduler, drivers)
        else:
            drivers.close()
        stack.close()
        db.close()
