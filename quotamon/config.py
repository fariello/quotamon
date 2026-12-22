"""Persistent user configuration for quotamon (``~/.config/quotamon/config.json``).

Stores machine-local preferences configured by ``quotamon setup`` (install,
update, or reconfigure) so ``quotamon-collector`` and ``quotamon`` pick up
changes immediately without editing systemd units or shell wrappers.
"""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_SPA_TITLE = "quotamon - Quota & Predictions Explorer"
DEFAULT_SPA_FILE_MODE = 0o644


@dataclass(frozen=True)
class QuotamonConfig:
    """User-level persistent settings stored in ``config.json``."""

    db_path: str | None = None
    spa_out: str | None = None
    spa_days: float | None = None
    spa_title: str | None = None
    spa_mode: str | None = None


def default_config_path(home_dir: Path | None = None) -> Path:
    """Resolve the user config path (honors ``QUOTAMON_CONFIG`` and ``XDG_CONFIG_HOME``)."""
    env_cfg = os.environ.get("QUOTAMON_CONFIG", "").strip()
    if env_cfg and home_dir is None:
        return Path(env_cfg).expanduser()
    if home_dir is None:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg:
            return Path(xdg).expanduser() / "quotamon" / "config.json"
        base = Path.home()
    else:
        base = Path(home_dir)
    return base / ".config" / "quotamon" / "config.json"


def normalize_spa_out_path(raw: str | Path) -> Path:
    """Normalize a static SPA publish target (directory paths resolve to ``<dir>/index.html``)."""
    raw_str = str(raw).strip()
    p = Path(raw_str).expanduser()
    if raw_str.endswith(("/", os.sep)) or p.is_dir():
        return p / "index.html"
    return p


def parse_octal_mode(mode_str: str | None, default: int = DEFAULT_SPA_FILE_MODE) -> int:
    """Parse an octal permission string such as ``'0644'`` or ``'644'``."""
    if not mode_str:
        return default
    cleaned = str(mode_str).strip().lower().removeprefix("0o")
    try:
        val = int(cleaned, 8)
    except ValueError:
        return default
    if 0 <= val <= 0o777:
        return val
    return default


def load_config(config_path: Path | None = None) -> QuotamonConfig:
    """Load persistent configuration; returns empty defaults if missing or invalid."""
    path = default_config_path() if config_path is None else Path(config_path)
    if not path.is_file():
        return QuotamonConfig()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return QuotamonConfig()
    if not isinstance(data, dict):
        return QuotamonConfig()

    def _opt_str(key: str) -> str | None:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        return None

    raw_days = data.get("spa_days")
    spa_days: float | None = None
    if isinstance(raw_days, (int, float)) and not isinstance(raw_days, bool) and raw_days > 0:
        spa_days = float(raw_days)

    return QuotamonConfig(
        db_path=_opt_str("db_path"),
        spa_out=_opt_str("spa_out"),
        spa_days=spa_days,
        spa_title=_opt_str("spa_title"),
        spa_mode=_opt_str("spa_mode"),
    )


def save_config(cfg: QuotamonConfig, config_path: Path | None = None) -> Path:
    """Atomically write ``config.json`` while preserving any unknown keys."""
    path = default_config_path() if config_path is None else Path(config_path)
    existing: dict[str, Any] = {}
    if path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError, ValueError):
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = dict(loaded)

    updates: dict[str, Any] = {
        "db_path": cfg.db_path,
        "spa_out": cfg.spa_out,
        "spa_days": cfg.spa_days,
        "spa_title": cfg.spa_title,
        "spa_mode": cfg.spa_mode,
    }
    for key, val in updates.items():
        if val is None:
            existing.pop(key, None)
        else:
            existing[key] = val

    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)

    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(
            json.dumps(existing, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
        tmp_path.replace(path)
    except OSError:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        raise
    return path


def resolve_spa_publish_settings(
    *,
    cli_spa_out: str | Path | None = None,
    disable_spa_out: bool = False,
    cli_days: float | None = None,
    cli_title: str | None = None,
    config_path: Path | None = None,
) -> tuple[Path | None, float | None, str, int]:
    """Resolve effective ``(out_path, days, title, file_mode)`` for collector SPA publishing.

    Precedence:
    1. ``--no-spa-out`` disables publishing.
    2. Explicit ``--spa-out PATH`` CLI flag.
    3. ``QUOTAMON_SPA_OUT`` environment variable.
    4. ``spa_out`` in ``~/.config/quotamon/config.json``.
    """
    cfg = load_config(config_path)
    days = cli_days if cli_days is not None else cfg.spa_days
    title = cli_title if cli_title is not None else (cfg.spa_title or DEFAULT_SPA_TITLE)
    file_mode = parse_octal_mode(cfg.spa_mode, default=DEFAULT_SPA_FILE_MODE)

    if disable_spa_out:
        return None, days, title, file_mode

    if cli_spa_out is not None and str(cli_spa_out).strip():
        return normalize_spa_out_path(cli_spa_out), days, title, file_mode

    env_out = os.environ.get("QUOTAMON_SPA_OUT", "").strip()
    if env_out:
        return normalize_spa_out_path(env_out), days, title, file_mode

    if cfg.spa_out:
        return normalize_spa_out_path(cfg.spa_out), days, title, file_mode

    return None, days, title, file_mode
