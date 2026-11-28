#!/usr/bin/env python3
"""Install the notification chain without taking over unrelated agent configuration."""

from __future__ import annotations

import argparse
import base64
import copy
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys

if __package__:
    from .codex_title import _write_text, load_toml, patch_config
else:
    from codex_title import _write_text, load_toml, patch_config


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "iterm2_tmux_tree/notifications.py"
# Keep the public label when migrating, so there is never a second expiry job.
EXPIRY_LABEL = "local.agent-dev.notification-expiry"
EXPIRY_MINUTES = 10
SOURCE_BLOCK = ('\n# BEGIN iterm2-tmux-tree notifications\n'
                'source-file ~/.config/tmux/agent-notify.conf\n'
                '# END iterm2-tmux-tree notifications\n')
WAIT_NOTIFICATIONS = ["approval-requested", "plan-mode-prompt", "async-question"]


def snapshot(path):
    if path.is_symlink():
        return {"kind": "link", "target": os.readlink(path)}
    if not path.exists():
        return {"kind": "absent"}
    if not path.is_file():
        raise ValueError(f"Expected a file or symlink: {path}")
    return {"kind": "file", "data": base64.b64encode(path.read_bytes()).decode(),
            "mode": path.stat().st_mode & 0o777}


def restore(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if value["kind"] == "absent":
        path.unlink(missing_ok=True)
    elif value["kind"] == "link":
        temporary = path.with_name(path.name + ".tmux-tree-link")
        temporary.unlink(missing_ok=True)
        try:
            temporary.symlink_to(value["target"])
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    else:
        # Managed resource files are UTF-8 scripts/configs or XML launchd plists.
        _write_text(path, base64.b64decode(value["data"]).decode("utf-8"))
        path.chmod(value["mode"])


def file_value(content, mode=0o600):
    return {"kind": "file", "data": base64.b64encode(content).decode(), "mode": mode}


def field(data, key):
    return {"present": key in data, "value": data.get(key)}


def source_is_present(text, home):
    for line in text.splitlines():
        try:
            words = shlex.split(line, comments=True)
        except ValueError:
            continue
        if words and words[0] in ("source", "source-file"):
            target = words[-1].replace("~/", str(home) + "/", 1)
            if target == str(home / ".config/tmux/agent-notify.conf"):
                return True
    return False


def known_callback(value, home):
    if not value:
        return True
    if not isinstance(value, list) or len(value) < 2 or not isinstance(value[1], str):
        return False
    path = Path(value[1]).expanduser()
    return path in (home / ".config/tmux/agent-notify.py", RUNTIME) or path.resolve() in (
        RUNTIME, (home / "agent-dev/tmux/agent-notify.py").resolve(),
    )


def manifest_path(home):
    base = Path(os.environ.get("XDG_STATE_HOME", str(home / ".local/state"))) if home == Path.home() else home / ".local/state"
    return base / "iterm2-tmux-tree/notifications-install.json"


def configure(home, *, uninstall=False):
    """Plan first, then install atomically per file with rollback on errors.

    Persistent backups contain only owned profile keys and compatibility resources,
    never full account configurations. Full-file rollback data stays in memory.
    """
    state_path = manifest_path(home)
    previous_state = snapshot(state_path)
    previous = json.loads(state_path.read_text()) if state_path.exists() else {}
    if uninstall and previous.get("status") not in ("installed", "installing"):
        return []
    manifest = copy.deepcopy(previous) if previous.get("status") in ("installed", "installing") else {
        "version": 1, "files": {}, "profiles": {}, "source_added": False,
    }
    changes = []
    notices = []

    def queue(path, desired):
        before = snapshot(path)
        if before != desired:
            changes.append((path, before, desired))

    def resource(path, desired):
        current = snapshot(path)
        record = manifest["files"].get(str(path))
        before = record["before"] if record and current == record["installed"] else current
        manifest["files"][str(path)] = {"before": before, "installed": desired}
        queue(path, desired)

    def profile(path, kind, updates):
        path = path.resolve()
        text = path.read_text()
        data = load_toml(text) if kind == "codex" else json.loads(text)
        records = manifest["profiles"].setdefault(str(path), {"kind": kind, "fields": {}})["fields"]
        grouped = {}
        for table, key, value in updates:
            current_table = data.get(table, {}) if table else data
            current = field(current_table, key)
            name = table + "." + key
            old = records.get(name)
            if uninstall:
                if old is None or current != old["installed"]:
                    continue
                desired = old["before"]
            else:
                desired = {"present": True, "value": value}
                before = old["before"] if old and current == old["installed"] else current
                records[name] = {"table": table, "key": key, "before": before, "installed": desired}
            grouped.setdefault(table, {})[key] = desired["value"] if desired["present"] else None
        if kind == "codex":
            for table, values in grouped.items():
                text = patch_config(text, table, values)
        else:
            for key, value in grouped.get("", {}).items():
                if value is None:
                    data.pop(key, None)
                else:
                    data[key] = value
            text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        queue(path, file_value(text.encode(), path.stat().st_mode & 0o777))

    if uninstall:
        for name, record in manifest["profiles"].items():
            if Path(name).is_file():
                profile(Path(name), record["kind"], [
                    (entry["table"], entry["key"], None) for entry in record["fields"].values()
                ])
        for name, record in manifest["files"].items():
            path = Path(name)
            if snapshot(path) == record["installed"]:
                queue(path, record["before"])
            else:
                notices.append(f"Preserved later edit: {path}")
        if manifest["source_added"]:
            path = (home / ".tmux.conf").resolve()
            if path.is_file():
                text = path.read_text()
                queue(path, file_value(text.replace(SOURCE_BLOCK, "").encode(), path.stat().st_mode & 0o777))
    else:
        for path in sorted(home.glob(".codex*/config.toml")):
            data = load_toml(path.read_text())
            if not known_callback(data.get("notify"), home):
                notices.append(f"Preserved custom notify callback: {path}")
                continue
            enabled = data.get("tui", {}).get("notifications", True)
            if isinstance(enabled, list):
                enabled = [event for event in enabled if event != "agent-turn-complete"]
            elif enabled is not False:
                enabled = WAIT_NOTIFICATIONS
            profile(path, "codex", [
                ("", "notify", [sys.executable, str(home / ".config/tmux/agent-notify.py"),
                                 "--codex-home", str(path.parent), "codex"]),
                ("tui", "notifications", enabled),
                ("tui", "notification_method", "bel"),
                ("tui", "notification_condition", "always"),
            ])
        for path in sorted(home.glob(".gemini/antigravity-cli*/settings.json")):
            current = json.loads(path.read_text())
            profile(path, "agy", [("", "notifications", current.get("notifications", True))])
        for name, source in {
            "agent-notify.py": RUNTIME,
            "agent-notify.conf": ROOT / "tmux/agent-notify.conf",
            "focus-iterm.applescript": ROOT / "iterm2_tmux_tree/focus-iterm.applescript",
        }.items():
            resource(home / ".config/tmux" / name, {"kind": "link", "target": str(source)})
        tmux_config = (home / ".tmux.conf").resolve()
        text = tmux_config.read_text() if tmux_config.exists() else ""
        if not source_is_present(text, home):
            manifest["source_added"] = True
            mode = tmux_config.stat().st_mode & 0o777 if tmux_config.exists() else 0o600
            queue(tmux_config, file_value((text + SOURCE_BLOCK).encode(), mode))
        plist = plistlib.dumps({
            "Label": EXPIRY_LABEL,
            "ProgramArguments": [sys.executable, str(home / ".config/tmux/agent-notify.py"),
                                 "expire", str(EXPIRY_MINUTES)],
            "RunAtLoad": True,
            "StartCalendarInterval": [{"Minute": minute} for minute in range(0, 60, EXPIRY_MINUTES)],
        })
        resource(home / "Library/LaunchAgents" / (EXPIRY_LABEL + ".plist"), file_value(plist))

    # Check every file before mutation; restore previous files if any write fails.
    for path, before, _ in changes:
        if snapshot(path) != before:
            raise ValueError(f"Configuration changed during planning: {path}")
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    applied = []
    try:
        manifest["status"] = "installing"
        _write_text(state_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        for path, before, desired in changes:
            applied.append((path, before))
            restore(path, desired)
        manifest["status"] = "uninstalled" if uninstall else "installed"
        _write_text(state_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    except BaseException:
        for path, before in reversed(applied):
            restore(path, before)
        restore(state_path, previous_state)
        raise
    return [f"{'Restored' if uninstall else 'Configured'}: {path}" for path, _, _ in changes] + notices


def activate(home):
    """Reload notification hooks and replace the existing cleanup job in place."""
    tmux = shutil.which("tmux")
    if tmux and subprocess.run([tmux, "list-sessions"], capture_output=True).returncode == 0:
        config = home / ".config/tmux/agent-notify.conf"
        if config.exists():
            subprocess.run([tmux, "source-file", str(config)], check=True)
        else:
            # Fresh uninstall: do not leave callbacks pointing at a removed script.
            for hook in ("alert-bell", "session-window-changed", "client-session-changed", "client-attached"):
                value = subprocess.run([tmux, "show-hooks", "-g", hook], capture_output=True, text=True).stdout
                if "agent-notify.py" in value:
                    subprocess.run([tmux, "set-hook", "-gu", hook + "[90]"], check=True)
            bindings = subprocess.run([tmux, "list-keys", "-T", "prefix"], capture_output=True, text=True).stdout
            for line in bindings.splitlines():
                if "agent-notify.py" not in line and "@agent_notify_tree_format" not in line:
                    continue
                words = shlex.split(line)
                key = words[words.index("-T") + 2]
                if key in ("a", "A"):
                    subprocess.run([tmux, "unbind-key", key], check=True)
                elif key in ("s", "w"):
                    subprocess.run([tmux, "bind-key", key, "choose-tree", "-Z" + key], check=True)
            right = subprocess.run([tmux, "show-options", "-gqv", "status-right"], capture_output=True, text=True).stdout
            if "@agent_notify_original_status_right" in right:
                for option in ("status-right", "status-right-length"):
                    original = "@agent_notify_original_" + option.replace("-", "_")
                    subprocess.run([tmux, "set-option", "-gF", option, "#{" + original + "}"], check=True)
            for option in ("original_status_right", "original_status_right_length", "tree_format",
                           "working_windows", "working_badge", "desktop", "terminal"):
                subprocess.run([tmux, "set-option", "-gu", "@agent_notify_" + option], check=True)
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        service = domain + "/" + EXPIRY_LABEL
        loaded = subprocess.run(["launchctl", "print", service], capture_output=True).returncode == 0
        if loaded:
            subprocess.run(["launchctl", "bootout", service], check=True)
        plist = home / "Library/LaunchAgents" / (EXPIRY_LABEL + ".plist")
        if plist.exists():
            subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--install", action="store_true")
    action.add_argument("--uninstall", action="store_true")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--skip-runtime", action="store_true", help="Do not reload tmux or launchd")
    args = parser.parse_args()
    home = args.home.expanduser().resolve()
    for message in configure(home, uninstall=args.uninstall):
        print(message)
    if not args.skip_runtime and home == Path.home():
        activate(home)


if __name__ == "__main__":
    main()
