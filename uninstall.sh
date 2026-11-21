#!/usr/bin/env bash
set -euo pipefail

TARGET_LINK="${HOME}/Library/Application Support/iTerm2/Scripts/AutoLaunch/iterm2_tmux_tree.py"

if [[ -L "${TARGET_LINK}" || -e "${TARGET_LINK}" ]]; then
  rm -f "${TARGET_LINK}"
  echo "Removed ${TARGET_LINK}"
else
  echo "Nothing to remove (${TARGET_LINK} does not exist)."
fi

echo "Restart iTerm2 (or terminate the script under Scripts -> Manage) to unload the Toolbelt panel."
