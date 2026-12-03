#!/usr/bin/env bash
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "Error: iterm2-tmux-tree requires macOS and iTerm2." >&2
  exit 1
fi

if [[ ! -d "/Applications/iTerm.app" && ! -d "${HOME}/Applications/iTerm.app" ]]; then
  echo "Warning: iTerm.app was not found in /Applications or ~/Applications." >&2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
exec python3 "${SCRIPT_DIR}/tmux_tree.py" install "$@"
