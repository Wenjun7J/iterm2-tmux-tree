#!/usr/bin/env python3
"""iTerm2 AutoLaunch entrypoint for iterm2-tmux-tree.

Symlink this file into:
    ~/Library/Application Support/iTerm2/Scripts/AutoLaunch/iterm2_tmux_tree.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from iterm2_tmux_tree.daemon import main  # noqa: E402

if __name__ == "__main__":
    main()
