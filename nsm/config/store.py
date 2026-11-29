"""config.yaml 읽기·쓰기와 활동 시간 문자열 변환."""

from __future__ import annotations

import logging
from datetime import time
from pathlib import Path

import yaml
from pydantic import ValidationError

from nsm.config.paths import config_path
from nsm.config.schema import (
    LENIENT,
    LENIENT_WINDOWS,
    MIN_WINDOW_MINUTES,
    AppConfig,
    check_windows,
)
from nsm.domain.models import ActiveWindow

log = logging.getLogger(__name__)


class ConfigNotFoundError(FileNotFoundError):
    pass


class ConfigInvalidError(ValueError):
    """config.yaml을 읽었지만 형식이 틀림(C61). CLI가 트레이스 없이 한 줄로 보여 준다."""


def load_config(path: Path | None = None) -> AppConfig:
    p = path or config_path()
    if not p.exists():
        raise ConfigNotFoundError(f"설정 파일이 없습니다: {p}. `nsm init`을 먼저 실행하세요.")
    raw = _read_yaml(p)
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as e:
        raise ConfigInvalidError(
            f"설정 파일이 잘못됐습니다: {p}. {_first_error(e)}. 그 줄을 고친 뒤 다시 실행하세요"
            "(`nsm init`을 다시 하면 기존 값을 기본값으로 보여 주고 이 칸을 다시 묻습니다)."
        ) from e


def load_config_lenient(path: Path) -> AppConfig:
    """마법사용(C61 리뷰): 새 규칙(60분 창·시간대)에 걸리는 예전 설정도 기본값으로 쓰게 관대하게 읽는다.
    형식 자체가 깨졌으면 load_config와 같은 ConfigInvalidError."""
    raw = _read_yaml(path)
    try:
        return AppConfig.model_validate(raw, context=LENIENT)
    except ValidationError as e:
        raise ConfigInvalidError(f"설정 파일이 잘못됐습니다: {path}. {_first_error(e)}") from e


def load_config_tolerant(path: Path | None = None) -> tuple[AppConfig, list[str]]:
    """켤 때 읽기(C62, ADR 0082): 엄격하게 읽어 보고, 안 되면 창 길이 하한만 풀어 다시 읽는다.

    돌려주는 것: (설정, 경고). 경고는 엄격 읽기의 오류 문구 하나(없으면 빈 목록). 관대하게 읽어도 안 되면
    (YAML 깨짐, 필수 항목 없음, 시간대 오타 등) 엄격 읽기의 ConfigInvalidError를 그대로 던진다.
    마법사용 load_config_lenient(시간대도 기본값으로 바꿈)와는 문맥이 다르다.
    """
    p = path or config_path()
    try:
        return load_config(p), []
    except ConfigInvalidError as strict:
        if not isinstance(strict.__cause__, ValidationError):
            raise  # YAML·인코딩·파일 읽기 오류는 관대하게 읽어도 같다
        try:
            cfg = AppConfig.model_validate(_read_yaml(p), context=LENIENT_WINDOWS)
        except (ValidationError, ConfigInvalidError):
            raise strict from strict.__cause__
        return cfg, [_warning_text(strict.__cause__)]


def _warning_text(e: ValidationError) -> str:
    return f"{_first_error(e)}. 지금은 그대로 켜지만, 설정 화면이나 `nsm init`에서 고치세요"


def strict_problems(cfg: AppConfig) -> list[str]:
    """설정이 저장 규칙(엄격)을 지나는지. 안 지나면 경고 문구 하나(C62)."""
    try:
        AppConfig.model_validate(cfg.model_dump(mode="json"))
    except ValidationError as e:
        return [_warning_text(e)]
    return []


def _read_yaml(p: Path) -> dict:
    try:
        return yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except UnicodeDecodeError as e:
        raise ConfigInvalidError(
            f"설정 파일을 읽지 못했습니다: {p}. UTF-8로 저장해 주세요(메모장: 다른 이름으로 저장 → 인코딩 UTF-8)."
        ) from e
    except yaml.YAMLError as e:
        raise ConfigInvalidError(
            f"설정 파일이 잘못됐습니다: {p}. {_first_error(e)}. 그 줄을 고친 뒤 다시 실행하세요."
        ) from e
    except OSError as e:
        raise ConfigInvalidError(f"설정 파일을 읽지 못했습니다: {p}. {e}") from e


def _first_error(e: Exception) -> str:
    if isinstance(e, ValidationError) and e.errors():
        err = e.errors()[0]
        where = ".".join(str(x) for x in err.get("loc", ()))
        msg = str(err.get("msg", "")).removeprefix("Value error, ")
        return f"{where}: {msg}" if where else msg
    return str(e).splitlines()[0] if str(e) else type(e).__name__


def save_config(cfg: AppConfig, path: Path | None = None) -> Path:
    p = path or config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = cfg.model_dump(mode="json", exclude_none=True)
    tmp = p.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    tmp.replace(p)  # 쓰다가 죽어도 기존 파일이 깨지지 않게
    return p


def changed_paths(old: object, new: object, prefix: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    """두 model_dump(mode="json") 결과에서 값이 달라진 경로(C62). 사전은 키마다 내려가고,
    리스트·값은 통째로 한 값으로 본다. 한쪽에만 있는 키도 달라진 것이다."""
    if isinstance(old, dict) and isinstance(new, dict):
        out: list[tuple[str, ...]] = []
        for k in list(old) + [k for k in new if k not in old]:
            if k not in old or k not in new:
                out.append((*prefix, k))
            else:
                out += changed_paths(old[k], new[k], (*prefix, k))
        return out
    return [] if old == new else [prefix]


_MISSING = object()


def _apply_path(base: dict, path: tuple[str, ...], src: dict) -> None:
    """src의 path 값을 base에 덮는다. src에 없으면 base에서도 지운다(값을 비운 경우)."""
    val: object = src
    for k in path:
        val = val.get(k, _MISSING) if isinstance(val, dict) else _MISSING
    node = base
    for k in path[:-1]:
        nxt = node.get(k)
        if not isinstance(nxt, dict):
            nxt = node[k] = {}
        node = nxt
    if val is _MISSING:
        node.pop(path[-1], None)
    else:
        node[path[-1]] = val


# 켤 때 한 번만 읽어 부품을 만드는 칸(C62 리뷰). 파일에서 손으로 고친 값은 파일에 남지만, 켜진 프로세스의
# 메모리 설정에는 끌어오지 않는다(어댑터·시계·예약은 옛 값으로 도는데 설정만 새 값이면 화면·점검이 어긋남)
STARTUP_ONLY: tuple[tuple[str, ...], ...] = (
    ("settings", "dry_run"),
    ("settings", "accounts"),
    ("settings", "enabled_platforms"),
    ("settings", "browser_driver"),
    ("settings", "timezone"),
    ("settings", "dashboard_port"),
)


def live_config(merged: AppConfig, old: AppConfig, new: AppConfig) -> AppConfig:
    """merge_save 결과를 켜진 프로세스의 메모리 설정으로(C62 리뷰). 이번 저장이 바꾸지 않은 STARTUP_ONLY 칸은
    메모리(old) 값을 지킨다. 다음 저장도 old와 견주므로 파일의 손편집 값은 계속 남는다."""
    a = old.model_dump(mode="json", exclude_none=True)
    b = new.model_dump(mode="json", exclude_none=True)
    m = merged.model_dump(mode="json", exclude_none=True)
    changed = set(changed_paths(a, b))
    for path_ in STARTUP_ONLY:
        if path_ not in changed:
            _apply_path(m, path_, a)
    if m == merged.model_dump(mode="json", exclude_none=True):
        return merged
    return AppConfig.model_validate(m, context=LENIENT_WINDOWS)


def _keep_copy(p: Path) -> None:
    """통째로 덮기 전에 지금 파일을 config.yaml.bak으로 남긴다(C62 리뷰: 고치던 손편집을 잃지 않게)."""
    try:
        if p.exists():
            bak = p.with_suffix(".yaml.bak")
            bak.write_bytes(p.read_bytes())
            log.warning(
                "덮기 전 설정 파일을 %s로 남겼습니다(손으로 고친 값은 여기서 옮기세요)", bak
            )
    except OSError as e:
        log.warning("설정 파일 사본을 남기지 못함: %s", e)


def merge_save(old: AppConfig, new: AppConfig, path: Path | None = None) -> AppConfig:
    """대시보드 저장(C62, 외부 검토 1-12, ADR 0082): 이번에 바뀐 항목만 지금 파일 위에 합쳐 쓴다.

    nsm run 중에 config.yaml을 손으로 고친 값(계정, dry_run, browser_driver처럼 화면에 없는 칸)이 다음
    저장 때 메모리의 옛 값으로 돌아가지 않게 한다. 파일은 창 길이 하한만 풀어 읽는다(파일에 남은 짧은 창
    때문에 다른 칸 저장이 막히지 않게). 파일이 없거나 못 읽으면 경고를 남기고 new를 통째로 쓴다
    (있던 파일은 config.yaml.bak으로 먼저 남긴다).
    주석(# 줄)은 여전히 사라진다(yaml로 다시 쓰므로).
    """
    p = path or config_path()
    a = old.model_dump(mode="json", exclude_none=True)
    b = new.model_dump(mode="json", exclude_none=True)
    paths_ = changed_paths(a, b)
    try:
        if not p.exists():
            raise FileNotFoundError(p)
        disk = AppConfig.model_validate(_read_yaml(p), context=LENIENT_WINDOWS)
    except (OSError, ConfigInvalidError, ValidationError) as e:
        log.warning(
            "설정 파일을 다시 읽지 못해 화면 값으로 통째로 씁니다(%s): %s", p, type(e).__name__
        )
        _keep_copy(p)
        save_config(new, p)
        return new
    base = disk.model_dump(mode="json", exclude_none=True)
    for path_ in paths_:
        _apply_path(base, path_, b)
    try:
        merged = AppConfig.model_validate(base, context=LENIENT_WINDOWS)
    except ValidationError as e:  # 손편집 값과 화면 값이 함께는 맞지 않음: 화면 값을 지킨다
        log.warning("합친 설정이 맞지 않아 화면 값으로 통째로 씁니다: %s", _first_error(e))
        _keep_copy(p)
        save_config(new, p)
        return new
    save_config(merged, p)
    return merged


def parse_windows(text: str, min_minutes: int = MIN_WINDOW_MINUTES) -> list[ActiveWindow]:
    """'09:00-12:00, 18:00-23:00' → [ActiveWindow, ...] (시작 시각 순, 창마다 min_minutes 이상, C61)"""
    windows: list[ActiveWindow] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            a, b = (s.strip() for s in part.split("-"))
            windows.append(ActiveWindow(start=time.fromisoformat(a), end=time.fromisoformat(b)))
        except ValueError as e:
            raise ValueError(f"활동 시간 형식이 잘못됐습니다: '{part}' (예: 09:00-12:00)") from e
    if not windows:
        raise ValueError("활동 시간이 하나 이상 필요합니다")
    return check_windows(windows, min_minutes)


def format_windows(windows: list[ActiveWindow]) -> str:
    return ", ".join(f"{w.start:%H:%M}-{w.end:%H:%M}" for w in windows)


def split_list(text: str) -> list[str]:
    return [s.strip() for s in text.split(",") if s.strip()]
