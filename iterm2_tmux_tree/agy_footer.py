"""Plan agy footer configuration and legacy-path migration without touching account policy."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import shlex


ROOT = Path(__file__).resolve().parents[1]
COMPAT_DIRECTORY = ROOT / "agy"
STATE_NAME = "agy-footer-install.json"
FIELDS = ("command", "type", "enabled")
FOOTER_PYTHON = "python3"


def _field(data, key):
    return {"present": key in data, "value": data.get(key)}


def _same(left, right):
    # JSON equality must distinguish true from 1, including saved field values.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _known_link(path, home):
    return path.resolve() in {
        COMPAT_DIRECTORY.resolve(),
        (home / "agent-dev/agy").resolve(),
        (ROOT.parent / "agent-dev/agy").resolve(),
    }


def plan_configuration(plan, home, *, uninstall=False, profiles=None):
    """Contribute footer settings/resources to the shared transaction plan.

    An explicit profile list limits profile edits. The shared legacy directory link
    remains installed until all recorded profiles have been uninstalled.
    """
    if not uninstall:
        candidates = ([path.parent for path in sorted(home.glob(".gemini/antigravity-cli*/settings.json"))]
                      if profiles is None else profiles)
        directories = []
        for directory in candidates:
            directory = Path(directory)
            if (directory / "settings.json").is_file():
                directories.append(directory)
            else:
                plan.notes.append(f"Profile not installed: {directory / 'settings.json'}")
        if not directories:
            return
    state_path = plan.state / STATE_NAME
    previous = plan.json(state_path, {})
    if uninstall and previous.get("status") != "installed":
        return
    manifest = copy.deepcopy(previous) if previous.get("status") == "installed" else {
        "version": 1, "profiles": {},
    }
    compat = home / ".config/agy"
    desired_link = {"kind": "link", "target": str(COMPAT_DIRECTORY)}
    custom_path = compat.exists() and not compat.is_symlink()
    if not uninstall:
        if custom_path or (compat.is_symlink() and not _known_link(compat, home)):
            raise ValueError(f"Refusing to replace custom agy directory: {compat}")
        for name in ("token_statusline.py", "token_statusline.p", "terminal_title.py"):
            if not (COMPAT_DIRECTORY / name).is_file():
                raise ValueError(f"Missing agy compatibility asset: {name}")
        current_link = plan.current(compat)
        old = manifest.get("link")
        before = old["before"] if old and current_link == old["installed"] else current_link
        manifest["link"] = {"before": before, "installed": desired_link}

    if uninstall:
        selected = None if profiles is None else {str(Path(p).resolve()) for p in profiles}
        for name, record in manifest["profiles"].items():
            if not record.get("active", True):
                continue
            if selected is not None and str(Path(record["profile"]).resolve()) not in selected:
                continue
            path = Path(name)
            if path.is_file():
                data = plan.json(path)
                footer = data.get("statusLine") if isinstance(data, dict) else None
                if not isinstance(footer, dict):
                    plan.notes.append(f"Preserved later statusLine setting: {path}")
                else:
                    original = copy.deepcopy(data)
                    for key, entry in record["fields"].items():
                        if not _same(_field(footer, key), entry["installed"]):
                            continue
                        if entry["before"]["present"]:
                            footer[key] = entry["before"]["value"]
                        else:
                            footer.pop(key, None)
                    if not footer and not record["had_status_line"]:
                        data.pop("statusLine", None)
                    if not _same(data, original):
                        plan.write_json(path, data)
            record["active"] = False
        remaining = any(record.get("active", True) for record in manifest["profiles"].values())
        if not remaining:
            record = manifest.get("link")
            if custom_path:
                plan.notes.append(f"Preserved later custom agy directory: {compat}")
            elif record and plan.current(compat) == record["installed"]:
                plan.set(compat, record["before"])
            elif record:
                plan.notes.append(f"Preserved later agy directory link: {compat}")
        manifest["status"] = "installed" if remaining else "uninstalled"
    else:
        targets = {}
        for directory in directories:
            profile = directory / "settings.json"
            path = plan.follow(profile)
            # A shared config file cannot hold two profile-specific --settings commands.
            if path in targets and targets[path].resolve() != directory.resolve():
                raise ValueError(f"agy profiles share one settings file: {profile}")
            targets[path] = directory
        for path, directory in targets.items():
            data = plan.json(path)
            if not isinstance(data, dict):
                raise ValueError(f"Expected a settings object: {path}")
            footer = data.get("statusLine", {})
            if not isinstance(footer, dict):
                raise ValueError(f"Expected a statusLine object: {path}")
            original = copy.deepcopy(data)
            old = manifest["profiles"].get(str(path), {})
            old_fields = old.get("fields", {}) if old.get("active", True) else {}
            still_owned = any(_same(_field(footer, key), entry["installed"]) for key, entry in old_fields.items())
            record = {
                "profile": str(directory), "active": True,
                "had_status_line": old["had_status_line"] if still_owned else "statusLine" in data,
                "fields": {},
            }
            desired = {"type": "command", "enabled": True, "command": shlex.join([
                FOOTER_PYTHON, str(compat / "token_statusline.py"), "--settings", str(directory / "settings.json"),
            ])}
            for key in FIELDS:
                current = _field(footer, key)
                entry = old_fields.get(key)
                before = entry["before"] if entry and _same(current, entry["installed"]) else current
                record["fields"][key] = {"before": before, "installed": {"present": True, "value": desired[key]}}
                footer[key] = desired[key]
            data["statusLine"] = footer
            if not _same(data, original):
                plan.write_json(path, data)
            manifest["profiles"][str(path)] = record
        plan.set(compat, desired_link)
        manifest["status"] = "installed"
    plan.write_json(state_path, manifest)
