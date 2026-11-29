#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

python3 -B -m py_compile gemini_protocol.py gemini_ax.py gemini_desktop.py tests/test_gemini_desktop.py
bash -n bin/gemini-desktop

if command -v mypy >/dev/null 2>&1; then
  mypy --ignore-missing-imports --follow-imports=silent gemini_protocol.py gemini_desktop.py gemini_ax.py
fi

python3 -B -m unittest discover -s tests -v
