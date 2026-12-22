"""Behavioral tests for shared quotamon.forecast and quotamon.storage modules."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from quotamon import cli, collector, forecast, spa, storage

pytestmark = pytest.mark.core


def test_ols_and_pooled_ols_burn_rate_across_reset() -> None:
    t0 = 1_764_260_000.0
    # Single segment burning at 10%/hr over 1 hour.
    seg1 = [(t0 + i * 900.0, 100.0 - 2.5 * i) for i in range(5)]
    rate = forecast.ols_burn_rate_pct_per_hr(seg1)
    assert rate is not None
    assert abs(rate - 10.0) < 1e-6

    # Quota resets back to 100% and continues burning at 10%/hr in a second segment.
    seg2 = [(t0 + 4500.0 + i * 900.0, 100.0 - 2.5 * i, t0 + 22500.0) for i in range(5)]
    pooled_rate, span = forecast.pooled_ols_burn_rate_pct_per_hr([seg1, seg2])
    assert pooled_rate is not None
    assert abs(pooled_rate - 10.0) < 1e-6
    assert abs(span - 7200.0) < 1e-6

    # Cutoff trims earlier segment cleanly.
    trimmed_rate, trimmed_span = forecast.pooled_ols_burn_rate_pct_per_hr(
        [seg1, seg2], cutoff_ts=t0 + 4500.0
    )
    assert trimmed_rate is not None
    assert abs(trimmed_rate - 10.0) < 1e-6
    assert abs(trimmed_span - 3600.0) < 1e-6

    # Sub-minute span returns None.
    assert forecast.ols_burn_rate_pct_per_hr([(t0, 90.0), (t0 + 30.0, 89.0)]) is None


def test_storage_resolve_db_path_precedence_and_readonly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("QUOTAMON_DB", raising=False)
    monkeypatch.delenv("AGY_QUOTA_DB", raising=False)

    primary = tmp_path / ".local" / "share" / "quotamon" / "quota_history.db"
    legacy = tmp_path / ".local" / "share" / "agy-quota" / "quota_history.db"

    # Neither exists -> defaults to primary quotamon path.
    assert storage.resolve_db_path() == primary

    # Only legacy exists -> falls back to legacy.
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"")
    assert storage.resolve_db_path() == legacy

    # Both exist -> prefers primary quotamon path.
    conn = storage.open_db(primary)
    try:
        version = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        assert version == (str(storage.SCHEMA_VERSION),)
    finally:
        conn.close()
    assert storage.resolve_db_path() == primary

    # Environment variable precedence: QUOTAMON_DB overrides AGY_QUOTA_DB.
    env_legacy = tmp_path / "env_legacy.db"
    env_primary = tmp_path / "env_primary.db"
    monkeypatch.setenv("AGY_QUOTA_DB", str(env_legacy))
    assert storage.resolve_db_path() == env_legacy
    monkeypatch.setenv("QUOTAMON_DB", str(env_primary))
    assert storage.resolve_db_path() == env_primary

    # Explicit custom path overrides env vars.
    custom = tmp_path / "explicit.db"
    assert storage.resolve_db_path(custom) == custom

    # Read-only opener refuses writes.
    ro_conn = storage.open_db_readonly(primary)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("INSERT INTO meta(key, value) VALUES ('k', 'v')")
    finally:
        ro_conn.close()

    # Modules re-export the same shared helpers.
    assert cli.resolve_db_path is storage.resolve_db_path
    assert collector.resolve_db_path is storage.resolve_db_path
    assert collector.open_db is storage.open_db
    assert cli._open_db_readonly is storage.open_db_readonly
    assert spa._open_db_readonly is storage.open_db_readonly
    assert cli._pooled_ols_burn_rate_pct_per_hr is forecast.pooled_ols_burn_rate_pct_per_hr
    assert collector._pooled_ols_burn_rate_pct_per_hr is forecast.pooled_ols_burn_rate_pct_per_hr
