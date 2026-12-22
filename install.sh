#!/usr/bin/env bash
# Bootstrap installer for quotamon.
# Installs the package into a dedicated virtualenv (or the active virtualenv)
# and launches the interactive framed walk-through wizard (`quotamon setup`).

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${QUOTAMON_VENV:-$HOME/.local/share/quotamon/venv}"
EDITABLE=0
NO_WIZARD=0
WIZARD_ARGS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --editable|-e)
      EDITABLE=1
      shift
      ;;
    --no-wizard)
      NO_WIZARD=1
      shift
      ;;
    --venv)
      if [ $# -lt 2 ]; then
        echo "Error: --venv requires a directory path." >&2
        exit 2
      fi
      VENV_DIR="$2"
      shift 2
      ;;
    -h|--help)
      cat <<'EOF'
Usage: ./install.sh [OPTIONS] [-- WIZARD_ARGS...]

Bootstrap installer for quotamon. Installs the Python package and launches the
interactive walk-through setup wizard (`quotamon setup`).

Installer options:
  -e, --editable     Install in editable mode from this checkout
  --venv DIR         Virtualenv directory (default: ~/.local/share/quotamon/venv)
  --no-wizard        Install package only without running `quotamon setup`
  -h, --help         Show this help text

Any other flags (such as --dry-run, --yes, --no-timer, --no-color) are forwarded
directly to `quotamon setup`.
EOF
      exit 0
      ;;
    --)
      shift
      WIZARD_ARGS+=("$@")
      break
      ;;
    *)
      WIZARD_ARGS+=("$1")
      shift
      ;;
  esac
done

PYTHON_BIN=""
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      PYTHON_BIN="$(command -v "$cand")"
      break
    fi
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo "Error: Python 3.10 or newer is required to install quotamon." >&2
  exit 1
fi

if [ -n "${VIRTUAL_ENV:-}" ] && [ -x "${VIRTUAL_ENV}/bin/python" ]; then
  TARGET_PY="${VIRTUAL_ENV}/bin/python"
else
  if [ ! -x "${VENV_DIR}/bin/python" ]; then
    mkdir -p "$(dirname -- "$VENV_DIR")"
    "$PYTHON_BIN" -m venv "$VENV_DIR"
  fi
  TARGET_PY="${VENV_DIR}/bin/python"
fi

if [ "$EDITABLE" -eq 1 ]; then
  "$TARGET_PY" -m pip install --quiet --upgrade -e "$SCRIPT_DIR"
else
  "$TARGET_PY" -m pip install --quiet --upgrade "$SCRIPT_DIR"
fi

if [ "$NO_WIZARD" -eq 1 ]; then
  echo "Installed quotamon using ${TARGET_PY}. Run 'quotamon setup' when ready."
  exit 0
fi

exec "$TARGET_PY" -m quotamon.wizard --install-launchers "${WIZARD_ARGS[@]}"
