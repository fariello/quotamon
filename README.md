# quotamon

Multi-provider AI coding-agent quota monitor, longitudinal SQLite collector, 4-hour pooled fixed-effects OLS burnout forecaster, and offline HTML/JS explorer.

## Supported Providers

- **Antigravity (`agy`)**: Uses the official `agy usage --output-format json` and `agy -p /credits --output-format json` CLI commands to monitor Gemini (5-hour and weekly), Claude/GPT (5-hour and weekly), and AI Credits balances.
- **OpenAI Codex (`codex`)**: Passively reads local `rate_limits` snapshots from `~/.codex/sessions/**/rollout-*.jsonl` (honors `$CODEX_HOME`) with zero extra API or network calls. Supports 5-hour, weekly, and monthly quota windows across Team, Pro, Plus, and Free plans.

## Features

- **Unified Terminal Dashboard (`quotamon`)**: Displays remaining quota bars, reset countdowns, 4-hour pooled fixed-effects OLS burn rates, burnout ETAs, projected remaining quota at reset, AI credits tracking, and optional 2D Braille trajectory plots (`--plot` / `--watch`).
- **Provider-Focused Shortcuts**:
  - `quotamon` - all configured providers (Antigravity + Codex)
  - `agy-quota` / `gemini-quota` - Antigravity (Gemini, Claude/GPT, AI Credits)
  - `codex-quota` - OpenAI Codex (5-hour and weekly windows)
- **Background Collector (`quotamon-collector`)**: Appends longitudinal quota samples, host agent activity, and AI credit snapshots into SQLite (`~/.local/share/quotamon/quota_history.db`, with automatic fallback to legacy `~/.local/share/agy-quota/quota_history.db`). Includes idle-skip throttling for `agy`, passive Codex ingestion, historical backfill (`backfill`), summary reports (`report`), and CSV/JSONL export (`export`).
- **Guided Setup Wizard (`quotamon setup` / `./install.sh`)**: Interactive 6-step terminal walk-through with framed status bars, Powerline pill badges (with automatic plain/ASCII fallback honoring `NO_COLOR`), environment and provider discovery, legacy SQLite migration (with WAL checkpoint and compatibility symlink), 15-minute `systemd --user` or macOS `launchd` setup, persistent static web auto-publishing (`~/.config/quotamon/config.json`), historical backfill, and pre-write plan review (`--dry-run`, `--yes`, `--json`).
- **Offline HTML/JS Explorer (`--html` / `quotamon-collector spa`)**: Generates a single self-contained HTML file with zero CDN or network dependencies. Includes interactive zoom/pan, provider and bucket filters, adjustable lookback window (0.5h to 24h), time-travel forecast replay, multi-window backtest scorecard, day-of-week/hour usage heatmaps, agent/model attribution, and filterable CSV/JSON export.

## Installation

### Guided Install Wizard (Recommended)

From a cloned checkout, run the bootstrap script (creates an isolated virtualenv, installs `~/.local/bin/` launchers, and launches the interactive setup wizard):

```sh
./install.sh
```

Or after installing with `pip`:

```sh
pip install -e .
quotamon setup
```

Useful wizard flags:

```sh
quotamon setup --dry-run                       # Preview detected environment and setup plan without changes
quotamon setup --yes                           # Apply recommended defaults non-interactively
quotamon setup --spa-out /var/www/html/quotamon/ # Persist static web auto-publish (refreshed every 15m)
quotamon setup --no-spa-out                    # Disable persistent static web auto-publish
quotamon setup --no-color --ascii              # Monochrome ASCII output (also honors NO_COLOR)
```

For development and tests:

```sh
pip install -e ".[dev]"
pytest
```

## Quick Start

```sh
# Show unified dashboard (Antigravity + Codex)
quotamon

# Show a single provider
quotamon --provider agy      # or: agy-quota
quotamon --provider codex    # or: codex-quota

# Compact single-line status bar (for tmux / statusline)
quotamon --bar

# JSON output with 4-hour burn forecasts
quotamon --json

# Backfill existing Antigravity and Codex history into SQLite
quotamon-collector backfill

# Collect one sample now (Antigravity + Codex)
quotamon-collector collect

# Check database statistics and latest sample per bucket
quotamon-collector status

# Generate offline interactive HTML explorer across all recorded samples
quotamon --html quotamon-explorer.html
```

## Background 15-Minute Collection (systemd user timer)

Install the unit templates from `systemd/`:

```sh
mkdir -p ~/.config/systemd/user
cp systemd/quotamon-collector.service systemd/quotamon-collector.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now quotamon-collector.timer
systemctl --user status quotamon-collector.timer
```

## Environment Variables & Configuration

- `~/.config/quotamon/config.json` (or `$QUOTAMON_CONFIG` / `$XDG_CONFIG_HOME/quotamon/config.json`): Persistent user configuration managed by `quotamon setup` (supports `spa_out`, `spa_days`, `spa_title`, `spa_mode`, and `db_path`).
- `QUOTAMON_DB` (or legacy `AGY_QUOTA_DB`): Override the SQLite database path (default: `~/.local/share/quotamon/quota_history.db`, falling back to `~/.local/share/agy-quota/quota_history.db` if present).
- `QUOTAMON_SPA_OUT`: Override the static HTML explorer auto-publish path for `quotamon-collector collect` (directories resolve to `<dir>/index.html`).
- `CODEX_HOME`: Override the Codex CLI home directory (sessions are read from `$CODEX_HOME/sessions`, default `~/.codex/sessions`).

## License

MIT. See `LICENSE`.
