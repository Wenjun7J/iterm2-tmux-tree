"""Plan Codex footer and input settings independently of titles and notifications."""

from __future__ import annotations

import copy
from pathlib import Path

from . import codex_title


OWNED_KEYS = ("status_line", "status_line_use_colors", "disable_paste_burst")
BACKUP_NAME = ".iterm2-tmux-tree-codex-display.json"
TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "codex/tui.toml"


def _field(data, key):
    return {"present": key in data, "value": data.get(key)}


def _same(left, right):
    if left["present"] != right["present"]:
        return False
    if not left["present"]:
        return True
    return type(left["value"]) is type(right["value"]) and left["value"] == right["value"]


def _validate_value(key, value):
    valid = (
        isinstance(value, list) and all(isinstance(item, str) for item in value)
        if key == "status_line"
        else type(value) is bool
    )
    if not valid:
        raise ValueError(f"Invalid Codex [tui].{key} value")


def _load_records(plan, path):
    saved = plan.json(path)
    if saved is None:
        return None
    if not isinstance(saved, dict) or saved.get("version") != 1 or not isinstance(saved.get("fields"), dict):
        raise ValueError(f"Invalid Codex display ownership record: {path}")
    for key, entry in saved["fields"].items():
        if key not in OWNED_KEYS or not isinstance(entry, dict):
            raise ValueError(f"Invalid Codex display ownership record: {path}")
        for name in ("before", "installed"):
            field = entry.get(name)
            if not isinstance(field, dict) or type(field.get("present")) is not bool:
                raise ValueError(f"Invalid Codex display ownership record: {path}")
            if field["present"]:
                _validate_value(key, field.get("value"))
    return copy.deepcopy(saved)


def plan_configuration(plan, home, *, uninstall=False, profiles=None):
    """Contribute scoped footer/input changes to a shared Plan without writing files."""
    desired = None
    if not uninstall:
        template = codex_title.load_toml(plan.text(plan.follow(TEMPLATE_PATH)))
        if set(template) != {"tui"} or not isinstance(template["tui"], dict) or set(template["tui"]) != set(OWNED_KEYS):
            raise ValueError("Codex display template must contain exactly its three owned [tui] fields")
        desired = template["tui"]
        for key in OWNED_KEYS:
            _validate_value(key, desired[key])

    paths = sorted(home.glob(".codex*/config.toml")) if profiles is None else [
        directory / "config.toml" for directory in profiles
    ]
    seen = set()
    for profile in paths:
        if not profile.is_file():
            plan.notes.append(f"Profile not installed: {profile}")
            continue
        path = plan.follow(profile)
        if path in seen:
            continue
        seen.add(path)
        text = plan.text(path)
        tui = codex_title.load_toml(text).get("tui", {})
        if not isinstance(tui, dict):
            raise ValueError(f"Expected a Codex [tui] table: {profile}")
        ownership = profile.parent / BACKUP_NAME
        record = _load_records(plan, ownership)
        if uninstall and record is None:
            continue
        record = record or {"version": 1, "fields": {}}
        updates = {}
        for key in OWNED_KEYS:
            current = _field(tui, key)
            old = record["fields"].get(key)
            if uninstall:
                if old is None:
                    continue
                if not _same(current, old["installed"]):
                    plan.notes.append(f"Preserved later edit: {profile} [tui].{key}")
                    continue
                target = old["before"]
                record["fields"].pop(key)
            else:
                if current["present"]:
                    _validate_value(key, current["value"])
                target = {"present": True, "value": desired[key]}
                before = old["before"] if old and _same(current, old["installed"]) else current
                record["fields"][key] = {"before": before, "installed": target}
            if not _same(current, target):
                updates[key] = target["value"] if target["present"] else None
        if updates:
            plan.write_text(path, codex_title.patch_config(text, "tui", updates))
        if record["fields"]:
            plan.write_json(ownership, record)
        else:
            plan.set(ownership, {"kind": "absent"})
