#!/usr/bin/env python3
"""Compatibility entrypoint for agy title commands cached before migration."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from iterm2_tmux_tree.agy_title import main


if __name__ == "__main__":
    main()
