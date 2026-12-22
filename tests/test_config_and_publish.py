"""Behavioral tests for quotamon.config persistent settings and collector static SPA publishing."""

from __future__ import annotations

import io
import json
import os
import stat
from pathlib import Path

import pytest

from quotamon import collector, config, storage, wizard

pytestmark = pytest.mark.core


def test_config_roundtrip_preserves_unknown_keys_and_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg_path = tmp_path / ".config" / "quotamon" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"custom_user_key": "keep-me"}), encoding="utf-8")

    web_dir = tmp_path / "www" / "quotamon"
    web_dir.mkdir(parents=True, exist_ok=True)
    saved = config.save_config(
        config.QuotamonConfig(
            db_path=str(tmp_path / "custom.db"),
            spa_out=str(web_dir),
            spa_days=30.0,
            spa_mode="0644",
        ),
        cfg_path,
    )
    assert saved == cfg_path
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw["custom_user_key"] == "keep-me"

    loaded = config.load_config(cfg_path)
    assert loaded.db_path == str(tmp_path / "custom.db")
    assert loaded.spa_days == 30.0

    # Directory path normalizes to <dir>/index.html.
    monkeypatch.delenv("QUOTAMON_SPA_OUT", raising=False)
    out_p, days, _title, mode = config.resolve_spa_publish_settings(config_path=cfg_path)
    assert out_p == web_dir / "index.html"
    assert days == 30.0
    assert mode == 0o644

    # Env var overrides config.json.
    env_target = tmp_path / "env_spa.html"
    monkeypatch.setenv("QUOTAMON_SPA_OUT", str(env_target))
    out_p2, _, _, _ = config.resolve_spa_publish_settings(config_path=cfg_path)
    assert out_p2 == env_target

    # CLI flag overrides env var.
    cli_target = tmp_path / "cli_spa.html"
    out_p3, _, _, _ = config.resolve_spa_publish_settings(
        cli_spa_out=cli_target, config_path=cfg_path
    )
    assert out_p3 == cli_target

    # --no-spa-out disables publishing regardless of env/config.
    out_p4, _, _, _ = config.resolve_spa_publish_settings(
        cli_spa_out=cli_target, disable_spa_out=True, config_path=cfg_path
    )
    assert out_p4 is None

    # storage.resolve_db_path honors config.json when env vars are absent.
    monkeypatch.setenv("QUOTAMON_CONFIG", str(cfg_path))
    monkeypatch.delenv("QUOTAMON_DB", raising=False)
    monkeypatch.delenv("AGY_QUOTA_DB", raising=False)
    assert storage.resolve_db_path() == tmp_path / "custom.db"


def test_collector_auto_publishes_spa_from_config_with_readable_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "quota_history.db"
    cfg_path = tmp_path / "config.json"
    web_target = tmp_path / "web" / "quotamon" / "index.html"

    config.save_config(
        config.QuotamonConfig(spa_out=str(web_target), spa_mode="0644"),
        cfg_path,
    )
    monkeypatch.setenv("QUOTAMON_CONFIG", str(cfg_path))
    monkeypatch.delenv("QUOTAMON_SPA_OUT", raising=False)

    now_ts = 1_764_260_000.0
    monkeypatch.setattr(collector.time, "time", lambda: now_ts)
    monkeypatch.setattr(
        collector,
        "sample_host_agent_context",
        lambda: {
            "load_1m": 0.5,
            "active_agy_headless": 1,
            "active_agy_interactive": 0,
            "active_opencode": 0,
            "active_codex": 0,
            "active_kiro": 0,
            "active_aw_runner": 0,
            "active_models": [],
        },
    )
    monkeypatch.setattr(
        collector,
        "fetch_live_quota",
        lambda: (
            {
                "gemini-5h": {
                    "remaining_fraction": 0.80,
                    "reset_time": "2025-11-27T21:00:00Z",
                }
            },
            [],
            "agy-cli",
            42,
            None,
        ),
    )
    monkeypatch.setattr(
        collector,
        "fetch_live_credits",
        lambda: (500.0, "agy-cli", 25, None),
    )

    rc = collector.main(["--db", str(db_path), "collect", "--no-codex"])
    assert rc == 0
    assert web_target.is_file()
    html_text = web_target.read_text(encoding="utf-8")
    assert html_text.startswith("<!DOCTYPE html>")
    if os.name != "nt":
        assert stat.S_IMODE(web_target.stat().st_mode) == 0o644

    # --no-spa-out prevents rewriting when explicitly suppressed.
    old_mtime = web_target.stat().st_mtime_ns
    web_target.unlink()
    rc2 = collector.main(
        ["--db", str(db_path), "collect", "--no-codex", "--no-spa-out", "--force"]
    )
    assert rc2 == 0
    assert not web_target.exists()
    assert old_mtime > 0


def test_wizard_configures_and_publishes_web_spa_and_can_reconfigure_off(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / ".local" / "share" / "quotamon" / "quota_history.db"
    conn = storage.open_db(db_path)
    try:
        collector.record_poll(
            conn,
            ts_epoch=1_764_260_000.0,
            ok=True,
            source="agy-cli",
            buckets={
                "gemini-5h": {
                    "remaining_fraction": 0.90,
                    "reset_time": "2025-11-27T21:00:00Z",
                }
            },
        )
    finally:
        conn.close()

    web_dir = tmp_path / "www" / "quotamon"
    web_dir.mkdir(parents=True, exist_ok=True)
    probe = wizard.probe_environment(home_dir=tmp_path, check_systemd=False)

    out = io.StringIO()
    rc = wizard.run_wizard(
        probe=probe,
        interactive=False,
        assume_yes=True,
        no_timer=True,
        no_backfill=True,
        no_collect=True,
        install_launchers=False,
        spa_out=web_dir,
        out=out,
        no_color=True,
    )
    assert rc == 0
    published = web_dir / "index.html"
    assert published.is_file()
    cfg = config.load_config(Path(probe.config_path))
    assert cfg.spa_out == str(published)

    # Re-running wizard with --no-spa-out disables it cleanly in config.json.
    probe2 = wizard.probe_environment(home_dir=tmp_path, check_systemd=False)
    assert probe2.configured_spa_out == str(published)
    rc2 = wizard.run_wizard(
        probe=probe2,
        interactive=False,
        assume_yes=True,
        no_timer=True,
        no_backfill=True,
        no_collect=True,
        install_launchers=False,
        disable_spa_out=True,
        out=io.StringIO(),
        no_color=True,
    )
    assert rc2 == 0
    assert config.load_config(Path(probe2.config_path)).spa_out is None
