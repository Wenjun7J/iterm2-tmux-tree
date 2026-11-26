#!/usr/bin/env python3
"""Publish agy's live state as a title, and manage its profile integration."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile
from typing import Any, Dict, List


BACKUP_NAME = ".iterm2-tmux-tree-title.json"


def plain_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c for c in value if c.isprintable() or c.isspace()).split())


def format_title(data: Any) -> str:
    """Use the non-blank Braille prefix recognized by the tree's status parser."""
    if not isinstance(data, dict):
        data = {}
    name = plain_text(data.get("conversation_title"))
    if not name:
        name = os.path.basename(plain_text(data.get("cwd")).rstrip("/"))
    label = "agy" + (" · " + name[:120] if name else "")
    # Tool approval can be pending while agent_state still says tool_use.
    if data.get("tool_confirmation_pending") is True:
        return "[?] " + label
    if data.get("agent_state") in ("working", "tool_use", "thinking"):
        return "⠋ " + label
    return label


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    """Replace a JSON file atomically; new backup files are private to the user."""
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), mode)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def configure_profiles(home: Path, *, uninstall: bool = False) -> List[Path]:
    """Manage only title settings; retain status lines and all permission settings."""
    command = shlex.join([sys.executable, str(Path(__file__).resolve())])
    changed: List[Path] = []
    for profile in sorted((home / ".gemini").glob("antigravity-cli*/settings.json")):
        # Preserve any existing profile symlink.
        path = profile.resolve()
        original = path.read_bytes()
        settings = json.loads(original)
        if not isinstance(settings, dict):
            raise ValueError(f"Expected a settings object: {profile}")
        backup_path = profile.parent / BACKUP_NAME
        backup = json.loads(backup_path.read_text()) if backup_path.exists() else None
        current = settings.get("title")

        if uninstall:
            # A subsequent user edit belongs to the user, not this installer.
            if backup is None or current != backup["installed"]:
                continue
            if backup["had_title"]:
                settings["title"] = backup["previous"]
            else:
                settings.pop("title", None)
        else:
            title = dict(current) if isinstance(current, dict) else {}
            title.update(type="command", enabled=True, command=command)
            if current == title:
                continue
            if backup is None or current != backup["installed"]:
                backup = {"had_title": "title" in settings, "previous": current}
            backup["installed"] = title
            _write_json(backup_path, backup)
            settings["title"] = title

        if path.read_bytes() != original:
            raise ValueError(f"Profile changed during configuration: {profile}")
        _write_json(path, settings)
        if uninstall:
            backup_path.unlink()
        changed.append(profile)
    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--install", action="store_true")
    action.add_argument("--uninstall", action="store_true")
    parser.add_argument("--home", type=Path, default=Path.home())
    args = parser.parse_args()
    if args.install or args.uninstall:
        for profile in configure_profiles(args.home, uninstall=args.uninstall):
            print(f"{'Restored' if args.uninstall else 'Configured'} agy title: {profile}")
        return
    try:
        data = json.load(sys.stdin)
    except (ValueError, OSError):
        data = {}
    # Missing state also clears a previously displayed working marker.
    print(format_title(data))


if __name__ == "__main__":
    main()
