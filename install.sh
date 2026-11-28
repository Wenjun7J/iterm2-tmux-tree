#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ENTRYPOINT="${SCRIPT_DIR}/tmux_tree_autolaunch.py"
AUTOLAUNCH_DIR="${HOME}/Library/Application Support/iTerm2/Scripts/AutoLaunch"
TARGET_LINK="${AUTOLAUNCH_DIR}/iterm2_tmux_tree.py"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "Error: iterm2-tmux-tree requires macOS and iTerm2." >&2
  exit 1
fi

if [[ ! -d "/Applications/iTerm.app" && ! -d "${HOME}/Applications/iTerm.app" ]]; then
  echo "Warning: iTerm.app was not found in /Applications or ~/Applications." >&2
fi

if [[ ! -f "${ENTRYPOINT}" ]]; then
  echo "Error: Entrypoint not found at ${ENTRYPOINT}" >&2
  exit 1
fi

if ! python3 -c 'import tomllib' 2>/dev/null; then
  echo "Error: installation requires Python 3.11+ to safely update Codex TOML settings." >&2
  exit 1
fi

echo "Configuring agy working-state titles for existing profiles..."
python3 "${SCRIPT_DIR}/iterm2_tmux_tree/agy_title.py" --install
echo "Configuring Codex working-state titles for existing profiles..."
python3 "${SCRIPT_DIR}/iterm2_tmux_tree/codex_title.py" --install
echo "Installing completion notifications, tmux hooks, and notification cleanup..."
python3 "${SCRIPT_DIR}/iterm2_tmux_tree/notification_setup.py" --install

chmod +x "${ENTRYPOINT}"

echo "Configuring recommended iTerm2 tmux -CC defaults..."
# 2 = Open tmux windows as tabs in the existing attaching window.
defaults write com.googlecode.iterm2 OpenTmuxWindowsIn -int 2
# Automatically bury the blank gateway session after connecting.
defaults write com.googlecode.iterm2 AutoHideTmuxClientSession -bool true
# Raise the dashboard popup threshold so windows open cleanly as tabs.
defaults write com.googlecode.iterm2 TmuxDashboardLimit -int 100
# Do not auto-open the Tmux Dashboard window when a session has hidden windows.
defaults write com.googlecode.iterm2 OpenTmuxDashboardIfHiddenWindows -bool false

echo "Linking AutoLaunch script into ${AUTOLAUNCH_DIR}..."
mkdir -p "${AUTOLAUNCH_DIR}"
ln -sfn "${ENTRYPOINT}" "${TARGET_LINK}"

echo ""
echo "Installed symlink:"
echo "  ${TARGET_LINK} -> ${ENTRYPOINT}"
echo ""
echo "Next steps in iTerm2:"
echo "  1. Enable Python API: Settings (Cmd+,) -> General -> Magic -> Enable Python API"
echo "     (If prompted, let iTerm2 download its bundled Python runtime.)"
echo "  2. Launch the script: Menu bar -> Scripts -> AutoLaunch -> iterm2_tmux_tree.py"
echo "     (Or restart iTerm2 to load it automatically.)"
echo "  3. Show the sidebar: Menu bar -> View -> Toolbelt -> Show Toolbelt (Shift+Cmd+B)"
echo "     then enable View -> Toolbelt -> Tmux Tree."
echo "  4. Connect to tmux in control mode:"
echo "     tmux -CC new -A -s main"
