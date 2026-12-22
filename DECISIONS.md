# Architectural and Project Decisions

This file records settled repository-wide decisions for `quotamon`. Entries are append-only and dated.

## D1: Add GitHub Actions CI before pushing `main` to `origin`

- **Date:** 2026-12-22
- **Status:** accepted
- **Source:** user via `/aw-askme` (Open Decision 1 from bootstrap handoff)
- **Decision:** Add a GitHub Actions continuous integration (CI) workflow covering `pytest` across Python 3.9 through 3.14, `mypy`, `ruff`, and `node --check` on generated Single-Page Application (SPA) JavaScript, resolve or configure the 25 existing `ruff` findings so CI passes, and then push `main` to `origin` (`git@github.com:fariello/quotamon`) after explicit push approval.
- **User rationale:** No reason was given.
- **Context:** On 2026-12-22, `main` had 6 local commits (tip `993727a`), `.github/workflows/secret-scan.yml` existed, and `origin` had no pushed branches. Locally, `python3 -m pytest` (33 passed on Python 3.14), `mypy quotamon` (0 issues across 5 files), and `aw check-local-leaks` (0 findings across 422 files) passed, while `ruff check quotamon tests` (`ruff 0.16.3`) reported 25 findings because `pyproject.toml` did not define an explicit `[tool.ruff.lint]` rule set.

## D2: Migrate local workstation collector unit and SQLite database to `quotamon`

- **Date:** 2026-12-22
- **Status:** accepted
- **Source:** user via `/aw-askme` (Open Decision 2 from bootstrap handoff)
- **Decision:** Migrate this workstation from `agy-quota-collector.{service,timer}` and `~/.local/share/agy-quota/quota_history.db` to `quotamon-collector.{service,timer}` and `~/.local/share/quotamon/quota_history.db` with a compatibility symlink from `~/.local/share/agy-quota`. During migration, stop `agy-quota-collector.timer`, checkpoint the SQLite Write-Ahead Logging (WAL) file before moving the database, align `systemd/quotamon-collector.{service,timer}` with the live 15-minute `OnCalendar=*:0/15:00` schedule and `TimeoutStartSec=75` setting, and enable `quotamon-collector.timer`.
- **User rationale:** No reason was given.
- **Context:** On 2026-12-22, `agy-quota-collector.timer` was active and writing to `~/.local/share/agy-quota/quota_history.db` (3.7 MiB, mode `0600`, WAL active, 2,353 polls with 2,315 successful) through `~/.local/bin/agy-quota-collector` (which already invokes `quotamon.collector:main`). `~/.local/share/quotamon/` did not exist and `quotamon-collector.timer` was inactive.

## D3: Limit `quotamon` `0.1.0` to authoritative quota providers (Antigravity and OpenAI Codex)

- **Date:** 2026-12-22
- **Status:** accepted
- **Source:** user via `/aw-askme` (Open Decision 3 from bootstrap handoff)
- **Decision:** Keep `quotamon` `0.1.0` restricted to providers that expose authoritative remaining-quota percentages and reset timestamps (Antigravity via official `agy` CLI commands and OpenAI Codex via passive local rollout JSONL logs). Defer Claude Code and Kiro until they provide an official CLI or local quota surface, or until a post-`0.1.0` specification introduces a separate opt-in token-spend tracker.
- **User rationale:** No reason was given.
- **Context:** On 2026-12-22, `~/.claude/projects/` on this workstation contained 17 JSONL session files with 649 per-turn `"usage"` token records and 0 `rate_limit` entries, and neither `claude` nor `kiro-cli` exposed an official CLI quota percentage command.

## D4: Refactor shared forecast and storage modules and add `CHANGELOG.md` before `0.1.0` PyPI release

- **Date:** 2026-12-22
- **Status:** accepted
- **Source:** user via `/aw-askme` (Open Decision 4 from bootstrap handoff)
- **Decision:** Extract the duplicated pooled ordinary least squares (OLS) forecast helpers into `quotamon/forecast.py` and the shared SQLite/path helpers into `quotamon/storage.py`, add `CHANGELOG.md`, complete GitHub Actions CI (D1) and the local workstation collector cutover (D2), and then prepare `quotamon` `0.1.0` for PyPI publication (with separate explicit approval before tagging or publishing).
- **User rationale:** No reason was given.
- **Context:** On 2026-12-22, `pyproject.toml` declared `quotamon` version `0.1.0` with `setuptools.build_meta` and MIT license, `CHANGELOG.md` did not exist, `quotamon/cli.py` (3,714 lines) and `quotamon/collector.py` (1,758 lines) duplicated `_ols_burn_rate_pct_per_hr`, `_pooled_ols_burn_rate_pct_per_hr`, `resolve_db_path`, and `fetch_live_credits`, and `quotamon/cli.py` and `quotamon/spa.py` (3,073 lines) duplicated `_open_db_readonly`.

## D5: Set minimum supported Python version to 3.10 (drop EOL Python 3.9)

- **Date:** 2026-12-22
- **Status:** accepted
- **Source:** user via `/aw-askme` (CI follow-up after first push)
- **Decision:** Drop end-of-life Python 3.9 from `.github/workflows/tests.yml`, `pyproject.toml` (`requires-python = ">=3.10"`, classifiers, `[tool.ruff] target-version = "py310"`), and `CHANGELOG.md`, supporting Python 3.10 through 3.14 (refining the Python version range in D1).
- **User rationale:** No reason was given.
- **Context:** On 2026-12-22, GitHub Actions run `51190620300` passed `lint-typecheck-spa` and Python 3.10 through 3.14, while `test (3.9)` failed because `ubuntu-latest` (Ubuntu 26.04) no longer ships prebuilt Python 3.9 (EOL October 2025), and `[tool.mypy]` already targeted `python_version = "3.10"`.




