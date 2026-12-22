"""Behavioral tests for quotamon.wizard setup discovery, planning, migration, and UX."""

from __future__ import annotations

import io
import json
import plistlib
from pathlib import Path

import pytest

from quotamon import cli, collector, storage, wizard

pytestmark = pytest.mark.core


def _seed_legacy_db(db_path: Path, count: int = 3) -> None:
    conn = storage.open_db(db_path)
    try:
        for i in range(count):
            collector.record_poll(
                conn,
                ts_epoch=1_764_260_000.0 + i * 900.0,
                ok=True,
                source="agy-cli",
                buckets={
                    "gemini-5h": {
                        "remaining_fraction": 0.90 - 0.05 * i,
                        "reset_time": "2025-11-27T21:00:00Z",
                    }
                },
            )
    finally:
        conn.close()


def _make_probe(
    tmp_path: Path,
    *,
    legacy_polls: int = 0,
    primary_polls: int = 0,
    systemd_available: bool = True,
    systemd_legacy_active: bool = False,
    codex_rollouts: int = 0,
) -> wizard.EnvironmentProbe:
    home = tmp_path
    primary_db = home / ".local" / "share" / "quotamon" / "quota_history.db"
    legacy_db = home / ".local" / "share" / "agy-quota" / "quota_history.db"
    if legacy_polls > 0:
        _seed_legacy_db(legacy_db, legacy_polls)
    if primary_polls > 0:
        _seed_legacy_db(primary_db, primary_polls)

    codex_dir = home / ".codex" / "sessions"
    if codex_rollouts > 0:
        codex_dir.mkdir(parents=True, exist_ok=True)
        for i in range(codex_rollouts):
            (codex_dir / f"rollout-2026-01-0{i + 1}.jsonl").write_text("{}\n", encoding="utf-8")

    return wizard.EnvironmentProbe(
        python_executable="/usr/bin/python3",
        python_version="3.12.0",
        platform_name="linux",
        home_dir=str(home),
        local_bin_dir=str(home / ".local" / "bin"),
        local_bin_on_path=True,
        quotamon_bin=None,
        collector_bin=None,
        agy_bin="/usr/local/bin/agy",
        agy_cache_exists=False,
        agy_history_exists=False,
        codex_sessions_dir=str(codex_dir),
        codex_rollout_count=codex_rollouts,
        primary_db_path=str(primary_db),
        primary_db_exists=primary_db.is_file(),
        primary_db_polls=primary_polls,
        legacy_db_path=str(legacy_db),
        legacy_db_exists=legacy_db.is_file(),
        legacy_db_polls=legacy_polls,
        legacy_is_symlink_to_primary=False,
        systemd_available=systemd_available,
        systemd_quotamon_installed=False,
        systemd_quotamon_active=False,
        systemd_legacy_active=systemd_legacy_active,
        launchd_available=False,
        launchd_installed=False,
        crontab_available=True,
    )


def test_wizard_dry_run_makes_no_writes(tmp_path: Path) -> None:
    probe = _make_probe(tmp_path, legacy_polls=2, codex_rollouts=1)
    out = io.StringIO()
    rc = wizard.run_wizard(
        probe=probe,
        interactive=False,
        assume_yes=True,
        dry_run=True,
        out=out,
        no_color=True,
        width=90,
    )
    assert rc == 0
    text = out.getvalue()
    assert "Dry-Run Complete" in text
    assert "[DRY-RUN]" in text
    # Primary DB and systemd units must NOT be created in dry-run mode.
    assert not Path(probe.primary_db_path).exists()
    assert not (tmp_path / ".config" / "systemd" / "user" / "quotamon-collector.timer").exists()
    assert not (tmp_path / ".local" / "bin" / "quotamon").exists()


def test_wizard_interactive_migrates_legacy_db_installs_systemd_and_launchers(
    tmp_path: Path,
) -> None:
    probe = _make_probe(
        tmp_path,
        legacy_polls=4,
        systemd_available=True,
        systemd_legacy_active=True,
        codex_rollouts=2,
    )

    systemctl_calls: list[list[str]] = []
    collector_calls: list[list[str]] = []

    def fake_systemctl(args: list[str] | tuple[str, ...]) -> tuple[bool, str]:
        systemctl_calls.append(list(args))
        return True, "ok"

    def fake_collector(argv: list[str]) -> tuple[int, str]:
        collector_calls.append(list(argv))
        return 0, "simulated ok"

    # Interactive responses:
    # 1. Invalid storage choice "9" -> reprompt -> "1" (migrate legacy DB)
    # 2. Launchers? "y"
    # 3. Scheduler? "" (Enter -> default 1: systemd)
    # 4. Web SPA auto-publish? "1" (keep off)
    # 5. Backfill/collect? "1" (backfill + collect)
    # 6. One-off SPA? "n"
    # 7. Apply plan? "y"
    inp = io.StringIO("9\n1\ny\n\n1\n1\nn\ny\n")
    out = io.StringIO()

    rc = wizard.run_wizard(
        probe=probe,
        interactive=True,
        assume_yes=False,
        dry_run=False,
        out=out,
        inp=inp,
        force_color=True,
        width=92,
        run_systemctl=fake_systemctl,
        run_collector=fake_collector,
    )
    assert rc == 0

    rendered = out.getvalue()
    assert "Invalid selection" in rendered
    assert "quotamon Setup Complete" in rendered

    # Legacy DB moved cleanly with all 4 polls preserved and compatibility symlink created.
    primary_db = Path(probe.primary_db_path)
    legacy_dir = tmp_path / ".local" / "share" / "agy-quota"
    assert primary_db.is_file()
    assert legacy_dir.is_symlink()
    assert legacy_dir.resolve() == primary_db.parent.resolve()
    conn = storage.open_db_readonly(primary_db)
    try:
        row = conn.execute("SELECT COUNT(*) FROM polls").fetchone()
        assert row == (4,)
    finally:
        conn.close()

    # Systemd units written with canonical schedule and timeout, and systemctl invoked.
    unit_dir = tmp_path / ".config" / "systemd" / "user"
    svc = (unit_dir / "quotamon-collector.service").read_text(encoding="utf-8")
    tmr = (unit_dir / "quotamon-collector.timer").read_text(encoding="utf-8")
    assert "TimeoutStartSec=75" in svc
    assert "OnCalendar=*:0/15:00" in tmr
    assert ["daemon-reload"] in systemctl_calls
    assert ["enable", "--now", "quotamon-collector.timer"] in systemctl_calls
    assert ["disable", "--now", "agy-quota-collector.timer"] in systemctl_calls

    # Managed launchers written including quotamon-setup.
    for cmd_name, _, _ in wizard.MANAGED_LAUNCHERS:
        launcher = tmp_path / ".local" / "bin" / cmd_name
        assert launcher.is_file()
        assert "# managed-by: quotamon" in launcher.read_text(encoding="utf-8")

    # Backfill and initial collect both ran against the migrated primary DB.
    assert any("backfill" in argv and str(primary_db) in argv for argv in collector_calls)
    assert any("collect" in argv and str(primary_db) in argv for argv in collector_calls)


def test_wizard_cancel_aborts_before_any_write(tmp_path: Path) -> None:
    probe = _make_probe(tmp_path, systemd_available=False)
    inp = io.StringIO("q\n")
    out = io.StringIO()
    rc = wizard.run_wizard(
        probe=probe,
        interactive=True,
        out=out,
        inp=inp,
        no_color=True,
    )
    assert rc == 130
    assert "Setup Cancelled" in out.getvalue()
    assert not Path(probe.primary_db_path).exists()


def test_launchd_plist_generation_is_valid_xml(tmp_path: Path) -> None:
    raw = wizard.render_launchd_plist("/usr/local/bin/quotamon-collector", tmp_path)
    parsed = plistlib.loads(raw)
    assert parsed["Label"] == "com.quotamon.collector"
    assert parsed["StartInterval"] == 900
    assert parsed["RunAtLoad"] is True
    assert parsed["ProgramArguments"] == [
        "/usr/local/bin/quotamon-collector",
        "collect",
        "--quiet",
    ]


def test_cli_setup_subcommand_dispatches_and_emits_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_probe = _make_probe(tmp_path, systemd_available=False)
    monkeypatch.setattr(wizard, "probe_environment", lambda: fake_probe)

    rc = cli.main(["setup", "--dry-run", "--yes", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["choices"]["db_path"] == str(fake_probe.primary_db_path)
    assert any(r["status"] == "DRY-RUN" for r in payload["results"])
