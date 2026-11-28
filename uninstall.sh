#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
if ! python3 -c 'import tomllib' 2>/dev/null; then
  echo "Error: uninstallation requires Python 3.11+ to restore Codex TOML settings." >&2
  exit 1
fi
python3 "${SCRIPT_DIR}/iterm2_tmux_tree/notification_setup.py" --uninstall
python3 "${SCRIPT_DIR}/iterm2_tmux_tree/agy_title.py" --uninstall
python3 "${SCRIPT_DIR}/iterm2_tmux_tree/codex_title.py" --uninstall

TARGET_LINK="${HOME}/Library/Application Support/iTerm2/Scripts/AutoLaunch/iterm2_tmux_tree.py"

if [[ -L "${TARGET_LINK}" || -e "${TARGET_LINK}" ]]; then
  rm -f "${TARGET_LINK}"
  echo "Removed ${TARGET_LINK}"
else
  echo "Nothing to remove (${TARGET_LINK} does not exist)."
fi

echo "Restart iTerm2 (or terminate the script under Scripts -> Manage) to unload the Toolbelt panel."
