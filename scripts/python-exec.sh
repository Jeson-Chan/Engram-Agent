#!/usr/bin/env bash
# Cross-platform Python 3.12 resolver for Engram quality gates.
# Precedence: $ENGRAM_PYTHON -> .venv -> D:/Python/Python312/python.exe -> python3 -> python.
set -euo pipefail
root=$(git -C "$(dirname "${BASH_SOURCE[0]}")/.." rev-parse --show-toplevel 2>/dev/null || pwd)

pick_python() {
  if [[ -n "${ENGRAM_PYTHON:-}" && -x "$ENGRAM_PYTHON" ]]; then echo "$ENGRAM_PYTHON"; return; fi
  if [[ -x "$root/.venv/Scripts/python.exe" ]]; then echo "$root/.venv/Scripts/python.exe"; return; fi
  if [[ -x "$root/.venv/bin/python" ]]; then echo "$root/.venv/bin/python"; return; fi
  if [[ -x "/d/Python/Python312/python.exe" ]]; then echo "/d/Python/Python312/python.exe"; return; fi
  if [[ -x "D:/Python/Python312/python.exe" ]]; then echo "D:/Python/Python312/python.exe"; return; fi
  if command -v python3 >/dev/null 2>&1; then command -v python3; return; fi
  command -v python
}

PY=$(pick_python)
exec "$PY" "$@"
