"""Passive local quota provider for OpenAI Codex CLI session transcripts.

Reads ``rate_limits`` snapshots emitted inside ``~/.codex/sessions/**/rollout-*.jsonl``
(or ``$CODEX_HOME/sessions``) with ZERO extra API or network calls.

Codex CLI writes ``event_msg`` / ``token_count`` records containing a structured
``payload.rate_limits`` object:

    {
      "limit_id": "codex",
      "primary": {"used_percent": 1.0, "window_minutes": 300, "resets_at": 1797064911},
      "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": 1797556117},
      "credits": {"has_credits": true, "unlimited": false, "balance": null},
      "plan_type": "team"
    }

Windows are classified by ``window_minutes`` (rather than assuming primary is always 5h,
because Team/Free plans sometimes emit a single 7-day or 30-day window in ``primary``):
- ``<= 360`` min (e.g. 300m / 5h)    -> ``codex-5h``
- ``<= 14400`` min (e.g. 10080m / 7d) -> ``codex-weekly``
- ``> 14400`` min (e.g. 43200m / 30d) -> ``codex-monthly``

All percentages are normalized to ``remaining_fraction`` in ``[0.0, 1.0]``
(``(100.0 - used_percent) / 100.0``) so Codex shares the exact same analytics,
4-hour pooled OLS forecaster, SQLite schema, and SPA explorer as Antigravity.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CODEX_SOURCE = "codex-sessions"
CODEX_BACKFILL_SOURCE = "codex-sessions:backfill"

CODEX_BUCKET_IDS = ("codex-5h", "codex-weekly", "codex-monthly")


@dataclass(frozen=True)
class CodexPollSample:
    """One chronologically ordered Codex quota observation extracted from local JSONL."""

    ts_epoch: float
    buckets: dict[str, dict[str, Any]]
    plan_type: str | None = None
    limit_id: str | None = None
    credits: dict[str, Any] | None = None
    raw_rate_limits: dict[str, Any] | None = None


def default_codex_sessions_dir() -> Path:
    """Return the default Codex CLI sessions directory (honors ``CODEX_HOME``)."""
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    if codex_home:
        return Path(codex_home).expanduser() / "sessions"
    return Path.home() / ".codex" / "sessions"


def resolve_codex_sessions_dir(custom_dir: str | Path | None = None) -> Path:
    """Resolve Codex sessions directory from explicit argument, env var, or default."""
    if custom_dir:
        p = Path(custom_dir).expanduser()
        if (p / "sessions").is_dir() and not any(p.glob("rollout-*.jsonl")):
            return p / "sessions"
        return p
    return default_codex_sessions_dir()


def parse_iso_utc_epoch(ts_str: str | None) -> float | None:
    """Parse an ISO-8601 UTC timestamp string into Unix epoch seconds."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    s = ts_str.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def epoch_to_iso_utc(epoch: float | None) -> str:
    """Format Unix epoch seconds as an ISO-8601 UTC string (YYYY-MM-DDTHH:MM:SSZ)."""
    if epoch is None:
        return ""
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except (OSError, OverflowError, ValueError):
        return ""


def classify_codex_window(
    window_minutes: float | None,
) -> tuple[str, float] | None:
    """Map Codex ``window_minutes`` to ``(bucket_id, window_seconds)``."""
    if window_minutes is None:
        return None
    try:
        mins = float(window_minutes)
    except (TypeError, ValueError):
        return None
    if mins <= 0:
        return None
    if mins <= 360.0:
        return "codex-5h", mins * 60.0
    if mins <= 14_400.0:
        return "codex-weekly", mins * 60.0
    return "codex-monthly", mins * 60.0


def parse_codex_rate_limits_event(obj: Any) -> CodexPollSample | None:
    """Parse one JSONL record from a Codex rollout log into a :class:`CodexPollSample`."""
    if not isinstance(obj, dict):
        return None
    ts_epoch = parse_iso_utc_epoch(obj.get("timestamp"))
    if ts_epoch is None or ts_epoch <= 0:
        return None

    payload = obj.get("payload")
    if not isinstance(payload, dict):
        return None
    rl = payload.get("rate_limits")
    if not isinstance(rl, dict):
        return None

    buckets: dict[str, dict[str, Any]] = {}
    for slot_name in ("primary", "secondary"):
        slot = rl.get(slot_name)
        if not isinstance(slot, dict):
            continue
        used_raw = slot.get("used_percent")
        if used_raw is None:
            continue
        try:
            used_pct = float(used_raw)
        except (TypeError, ValueError):
            continue
        classified = classify_codex_window(slot.get("window_minutes"))
        if classified is None:
            continue
        bucket_id, window_secs = classified
        rem_frac = max(0.0, min(1.0, (100.0 - used_pct) / 100.0))
        resets_at_raw = slot.get("resets_at")
        reset_epoch: float | None = None
        if resets_at_raw is not None:
            try:
                reset_epoch = float(resets_at_raw)
            except (TypeError, ValueError):
                reset_epoch = None
        reset_iso = epoch_to_iso_utc(reset_epoch)
        buckets[bucket_id] = {
            "remaining_fraction": rem_frac,
            "reset_time": reset_iso,
            "reset_epoch": reset_epoch,
            "window_seconds": window_secs,
        }

    if not buckets:
        return None

    plan_type = rl.get("plan_type")
    if plan_type is not None:
        plan_type = str(plan_type).strip() or None

    limit_id = rl.get("limit_id")
    if limit_id is not None:
        limit_id = str(limit_id).strip() or None

    credits_raw = rl.get("credits")
    credits_clean: dict[str, Any] | None = None
    if isinstance(credits_raw, dict):
        bal_raw = credits_raw.get("balance")
        bal_val: float | None = None
        if bal_raw is not None:
            try:
                bal_val = float(bal_raw)
            except (TypeError, ValueError):
                bal_val = None
        credits_clean = {
            "has_credits": bool(credits_raw.get("has_credits", False)),
            "unlimited": bool(credits_raw.get("unlimited", False)),
            "balance": bal_val,
        }

    return CodexPollSample(
        ts_epoch=ts_epoch,
        buckets=buckets,
        plan_type=plan_type,
        limit_id=limit_id,
        credits=credits_clean,
        raw_rate_limits=rl,
    )


def _sample_meaningfully_changed(
    prev: CodexPollSample,
    curr: CodexPollSample,
    min_interval_secs: float,
) -> bool:
    """Return True if ``curr`` represents a state change or elapsed cadence since ``prev``."""
    if (curr.ts_epoch - prev.ts_epoch) >= min_interval_secs:
        return True
    if set(curr.buckets.keys()) != set(prev.buckets.keys()):
        return True
    for bid, b_curr in curr.buckets.items():
        b_prev = prev.buckets[bid]
        if (
            abs(
                float(b_curr["remaining_fraction"])
                - float(b_prev["remaining_fraction"])
            )
            >= 0.0005
        ):
            return True
        r_curr = b_curr.get("reset_epoch")
        r_prev = b_prev.get("reset_epoch")
        if (r_curr is None) != (r_prev is None):
            return True
        if r_curr is not None and r_prev is not None and abs(r_curr - r_prev) >= 60.0:
            return True
    return False


def scan_codex_sessions(
    sessions_dir: str | Path | None = None,
    *,
    since_epoch: float | None = None,
    min_interval_secs: float = 60.0,
) -> tuple[list[CodexPollSample], int]:
    """Scan local Codex rollout JSONL logs and return deduplicated chronological samples.

    Returns ``(samples, files_scanned)``. Never makes network or subprocess calls.
    """
    root = resolve_codex_sessions_dir(sessions_dir)
    if not root.is_dir():
        return [], 0

    candidates = sorted(root.rglob("rollout-*.jsonl"))
    raw_samples: list[CodexPollSample] = []
    files_scanned = 0

    for path in candidates:
        if since_epoch is not None:
            try:
                if path.stat().st_mtime < (since_epoch - 3600.0):
                    continue
            except OSError:
                continue
        files_scanned += 1
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"rate_limits"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    sample = parse_codex_rate_limits_event(obj)
                    if sample is None:
                        continue
                    if since_epoch is not None and sample.ts_epoch <= since_epoch:
                        continue
                    raw_samples.append(sample)
        except OSError:
            continue

    if not raw_samples:
        return [], files_scanned

    raw_samples.sort(key=lambda s: s.ts_epoch)

    if min_interval_secs <= 0:
        return raw_samples, files_scanned

    deduped: list[CodexPollSample] = [raw_samples[0]]
    for sample in raw_samples[1:]:
        if _sample_meaningfully_changed(deduped[-1], sample, min_interval_secs):
            deduped.append(sample)
    return deduped, files_scanned


def latest_codex_snapshot(
    sessions_dir: str | Path | None = None,
    *,
    now_ts: float | None = None,
    max_inactive_monthly_age_secs: float = 7 * 86_400.0,
) -> dict[str, Any] | None:
    """Return the latest Codex quota snapshot by scanning local rollout logs directly.

    Useful as a zero-setup fallback when no collector SQLite DB exists yet.
    """
    ref = time.time() if now_ts is None else float(now_ts)
    samples, _ = scan_codex_sessions(sessions_dir, min_interval_secs=0.0)
    if not samples:
        return None

    latest_by_bucket: dict[str, tuple[float, dict[str, Any]]] = {}
    latest_ts = samples[-1].ts_epoch
    plan_type = samples[-1].plan_type
    credits = samples[-1].credits

    for s in samples:
        for bid, b_data in s.buckets.items():
            prev = latest_by_bucket.get(bid)
            if prev is None or s.ts_epoch >= prev[0]:
                latest_by_bucket[bid] = (s.ts_epoch, b_data)
        if s.plan_type:
            plan_type = s.plan_type
        if s.credits is not None:
            credits = s.credits

    quota: dict[str, dict[str, Any]] = {}
    for bid, (b_ts, b_data) in latest_by_bucket.items():
        if bid == "codex-monthly":
            r_ep = b_data.get("reset_epoch")
            expired = r_ep is not None and float(r_ep) < ref
            if expired and (ref - b_ts) > max_inactive_monthly_age_secs:
                continue
        r_ep = b_data.get("reset_epoch")
        if r_ep is not None and float(r_ep) <= ref:
            # Passive log has not recorded a newer sample since the window reset -> 100% available.
            entry: dict[str, Any] = {
                "remaining_fraction": 1.0,
                "reset_time": "",
                "reset_in_seconds": 0,
                "updated_at": b_ts,
                "window_reset_elapsed": True,
            }
        else:
            entry = {
                "remaining_fraction": float(b_data["remaining_fraction"]),
                "reset_time": str(b_data.get("reset_time") or ""),
                "updated_at": b_ts,
            }
            if r_ep is not None:
                entry["reset_in_seconds"] = max(0, round(float(r_ep) - ref))
        quota[bid] = entry

    if not quota:
        return None

    return {
        "provider": "codex",
        "plan_tier": f"Codex {plan_type.capitalize()}" if plan_type else "Codex",
        "codex_plan_type": plan_type,
        "codex_credits": credits,
        "quota": quota,
        "quota_updated_at": latest_ts,
    }


def ingest_codex_into_db(
    conn: sqlite3.Connection,
    *,
    record_poll_fn: Callable[..., int],
    sessions_dir: str | Path | None = None,
    full_backfill: bool = False,
    min_interval_secs: float = 60.0,
) -> dict[str, int]:
    """Import Codex session ``rate_limits`` observations into ``quota_history.db`` idempotently."""
    since_epoch: float | None = None
    if not full_backfill:
        row = conn.execute(
            """
            SELECT MAX(ts_epoch)
            FROM polls
            WHERE ok = 1 AND source LIKE 'codex-sessions%'
            """
        ).fetchone()
        if row and row[0] is not None:
            since_epoch = float(row[0])

    samples, files_scanned = scan_codex_sessions(
        sessions_dir,
        since_epoch=since_epoch,
        min_interval_secs=min_interval_secs,
    )
    if not samples:
        return {"imported": 0, "skipped": 0, "files_scanned": files_scanned}

    source_tag = CODEX_BACKFILL_SOURCE if full_backfill else CODEX_SOURCE
    imported = 0
    skipped = 0

    for sample in samples:
        exists = conn.execute(
            """
            SELECT 1 FROM polls
            WHERE source LIKE 'codex-sessions%' AND ABS(ts_epoch - ?) < 1.0
            LIMIT 1
            """,
            (sample.ts_epoch,),
        ).fetchone()
        if exists:
            skipped += 1
            continue

        plan_tier = (
            f"Codex {sample.plan_type.capitalize()}" if sample.plan_type else None
        )
        raw_groups = (
            [sample.raw_rate_limits] if sample.raw_rate_limits is not None else None
        )
        record_poll_fn(
            conn,
            ts_epoch=sample.ts_epoch,
            ok=True,
            source=source_tag,
            buckets=sample.buckets,
            raw_groups=raw_groups,
            plan_tier=plan_tier,
            host_ctx={},
        )
        imported += 1

    return {
        "imported": imported,
        "skipped": skipped,
        "files_scanned": files_scanned,
    }
