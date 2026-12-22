"""Shared SQLite database path resolution, schema, and connection helpers.

Used by ``quotamon.cli``, ``quotamon.collector``, and ``quotamon.spa`` so all
readers and writers share one canonical database path resolution order, WAL
schema setup, and read-only opener.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS polls (
    poll_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_epoch REAL NOT NULL,
    ts_utc TEXT NOT NULL,
    ts_local TEXT NOT NULL,
    local_date TEXT NOT NULL,
    local_dow INTEGER NOT NULL,
    local_hour INTEGER NOT NULL,
    ok INTEGER NOT NULL,
    source TEXT NOT NULL,
    latency_ms INTEGER,
    error_text TEXT,
    plan_tier TEXT,
    load_1m REAL,
    active_agy_headless INTEGER NOT NULL DEFAULT 0,
    active_agy_interactive INTEGER NOT NULL DEFAULT 0,
    active_opencode INTEGER NOT NULL DEFAULT 0,
    active_codex INTEGER NOT NULL DEFAULT 0,
    active_kiro INTEGER NOT NULL DEFAULT 0,
    active_aw_runner INTEGER NOT NULL DEFAULT 0,
    active_models_json TEXT NOT NULL DEFAULT '[]',
    raw_groups_json TEXT,
    remaining_credits REAL,
    credits_source TEXT,
    credits_latency_ms INTEGER,
    credits_error TEXT,
    credits_dt_seconds REAL,
    credits_delta REAL,
    credits_is_topup INTEGER NOT NULL DEFAULT 0,
    credits_burn_per_hr REAL
);

CREATE INDEX IF NOT EXISTS idx_polls_ts_epoch ON polls(ts_epoch);
CREATE INDEX IF NOT EXISTS idx_polls_local_date ON polls(local_date);
CREATE INDEX IF NOT EXISTS idx_polls_dow_hour ON polls(local_dow, local_hour);

CREATE TABLE IF NOT EXISTS bucket_samples (
    poll_id INTEGER NOT NULL REFERENCES polls(poll_id) ON DELETE CASCADE,
    bucket_id TEXT NOT NULL,
    remaining_fraction REAL NOT NULL,
    remaining_pct REAL NOT NULL,
    reset_time_utc TEXT,
    reset_epoch REAL,
    reset_in_seconds INTEGER,
    window_seconds INTEGER,
    window_start_epoch REAL,
    dt_seconds REAL,
    delta_pct REAL,
    is_reset INTEGER NOT NULL DEFAULT 0,
    burn_pct_per_hr REAL,
    window_avg_pct_per_hr REAL,
    agy_quota_forecast_rate_pct_per_hr REAL,
    agy_quota_proj_pct_at_reset REAL,
    agy_quota_eta_zero_epoch REAL,
    PRIMARY KEY (poll_id, bucket_id)
);

CREATE INDEX IF NOT EXISTS idx_bucket_samples_bucket_poll
    ON bucket_samples(bucket_id, poll_id);
CREATE INDEX IF NOT EXISTS idx_bucket_samples_bucket_window
    ON bucket_samples(bucket_id, window_start_epoch);

CREATE VIEW IF NOT EXISTS v_intervals AS
SELECT
    p.poll_id,
    p.ts_epoch,
    p.ts_utc,
    p.ts_local,
    p.local_date,
    p.local_dow,
    p.local_hour,
    p.source,
    p.latency_ms,
    p.plan_tier,
    p.load_1m,
    p.active_agy_headless,
    p.active_agy_interactive,
    p.active_opencode,
    p.active_codex,
    p.active_kiro,
    p.active_aw_runner,
    (p.active_agy_headless + p.active_opencode + p.active_codex + p.active_kiro) AS active_headless_total,
    p.active_models_json,
    b.bucket_id,
    b.remaining_fraction,
    b.remaining_pct,
    b.reset_time_utc,
    b.reset_epoch,
    b.reset_in_seconds,
    b.window_seconds,
    b.window_start_epoch,
    b.dt_seconds,
    b.delta_pct,
    b.is_reset,
    b.burn_pct_per_hr,
    b.window_avg_pct_per_hr,
    b.agy_quota_forecast_rate_pct_per_hr,
    b.agy_quota_proj_pct_at_reset,
    b.agy_quota_eta_zero_epoch
FROM polls p
JOIN bucket_samples b ON b.poll_id = p.poll_id
WHERE p.ok = 1;

CREATE VIEW IF NOT EXISTS v_hourly_profile AS
SELECT
    bucket_id,
    local_dow,
    local_hour,
    COUNT(*) AS sample_count,
    SUM(CASE WHEN burn_pct_per_hr > 0.05 THEN 1 ELSE 0 END) AS active_samples,
    ROUND(100.0 * SUM(CASE WHEN burn_pct_per_hr > 0.05 THEN 1 ELSE 0 END) / COUNT(*), 2) AS active_pct,
    ROUND(AVG(burn_pct_per_hr), 4) AS mean_burn_pct_per_hr,
    ROUND(MAX(burn_pct_per_hr), 4) AS peak_burn_pct_per_hr,
    ROUND(AVG(active_agy_headless + active_opencode + active_codex + active_kiro), 2) AS mean_headless_agents
FROM v_intervals
WHERE is_reset = 0 AND burn_pct_per_hr IS NOT NULL
GROUP BY bucket_id, local_dow, local_hour;

CREATE VIEW IF NOT EXISTS v_windows AS
SELECT
    bucket_id,
    ROUND(window_start_epoch / 300.0) * 300 AS window_cluster_epoch,
    MIN(ts_utc) AS first_seen_utc,
    MAX(ts_utc) AS last_seen_utc,
    MAX(reset_time_utc) AS reset_time_utc,
    COUNT(*) AS samples,
    ROUND(MAX(remaining_pct), 4) AS max_remaining_pct,
    ROUND(MIN(remaining_pct), 4) AS min_remaining_pct,
    ROUND(SUM(CASE WHEN is_reset = 0 AND delta_pct > 0 THEN delta_pct ELSE 0.0 END), 4) AS observed_burned_pct,
    ROUND(MAX(CASE WHEN is_reset = 0 THEN burn_pct_per_hr ELSE NULL END), 3) AS peak_burn_pct_per_hr,
    SUM(CASE WHEN is_reset = 0 AND burn_pct_per_hr > 0.05 THEN 1 ELSE 0 END) AS active_samples,
    MAX(CASE WHEN remaining_pct <= 0.05 THEN 1 ELSE 0 END) AS hit_zero
FROM v_intervals
WHERE window_start_epoch IS NOT NULL
GROUP BY bucket_id, ROUND(window_start_epoch / 300.0) * 300;

CREATE VIEW IF NOT EXISTS v_forecast_backtest AS
SELECT
    i.poll_id,
    i.ts_utc,
    i.bucket_id,
    i.remaining_pct,
    i.reset_in_seconds,
    i.agy_quota_forecast_rate_pct_per_hr,
    i.agy_quota_proj_pct_at_reset,
    w.min_remaining_pct AS actual_min_remaining_pct,
    ROUND(i.agy_quota_proj_pct_at_reset - w.min_remaining_pct, 3) AS proj_error_pct,
    w.hit_zero AS actual_hit_zero
FROM v_intervals i
JOIN v_windows w
  ON w.bucket_id = i.bucket_id
 AND w.window_cluster_epoch = ROUND(i.window_start_epoch / 300.0) * 300
WHERE i.agy_quota_proj_pct_at_reset IS NOT NULL
  AND i.reset_epoch IS NOT NULL
  AND i.reset_epoch < CAST(strftime('%s', 'now') AS REAL);
"""

CREDITS_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("remaining_credits", "REAL"),
    ("credits_source", "TEXT"),
    ("credits_latency_ms", "INTEGER"),
    ("credits_error", "TEXT"),
    ("credits_dt_seconds", "REAL"),
    ("credits_delta", "REAL"),
    ("credits_is_topup", "INTEGER NOT NULL DEFAULT 0"),
    ("credits_burn_per_hr", "REAL"),
)

CREDITS_VIEW_SQL = """
CREATE VIEW IF NOT EXISTS v_credits AS
SELECT
    poll_id,
    ts_epoch,
    ts_utc,
    ts_local,
    local_date,
    local_dow,
    local_hour,
    source,
    credits_source,
    credits_latency_ms,
    plan_tier,
    load_1m,
    active_agy_headless,
    active_agy_interactive,
    active_opencode,
    active_codex,
    active_kiro,
    active_aw_runner,
    (active_agy_headless + active_opencode + active_codex + active_kiro) AS active_headless_total,
    active_models_json,
    remaining_credits,
    credits_dt_seconds,
    credits_delta,
    credits_is_topup,
    credits_burn_per_hr
FROM polls
WHERE remaining_credits IS NOT NULL;
"""


def default_data_dir() -> Path:
    """Return the default longitudinal quota data directory under the current home."""
    return Path.home() / ".local" / "share" / "quotamon"


def legacy_agy_db_path() -> Path:
    """Return the legacy agy-quota SQLite DB path for migration fallback."""
    return Path.home() / ".local" / "share" / "agy-quota" / "quota_history.db"


def default_db_path() -> Path:
    """Return the default collector SQLite database path under the current home."""
    primary = default_data_dir() / "quota_history.db"
    if primary.is_file():
        return primary
    legacy = legacy_agy_db_path()
    if legacy.is_file():
        return legacy
    return primary


def resolve_db_path(custom_db: str | Path | None = None) -> Path:
    """Resolve the SQLite DB path from explicit arg, env var, config.json, or default."""
    if custom_db:
        return Path(custom_db).expanduser()
    for env_name in ("QUOTAMON_DB", "AGY_QUOTA_DB"):
        env_db = os.environ.get(env_name, "").strip()
        if env_db:
            return Path(env_db).expanduser()
    from quotamon.config import load_config

    cfg_db = load_config().db_path
    if cfg_db:
        return Path(cfg_db).expanduser()
    return default_db_path()


def open_db_readonly(db_path: Path) -> sqlite3.Connection:
    """Open the collector SQLite database strictly read-only."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=5.0)


def open_db(db_path: Path) -> sqlite3.Connection:
    """Open or initialize the collector SQLite database in WAL mode with owner-only perms."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(db_path.parent, 0o700)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.executescript(SCHEMA_SQL)
    existing_cols = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(polls)").fetchall()
    }
    for col_name, col_def in CREDITS_MIGRATION_COLUMNS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE polls ADD COLUMN {col_name} {col_def}")
    conn.executescript(CREDITS_VIEW_SQL)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(db_path, 0o600)
    return conn
