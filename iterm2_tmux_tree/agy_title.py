#!/usr/bin/env python3
"""Publish agy's live state as a title, and manage its profile integration."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sys
from typing import Any

BACKUP_NAME = ".iterm2-tmux-tree-title.json"


def plain_text(value: Any) -> str:
    """Normalize a title field into single-line printable text."""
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


def plan_profiles(plan, home: Path, *, uninstall: bool = False, profiles=None) -> None:
    """Add title changes to a shared read-only plan."""
    command = shlex.join(["python3", str(Path(__file__).resolve())])
    if profiles is None:
        paths = sorted((home / ".gemini").glob("antigravity-cli*/settings.json"))
    else:
        paths = [profile / "settings.json" for profile in profiles]
    for profile in paths:
        if not profile.is_file():
            plan.notes.append(f"Profile not installed: {profile}")
            continue
        path = plan.follow(profile)
        settings = json.loads(plan.text(path))
        if not isinstance(settings, dict):
            raise ValueError(f"Expected a settings object: {profile}")
        backup_path = profile.parent / BACKUP_NAME
        backup = plan.json(backup_path)
        current = settings.get("title")
        if uninstall:
            if backup is None or current != backup["installed"]:
                continue
            if backup["had_title"]:
                settings["title"] = backup["previous"]
            else:
                settings.pop("title", None)
            plan.set(backup_path, {"kind": "absent"})
        else:
            title = dict(current) if isinstance(current, dict) else {}
            title.update(type="command", enabled=True, command=command)
            if current == title:
                continue
            if backup is None or current != backup["installed"]:
                backup = {"had_title": "title" in settings, "previous": current}
            backup["installed"] = title
            plan.write_json(backup_path, backup)
            settings["title"] = title
        plan.write_json(path, settings)


def main() -> None:
    """Run agy title formatting on stdin or delegate profile installation to manage."""
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--install", action="store_true")
    action.add_argument("--uninstall", action="store_true")
    action.add_argument("--check", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument(
        "--profile",
        type=Path,
        action="append",
        help="Explicit agy configuration directory",
    )
    args = parser.parse_args()
    if args.install or args.uninstall or args.check:
        if not __package__:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from iterm2_tmux_tree import manage
        command = "check" if args.check else "uninstall" if args.uninstall else "install"
        home = args.home if args.home is not None else Path.home()
        options = ["--home", str(home), "--component", "agy"]
        for profile in args.profile or []:
            options.extend(["--profile", str(profile)])
        options.append(command)
        if args.dry_run and command != "check":
            options.append("--dry-run")
        raise SystemExit(manage.main(options))
    if args.dry_run or args.home is not None or args.profile:
        parser.error("--dry-run, --home, and --profile require --install, --uninstall, or --check")
    try:
        data = json.load(sys.stdin)
    except (ValueError, OSError):
        data = {}
    # Missing state also clears a previously displayed working marker.
    print(format_title(data))


if __name__ == "__main__":
    main()
