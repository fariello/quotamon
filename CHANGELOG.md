# Changelog

All notable changes to `quotamon` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Standalone `quotamon` Python package (MIT license, Python 3.10 through 3.14) with CLI entrypoints `quotamon`, `quotamon-collector`, `quotamon-setup`, `agy-quota`, `gemini-quota`, `codex-quota`, and `agy-quota-collector`.
- Interactive 6-step walk-through setup wizard (`quotamon setup`, `quotamon install`, `quotamon init`, `quotamon-setup`, and `./install.sh`) built on a reusable framed terminal UI kit (`quotamon/ui.py` and `quotamon/wizard.py`) with rounded borders, Powerline pill badges, `NO_COLOR`/ASCII fallback, environment discovery, safe legacy SQLite WAL migration, `systemd --user` and macOS `launchd` scheduling, persistent static web auto-publishing (`~/.config/quotamon/config.json`), pre-write plan review, and `--dry-run` / `--yes` / `--json` modes.
- Persistent user configuration (`quotamon/config.py`) and atomic static HTML explorer auto-publishing (`--spa-out` / `--no-spa-out`, `QUOTAMON_SPA_OUT`, or `spa_out` in `config.json`) in `quotamon-collector collect`, writing mode `0644` files atomically via `os.replace` for direct serving behind Apache, nginx, or Caddy.
- Antigravity (`agy`) quota and AI Credits collection strictly through official `agy usage --output-format json` and `agy -p /credits --output-format json` CLI commands, with 15-minute idle-skip background polling.
- Passive OpenAI Codex (`codex`) quota ingestion from local session rollout files (`~/.codex/sessions/**/rollout-*.jsonl`, honoring `$CODEX_HOME`) with zero extra API or network calls, classifying 5-hour, weekly, and monthly buckets by `window_minutes` and reporting 100% remaining when a passive window reset has elapsed.
- Shared 4-hour pooled fixed-effects ordinary least squares (OLS) burn-rate forecaster (`quotamon/forecast.py`) used across the terminal dashboard and collector baseline forecasts.
- Shared SQLite Write-Ahead Logging (WAL) storage and path resolution layer (`quotamon/storage.py`) supporting `QUOTAMON_DB`, legacy `AGY_QUOTA_DB`, `~/.local/share/quotamon/quota_history.db`, and fallback to `~/.local/share/agy-quota/quota_history.db`.
- Self-contained offline HTML/JavaScript Single-Page Application (SPA) explorer (`quotamon/spa.py`) with zero external CDN or network dependencies, interactive zoom/pan, provider and bucket filters, forecast replay, multi-window backtest scoring, usage heatmaps, and CSV/JSON export.
- Systemd user unit templates (`systemd/quotamon-collector.service` and `systemd/quotamon-collector.timer`) configured for 15-minute `OnCalendar=*:0/15:00` collection with `TimeoutStartSec=75`.
- GitHub Actions workflows for Python 3.10 through 3.14 tests, `ruff`, `mypy`, generated SPA JavaScript syntax checks (`node --check`), and `gitleaks` secret scanning.
- Repository decision log (`DECISIONS.md`) recording initial project decisions D1 through D5.
