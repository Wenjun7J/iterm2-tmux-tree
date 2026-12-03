#!/usr/bin/env python3
"""Configure native Codex titles for Tmux Tree (installer requires Python 3.11+)."""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import sys
from typing import Any, Dict, Iterable, List, Optional

try:
    import tomllib
except ImportError:
    tomllib = None

if __package__:
    from . import manage
else:
    import manage


TITLE_ITEMS = ["spinner", "app-name", "status", "thread", "project"]
BACKUP_NAME = ".iterm2-tmux-tree-title.json"


def load_toml(text: str) -> Dict[str, Any]:
    """Parse TOML text using stdlib ``tomllib`` (Python 3.11+)."""
    if tomllib is None:
        raise RuntimeError("Codex title configuration requires Python 3.11 or newer")
    return tomllib.loads(text)


def _statements(text: str) -> Iterable[str]:
    """Keep multiline strings/arrays intact so embedded headers are never edited."""
    lines = text.splitlines(keepends=True)
    start = 0
    while start < len(lines):
        for end in range(start + 1, len(lines) + 1):
            statement = "".join(lines[start:end])
            try:
                load_toml(statement)
            except ValueError:
                if end == len(lines):
                    raise ValueError("Cannot safely edit the TOML configuration") from None
                continue
            yield statement
            start = end
            break


def patch_config(text: str, table: str, updates: Dict[str, Any]) -> str:
    """Patch owned root/[tui] keys; None removes a key. Preserve all other settings."""
    if table not in ("", "tui"):
        raise ValueError("Only root and tui settings are supported")
    expected = copy.deepcopy(load_toml(text))
    destination = expected.setdefault(table, {}) if table else expected
    for key, value in updates.items():
        if value is None:
            destination.pop(key, None)
        else:
            destination[key] = value
    output: List[str] = []
    current = ""
    found = not table
    remaining = dict(updates)

    def append_remaining() -> None:
        for key, value in remaining.items():
            if value is not None:
                if output and not output[-1].endswith("\n"):
                    output.append("\n")
                output.append(key + " = " + json.dumps(value, ensure_ascii=False) + "\n")
        remaining.clear()

    for statement in _statements(text):
        parsed = load_toml(statement)
        if statement.lstrip().startswith("["):
            if current == table:
                append_remaining()
            current = "tui" if parsed == {"tui": {}} else None
            found = found or current == table
            output.append(statement)
        elif current == table and len(parsed) == 1 and next(iter(parsed)) in updates:
            key = next(iter(parsed))
            value = updates[key]
            if value is not None:
                output.append(key + " = " + json.dumps(value, ensure_ascii=False) + "\n")
            remaining.pop(key, None)
        else:
            output.append(statement)
    if current == table:
        append_remaining()
    if not found:
        output.append("\n[" + table + "]\n")
        append_remaining()
    result = "".join(output)
    if load_toml(result) != expected:
        raise ValueError("Cannot safely edit configuration without changing unrelated settings")
    return result


def patch_terminal_title(text: str, items: Optional[List[str]]) -> str:
    """Update or remove ``[tui].terminal_title`` while preserving all other TOML settings."""
    return patch_config(text, "tui", {"terminal_title": items})


def plan_profiles(plan, home: Path, *, uninstall: bool = False, profiles=None) -> None:
    """Add Codex terminal title changes to a shared read-only installation plan."""
    paths = sorted(home.glob(".codex*/config.toml")) if profiles is None else [
        profile / "config.toml" for profile in profiles
    ]
    for profile in paths:
        if not profile.is_file():
            plan.notes.append(f"Profile not installed: {profile}")
            continue
        path = plan.follow(profile)
        text = plan.text(path)
        tui = load_toml(text).get("tui", {})
        current = tui.get("terminal_title")
        backup_path = profile.parent / BACKUP_NAME
        backup = plan.json(backup_path)
        if uninstall:
            if backup is None or current != backup["installed"]:
                continue
            desired = backup["previous"] if backup["had_title"] else None
            plan.set(backup_path, {"kind": "absent"})
        else:
            if current == TITLE_ITEMS:
                continue
            desired = TITLE_ITEMS
            if backup is None or current != backup["installed"]:
                backup = {"had_title": "terminal_title" in tui, "previous": current}
            backup["installed"] = TITLE_ITEMS
            plan.write_json(backup_path, backup)
        plan.write_text(path, patch_terminal_title(text, desired))


def main() -> None:
    """Delegate Codex title installation commands to the unified configuration manager."""
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--install", action="store_true")
    action.add_argument("--uninstall", action="store_true")
    action.add_argument("--check", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument(
        "--profile", type=Path, action="append", help="Explicit CODEX_HOME directory"
    )
    args = parser.parse_args()
    command = "check" if args.check else "uninstall" if args.uninstall else "install"
    options = ["--home", str(args.home), "--component", "codex"]
    for profile in args.profile or []:
        options.extend(["--profile", str(profile)])
    options.append(command)
    if args.dry_run and command != "check":
        options.append("--dry-run")
    raise SystemExit(manage.main(options))


if __name__ == "__main__":
    main()
