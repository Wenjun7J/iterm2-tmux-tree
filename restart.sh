#!/usr/bin/env bash
set -euo pipefail

PORT="${ITERM2_TMUX_TREE_PORT:-17987}"
SCRIPT_NAME="${ITERM2_TMUX_TREE_SCRIPT_NAME:-iterm2_tmux_tree.py}"

# 1. Terminate any older running AutoLaunch daemon processes.
pkill -TERM -f 'iterm2_tmux_tree\.py' >/dev/null 2>&1 || true

for _ in $(seq 1 20); do
  if ! pgrep -f 'iterm2_tmux_tree\.py' >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done

# 2. Relaunch the AutoLaunch script inside iTerm2's bundled Python API runtime.
osascript -e "tell application \"iTerm2\" to launch API script named \"${SCRIPT_NAME}\""

# 3. Wait for the localhost HTTP server to report the newly loaded version.
for _ in $(seq 1 50); do
  if body="$(curl -fsS -m 1 "http://127.0.0.1:${PORT}/api/health" 2>/dev/null)"; then
    version="$(python3 -c 'import json, sys; print(json.loads(sys.argv[1]).get("version", "unknown"))' "${body}" 2>/dev/null || echo "unknown")"
    echo "iterm2-tmux-tree restarted cleanly on http://127.0.0.1:${PORT}/ (v${version})"
    exit 0
  fi
  sleep 0.1
done

echo "Warning: relaunched ${SCRIPT_NAME}, but http://127.0.0.1:${PORT}/api/health did not respond within 5s." >&2
echo "Check ~/.local/state/iterm2-tmux-tree/daemon.log or iTerm2 Scripts -> Manage -> Console." >&2
exit 1
