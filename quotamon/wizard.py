"""Interactive walk-through setup and installation wizard for quotamon.

Architecture separates pure environment probing, installation plan generation,
and idempotent execution from framed terminal UI rendering (``quotamon.ui``),
so every path can be exercised deterministically in behavioral tests as well as
interactively in a terminal.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TextIO

from quotamon import codex_provider, collector, config, spa, storage, ui

WIZARD_STEPS: tuple[str, ...] = (
    "Discover",
    "Storage",
    "Collector",
    "Web SPA",
    "Sync",
    "Apply",
)

MANAGED_LAUNCHERS: tuple[tuple[str, str, str], ...] = (
    ("quotamon", "quotamon.cli", "main"),
    ("quotamon-collector", "quotamon.collector", "main"),
    ("quotamon-setup", "quotamon.wizard", "main"),
    ("agy-quota", "quotamon.cli", "main_agy"),
    ("gemini-quota", "quotamon.cli", "main_agy"),
    ("codex-quota", "quotamon.cli", "main_codex"),
    ("agy-quota-collector", "quotamon.collector", "main"),
)


@dataclass(frozen=True)
class EnvironmentProbe:
    """Read-only snapshot of the current host environment for setup decisions."""

    python_executable: str
    python_version: str
    platform_name: str
    home_dir: str
    local_bin_dir: str
    local_bin_on_path: bool
    quotamon_bin: str | None
    collector_bin: str | None
    agy_bin: str | None
    agy_cache_exists: bool
    agy_history_exists: bool
    codex_sessions_dir: str
    codex_rollout_count: int
    primary_db_path: str
    primary_db_exists: bool
    primary_db_polls: int
    legacy_db_path: str
    legacy_db_exists: bool
    legacy_db_polls: int
    legacy_is_symlink_to_primary: bool
    systemd_available: bool
    systemd_quotamon_installed: bool
    systemd_quotamon_active: bool
    systemd_legacy_active: bool
    launchd_available: bool
    launchd_installed: bool
    crontab_available: bool
    config_path: str = ""
    config_exists: bool = False
    configured_db_path: str | None = None
    configured_spa_out: str | None = None


@dataclass(frozen=True)
class WizardChoices:
    """Resolved installation choices ready for plan generation."""

    db_action: str  # "use_primary" | "migrate_legacy" | "keep_legacy" | "custom"
    db_path: Path
    install_launchers: bool
    scheduler_action: str  # "systemd" | "launchd" | "cron_hint" | "skip"
    run_backfill: bool
    run_initial_collect: bool
    spa_out_path: Path | None = None
    generate_spa_path: Path | None = None


@dataclass(frozen=True)
class PlanAction:
    """One explicit mutation or verification step shown before execution."""

    action_id: str
    title: str
    detail: str
    target_path: str | None = None


@dataclass(frozen=True)
class ActionResult:
    """Outcome of executing one ``PlanAction``."""

    action_id: str
    title: str
    status: str  # "OK" | "SKIP" | "WARN" | "FAIL" | "DRY-RUN"
    tone: str
    detail: str


def _display_path(path: str | Path, home: Path | None = None) -> str:
    """Format paths cleanly with ``~`` when inside the user's home directory."""
    p = Path(path)
    base = Path.home() if home is None else home
    try:
        rel = p.relative_to(base)
        return f"~/{rel}" if str(rel) != "." else "~"
    except ValueError:
        return str(p)


def _count_db_polls(db_path: Path) -> int:
    if not db_path.is_file():
        return 0
    try:
        conn = storage.open_db_readonly(db_path)
        try:
            row = conn.execute("SELECT COUNT(*) FROM polls").fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return 0


def _systemctl_ok(args: Sequence[str]) -> tuple[bool, str]:
    if not shutil.which("systemctl"):
        return False, ""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        return proc.returncode == 0, (proc.stdout or proc.stderr or "").strip()
    except (OSError, subprocess.SubprocessError):
        return False, ""


def _path_contains(target_dir: Path) -> bool:
    raw = os.environ.get("PATH", "")
    if not raw:
        return False
    try:
        resolved_target = target_dir.resolve()
    except OSError:
        resolved_target = target_dir
    for entry in raw.split(os.pathsep):
        if not entry.strip():
            continue
        cand = Path(entry).expanduser()
        if cand == target_dir:
            return True
        with contextlib.suppress(OSError):
            if cand.resolve() == resolved_target:
                return True
    return False


def probe_environment(
    *,
    home_dir: Path | None = None,
    codex_dir: Path | None = None,
    check_systemd: bool = True,
) -> EnvironmentProbe:
    """Inspect the host environment without modifying any files."""
    home = Path.home() if home_dir is None else Path(home_dir)
    local_bin = home / ".local" / "bin"

    quotamon_bin = shutil.which("quotamon")
    if not quotamon_bin and (local_bin / "quotamon").is_file():
        quotamon_bin = str(local_bin / "quotamon")

    collector_bin = shutil.which("quotamon-collector")
    if not collector_bin and (local_bin / "quotamon-collector").is_file():
        collector_bin = str(local_bin / "quotamon-collector")

    agy_bin = shutil.which("agy")
    if not agy_bin:
        cand = local_bin / "agy"
        if cand.is_file() and os.access(cand, os.X_OK):
            agy_bin = str(cand)

    agy_dir = home / ".gemini" / "antigravity-cli"
    agy_cache_exists = (agy_dir / "last_quota.json").is_file()
    agy_history_exists = (agy_dir / "quota_history.json").is_file()

    resolved_codex = (
        codex_provider.resolve_codex_sessions_dir(codex_dir)
        if codex_dir is not None
        else (
            codex_provider.resolve_codex_sessions_dir()
            if home_dir is None
            else home / ".codex" / "sessions"
        )
    )
    codex_rollout_count = (
        len(list(resolved_codex.rglob("rollout-*.jsonl")))
        if resolved_codex.is_dir()
        else 0
    )

    primary_db = home / ".local" / "share" / "quotamon" / "quota_history.db"
    legacy_dir = home / ".local" / "share" / "agy-quota"
    legacy_db = legacy_dir / "quota_history.db"

    primary_exists = primary_db.is_file()
    legacy_exists = legacy_db.is_file()
    legacy_same = False
    if primary_exists and legacy_exists:
        with contextlib.suppress(OSError):
            legacy_same = legacy_db.resolve() == primary_db.resolve()

    primary_polls = _count_db_polls(primary_db) if primary_exists else 0
    legacy_polls = (
        primary_polls
        if legacy_same
        else (_count_db_polls(legacy_db) if legacy_exists else 0)
    )

    plat = sys.platform
    systemd_unit_dir = home / ".config" / "systemd" / "user"
    systemd_quotamon_installed = (
        (systemd_unit_dir / "quotamon-collector.service").is_file()
        and (systemd_unit_dir / "quotamon-collector.timer").is_file()
    )

    systemd_available = False
    systemd_quotamon_active = False
    systemd_legacy_active = False
    if check_systemd and plat.startswith("linux"):
        systemd_available, _ = _systemctl_ok(["show-environment"])
        if systemd_available:
            systemd_quotamon_active, _ = _systemctl_ok(
                ["is-active", "quotamon-collector.timer"]
            )
            systemd_legacy_active, _ = _systemctl_ok(
                ["is-active", "agy-quota-collector.timer"]
            )

    launchd_available = plat == "darwin" and bool(shutil.which("launchctl"))
    launchd_plist = (
        home / "Library" / "LaunchAgents" / "com.quotamon.collector.plist"
    )
    launchd_installed = launchd_plist.is_file()
    crontab_available = bool(shutil.which("crontab"))

    cfg_path = config.default_config_path(home_dir=home if home_dir is not None else None)
    cfg = config.load_config(cfg_path)

    return EnvironmentProbe(
        python_executable=sys.executable,
        python_version=(
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        ),
        platform_name=plat,
        home_dir=str(home),
        local_bin_dir=str(local_bin),
        local_bin_on_path=_path_contains(local_bin),
        quotamon_bin=quotamon_bin,
        collector_bin=collector_bin,
        agy_bin=agy_bin,
        agy_cache_exists=agy_cache_exists,
        agy_history_exists=agy_history_exists,
        codex_sessions_dir=str(resolved_codex),
        codex_rollout_count=codex_rollout_count,
        primary_db_path=str(primary_db),
        primary_db_exists=primary_exists,
        primary_db_polls=primary_polls,
        legacy_db_path=str(legacy_db),
        legacy_db_exists=legacy_exists,
        legacy_db_polls=legacy_polls,
        legacy_is_symlink_to_primary=legacy_same,
        systemd_available=systemd_available,
        systemd_quotamon_installed=systemd_quotamon_installed,
        systemd_quotamon_active=systemd_quotamon_active,
        systemd_legacy_active=systemd_legacy_active,
        launchd_available=launchd_available,
        launchd_installed=launchd_installed,
        crontab_available=crontab_available,
        config_path=str(cfg_path),
        config_exists=cfg_path.is_file(),
        configured_db_path=cfg.db_path,
        configured_spa_out=cfg.spa_out,
    )


def default_choices_from_probe(
    probe: EnvironmentProbe,
    *,
    custom_db: str | Path | None = None,
    no_timer: bool = False,
    no_backfill: bool = False,
    no_collect: bool = False,
    install_launchers: bool | None = None,
    spa_out: str | Path | None = None,
    disable_spa_out: bool = False,
    spa_path: Path | None = None,
) -> WizardChoices:
    """Derive safe recommended ``WizardChoices`` from an ``EnvironmentProbe``."""
    if custom_db:
        db_action = "custom"
        db_path = Path(custom_db).expanduser()
    elif probe.configured_db_path:
        db_action = "custom"
        db_path = Path(probe.configured_db_path).expanduser()
    elif probe.legacy_db_exists and not probe.primary_db_exists:
        db_action = "migrate_legacy"
        db_path = Path(probe.primary_db_path)
    else:
        db_action = "use_primary"
        db_path = Path(probe.primary_db_path)

    if install_launchers is None:
        need_launchers = not bool(probe.quotamon_bin and probe.collector_bin)
    else:
        need_launchers = install_launchers

    if no_timer:
        scheduler_action = "skip"
    elif probe.systemd_available:
        scheduler_action = "systemd"
    elif probe.launchd_available:
        scheduler_action = "launchd"
    elif probe.crontab_available:
        scheduler_action = "cron_hint"
    else:
        scheduler_action = "skip"

    if disable_spa_out:
        resolved_spa_out: Path | None = None
    elif spa_out is not None and str(spa_out).strip():
        resolved_spa_out = config.normalize_spa_out_path(spa_out)
    elif probe.configured_spa_out:
        resolved_spa_out = config.normalize_spa_out_path(probe.configured_spa_out)
    else:
        resolved_spa_out = None

    has_backfill_sources = probe.agy_history_exists or probe.codex_rollout_count > 0
    has_live_sources = bool(probe.agy_bin) or probe.codex_rollout_count > 0

    return WizardChoices(
        db_action=db_action,
        db_path=db_path,
        install_launchers=need_launchers,
        scheduler_action=scheduler_action,
        run_backfill=(not no_backfill) and has_backfill_sources,
        run_initial_collect=(not no_collect) and has_live_sources,
        spa_out_path=resolved_spa_out,
        generate_spa_path=spa_path,
    )


def render_systemd_service(collector_exec: str) -> str:
    """Return canonical systemd user service unit content."""
    return (
        "[Unit]\n"
        "Description=quotamon background quota collector (Antigravity + Codex)\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={collector_exec} collect --quiet\n"
        "TimeoutStartSec=75\n"
        "Nice=10\n"
        "IOSchedulingClass=idle\n"
    )


def render_systemd_timer() -> str:
    """Return canonical systemd user timer unit content."""
    return (
        "[Unit]\n"
        "Description=Run quotamon quota collector every 15 minutes (24/7)\n\n"
        "[Timer]\n"
        "OnCalendar=*:0/15:00\n"
        "RandomizedDelaySec=60s\n"
        "OnBootSec=30s\n"
        "AccuracySec=5s\n"
        "Persistent=true\n"
        "Unit=quotamon-collector.service\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_launchd_plist(collector_exec: str, log_dir: Path) -> bytes:
    """Return macOS launchd LaunchAgent plist XML bytes."""
    payload = {
        "Label": "com.quotamon.collector",
        "ProgramArguments": [collector_exec, "collect", "--quiet"],
        "StartInterval": 900,
        "RunAtLoad": True,
        "StandardOutPath": str(log_dir / "collector.log"),
        "StandardErrorPath": str(log_dir / "collector.err.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML)


def _resolve_collector_exec(probe: EnvironmentProbe, choices: WizardChoices) -> str:
    local_bin = Path(probe.local_bin_dir)
    if choices.install_launchers:
        return str(local_bin / "quotamon-collector")
    if probe.collector_bin:
        return probe.collector_bin
    return f"{probe.python_executable} -m quotamon.collector"


def build_install_plan(
    probe: EnvironmentProbe,
    choices: WizardChoices,
) -> list[PlanAction]:
    """Compute the exact ordered list of setup actions prior to any disk mutation."""
    home = Path(probe.home_dir)
    actions: list[PlanAction] = []

    if choices.install_launchers:
        actions.append(
            PlanAction(
                action_id="install_launchers",
                title="Install CLI launchers",
                detail=(
                    f"Write managed entrypoints ({len(MANAGED_LAUNCHERS)} commands) into "
                    f"{_display_path(probe.local_bin_dir, home)} using {_display_path(probe.python_executable, home)}"
                ),
                target_path=probe.local_bin_dir,
            )
        )

    if choices.db_action == "migrate_legacy":
        actions.append(
            PlanAction(
                action_id="migrate_legacy_db",
                title="Migrate legacy SQLite database",
                detail=(
                    f"Checkpoint WAL, verify integrity, move {_display_path(probe.legacy_db_path, home)} "
                    f"({probe.legacy_db_polls} polls) to {_display_path(choices.db_path, home)}, "
                    "and link ~/.local/share/agy-quota -> quotamon"
                ),
                target_path=str(choices.db_path),
            )
        )
    elif not choices.db_path.is_file():
        actions.append(
            PlanAction(
                action_id="init_db",
                title="Initialize SQLite database",
                detail=(
                    f"Create WAL database and schema at {_display_path(choices.db_path, home)} "
                    "(directory 0700, file 0600)"
                ),
                target_path=str(choices.db_path),
            )
        )

    collector_exec = _resolve_collector_exec(probe, choices)
    if choices.scheduler_action == "systemd":
        unit_dir = home / ".config" / "systemd" / "user"
        legacy_note = (
            " and disable legacy agy-quota-collector.timer"
            if probe.systemd_legacy_active
            else ""
        )
        actions.append(
            PlanAction(
                action_id="install_systemd",
                title="Configure systemd user timer",
                detail=(
                    f"Write quotamon-collector.service and quotamon-collector.timer in "
                    f"{_display_path(unit_dir, home)} (every 15m){legacy_note}, then enable timer"
                ),
                target_path=str(unit_dir),
            )
        )
    elif choices.scheduler_action == "launchd":
        plist_path = (
            home / "Library" / "LaunchAgents" / "com.quotamon.collector.plist"
        )
        actions.append(
            PlanAction(
                action_id="install_launchd",
                title="Configure macOS launchd agent",
                detail=(
                    f"Write {_display_path(plist_path, home)} (every 15m) and load via launchctl"
                ),
                target_path=str(plist_path),
            )
        )
    elif choices.scheduler_action == "cron_hint":
        actions.append(
            PlanAction(
                action_id="cron_hint",
                title="Prepare cron schedule command",
                detail=f"Print ready-to-paste crontab entry for: */15 * * * * {collector_exec} collect --quiet",
            )
        )

    if choices.run_backfill:
        sources: list[str] = []
        if probe.agy_history_exists:
            sources.append("Antigravity history")
        if probe.codex_rollout_count > 0:
            sources.append(f"{probe.codex_rollout_count} Codex session logs")
        src_desc = " + ".join(sources) if sources else "local provider logs"
        actions.append(
            PlanAction(
                action_id="backfill",
                title="Backfill historical quota logs",
                detail=f"Import {src_desc} into {_display_path(choices.db_path, home)} (idempotent)",
                target_path=str(choices.db_path),
            )
        )

    if choices.run_initial_collect:
        actions.append(
            PlanAction(
                action_id="initial_collect",
                title="Collect initial quota snapshot",
                detail=f"Run one collection pass into {_display_path(choices.db_path, home)} to verify setup",
                target_path=str(choices.db_path),
            )
        )

    if choices.generate_spa_path is not None:
        actions.append(
            PlanAction(
                action_id="generate_spa",
                title="Generate offline HTML explorer",
                detail=f"Build zero-CDN Single-Page Application at {_display_path(choices.generate_spa_path, home)}",
                target_path=str(choices.generate_spa_path),
            )
        )

    desired_cfg_db = str(choices.db_path) if choices.db_action == "custom" else None
    desired_cfg_spa = (
        str(choices.spa_out_path) if choices.spa_out_path is not None else None
    )
    cfg_changed = (
        desired_cfg_db != probe.configured_db_path
        or desired_cfg_spa != probe.configured_spa_out
    )
    cfg_path = (
        Path(probe.config_path)
        if probe.config_path
        else config.default_config_path(home_dir=home)
    )
    if cfg_changed:
        spa_note = (
            f"spa_out={_display_path(desired_cfg_spa, home)}"
            if desired_cfg_spa
            else "spa_out=disabled"
        )
        db_note = (
            f", db_path={_display_path(desired_cfg_db, home)}"
            if desired_cfg_db
            else ""
        )
        actions.append(
            PlanAction(
                action_id="save_config",
                title="Save persistent user configuration",
                detail=f"Update {_display_path(cfg_path, home)} ({spa_note}{db_note})",
                target_path=str(cfg_path),
            )
        )

    if choices.spa_out_path is not None:
        actions.append(
            PlanAction(
                action_id="publish_spa",
                title="Publish static HTML explorer",
                detail=(
                    f"Atomically write {_display_path(choices.spa_out_path, home)} "
                    "(mode 0644; refreshed on every 15-minute collect)"
                ),
                target_path=str(choices.spa_out_path),
            )
        )

    return actions


def _write_managed_launchers(local_bin: Path, python_exec: str) -> int:
    local_bin.mkdir(parents=True, exist_ok=True)
    written = 0
    for cmd_name, mod_name, fn_name in MANAGED_LAUNCHERS:
        target = local_bin / cmd_name
        content = (
            f"#!{python_exec}\n"
            "# managed-by: quotamon\n"
            f"from {mod_name} import {fn_name}\n\n"
            'if __name__ == "__main__":\n'
            f"    raise SystemExit({fn_name}())\n"
        )
        if target.is_file():
            with contextlib.suppress(OSError):
                if target.read_text(encoding="utf-8") == content:
                    continue
        target.write_text(content, encoding="utf-8")
        if os.name != "nt":
            target.chmod(0o755)
        written += 1
    return written


def _migrate_legacy_database(
    probe: EnvironmentProbe,
    target_db: Path,
    *,
    run_systemctl: Callable[[Sequence[str]], tuple[bool, str]] = _systemctl_ok,
) -> tuple[str, str, str]:
    legacy_db = Path(probe.legacy_db_path)
    legacy_dir = legacy_db.parent
    if not legacy_db.is_file():
        return "SKIP", "skip", "Legacy database not found; nothing to migrate."
    if target_db.is_file():
        with contextlib.suppress(OSError):
            if legacy_db.resolve() == target_db.resolve():
                return "OK", "ok", "Legacy database already linked to primary path."
        return "WARN", "warn", f"Primary database already exists at {target_db}; skipped overwrite."

    if probe.systemd_legacy_active:
        run_systemctl(["disable", "--now", "agy-quota-collector.timer"])

    # Checkpoint WAL and verify SQLite integrity before moving.
    conn = sqlite3.connect(str(legacy_db), timeout=15.0)
    try:
        before_row = conn.execute("SELECT COUNT(*) FROM polls").fetchone()
        before_count = int(before_row[0]) if before_row else 0
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()
        if not integrity or str(integrity[0]).lower() != "ok":
            return "FAIL", "fail", f"SQLite integrity check failed before move: {integrity}"
    finally:
        conn.close()

    target_db.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(target_db.parent, 0o700)

    shutil.move(str(legacy_db), str(target_db))
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{legacy_db}{suffix}")
        if sidecar.exists():
            shutil.move(str(sidecar), str(Path(f"{target_db}{suffix}")))

    lock_file = legacy_dir / "collector.lock"
    with contextlib.suppress(OSError):
        if lock_file.exists():
            lock_file.unlink()

    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(target_db, 0o600)

    # Create compatibility symlink if legacy directory is now empty and shares parent dir.
    symlink_note = ""
    if legacy_dir.is_dir() and not any(legacy_dir.iterdir()):
        with contextlib.suppress(OSError):
            legacy_dir.rmdir()
            if legacy_dir.parent == target_db.parent.parent:
                os.symlink(target_db.parent.name, legacy_dir)
                symlink_note = f" and linked {legacy_dir.name} -> {target_db.parent.name}"

    after_count = _count_db_polls(target_db)
    if after_count != before_count:
        return (
            "FAIL",
            "fail",
            f"Poll count mismatch after move (before={before_count}, after={after_count}).",
        )
    return "OK", "ok", f"Moved {after_count} polls safely (WAL checkpointed, integrity ok{symlink_note})."


def _install_systemd_units(
    probe: EnvironmentProbe,
    choices: WizardChoices,
    *,
    run_systemctl: Callable[[Sequence[str]], tuple[bool, str]] = _systemctl_ok,
) -> tuple[str, str, str]:
    home = Path(probe.home_dir)
    unit_dir = home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)

    collector_exec = _resolve_collector_exec(probe, choices)
    if collector_exec.startswith(str(home) + "/"):
        collector_exec_unit = "%h/" + collector_exec[len(str(home)) + 1 :]
    else:
        collector_exec_unit = collector_exec

    svc_path = unit_dir / "quotamon-collector.service"
    tmr_path = unit_dir / "quotamon-collector.timer"
    svc_text = render_systemd_service(collector_exec_unit)
    tmr_text = render_systemd_timer()

    changed = False
    for path, content in ((svc_path, svc_text), (tmr_path, tmr_text)):
        if not path.is_file() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
            changed = True

    if probe.systemd_legacy_active:
        run_systemctl(["disable", "--now", "agy-quota-collector.timer"])
        for old_name in ("agy-quota-collector.service", "agy-quota-collector.timer"):
            old_path = unit_dir / old_name
            with contextlib.suppress(OSError):
                if old_path.is_file():
                    old_path.unlink()

    if not probe.systemd_available:
        return (
            "WARN",
            "warn",
            "Wrote unit files, but systemctl --user is unavailable; enable manually later.",
        )

    ok_reload, err_reload = run_systemctl(["daemon-reload"])
    if not ok_reload:
        return "FAIL", "fail", f"systemctl --user daemon-reload failed: {err_reload}"

    ok_en, err_en = run_systemctl(["enable", "--now", "quotamon-collector.timer"])
    if not ok_en:
        return "FAIL", "fail", f"Failed to enable quotamon-collector.timer: {err_en}"

    state_note = "updated and enabled" if changed else "already up to date and active"
    return "OK", "ok", f"quotamon-collector.timer is {state_note} (15-minute schedule)."


def _install_launchd_agent(
    probe: EnvironmentProbe,
    choices: WizardChoices,
) -> tuple[str, str, str]:
    home = Path(probe.home_dir)
    agents_dir = home / "Library" / "LaunchAgents"
    log_dir = home / ".local" / "share" / "quotamon"
    agents_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    collector_exec = _resolve_collector_exec(probe, choices)
    plist_path = agents_dir / "com.quotamon.collector.plist"
    plist_bytes = render_launchd_plist(collector_exec, log_dir)
    plist_path.write_bytes(plist_bytes)

    if not probe.launchd_available:
        return "OK", "ok", f"Wrote {plist_path} (launchctl unavailable in this environment)."

    try:
        subprocess.run(
            ["launchctl", "unload", str(plist_path)],
            capture_output=True,
            timeout=5.0,
            check=False,
        )
        proc = subprocess.run(
            ["launchctl", "load", "-w", str(plist_path)],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return "WARN", "warn", f"Wrote plist, but launchctl load returned: {err}"
    except (OSError, subprocess.SubprocessError) as exc:
        return "WARN", "warn", f"Wrote plist, but launchctl failed: {exc}"
    return "OK", "ok", "Loaded com.quotamon.collector (every 15 minutes)."


def _run_collector_subcommand(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err_buf):
        rc = collector.main(argv)
    combined = (buf.getvalue() + "\n" + err_buf.getvalue()).strip()
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    summary = " | ".join(lines[:3]) if lines else f"exit {rc}"
    return rc, summary


def execute_install_plan(
    plan: Sequence[PlanAction],
    probe: EnvironmentProbe,
    choices: WizardChoices,
    *,
    dry_run: bool = False,
    on_result: Callable[[ActionResult], None] | None = None,
    run_systemctl: Callable[[Sequence[str]], tuple[bool, str]] = _systemctl_ok,
    run_collector: Callable[[list[str]], tuple[int, str]] = _run_collector_subcommand,
) -> list[ActionResult]:
    """Execute an ordered ``PlanAction`` list, emitting structured per-step results."""
    results: list[ActionResult] = []
    home = Path(probe.home_dir)

    for action in plan:
        if dry_run:
            res = ActionResult(
                action_id=action.action_id,
                title=action.title,
                status="DRY-RUN",
                tone="info",
                detail=action.detail,
            )
            results.append(res)
            if on_result:
                on_result(res)
            continue

        if action.action_id == "install_launchers":
            written = _write_managed_launchers(
                Path(probe.local_bin_dir), probe.python_executable
            )
            detail = (
                f"Installed {written} launcher(s) in {_display_path(probe.local_bin_dir, home)}."
                if written > 0
                else f"All {len(MANAGED_LAUNCHERS)} launchers already up to date."
            )
            res = ActionResult(action.action_id, action.title, "OK", "ok", detail)

        elif action.action_id == "migrate_legacy_db":
            st, tone, detail = _migrate_legacy_database(
                probe, choices.db_path, run_systemctl=run_systemctl
            )
            res = ActionResult(action.action_id, action.title, st, tone, detail)

        elif action.action_id == "init_db":
            conn = storage.open_db(choices.db_path)
            conn.close()
            res = ActionResult(
                action.action_id,
                action.title,
                "OK",
                "ok",
                f"Initialized {_display_path(choices.db_path, home)} (schema v{storage.SCHEMA_VERSION}).",
            )

        elif action.action_id == "install_systemd":
            st, tone, detail = _install_systemd_units(
                probe, choices, run_systemctl=run_systemctl
            )
            res = ActionResult(action.action_id, action.title, st, tone, detail)

        elif action.action_id == "install_launchd":
            st, tone, detail = _install_launchd_agent(probe, choices)
            res = ActionResult(action.action_id, action.title, st, tone, detail)

        elif action.action_id == "cron_hint":
            collector_exec = _resolve_collector_exec(probe, choices)
            res = ActionResult(
                action.action_id,
                action.title,
                "OK",
                "info",
                f"Add to crontab -e: */15 * * * * {collector_exec} collect --quiet",
            )

        elif action.action_id == "backfill":
            rc, summary = run_collector(
                ["--db", str(choices.db_path), "backfill", "--codex-dir", probe.codex_sessions_dir]
            )
            if rc == 0:
                res = ActionResult(action.action_id, action.title, "OK", "ok", summary)
            else:
                res = ActionResult(action.action_id, action.title, "WARN", "warn", summary)

        elif action.action_id == "initial_collect":
            rc, summary = run_collector(
                ["--db", str(choices.db_path), "collect", "--codex-dir", probe.codex_sessions_dir]
            )
            if rc == 0:
                res = ActionResult(action.action_id, action.title, "OK", "ok", summary)
            else:
                res = ActionResult(action.action_id, action.title, "WARN", "warn", summary)

        elif action.action_id == "generate_spa":
            assert choices.generate_spa_path is not None
            rc, summary = run_collector(
                ["--db", str(choices.db_path), "spa", "-o", str(choices.generate_spa_path)]
            )
            if rc == 0:
                res = ActionResult(action.action_id, action.title, "OK", "ok", summary)
            else:
                res = ActionResult(action.action_id, action.title, "WARN", "warn", summary)

        elif action.action_id == "save_config":
            cfg_path = (
                Path(probe.config_path)
                if probe.config_path
                else config.default_config_path(home_dir=home)
            )
            existing_cfg = config.load_config(cfg_path)
            new_cfg = config.QuotamonConfig(
                db_path=str(choices.db_path) if choices.db_action == "custom" else None,
                spa_out=(
                    str(choices.spa_out_path)
                    if choices.spa_out_path is not None
                    else None
                ),
                spa_days=existing_cfg.spa_days,
                spa_title=existing_cfg.spa_title,
                spa_mode=existing_cfg.spa_mode,
            )
            saved_path = config.save_config(new_cfg, cfg_path)
            spa_msg = (
                f"spa_out -> {_display_path(choices.spa_out_path, home)}"
                if choices.spa_out_path is not None
                else "spa_out disabled"
            )
            res = ActionResult(
                action.action_id,
                action.title,
                "OK",
                "ok",
                f"Saved {_display_path(saved_path, home)} ({spa_msg}).",
            )

        elif action.action_id == "publish_spa":
            assert choices.spa_out_path is not None
            cfg_path = (
                Path(probe.config_path)
                if probe.config_path
                else config.default_config_path(home_dir=home)
            )
            cfg = config.load_config(cfg_path)
            file_mode = config.parse_octal_mode(cfg.spa_mode)
            dir_mode = 0o755 if (file_mode & 0o044) else None
            try:
                info = spa.write_spa_from_db(
                    choices.db_path,
                    choices.spa_out_path,
                    days=cfg.spa_days,
                    title=cfg.spa_title or config.DEFAULT_SPA_TITLE,
                    file_mode=file_mode,
                    dir_mode=dir_mode,
                )
                size_kib = float(info["bytes"]) / 1024.0
                res = ActionResult(
                    action.action_id,
                    action.title,
                    "OK",
                    "ok",
                    (
                        f"Published {_display_path(choices.spa_out_path, home)} "
                        f"({size_kib:.1f} KiB, {info['ok_polls']} polls, mode {file_mode:04o})."
                    ),
                )
            except (OSError, sqlite3.Error, ValueError) as exc:
                res = ActionResult(
                    action.action_id,
                    action.title,
                    "FAIL",
                    "fail",
                    f"Could not write {_display_path(choices.spa_out_path, home)}: {exc}",
                )

        else:
            res = ActionResult(
                action.action_id,
                action.title,
                "SKIP",
                "skip",
                "No handler registered for action.",
            )

        results.append(res)
        if on_result:
            on_result(res)

    return results


def _build_statusbar_meta(
    probe: EnvironmentProbe,
    db_path: Path | None = None,
) -> list[tuple[str, str, str]]:
    home = Path(probe.home_dir)
    agy_pill = ("agy", "ready", "ok") if probe.agy_bin else ("agy", "missing", "warn")
    codex_pill = (
        ("codex", f"{probe.codex_rollout_count} logs", "ok")
        if probe.codex_rollout_count > 0
        else ("codex", "no logs", "muted")
    )
    target_db = db_path if db_path is not None else Path(probe.primary_db_path)
    db_disp = _display_path(target_db, home)
    db_pill = ("db", target_db.name if len(db_disp) > 28 else db_disp, "meta")
    if probe.systemd_available:
        sched = ("timer", "systemd", "ok" if probe.systemd_quotamon_active else "info")
    elif probe.launchd_available:
        sched = ("timer", "launchd", "ok" if probe.launchd_installed else "info")
    elif probe.crontab_available:
        sched = ("timer", "cron", "info")
    else:
        sched = ("timer", "manual", "muted")
    return [agy_pill, codex_pill, db_pill, sched]


def _prompt_option(
    *,
    theme: ui.TerminalTheme,
    out: TextIO,
    inp: TextIO,
    num_options: int,
    default_index: int,
    allow_custom_hint: str = "",
) -> int | None:
    """Prompt for a 1-based option index, returning None on cancel (q / EOF)."""
    hint = f"Enter 1-{num_options} (press Enter for Option {default_index}, or q to cancel)."
    if allow_custom_hint:
        hint = f"{hint} {allow_custom_hint}"
    out.write(f"  {theme.fg(hint, ui.COLOR_TEXT_MUTED)}\n")
    prompt_arrow = "\u25b8" if theme.unicode else ">"
    while True:
        out.write(f"  {theme.fg(prompt_arrow, ui.COLOR_TEXT_ACCENT, bold=True)} Choice [{default_index}]: ")
        out.flush()
        raw = inp.readline()
        if raw == "":
            return None
        choice = raw.strip().lower()
        if choice == "":
            return default_index
        if choice in ("q", "quit", "exit", "cancel"):
            return None
        if choice.isdigit():
            val = int(choice)
            if 1 <= val <= num_options:
                return val
        out.write(
            ui.render_step_feedback(
                theme,
                status="WARN",
                tone="warn",
                label="Invalid selection",
                detail=f"Enter a number between 1 and {num_options}, Enter for {default_index}, or q to cancel.",
            )
            + "\n"
        )


def _prompt_yes_no(
    *,
    theme: ui.TerminalTheme,
    out: TextIO,
    inp: TextIO,
    label: str,
    default: bool = True,
) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    prompt_arrow = "\u25b8" if theme.unicode else ">"
    while True:
        out.write(
            f"  {theme.fg(prompt_arrow, ui.COLOR_TEXT_ACCENT, bold=True)} {theme.bold(label)} {suffix}: "
        )
        out.flush()
        raw = inp.readline()
        if raw == "":
            return False
        ans = raw.strip().lower()
        if ans == "":
            return default
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no", "q", "quit", "cancel"):
            return False
        out.write(
            ui.render_step_feedback(
                theme,
                status="WARN",
                tone="warn",
                label="Please enter y or n",
            )
            + "\n"
        )


def _prompt_text(
    *,
    theme: ui.TerminalTheme,
    out: TextIO,
    inp: TextIO,
    label: str,
    default: str,
) -> str | None:
    prompt_arrow = "\u25b8" if theme.unicode else ">"
    out.write(
        f"  {theme.fg(prompt_arrow, ui.COLOR_TEXT_ACCENT, bold=True)} {theme.bold(label)} [{default}]: "
    )
    out.flush()
    raw = inp.readline()
    if raw == "":
        return None
    val = raw.strip()
    if val.lower() in ("q", "quit", "cancel"):
        return None
    return val or default


def render_environment_card(
    theme: ui.TerminalTheme,
    probe: EnvironmentProbe,
) -> str:
    """Render the framed Environment Discovery card with status pills."""
    home = Path(probe.home_dir)
    items: list[tuple[str, str, str]] = [
        (
            "OK",
            "ok",
            f"Python {probe.python_version} ({_display_path(probe.python_executable, home)})",
        ),
    ]

    if probe.quotamon_bin and probe.collector_bin:
        items.append(
            (
                "FOUND",
                "found",
                f"CLI entrypoints ready ({_display_path(probe.quotamon_bin, home)})",
            )
        )
    else:
        items.append(
            (
                "MISSING",
                "warn",
                f"quotamon launchers not found on PATH (can install into {_display_path(probe.local_bin_dir, home)})",
            )
        )

    if probe.agy_bin:
        cache_note = "cache detected" if probe.agy_cache_exists else "no local cache yet"
        items.append(
            (
                "FOUND",
                "found",
                f"Antigravity CLI (agy) at {_display_path(probe.agy_bin, home)} ({cache_note})",
            )
        )
    else:
        items.append(
            (
                "MISSING",
                "warn",
                "Antigravity CLI (agy) not found on PATH; Codex passive tracking still works.",
            )
        )

    if probe.codex_rollout_count > 0:
        items.append(
            (
                "FOUND",
                "found",
                f"OpenAI Codex: {probe.codex_rollout_count} session rollout files in "
                f"{_display_path(probe.codex_sessions_dir, home)}",
            )
        )
    else:
        items.append(
            (
                "SKIP",
                "muted",
                f"OpenAI Codex: no rollout logs found in {_display_path(probe.codex_sessions_dir, home)}",
            )
        )

    if probe.primary_db_exists:
        items.append(
            (
                "FOUND",
                "found",
                f"SQLite DB: {_display_path(probe.primary_db_path, home)} ({probe.primary_db_polls} polls)",
            )
        )
    elif probe.legacy_db_exists:
        items.append(
            (
                "WARN",
                "warn",
                f"Legacy SQLite DB found at {_display_path(probe.legacy_db_path, home)} "
                f"({probe.legacy_db_polls} polls); ready to migrate cleanly",
            )
        )
    else:
        items.append(
            (
                "INFO",
                "info",
                f"No SQLite DB yet; will initialize {_display_path(probe.primary_db_path, home)}",
            )
        )

    if probe.systemd_available:
        if probe.systemd_quotamon_active:
            items.append(("ACTIVE", "ok", "systemd user timer: quotamon-collector.timer is active"))
        elif probe.systemd_legacy_active:
            items.append(
                (
                    "WARN",
                    "warn",
                    "systemd user timer: legacy agy-quota-collector.timer is active (can cut over to quotamon-collector)",
                )
            )
        else:
            items.append(("READY", "info", "systemd --user available for 15-minute background collection"))
    elif probe.launchd_available:
        st = "ACTIVE" if probe.launchd_installed else "READY"
        tone = "ok" if probe.launchd_installed else "info"
        items.append((st, tone, "macOS launchd available for 15-minute background collection"))
    elif probe.crontab_available:
        items.append(("READY", "info", "cron available (can print a 15-minute crontab entry)"))
    else:
        items.append(("SKIP", "muted", "No background scheduler detected; run quotamon-collector manually"))

    if probe.configured_spa_out:
        items.append(
            (
                "FOUND",
                "found",
                f"Static web auto-publish: {_display_path(probe.configured_spa_out, home)} (via config.json)",
            )
        )
    else:
        items.append(
            (
                "SKIP",
                "muted",
                "Static web auto-publish: off (can enable in Step 4 for Apache/nginx/Caddy)",
            )
        )

    return ui.render_card(
        theme,
        title="Environment Discovery",
        tone="info",
        items=items,
        right_badge=probe.platform_name,
    )


def render_plan_card(
    theme: ui.TerminalTheme,
    plan: Sequence[PlanAction],
    *,
    dry_run: bool = False,
) -> str:
    """Render the pre-write Execution Plan card before touching disk."""
    if not plan:
        return ui.render_card(
            theme,
            title="Execution Plan",
            tone="ok",
            items=[("OK", "ok", "Everything is already configured; no changes are needed.")],
            right_badge="0 actions",
        )
    items = [(f"STEP {idx}", "plan", f"{act.title}: {act.detail}") for idx, act in enumerate(plan, 1)]
    badge = f"{len(plan)} action{'s' if len(plan) != 1 else ''}"
    if dry_run:
        badge = f"DRY-RUN ({badge})"
    return ui.render_card(
        theme,
        title="Execution Plan",
        tone="plan",
        items=items,
        right_badge=badge,
    )


def render_completion_card(
    theme: ui.TerminalTheme,
    probe: EnvironmentProbe,
    choices: WizardChoices,
    results: Sequence[ActionResult],
    *,
    dry_run: bool = False,
) -> str:
    """Render the framed completion summary and quick-start cheat sheet."""
    failed = sum(1 for r in results if r.status == "FAIL")
    warned = sum(1 for r in results if r.status == "WARN")
    ok_count = sum(1 for r in results if r.status in ("OK", "DRY-RUN"))

    if dry_run:
        title = "Dry-Run Complete (No Files Changed)"
        tone = "info"
    elif failed > 0:
        title = "Setup Finished With Errors"
        tone = "error"
    elif warned > 0:
        title = "Setup Complete With Warnings"
        tone = "warn"
    else:
        title = "quotamon Setup Complete"
        tone = "ok"

    home = Path(probe.home_dir)
    summary_items: list[tuple[str, str, str]] = [
        ("SUMMARY", tone, f"{ok_count} succeeded, {warned} warning(s), {failed} failed."),
        ("DB", "meta", _display_path(choices.db_path, home)),
    ]
    if choices.spa_out_path is not None:
        summary_items.append(
            (
                "WEB SPA",
                "ok",
                f"{_display_path(choices.spa_out_path, home)} (auto-refreshed every 15m)",
            )
        )
    if not probe.local_bin_on_path and choices.install_launchers:
        summary_items.append(
            (
                "PATH",
                "warn",
                f"Add {_display_path(probe.local_bin_dir, home)} to PATH: "
                'export PATH="$HOME/.local/bin:$PATH"',
            )
        )

    quick_start = [
        "Quick commands:",
        "  quotamon                     Show unified Antigravity + Codex dashboard",
        "  quotamon --bar               Single-line compact status bar (tmux/prompt)",
        "  quotamon --html              Generate offline interactive HTML explorer",
        "  quotamon-collector status    Check database polls and latest samples",
    ]
    if choices.generate_spa_path is not None:
        quick_start.append(
            f"  Explorer HTML:               {_display_path(choices.generate_spa_path, home)}"
        )

    return ui.render_card(
        theme,
        title=title,
        tone=tone,
        items=summary_items,
        body_lines=quick_start,
        footer_badge="quotamon",
    )


def run_wizard(
    *,
    probe: EnvironmentProbe | None = None,
    interactive: bool = True,
    assume_yes: bool = False,
    dry_run: bool = False,
    custom_db: str | Path | None = None,
    no_timer: bool = False,
    no_backfill: bool = False,
    no_collect: bool = False,
    install_launchers: bool | None = None,
    spa_out: str | Path | None = None,
    disable_spa_out: bool = False,
    spa_path: Path | None = None,
    json_output: bool = False,
    out: TextIO | None = None,
    inp: TextIO | None = None,
    no_color: bool = False,
    force_color: bool = False,
    ascii_only: bool = False,
    width: int | None = None,
    run_systemctl: Callable[[Sequence[str]], tuple[bool, str]] = _systemctl_ok,
    run_collector: Callable[[list[str]], tuple[int, str]] = _run_collector_subcommand,
) -> int:
    """Run the full 5-step walk-through setup wizard."""
    out_stream = sys.stdout if out is None else out
    in_stream = sys.stdin if inp is None else inp

    env = probe_environment() if probe is None else probe
    home = Path(env.home_dir)
    theme = ui.TerminalTheme(
        out_stream,
        no_color=no_color,
        force_color=force_color,
        ascii_only=ascii_only,
        width=width,
    )

    def _write_block(text: str) -> None:
        if not json_output:
            out_stream.write(text + "\n\n")
            out_stream.flush()

    # Step 1: Discover
    _write_block(
        ui.render_step_statusbar(
            theme,
            steps=WIZARD_STEPS,
            current_index=0,
            meta_items=_build_statusbar_meta(env),
        )
    )
    _write_block(render_environment_card(theme, env))

    defaults = default_choices_from_probe(
        env,
        custom_db=custom_db,
        no_timer=no_timer,
        no_backfill=no_backfill,
        no_collect=no_collect,
        install_launchers=install_launchers,
        spa_out=spa_out,
        disable_spa_out=disable_spa_out,
        spa_path=spa_path,
    )

    use_prompts = interactive and (not assume_yes)

    if not use_prompts:
        choices = defaults
    else:
        # Step 2: Storage & Launchers
        _write_block(
            ui.render_step_statusbar(
                theme,
                steps=WIZARD_STEPS,
                current_index=1,
                meta_items=_build_statusbar_meta(env, defaults.db_path),
            )
        )
        if env.legacy_db_exists and not env.primary_db_exists:
            storage_opts = [
                (
                    f"Migrate legacy DB to {_display_path(env.primary_db_path, home)}",
                    "Checkpoints SQLite WAL, verifies integrity, moves polls safely, and creates a compatibility symlink.",
                ),
                (
                    f"Keep legacy path {_display_path(env.legacy_db_path, home)}",
                    "Leaves the existing database in place; quotamon reads it via automatic legacy fallback.",
                ),
                (
                    "Choose a custom SQLite database path",
                    "Specify any custom file path (you can also set QUOTAMON_DB later).",
                ),
            ]
            storage_ev = [
                f"Legacy DB found: {_display_path(env.legacy_db_path, home)} ({env.legacy_db_polls} polls).",
                f"Primary quotamon DB does not exist yet at {_display_path(env.primary_db_path, home)}.",
            ]
            storage_rec = "Migrating consolidates data under ~/.local/share/quotamon while keeping legacy readers working via symlink."
            _write_block(
                ui.render_question_box(
                    theme,
                    header="Step 2 of 6: Storage & Database Location",
                    subject="Choose where quotamon should store longitudinal SQLite quota history.",
                    evidence=storage_ev,
                    options=storage_opts,
                    recommended_index=1,
                    recommendation_reason=storage_rec,
                )
            )
            sel = _prompt_option(
                theme=theme, out=out_stream, inp=in_stream, num_options=3, default_index=1
            )
            if sel is None:
                _write_block(
                    ui.render_card(
                        theme,
                        title="Setup Cancelled",
                        tone="muted",
                        body_lines=["Cancelled before making any changes."],
                    )
                )
                return 130
            if sel == 1:
                db_action, db_path = "migrate_legacy", Path(env.primary_db_path)
            elif sel == 2:
                db_action, db_path = "keep_legacy", Path(env.legacy_db_path)
            else:
                entered = _prompt_text(
                    theme=theme,
                    out=out_stream,
                    inp=in_stream,
                    label="SQLite database path",
                    default=env.primary_db_path,
                )
                if entered is None:
                    return 130
                db_action, db_path = "custom", Path(entered).expanduser()
        else:
            storage_opts = [
                (
                    f"Use standard path {_display_path(env.primary_db_path, home)}",
                    (
                        f"Keeps your existing database ({env.primary_db_polls} polls)."
                        if env.primary_db_exists
                        else "Creates a new owner-only SQLite WAL database under ~/.local/share/quotamon/."
                    ),
                ),
                (
                    "Choose a custom SQLite database path",
                    "Specify any custom file path (set QUOTAMON_DB to use it automatically).",
                ),
            ]
            storage_ev = [
                (
                    f"Existing DB: {_display_path(env.primary_db_path, home)} ({env.primary_db_polls} polls)."
                    if env.primary_db_exists
                    else f"No existing database found; default target is {_display_path(env.primary_db_path, home)}."
                )
            ]
            _write_block(
                ui.render_question_box(
                    theme,
                    header="Step 2 of 6: Storage & Database Location",
                    subject="Choose where quotamon should store longitudinal SQLite quota history.",
                    evidence=storage_ev,
                    options=storage_opts,
                    recommended_index=1,
                    recommendation_reason="The standard XDG path is discovered automatically by quotamon, quotamon-collector, and the HTML explorer.",
                )
            )
            sel = _prompt_option(
                theme=theme, out=out_stream, inp=in_stream, num_options=2, default_index=1
            )
            if sel is None:
                _write_block(
                    ui.render_card(
                        theme,
                        title="Setup Cancelled",
                        tone="muted",
                        body_lines=["Cancelled before making any changes."],
                    )
                )
                return 130
            if sel == 1:
                db_action, db_path = "use_primary", Path(env.primary_db_path)
            else:
                entered = _prompt_text(
                    theme=theme,
                    out=out_stream,
                    inp=in_stream,
                    label="SQLite database path",
                    default=env.primary_db_path,
                )
                if entered is None:
                    return 130
                db_action, db_path = "custom", Path(entered).expanduser()

        chosen_launchers = defaults.install_launchers
        if install_launchers is None and not (env.quotamon_bin and env.collector_bin):
            chosen_launchers = _prompt_yes_no(
                theme=theme,
                out=out_stream,
                inp=in_stream,
                label=f"Install managed launchers into {_display_path(env.local_bin_dir, home)}?",
                default=True,
            )

        # Step 3: Background Collector Scheduler
        _write_block(
            ui.render_step_statusbar(
                theme,
                steps=WIZARD_STEPS,
                current_index=2,
                meta_items=_build_statusbar_meta(env, db_path),
            )
        )
        if env.systemd_available:
            sched_opts = [
                (
                    "Install / update 15-minute systemd user timer",
                    "Writes quotamon-collector.{service,timer} (OnCalendar=*:0/15:00, idle-skip throttling) and enables it.",
                ),
                (
                    "Skip background timer setup",
                    "Run quotamon-collector collect manually or configure scheduling later.",
                ),
            ]
            sched_ev = [
                (
                    "quotamon-collector.timer is already active."
                    if env.systemd_quotamon_active
                    else (
                        "Legacy agy-quota-collector.timer is active and will be replaced cleanly."
                        if env.systemd_legacy_active
                        else "systemd --user is available and no quotamon timer is enabled yet."
                    )
                )
            ]
            _write_block(
                ui.render_question_box(
                    theme,
                    header="Step 3 of 6: Background 15-Minute Collector",
                    subject="Configure automatic 15-minute background quota collection via systemd --user.",
                    evidence=sched_ev,
                    options=sched_opts,
                    recommended_index=1,
                    recommendation_reason="Background collection keeps dashboard reads instant (zero live agy calls per terminal command) and builds 4-hour burn-rate forecasts.",
                )
            )
            sel = _prompt_option(
                theme=theme, out=out_stream, inp=in_stream, num_options=2, default_index=1
            )
            if sel is None:
                return 130
            scheduler_action = "systemd" if sel == 1 else "skip"
        elif env.launchd_available:
            sched_opts = [
                (
                    "Install 15-minute macOS launchd agent",
                    "Writes ~/Library/LaunchAgents/com.quotamon.collector.plist and loads it with launchctl.",
                ),
                (
                    "Skip background timer setup",
                    "Run quotamon-collector collect manually or configure scheduling later.",
                ),
            ]
            _write_block(
                ui.render_question_box(
                    theme,
                    header="Step 3 of 6: Background 15-Minute Collector",
                    subject="Configure automatic 15-minute background quota collection via macOS launchd.",
                    evidence=["macOS launchctl detected on this host."],
                    options=sched_opts,
                    recommended_index=1,
                    recommendation_reason="Background collection keeps dashboard reads instant and captures longitudinal burn-rate data.",
                )
            )
            sel = _prompt_option(
                theme=theme, out=out_stream, inp=in_stream, num_options=2, default_index=1
            )
            if sel is None:
                return 130
            scheduler_action = "launchd" if sel == 1 else "skip"
        else:
            sched_opts = [
                (
                    "Show ready-to-paste crontab entry",
                    "Prints the exact 15-minute cron command without modifying your crontab automatically.",
                ),
                (
                    "Skip background scheduling",
                    "Run quotamon-collector collect manually whenever you want a snapshot.",
                ),
            ]
            _write_block(
                ui.render_question_box(
                    theme,
                    header="Step 3 of 6: Background 15-Minute Collector",
                    subject="No systemd --user or macOS launchd session was detected.",
                    evidence=[f"Platform: {env.platform_name}."],
                    options=sched_opts,
                    recommended_index=1 if env.crontab_available else 2,
                    recommendation_reason="A 15-minute cron job provides the same longitudinal history as systemd.",
                )
            )
            sel = _prompt_option(
                theme=theme,
                out=out_stream,
                inp=in_stream,
                num_options=2,
                default_index=1 if env.crontab_available else 2,
            )
            if sel is None:
                return 130
            scheduler_action = "cron_hint" if sel == 1 else "skip"

        # Step 4: Static Web Explorer Auto-Publish (config.json)
        _write_block(
            ui.render_step_statusbar(
                theme,
                steps=WIZARD_STEPS,
                current_index=3,
                meta_items=_build_statusbar_meta(env, db_path),
            )
        )
        chosen_spa_out = defaults.spa_out_path
        if disable_spa_out:
            chosen_spa_out = None
        elif spa_out is None:
            if env.configured_spa_out:
                web_opts = [
                    (
                        f"Keep current static web publish path ({_display_path(env.configured_spa_out, home)})",
                        "Continues atomically updating index.html (mode 0644) after every 15-minute collect.",
                    ),
                    (
                        "Change static web publish path",
                        "Enter a new directory or .html file path (directories resolve to <dir>/index.html).",
                    ),
                    (
                        "Disable automatic static web publishing",
                        "Removes spa_out from ~/.config/quotamon/config.json; manual quotamon --html still works.",
                    ),
                ]
                web_ev = [
                    f"Current config ({_display_path(env.config_path or config.default_config_path(home), home)}): spa_out = {_display_path(env.configured_spa_out, home)}."
                ]
                _write_block(
                    ui.render_question_box(
                        theme,
                        header="Step 4 of 6: Static Web Explorer Auto-Publish",
                        subject="Configure automatic static HTML explorer publishing for an existing web server (Apache, nginx, or Caddy).",
                        evidence=web_ev,
                        options=web_opts,
                        recommended_index=1,
                        recommendation_reason="Keeping your configured path refreshes the web dashboard automatically without touching systemd units.",
                    )
                )
                sel = _prompt_option(
                    theme=theme, out=out_stream, inp=in_stream, num_options=3, default_index=1
                )
                if sel is None:
                    return 130
                if sel == 1:
                    chosen_spa_out = config.normalize_spa_out_path(env.configured_spa_out)
                elif sel == 2:
                    entered_spa = _prompt_text(
                        theme=theme,
                        out=out_stream,
                        inp=in_stream,
                        label="Static HTML publish path or directory",
                        default=env.configured_spa_out,
                    )
                    if entered_spa is None:
                        return 130
                    chosen_spa_out = config.normalize_spa_out_path(entered_spa)
                else:
                    chosen_spa_out = None
            else:
                web_opts = [
                    (
                        "Skip automatic web publishing (keep off)",
                        "Generate an offline HTML explorer on demand anytime via quotamon --html.",
                    ),
                    (
                        "Enable automatic static HTML publishing on every 15-minute collect",
                        "Saves spa_out in ~/.config/quotamon/config.json and atomically publishes index.html (mode 0644) for your web server.",
                    ),
                ]
                _write_block(
                    ui.render_question_box(
                        theme,
                        header="Step 4 of 6: Static Web Explorer Auto-Publish",
                        subject="Optionally publish the self-contained HTML explorer into a static web directory (no separate server or port needed).",
                        evidence=["Static web auto-publish is currently off in ~/.config/quotamon/config.json."],
                        options=web_opts,
                        recommended_index=1,
                        recommendation_reason="Leave off for terminal-only setups, or enable if you already serve a static web directory such as /var/www/html/quotamon/.",
                    )
                )
                sel = _prompt_option(
                    theme=theme, out=out_stream, inp=in_stream, num_options=2, default_index=1
                )
                if sel is None:
                    return 130
                if sel == 2:
                    entered_spa = _prompt_text(
                        theme=theme,
                        out=out_stream,
                        inp=in_stream,
                        label="Static HTML publish path or directory",
                        default="/var/www/html/quotamon/index.html",
                    )
                    if entered_spa is None:
                        return 130
                    chosen_spa_out = config.normalize_spa_out_path(entered_spa)
                else:
                    chosen_spa_out = None

        # Step 5: Backfill, Initial Snapshot & Optional One-Off SPA
        _write_block(
            ui.render_step_statusbar(
                theme,
                steps=WIZARD_STEPS,
                current_index=4,
                meta_items=_build_statusbar_meta(env, db_path),
            )
        )
        sync_opts = [
            (
                "Backfill existing history and collect one live snapshot",
                "Imports existing Antigravity/Codex history (idempotent) and records one current sample.",
            ),
            (
                "Collect one live snapshot only (skip historical backfill)",
                "Starts longitudinal history from now without importing older local log files.",
            ),
            (
                "Skip initial sync",
                "Leave data collection to the background timer or a manual quotamon-collector run.",
            ),
        ]
        sync_ev = [
            f"Antigravity rolling history file: {'present' if env.agy_history_exists else 'not found'}.",
            f"OpenAI Codex local rollout files: {env.codex_rollout_count} found.",
        ]
        default_sync = 1 if (env.agy_history_exists or env.codex_rollout_count > 0) else 2
        _write_block(
            ui.render_question_box(
                theme,
                header="Step 5 of 6: Historical Backfill & Initial Snapshot",
                subject="Populate your SQLite database so burn rates and charts are immediately useful.",
                evidence=sync_ev,
                options=sync_opts,
                recommended_index=default_sync,
                recommendation_reason="Backfilling local history gives immediate multi-window burn rates and explorer charts with zero extra API calls for Codex.",
            )
        )
        sel = _prompt_option(
            theme=theme,
            out=out_stream,
            inp=in_stream,
            num_options=3,
            default_index=default_sync,
        )
        if sel is None:
            return 130
        run_backfill = sel == 1
        run_initial_collect = sel in (1, 2)

        chosen_spa = spa_path
        if (
            chosen_spa is None
            and chosen_spa_out is None
            and (run_backfill or run_initial_collect or env.primary_db_exists)
        ):
            want_spa = _prompt_yes_no(
                theme=theme,
                out=out_stream,
                inp=in_stream,
                label="Also generate a one-off offline HTML explorer (quotamon-explorer.html)?",
                default=False,
            )
            if want_spa:
                spa_str = _prompt_text(
                    theme=theme,
                    out=out_stream,
                    inp=in_stream,
                    label="Output HTML path",
                    default="quotamon-explorer.html",
                )
                if spa_str:
                    chosen_spa = Path(spa_str).expanduser()

        choices = WizardChoices(
            db_action=db_action,
            db_path=db_path,
            install_launchers=chosen_launchers,
            scheduler_action=scheduler_action,
            run_backfill=run_backfill,
            run_initial_collect=run_initial_collect,
            spa_out_path=chosen_spa_out,
            generate_spa_path=chosen_spa,
        )

    # Step 6: Pre-Write Plan Review, Apply & Feedback
    plan = build_install_plan(env, choices)
    _write_block(
        ui.render_step_statusbar(
            theme,
            steps=WIZARD_STEPS,
            current_index=5,
            meta_items=_build_statusbar_meta(env, choices.db_path),
        )
    )
    _write_block(render_plan_card(theme, plan, dry_run=dry_run))

    if use_prompts and plan and not dry_run:
        confirmed = _prompt_yes_no(
            theme=theme,
            out=out_stream,
            inp=in_stream,
            label="Apply this setup plan now?",
            default=True,
        )
        if not confirmed:
            _write_block(
                ui.render_card(
                    theme,
                    title="Setup Cancelled",
                    tone="muted",
                    body_lines=["No files or timers were modified."],
                )
            )
            return 130

    def _emit_live_result(res: ActionResult) -> None:
        if not json_output:
            out_stream.write(
                ui.render_step_feedback(
                    theme,
                    status=res.status,
                    tone=res.tone,
                    label=res.title,
                    detail=res.detail,
                )
                + "\n"
            )
            out_stream.flush()

    results = execute_install_plan(
        plan,
        env,
        choices,
        dry_run=dry_run,
        on_result=_emit_live_result,
        run_systemctl=run_systemctl,
        run_collector=run_collector,
    )

    if not json_output and results:
        out_stream.write("\n")

    # Final completed status bar + summary card
    _write_block(
        ui.render_step_statusbar(
            theme,
            steps=WIZARD_STEPS,
            current_index=len(WIZARD_STEPS),
            meta_items=_build_statusbar_meta(env, choices.db_path),
        )
    )
    _write_block(render_completion_card(theme, env, choices, results, dry_run=dry_run))

    if json_output:
        payload: dict[str, Any] = {
            "dry_run": dry_run,
            "probe": asdict(env),
            "choices": {
                "db_action": choices.db_action,
                "db_path": str(choices.db_path),
                "install_launchers": choices.install_launchers,
                "scheduler_action": choices.scheduler_action,
                "run_backfill": choices.run_backfill,
                "run_initial_collect": choices.run_initial_collect,
                "spa_out_path": (
                    str(choices.spa_out_path)
                    if choices.spa_out_path is not None
                    else None
                ),
                "generate_spa_path": (
                    str(choices.generate_spa_path)
                    if choices.generate_spa_path is not None
                    else None
                ),
            },
            "plan": [asdict(a) for a in plan],
            "results": [asdict(r) for r in results],
        }
        out_stream.write(json.dumps(payload, indent=2) + "\n")
        out_stream.flush()

    return 1 if any(r.status == "FAIL" for r in results) else 0


def build_parser(prog: str = "quotamon setup") -> argparse.ArgumentParser:
    """Build argument parser for the quotamon setup wizard."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Interactive walk-through setup wizard for quotamon: checks providers, "
            "initializes or migrates SQLite storage, configures 15-minute background "
            "collection, and optionally backfills existing history."
        ),
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Accept recommended setup options non-interactively",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect the environment and show the exact setup plan without making changes",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Custom path to the SQLite quota history database",
    )
    parser.add_argument(
        "--no-timer",
        action="store_true",
        help="Skip background timer/agent setup",
    )
    parser.add_argument(
        "--no-backfill",
        action="store_true",
        help="Skip importing historical Antigravity/Codex logs",
    )
    parser.add_argument(
        "--no-collect",
        action="store_true",
        help="Skip running an initial collection pass",
    )
    parser.add_argument(
        "--install-launchers",
        dest="install_launchers",
        action="store_true",
        default=None,
        help="Install managed CLI launchers into ~/.local/bin",
    )
    parser.add_argument(
        "--no-launchers",
        dest="install_launchers",
        action="store_false",
        help="Do not install launchers into ~/.local/bin",
    )
    parser.add_argument(
        "--spa-out",
        default=None,
        metavar="PATH",
        help=(
            "Persist automatic static HTML explorer publishing to PATH in "
            "~/.config/quotamon/config.json (directories resolve to <dir>/index.html)"
        ),
    )
    parser.add_argument(
        "--no-spa-out",
        action="store_true",
        help="Disable persistent static HTML explorer publishing in config.json",
    )
    parser.add_argument(
        "--spa",
        nargs="?",
        const="quotamon-explorer.html",
        default=None,
        metavar="PATH",
        help="Also generate a one-off offline HTML explorer at PATH",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON summary instead of framed terminal UI",
    )
    parser.add_argument(
        "--no-color",
        "--plain",
        action="store_true",
        help="Disable ANSI colors",
    )
    parser.add_argument(
        "--color",
        action="store_true",
        help="Force ANSI colors even when piped",
    )
    parser.add_argument(
        "--ascii",
        action="store_true",
        help="Use ASCII box borders and badges instead of Unicode/Powerline pills",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=None,
        help="Override box width in terminal columns (clamped to 68..116)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``quotamon setup`` / ``quotamon-setup``."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    is_tty = bool(hasattr(sys.stdin, "isatty") and sys.stdin.isatty())
    interactive = is_tty and (not args.yes) and (not args.json)
    spa_path = Path(args.spa).expanduser() if args.spa else None

    try:
        return run_wizard(
            interactive=interactive,
            assume_yes=args.yes or (not is_tty),
            dry_run=args.dry_run,
            custom_db=args.db,
            no_timer=args.no_timer,
            no_backfill=args.no_backfill,
            no_collect=args.no_collect,
            install_launchers=args.install_launchers,
            spa_out=args.spa_out,
            disable_spa_out=args.no_spa_out,
            spa_path=spa_path,
            json_output=args.json,
            no_color=args.no_color,
            force_color=args.color,
            ascii_only=args.ascii,
            width=args.width,
        )
    except KeyboardInterrupt:
        sys.stdout.write("\nCancelled.\n")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
