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
    return patch_config(text, "tui", {"terminal_title": items})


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
