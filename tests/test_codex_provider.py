"""Behavioral tests for OpenAI Codex passive provider, collector integration, CLI, and SPA."""

from __future__ import annotations

import datetime
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from quotamon import cli, codex_provider, collector, spa


def _write_codex_rollout(
    path: Path,
    events: list[dict],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")


def _make_rate_limit_event(
    ts_epoch: float,
    *,
    primary_used: float | None = 15.0,
    primary_mins: int | None = 300,
    primary_reset: float | None = None,
    secondary_used: float | None = 25.0,
    secondary_mins: int | None = 10080,
    secondary_reset: float | None = None,
    plan_type: str = "team",
    limit_id: str = "codex",
) -> dict:
    ts_iso = datetime.datetime.fromtimestamp(
        ts_epoch, tz=datetime.timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    primary = (
        {
            "used_percent": primary_used,
            "window_minutes": primary_mins,
            "resets_at": int(
                primary_reset if primary_reset is not None else ts_epoch + 10_000
            ),
        }
        if primary_used is not None and primary_mins is not None
        else None
    )
    secondary = (
        {
            "used_percent": secondary_used,
            "window_minutes": secondary_mins,
            "resets_at": int(
                secondary_reset if secondary_reset is not None else ts_epoch + 400_000
            ),
        }
        if secondary_used is not None and secondary_mins is not None
        else None
    )
    return {
        "timestamp": ts_iso,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "limit_id": limit_id,
                "limit_name": None,
                "primary": primary,
                "secondary": secondary,
                "credits": {"has_credits": True, "unlimited": False, "balance": None},
                "plan_type": plan_type,
            },
        },
    }


def test_classify_codex_window_variants() -> None:
    assert codex_provider.classify_codex_window(300) == ("codex-5h", 18000.0)
    assert codex_provider.classify_codex_window(10080) == ("codex-weekly", 604800.0)
    assert codex_provider.classify_codex_window(43200) == ("codex-monthly", 2592000.0)
    assert codex_provider.classify_codex_window(None) is None
    assert codex_provider.classify_codex_window(0) is None
    assert codex_provider.classify_codex_window(-10) is None


def test_parse_codex_rate_limits_handles_weekly_only_and_nulls() -> None:
    now = 1_797_000_000.0
    ev_both = _make_rate_limit_event(now, primary_used=12.5, secondary_used=40.0)
    s_both = codex_provider.parse_codex_rate_limits_event(ev_both)
    assert s_both is not None
    assert pytest.approx(s_both.buckets["codex-5h"]["remaining_fraction"]) == 0.875
    assert pytest.approx(s_both.buckets["codex-weekly"]["remaining_fraction"]) == 0.60
    assert s_both.plan_type == "team"

    # Weekly emitted in primary slot with secondary=None (observed on team accounts)
    ev_wk_only = _make_rate_limit_event(
        now,
        primary_used=80.0,
        primary_mins=10080,
        secondary_used=None,
        secondary_mins=None,
    )
    s_wk = codex_provider.parse_codex_rate_limits_event(ev_wk_only)
    assert s_wk is not None
    assert list(s_wk.buckets.keys()) == ["codex-weekly"]
    assert pytest.approx(s_wk.buckets["codex-weekly"]["remaining_fraction"]) == 0.20

    # Null primary and null secondary (e.g. free-tier "premium" placeholder) -> ignored
    ev_empty = _make_rate_limit_event(
        now,
        primary_used=None,
        primary_mins=None,
        secondary_used=None,
        secondary_mins=None,
        limit_id="premium",
    )
    assert codex_provider.parse_codex_rate_limits_event(ev_empty) is None


def test_scan_deduplicates_rapid_unchanged_events_but_keeps_changes(
    tmp_path: Path,
) -> None:
    base = 1_797_000_000.0
    sessions = tmp_path / "sessions" / "2026" / "12" / "10"
    _write_codex_rollout(
        sessions / "rollout-2026-12-10T10-00-00.jsonl",
        [
            _make_rate_limit_event(base, primary_used=10.0, secondary_used=20.0),
            # 5 seconds later, identical values -> suppressed
            _make_rate_limit_event(base + 5, primary_used=10.0, secondary_used=20.0),
            # 10 seconds later, used_percent changed -> kept
            _make_rate_limit_event(base + 10, primary_used=12.0, secondary_used=20.0),
            # 90 seconds later, same values but >= 60s elapsed -> kept
            _make_rate_limit_event(base + 100, primary_used=12.0, secondary_used=20.0),
        ],
    )
    samples, n_files = codex_provider.scan_codex_sessions(
        tmp_path / "sessions", min_interval_secs=60.0
    )
    assert n_files == 1
    assert len(samples) == 3
    assert [
        round(s.buckets["codex-5h"]["remaining_fraction"] * 100, 1) for s in samples
    ] == [
        90.0,
        88.0,
        88.0,
    ]


def test_collector_backfill_and_collect_codex_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = time.time()
    sessions = tmp_path / "codex_home" / "sessions" / "2026" / "12" / "22"
    _write_codex_rollout(
        sessions / "rollout-2026-12-22T10-00-00.jsonl",
        [
            _make_rate_limit_event(now - 3600, primary_used=10.0, secondary_used=20.0),
            _make_rate_limit_event(now - 1800, primary_used=20.0, secondary_used=21.0),
            _make_rate_limit_event(now - 300, primary_used=30.0, secondary_used=22.0),
        ],
    )
    db_path = tmp_path / "quota_history.db"

    rc = collector.main(
        [
            "--db",
            str(db_path),
            "backfill",
            "--codex-only",
            "--codex-dir",
            str(tmp_path / "codex_home" / "sessions"),
        ]
    )
    assert rc == 0
    out1 = capsys.readouterr().out
    assert "Codex: imported 3, skipped 0" in out1

    # Second backfill is idempotent
    rc2 = collector.main(
        [
            "--db",
            str(db_path),
            "backfill",
            "--codex-only",
            "--codex-dir",
            str(tmp_path / "codex_home" / "sessions"),
        ]
    )
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "Codex: imported 0, skipped 3" in out2

    # Status shows both codex-5h and codex-weekly
    rc3 = collector.main(["--db", str(db_path), "status"])
    assert rc3 == 0
    out3 = capsys.readouterr().out
    assert "codex-5h" in out3
    assert "codex-weekly" in out3
    assert "70.000%" in out3


def test_cli_unified_and_codex_only_dashboard_json_bar_and_spa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = time.time()
    db_path = tmp_path / "quota_history.db"
    conn = collector.open_db(db_path)
    try:
        # Seed 2 Antigravity polls + 2 Codex polls
        agy_rst5 = codex_provider.epoch_to_iso_utc(now + 10_800)
        agy_rstw = codex_provider.epoch_to_iso_utc(now + 400_000)
        collector.record_poll(
            conn,
            ts_epoch=now - 3600,
            ok=True,
            source="agy-cli",
            buckets={
                "gemini-5h": {"remaining_fraction": 0.90, "reset_time": agy_rst5},
                "gemini-weekly": {"remaining_fraction": 0.85, "reset_time": agy_rstw},
                "3p-5h": {"remaining_fraction": 1.00, "reset_time": agy_rst5},
                "3p-weekly": {"remaining_fraction": 0.95, "reset_time": agy_rstw},
            },
            plan_tier="Google AI Ultra",
            remaining_credits=2500.0,
            credits_source="agy-cli",
        )
        collector.record_poll(
            conn,
            ts_epoch=now - 300,
            ok=True,
            source="agy-cli",
            buckets={
                "gemini-5h": {"remaining_fraction": 0.80, "reset_time": agy_rst5},
                "gemini-weekly": {"remaining_fraction": 0.84, "reset_time": agy_rstw},
                "3p-5h": {"remaining_fraction": 1.00, "reset_time": agy_rst5},
                "3p-weekly": {"remaining_fraction": 0.95, "reset_time": agy_rstw},
            },
            plan_tier="Google AI Ultra",
            remaining_credits=2480.0,
            credits_source="agy-cli",
        )
        cx_rst5 = codex_provider.epoch_to_iso_utc(now + 9_000)
        cx_rstw = codex_provider.epoch_to_iso_utc(now + 350_000)
        collector.record_poll(
            conn,
            ts_epoch=now - 3000,
            ok=True,
            source="codex-sessions",
            buckets={
                "codex-5h": {"remaining_fraction": 0.95, "reset_time": cx_rst5},
                "codex-weekly": {"remaining_fraction": 0.82, "reset_time": cx_rstw},
            },
            plan_tier="Codex Team",
        )
        collector.record_poll(
            conn,
            ts_epoch=now - 200,
            ok=True,
            source="codex-sessions",
            buckets={
                "codex-5h": {"remaining_fraction": 0.75, "reset_time": cx_rst5},
                "codex-weekly": {"remaining_fraction": 0.80, "reset_time": cx_rstw},
            },
            plan_tier="Codex Team",
        )
    finally:
        conn.close()

    # Isolate home so host caches are ignored
    monkeypatch.setenv("HOME", str(tmp_path / "empty_home"))
    (tmp_path / "empty_home").mkdir()

    # 1. Unified quotamon shows Gemini, Claude/GPT, Codex, and AI Credits
    assert cli.main(["--db", str(db_path), "--no-color"]) == 0
    out_all = capsys.readouterr().out
    assert "Gemini" in out_all
    assert "Claude/GPT" in out_all
    assert "Codex" in out_all
    assert "AI Credits" in out_all
    assert "Codex 5h" in out_all

    # 2. agy-quota default hides Codex
    assert cli.main_agy(["--db", str(db_path), "--no-color"]) == 0
    out_agy = capsys.readouterr().out
    assert "Gemini" in out_agy
    assert "Codex 5h" not in out_agy

    # 3. codex-quota shows Codex only
    assert cli.main_codex(["--db", str(db_path), "--no-color"]) == 0
    out_cx = capsys.readouterr().out
    assert "Codex 5h" in out_cx
    assert "Gemini 5h" not in out_cx

    # 4. Compact --bar includes Codex
    assert cli.main(["--db", str(db_path), "--no-color", "--bar"]) == 0
    out_bar = capsys.readouterr().out
    assert "Gem:" in out_bar
    assert "Codex:" in out_bar

    # 5. JSON includes codex-5h & codex-weekly forecasts
    assert cli.main(["--db", str(db_path), "--json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert "codex-5h" in parsed["quota"]
    assert "codex-5h" in parsed["burn_forecast"]
    assert parsed["burn_forecast"]["codex-5h"]["burn_rate_pct_per_hr"] > 0

    # 6. Multi-provider SPA includes both Antigravity and Codex buckets and valid JS
    spa_out = tmp_path / "quotamon-explorer.html"
    summary = spa.write_spa_from_db(db_path, spa_out)
    assert "codex-5h" in summary["buckets"]
    assert "gemini-5h" in summary["buckets"]
    html = spa_out.read_text(encoding="utf-8")
    assert 'id="providerPills"' in html
    assert '"codex-5h"' in html

    if shutil.which("node"):
        # Verify inline JS parses cleanly with node --check
        start = html.index("<script>\n") + len("<script>\n")
        end = html.rindex("</script>")
        js_file = tmp_path / "spa_check.js"
        js_file.write_text(html[start:end], encoding="utf-8")
        proc = subprocess.run(
            ["node", "--check", str(js_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed:\n{proc.stderr}"


def test_passive_codex_bucket_resets_to_100_when_reset_epoch_elapsed(
    tmp_path: Path,
) -> None:
    now = 1_800_000_000.0
    sessions = tmp_path / "sessions" / "2026" / "12" / "01"
    _write_codex_rollout(
        sessions / "rollout-2026-12-01T10-00-00.jsonl",
        [
            _make_rate_limit_event(
                now - 10 * 86_400,
                primary_used=45.0,
                primary_mins=300,
                primary_reset=now - 9 * 86_400,
                secondary_used=30.0,
                secondary_mins=10080,
                secondary_reset=now - 3 * 86_400,
            )
        ],
    )
    snap = codex_provider.latest_codex_snapshot(tmp_path / "sessions", now_ts=now)
    assert snap is not None
    assert snap["quota"]["codex-5h"]["remaining_fraction"] == 1.0
    assert snap["quota"]["codex-5h"]["reset_time"] == ""
    assert snap["quota"]["codex-5h"]["window_reset_elapsed"] is True
    assert snap["quota"]["codex-weekly"]["remaining_fraction"] == 1.0
    assert snap["quota"]["codex-weekly"]["reset_time"] == ""
