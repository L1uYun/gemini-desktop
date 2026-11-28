#!/usr/bin/env bash
set -euo pipefail

SOURCE="${BASH_SOURCE[0]}"
while [[ -L "$SOURCE" ]]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  [[ "$SOURCE" != /* ]] && SOURCE="$DIR/$SOURCE"
done
REPO_DIR="$(cd -P "$(dirname "$SOURCE")/.." && pwd)"

BIN_DIR="$HOME/.local/bin"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --bin-dir)
      [[ $# -ge 2 ]] || { echo "Error: --bin-dir requires an argument" >&2; exit 2; }
      BIN_DIR="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: install.sh [--bin-dir <dir>]"
      exit 0
      ;;
    *)
      echo "Error: unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

PY_BIN="$(command -v python3 || true)"
if [[ -z "$PY_BIN" ]]; then
  echo "Error: python3 (3.9+) is required but was not found" >&2
  exit 1
fi
"$PY_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || {
  echo "Error: Python 3.9+ is required (found $("$PY_BIN" --version 2>&1))" >&2
  exit 1
}

mkdir -p "$BIN_DIR"
ln -sfn "$REPO_DIR/bin/gemini-desktop" "$BIN_DIR/gemini-desktop"

echo "Installed gemini-desktop:"
echo "  Repo        : $REPO_DIR"
echo "  CLI wrapper : $BIN_DIR/gemini-desktop"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "  [warn] Gemini Desktop automation requires macOS"
fi
if [[ ! -d "/Applications/Gemini.app" && ! -d "$HOME/Applications/Gemini.app" ]]; then
  echo "  [warn] Gemini.app not found in /Applications or ~/Applications"
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo ""
    echo "Hint: $BIN_DIR is not in your PATH. Add it to your shell profile:"
    echo "  export PATH=\"$BIN_DIR:\$PATH\""
    ;;
esac

echo ""
echo "Next steps:"
echo "  1. Grant Accessibility permission to your terminal app in"
echo "     System Settings -> Privacy & Security -> Accessibility."
echo "  2. Launch /Applications/Gemini.app."
echo "  3. Verify:"
echo "       $BIN_DIR/gemini-desktop doctor --json"