"""명령줄 진입점: `uv run nsm --help`."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import typer

from nsm.engine.job_names import job_help

app = typer.Typer(help="논슬립 마케터: 로컬 AI 가상 인플루언서 마케터", no_args_is_help=True)


@contextmanager
def friendly_errors() -> Iterator[None]:
    """사람이 고칠 수 있는 시작 오류는 Typer 예외 상자 대신 한국어 한 줄과 종료 코드 1로(C61).

    설정 파일 없음·형식 오류(외부 검토 1-15), 이미 켜져 있음(DB 잠금·포트, 1-16).
    """
    from nsm.config.store import ConfigInvalidError, ConfigNotFoundError

    try:
        yield
    except (ConfigNotFoundError, ConfigInvalidError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from None
    except Exception as e:
        from nsm.runtime import AlreadyRunningError

        if isinstance(e, AlreadyRunningError):
            typer.echo(str(e), err=True)
            raise typer.Exit(1) from None
        raise


@app.command()
def doctor(
    live: bool = typer.Option(
        False, "--live", help="실제 API를 한 번씩 호출해 키를 확인(비용 아주 조금)"
    ),
    with_image: bool = typer.Option(
        False, "--with-image", help="실제 API 확인 + 이미지 1장 생성(약 $0.05). --live를 포함"
    ),
    live_only: bool = typer.Option(
        False, "--live-only", help="오프라인 점검은 건너뛰고 실제 API 확인만"
    ),
) -> None:
    """환경을 진단합니다 (Python, DB, 설정, API 키, 브라우저, 폰트)."""
    from nsm.doctor import run_checks

    live = live or with_image or live_only
    checks = [] if live_only else run_checks()
    if live:
        from nsm.doctor_live import cost_sink, run_live_checks

        # 실제 호출 비용도 오늘 비용에 들어가게 DB에 기록한다(배치 Q1). DB를 못 열면 기록 없이 점검만.
        with cost_sink() as sink:
            checks += run_live_checks(with_image=with_image, sink=sink)
    for c in checks:
        typer.echo(f"[{c.status:4}] {c.name}: {c.detail}")
    if any(c.status == "FAIL" for c in checks):
        raise typer.Exit(1)


@app.command()
def init() -> None:
    """설정 마법사: 위험 고지 → 브랜드 → 페르소나 → API 키."""
    from nsm.config.wizard import run_wizard

    run_wizard()


@app.command()
def run(
    once: bool = typer.Option(False, "--once", help="잡 하나만 1회 실행하고 종료"),
    job: str = typer.Option(
        "",
        "--job",
        help=job_help(),  # 원본은 engine.runner.JOBS(C61: index가 빠져 있었다)
    ),
    keyword: str = typer.Option(
        "", "--keyword", help="--job keyword와 함께: 이 키워드로 자료를 찾아 원고 1건"
    ),
) -> None:
    """스케줄러와 대시보드를 한 프로세스로 실행합니다."""
    from nsm.runtime import run_forever, run_job_once

    if once:
        if not job:
            raise typer.BadParameter("--once에는 --job이 필요합니다")
        if (job == "keyword") != bool(keyword.strip()):
            raise typer.BadParameter("--keyword는 --job keyword와 함께, 그리고 함께만 씁니다")
        with friendly_errors():
            run_job_once(job, keyword or None)
    else:
        with friendly_errors():
            run_forever()


@app.command("index")
def index(
    dry_run: bool = typer.Option(False, "--dry-run", help="API·DB 없이 조각 통계만 출력"),
    rebuild: bool = typer.Option(False, "--rebuild", help="저장된 조각을 지우고 전부 다시 임베딩"),
    stats: bool = typer.Option(False, "--stats", help="저장된 조각 수·파일 수·벡터 없는 조각 수"),
    db: Path | None = typer.Option(None, "--db", help="대상 DB 파일(기본: 지금 프리셋의 DB)"),
    docs: Path | None = typer.Option(None, "--docs", help="문서 폴더(기본: 저장소 docs)"),
    chunk_chars: int | None = typer.Option(
        None, "--chunk-chars", help="조각 크기 실험용(기본: 설정값)"
    ),
    overlap: int | None = typer.Option(None, "--overlap", help="겹침 실험용(기본: 설정값)"),
    source: str = typer.Option(
        "all",
        "--source",
        help="출처 docs|collected|posts|all(기본 all: 설정 rag.sources 순서, 하루 상한을 나눠 씀)",
    ),
) -> None:
    """문서 색인(개발·점검용, R1·R4): 문서·수집 자료·우리 글을 조각내고 Gemini 임베딩을 붙여 DB에 저장. 기본은 증분."""
    from nsm.config.presets import workspace_db_path
    from nsm.config.store import load_config_tolerant
    from nsm.rag.command import DbLockedError, IndexInputError, run_index

    with friendly_errors():
        cfg = _tolerant(load_config_tolerant)
    target = db or workspace_db_path(cfg)
    try:
        code = run_index(
            cfg,
            target,
            docs=docs,
            dry_run=dry_run,
            rebuild=rebuild,
            stats=stats,
            size=chunk_chars,
            overlap=overlap,
            source=source,
            echo=typer.echo,
        )
    except IndexInputError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from None
    except DbLockedError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from None
    raise typer.Exit(code)


def _tolerant(load):
    """켤 때와 같은 관대한 읽기(C62): 짧은 창은 경고 한 줄만 보이고 계속한다."""
    cfg, warnings = load()
    for w in warnings:
        typer.echo(f"설정 경고: {w}", err=True)
    return cfg


@app.command("ask")
def ask(
    question: str = typer.Argument(..., help='묻고 싶은 것(예: "보호 모드가 뭐야")'),
    db: Path | None = typer.Option(None, "--db", help="대상 DB 파일(기본: 지금 프리셋의 DB)"),
    k: int | None = typer.Option(None, "--k", help="상위 몇 개(기본: 설정값 5)"),
) -> None:
    """문서 검색(개발용, R2): 비슷한 조각을 점수·경로와 함께 보여 줍니다. 답은 만들지 않습니다(R3)."""
    from nsm.config.presets import workspace_db_path
    from nsm.config.store import load_config_tolerant
    from nsm.rag.command import DbLockedError, run_ask

    with friendly_errors():
        cfg = _tolerant(load_config_tolerant)
    try:
        code = run_ask(cfg, db or workspace_db_path(cfg), question, k=k, echo=typer.echo)
    except DbLockedError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from None
    raise typer.Exit(code)


@app.command("render-preview")
def render_preview(
    deck: Path = typer.Argument(..., exists=True, help="카드 덱 JSON"),
    out: Path | None = typer.Option(None, "--out", help="기본: <NSM_HOME>/preview/render"),
    style: str | None = typer.Option(
        None,
        "--style",
        help="카드 스타일 clean|photo|illust. 기본: 설정 파일의 brand.card_style(없으면 clean)",
    ),
) -> None:
    """카드 덱 JSON을 PNG로 렌더합니다 (렌더러는 배치 S-α, 스타일은 S8)."""
    from nsm.config.paths import preview_dir
    from nsm.config.schema import CARD_STYLES
    from nsm.domain.models import CardDeck
    from nsm.render import get_renderer

    if style is None:
        style = _configured_card_style()
    character = _configured_character()
    if style not in CARD_STYLES:
        raise typer.BadParameter(f"{', '.join(CARD_STYLES)} 중 하나", param_hint="--style")
    d = CardDeck.model_validate_json(deck.read_text(encoding="utf-8"))
    paths = get_renderer(style=style, character=character).render(
        d, out or preview_dir() / "render"
    )
    for p in paths:
        typer.echo(str(p))


def _configured_card_style() -> str:
    from nsm.config.store import load_config

    try:
        return load_config().brand.card_style
    except Exception:  # noqa: BLE001  설정 전(nsm init 전)에도 미리보기는 된다
        return "clean"


def _configured_character():
    from nsm.config.store import load_config
    from nsm.render.character import DRAWN, character_art

    try:
        return character_art(load_config().brand)
    except Exception:  # noqa: BLE001  설정 전에는 코드 캐릭터
        return DRAWN


@app.command("install-autostart")
def install_autostart() -> None:
    """Windows 로그온 시 `nsm run`이 자동 실행되도록 작업 스케줄러에 등록합니다."""
    from nsm.scheduler.autostart import install

    typer.echo(install())


@app.command("uninstall-autostart")
def uninstall_autostart() -> None:
    """자동 실행 등록을 해제합니다."""
    from nsm.scheduler.autostart import uninstall

    typer.echo(uninstall())


if __name__ == "__main__":
    app()
