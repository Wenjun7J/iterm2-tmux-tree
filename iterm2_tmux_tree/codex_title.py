#!/usr/bin/env python3
"""Configure native Codex titles for Tmux Tree (installer requires Python 3.11+)."""

from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, Dict, Iterable, List, Optional


TITLE_ITEMS = ["spinner", "app-name", "status", "thread", "project"]
BACKUP_NAME = ".iterm2-tmux-tree-title.json"


def load_toml(text: str) -> Dict[str, Any]:
    try:
        import tomllib
    except ImportError:
        raise RuntimeError("Codex title configuration requires Python 3.11 or newer") from None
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


def patch_terminal_title(text: str, items: Optional[List[str]]) -> str:
    """Edit only [tui].terminal_title, preserving other text and validating semantics."""
    expected = copy.deepcopy(load_toml(text))
    tui = expected.setdefault("tui", {})
    if items is None:
        tui.pop("terminal_title", None)
    else:
        tui["terminal_title"] = items
    output: List[str] = []
    in_tui = False
    found_tui = False
    written = False

    def append_title() -> None:
        nonlocal written
        if written or items is None:
            return
        if output and not output[-1].endswith("\n"):
            output.append("\n")
        output.append("terminal_title = " + json.dumps(items, ensure_ascii=False) + "\n")
        written = True

    for statement in _statements(text):
        parsed = load_toml(statement)
        if statement.lstrip().startswith("["):
            if in_tui:
                append_title()
            in_tui = parsed == {"tui": {}}
            found_tui = found_tui or in_tui
            output.append(statement)
        elif in_tui and set(parsed) == {"terminal_title"}:
            append_title()
        else:
            output.append(statement)
    if in_tui:
        append_title()
    if not found_tui:
        output.append("\n[tui]\n")
        append_title()
    result = "".join(output)
    if load_toml(result) != expected:
        raise ValueError("Cannot safely edit terminal_title without changing unrelated settings")
    return result


def _write_text(path: Path, text: str) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def configure_profiles(
    home: Path, *, uninstall: bool = False, profiles: Optional[List[Path]] = None,
) -> List[Path]:
    """Manage titles without replacing notification callbacks or permission settings."""
    paths = sorted(home.glob(".codex*/config.toml")) if profiles is None else [
        profile / "config.toml" for profile in profiles
    ]
    changed: List[Path] = []
    for profile in paths:
        path = profile.resolve()
        original = path.read_bytes()
        text = original.decode("utf-8")
        tui = load_toml(text).get("tui", {})
        current = tui.get("terminal_title")
        backup_path = profile.parent / BACKUP_NAME
        backup = json.loads(backup_path.read_text()) if backup_path.exists() else None
        if uninstall:
            if backup is None or current != backup["installed"]:
                continue
            desired = backup["previous"] if backup["had_title"] else None
        else:
            if current == TITLE_ITEMS:
                continue
            desired = TITLE_ITEMS
            if backup is None or current != backup["installed"]:
                backup = {"had_title": "terminal_title" in tui, "previous": current}
            backup["installed"] = TITLE_ITEMS
        updated = patch_terminal_title(text, desired)
        if path.read_bytes() != original:
            raise ValueError(f"Profile changed during configuration: {profile}")
        if not uninstall:
            _write_text(backup_path, json.dumps(backup, ensure_ascii=False, indent=2) + "\n")
        _write_text(path, updated)
        if uninstall:
            backup_path.unlink()
        changed.append(profile)
    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--install", action="store_true")
    action.add_argument("--uninstall", action="store_true")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--profile", type=Path, action="append", help="Explicit CODEX_HOME directory")
    args = parser.parse_args()
    for profile in configure_profiles(args.home, uninstall=args.uninstall, profiles=args.profile):
        print(f"{'Restored' if args.uninstall else 'Configured'} Codex title: {profile}")


if __name__ == "__main__":
    main()
