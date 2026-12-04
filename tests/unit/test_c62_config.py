"""C62: 켤 때 관대한 읽기, 대시보드 저장은 바뀐 항목만 합쳐 쓰기, 댓글 attempts 열 이행."""

from __future__ import annotations

from datetime import time
from pathlib import Path

import pytest
import yaml

from nsm.config.schema import AppConfig
from nsm.config.store import (
    ConfigInvalidError,
    changed_paths,
    load_config,
    load_config_lenient,
    load_config_tolerant,
    merge_save,
    save_config,
    strict_problems,
)


def _write(p: Path, cfg: AppConfig, **edits) -> dict:
    """cfg를 저장한 뒤 YAML을 손으로 고친 것처럼 바꾼다. edits: 'a.b.c' 경로 → 값."""
    save_config(cfg, p)
    raw = yaml.safe_load(p.read_text("utf-8"))
    for dotted, value in edits.items():
        node = raw
        *head, last = dotted.split("__")
        for k in head:
            node = node.setdefault(k, {})
        node[last] = value
    p.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return raw


SHORT = [{"start": "09:00:00", "end": "09:30:00"}]


# ------------------------------------------------------------ 켤 때 관대한 읽기


def test_tolerant_read_accepts_short_window_with_one_warning(tmp_path, app_config) -> None:
    p = tmp_path / "config.yaml"
    _write(p, app_config, persona__active_hours=SHORT)
    with pytest.raises(ConfigInvalidError):
        load_config(p)  # 저장 규칙(엄격)은 그대로
    cfg, warnings = load_config_tolerant(p)
    assert cfg.persona.active_hours[0].end == time(9, 30)
    assert len(warnings) == 1 and "60분" in warnings[0] and "nsm init" in warnings[0]


def test_tolerant_read_still_rejects_timezone_typo(tmp_path, app_config) -> None:
    p = tmp_path / "config.yaml"
    _write(p, app_config, settings__timezone="Asia/Seoull")
    with pytest.raises(ConfigInvalidError, match="시간대"):
        load_config_tolerant(p)
    # 마법사용 관대한 읽기는 예전처럼 기본값으로 바꾼다(동작 그대로)
    assert load_config_lenient(p).settings.timezone == "Asia/Seoul"


def test_tolerant_read_rejects_broken_yaml_and_missing_fields(tmp_path, app_config) -> None:
    p = tmp_path / "config.yaml"
    p.write_text("persona: [\n", encoding="utf-8")
    with pytest.raises(ConfigInvalidError):
        load_config_tolerant(p)
    raw = _write(p, app_config)
    raw.pop("brand")
    p.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ConfigInvalidError, match="brand"):
        load_config_tolerant(p)


def test_tolerant_read_of_valid_config_has_no_warning(tmp_path, app_config) -> None:
    p = tmp_path / "config.yaml"
    save_config(app_config, p)
    cfg, warnings = load_config_tolerant(p)
    assert warnings == [] and cfg == app_config


def test_tolerant_read_short_posting_hours_too(tmp_path, app_config) -> None:
    p = tmp_path / "config.yaml"
    _write(p, app_config, settings__posting_hours=[{"start": "10:00:00", "end": "10:00:00"}])
    _, warnings = load_config_tolerant(p)
    assert len(warnings) == 1


def test_strict_problems(app_config) -> None:
    assert strict_problems(app_config) == []
    short = AppConfig.model_validate(
        {
            **app_config.model_dump(mode="json"),
            "persona": {**app_config.persona.model_dump(mode="json"), "active_hours": SHORT},
        },
        context={"lenient_windows": True},
    )
    assert len(strict_problems(short)) == 1


# ------------------------------------------------------------ 바뀐 항목만 합쳐 쓰기


def test_changed_paths_nested_and_lists() -> None:
    a = {"x": 1, "s": {"a": 1, "b": [1, 2], "c": {"d": 1}}, "gone": 1}
    b = {"x": 1, "s": {"a": 2, "b": [1, 2, 3], "c": {"d": 1}}, "new": 1}
    assert sorted(changed_paths(a, b)) == [("gone",), ("new",), ("s", "a"), ("s", "b")]


def test_merge_keeps_hand_edited_accounts(tmp_path, app_config) -> None:
    p = tmp_path / "config.yaml"
    old = app_config  # nsm run이 켤 때 읽은 값(메모리)
    _write(p, old, settings__accounts={"threads": "@hand_edited"})  # 켜진 뒤 손으로 고침
    new = old.model_copy(
        update={
            "settings": old.settings.model_copy(
                update={"desktop_notifications": not old.settings.desktop_notifications}
            )
        }
    )
    merged = merge_save(old, new, p)
    on_disk = load_config(p)
    for cfg in (merged, on_disk):
        assert cfg.settings.accounts == {"threads": "@hand_edited"}  # 손편집 그대로
        assert cfg.settings.desktop_notifications is not old.settings.desktop_notifications


def test_merge_changed_field_wins_over_file(tmp_path, app_config) -> None:
    """같은 칸을 둘 다 고쳤으면 이번 저장(화면) 값이 이긴다."""
    p = tmp_path / "config.yaml"
    _write(p, app_config, settings__daily_cost_cap_usd=9.0)
    new = app_config.model_copy(
        update={"settings": app_config.settings.model_copy(update={"daily_cost_cap_usd": 1.25})}
    )
    assert merge_save(app_config, new, p).settings.daily_cost_cap_usd == 1.25
    assert load_config(p).settings.daily_cost_cap_usd == 1.25


def test_merge_clears_value_set_to_none(tmp_path, app_config) -> None:
    from nsm.config.store import parse_windows

    p = tmp_path / "config.yaml"
    old = app_config.model_copy(
        update={
            "settings": app_config.settings.model_copy(
                update={"posting_hours": parse_windows("08:00-23:00", 1)}
            )
        }
    )
    save_config(old, p)
    # 메모리는 게시 시간이 있었고, 이번 저장에서 지웠다
    new = old.model_copy(
        update={"settings": old.settings.model_copy(update={"posting_hours": None})}
    )
    merged = merge_save(old, new, p)
    assert merged.settings.posting_hours is None and load_config(p).settings.posting_hours is None


def test_merge_without_file_writes_new_whole(tmp_path, app_config, caplog) -> None:
    p = tmp_path / "missing" / "config.yaml"
    new = app_config.model_copy(update={"version": 1})
    assert merge_save(app_config, new, p) == new
    assert load_config(p) == new
    assert "통째로" in caplog.text


def test_merge_with_unreadable_file_writes_new_whole(tmp_path, app_config) -> None:
    p = tmp_path / "config.yaml"
    p.write_text("persona: [\n", encoding="utf-8")
    assert merge_save(app_config, app_config, p) == app_config
    assert load_config(p) == app_config


def test_merge_works_when_file_has_short_window(tmp_path, app_config) -> None:
    p = tmp_path / "config.yaml"
    _write(p, app_config, persona__active_hours=SHORT)
    old, _ = load_config_tolerant(p)
    new = old.model_copy(
        update={"persona": old.persona.model_copy(update={"enabled": not old.persona.enabled})}
    )
    merged = merge_save(old, new, p)  # 다른 칸(켜기·끄기) 저장이 막히지 않는다
    assert merged.persona.enabled is new.persona.enabled
    cfg, warnings = load_config_tolerant(p)
    assert cfg.persona.active_hours[0].end == time(9, 30) and warnings  # 창은 손대지 않음


# ------------------------------------------------------------ doctor


def test_doctor_warns_on_short_window_and_fails_on_tz_typo(nsm_home, app_config) -> None:
    from nsm.doctor import _config, _load

    p = nsm_home / "config.yaml"
    _write(p, app_config, persona__active_hours=SHORT)
    cfg, warnings = _load()
    check = _config(cfg, warnings)
    assert check.status == "WARN" and "켜지기는" in check.detail
    _write(p, app_config, settings__timezone="Nowhere/City")
    cfg, warnings = _load()
    assert _config(cfg, warnings).status == "FAIL"


# ------------------------------------------------------------ DB 이행


def test_v8_database_gains_comment_attempts(tmp_path: Path) -> None:
    import duckdb

    from nsm.store.db import SCHEMA_VERSION, Database

    p = tmp_path / "v8.duckdb"
    Database(p).close()
    raw = duckdb.connect(str(p))
    raw.execute("ALTER TABLE comments DROP COLUMN attempts")
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version VALUES (8)")
    raw.close()
    d = Database(p)
    cols = {
        r[0]
        for r in d.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name='comments'"
        )
    }
    assert "attempts" in cols and d.schema_version == SCHEMA_VERSION == 9
    d.close()


# ------------------------------------------------------------ 켤 때(run_job_once)


def test_run_job_once_starts_with_short_window(nsm_home, app_config, monkeypatch, caplog) -> None:
    """30분 창이 든 예전 설정이어도 한 줄 오류로 끝나지 않고 경고를 남긴 채 DB 열기까지 간다."""
    import nsm.runtime as rt

    class Reached(Exception):
        pass

    def stop(cfg):
        assert cfg.persona.active_hours[0].end == time(9, 30)
        raise Reached

    _write(nsm_home / "config.yaml", app_config, persona__active_hours=SHORT)
    monkeypatch.setattr(rt, "open_workspace_db", stop)
    with pytest.raises(Reached):
        rt.run_job_once("collect")
    assert "설정 경고" in caplog.text and "60분" in caplog.text


# ------------------------------------------------------------ 폐기 대체 실행(스케줄러)


def test_run_auto_is_not_manual(monkeypatch) -> None:
    from concurrent.futures import Future

    from nsm.engine import runner
    from nsm.scheduler.app import JobScheduler

    s = JobScheduler(lambda: None, set(runner.JOBS))
    seen: list = []
    monkeypatch.setattr(s, "_run", lambda name, **kw: seen.append((name, kw)) or "done")

    def now(fn) -> Future:
        f: Future = Future()
        f.set_result(fn())
        return f

    monkeypatch.setattr(s, "submit", now)
    assert s.run_auto("generate", prefix="폐기 대체 · ").result() == "done"
    assert seen == [("generate", {"prefix": "폐기 대체 · "})]  # manual 없음 = 하루 목표를 따른다


# ------------------------------------------------------------ 리뷰 반영


def test_live_config_keeps_startup_only_fields(tmp_path, app_config) -> None:
    """파일에서 dry_run·계정을 손으로 고친 뒤 다른 칸을 저장하면, 파일에는 손편집 값이 남고
    켜진 프로세스의 메모리는 켤 때 값을 지킨다(어댑터는 켤 때 만든 그대로라서)."""
    from nsm.config.store import live_config

    p = tmp_path / "config.yaml"
    old = app_config
    _write(p, old, settings__dry_run=not old.settings.dry_run, settings__accounts={"threads": "@x"})
    new = old.model_copy(
        update={"settings": old.settings.model_copy(update={"daily_cost_cap_usd": 2.5})}
    )
    merged = merge_save(old, new, p)
    live = live_config(merged, old, new)
    on_disk = load_config(p)
    assert on_disk.settings.dry_run is not old.settings.dry_run
    assert on_disk.settings.accounts == {"threads": "@x"}
    assert live.settings.dry_run is old.settings.dry_run
    assert live.settings.accounts == old.settings.accounts
    assert live.settings.daily_cost_cap_usd == 2.5 == on_disk.settings.daily_cost_cap_usd
    # 다음 저장도 메모리(live)와 견주므로 파일의 손편집 값은 계속 남는다
    again = live.model_copy(
        update={"persona": live.persona.model_copy(update={"enabled": not live.persona.enabled})}
    )
    merge_save(live, again, p)
    assert load_config(p).settings.accounts == {"threads": "@x"}


def test_whole_overwrite_keeps_backup_of_unreadable_file(tmp_path, app_config) -> None:
    p = tmp_path / "config.yaml"
    p.write_text("persona: [\n  # 고치는 중\n", encoding="utf-8")
    merge_save(app_config, app_config, p)
    bak = p.with_suffix(".yaml.bak")
    assert bak.exists() and "고치는 중" in bak.read_text("utf-8")
    assert load_config(p) == app_config


def test_merge_save_rewrites_old_webhook_keys(tmp_path, app_config) -> None:
    """⑦ C65: 옛 체크 키가 남은 파일 위에 저장하면 webhook_level만 남는다(별도 이행 스크립트 없음)."""
    p = tmp_path / "config.yaml"
    raw = app_config.model_dump(mode="json", exclude_none=True)
    raw["settings"].pop("webhook_level")
    raw["settings"].update(webhook_notifications=True, webhook_info=False)  # 0.4.53까지의 파일
    p.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    old = load_config(p)
    assert old.settings.webhook_level == "warn"
    new = old.model_copy(
        update={"settings": old.settings.model_copy(update={"daily_cost_cap_usd": 1.25})}
    )
    merge_save(old, new, p)
    on_disk = yaml.safe_load(p.read_text("utf-8"))["settings"]
    assert on_disk["webhook_level"] == "warn"
    assert "webhook_notifications" not in on_disk and "webhook_info" not in on_disk
