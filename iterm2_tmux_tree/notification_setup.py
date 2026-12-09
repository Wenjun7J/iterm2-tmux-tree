#!/usr/bin/env python3
"""Install the notification chain without taking over unrelated agent configuration."""

from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys
import time

if __package__:
    from . import codex_title
    from .installation import Plan, apply, file_value
else:
    import codex_title
    from installation import Plan, apply, file_value


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "iterm2_tmux_tree/notifications.py"
# Keep the public label when migrating, so there is never a second expiry job.
EXPIRY_LABEL = "local.agent-dev.notification-expiry"
EXPIRY_MINUTES = 10
SOURCE_BLOCK = ('\n# BEGIN iterm2-tmux-tree notifications\n'
                'source-file ~/.config/tmux/agent-notify.conf\n'
                '# END iterm2-tmux-tree notifications\n')
WAIT_NOTIFICATIONS = ["approval-requested", "plan-mode-prompt", "async-question"]
CALLBACK_PYTHON = "python3"
LAUNCHD_PYTHONS = (
    "/usr/bin/python3",
    "/opt/homebrew/bin/python3",
    "/usr/local/bin/python3",
)


def launchd_python():
    """Return a stable system Python path for launchd rather than an ephemeral venv/conda binary."""
    for candidate in LAUNCHD_PYTHONS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return CALLBACK_PYTHON


def field(data, key):
    """Capture whether ``key`` exists in ``data`` along with its current value."""
    return {"present": key in data, "value": data.get(key)}


def source_is_present(text, home):
    """Return True if ``text`` already sources ``~/.config/tmux/agent-notify.conf``."""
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
    """Return True if a Codex ``notify`` value is empty or owned by this tool/agent-dev."""
    if not value:
        return True
    if not isinstance(value, list) or len(value) < 2 or not isinstance(value[1], str):
        return False
    path = Path(value[1]).expanduser()
    return path in (home / ".config/tmux/agent-notify.py", RUNTIME) or path.resolve() in (
        RUNTIME, (home / "agent-dev/tmux/agent-notify.py").resolve(),
    )


def plan_configuration(plan, home, *, uninstall=False, profiles=None):
    """Contribute notification settings and resources without writing any files."""
    state_path = plan.state / "notifications-install.json"
    previous = plan.json(state_path, {})
    if uninstall and previous.get("status") not in ("installed", "installing"):
        return
    if previous.get("status") in ("installed", "installing"):
        manifest = copy.deepcopy(previous)
    else:
        manifest = {"version": 1, "files": {}, "profiles": {}, "source_added": False}
    notices = plan.notes

    def resource(path, desired):
        current = plan.current(path)
        record = manifest["files"].get(str(path))
        before = record["before"] if record and current == record["installed"] else current
        manifest["files"][str(path)] = {"before": before, "installed": desired}
        plan.set(path, desired)

    def profile(path, kind, updates):
        path = plan.follow(path)
        text = plan.text(path)
        data = codex_title.load_toml(text) if kind == "codex" else json.loads(text)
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
                records.pop(name, None)
            else:
                desired = {"present": True, "value": value}
                before = old["before"] if old and current == old["installed"] else current
                records[name] = {"table": table, "key": key, "before": before, "installed": desired}
            grouped.setdefault(table, {})[key] = desired["value"] if desired["present"] else None
        if uninstall and not records:
            manifest["profiles"].pop(str(path), None)
        if kind == "codex":
            for table, values in grouped.items():
                current_table = data.get(table, {}) if table else data
                changed = {}
                for key, value in values.items():
                    if value is None:
                        if key in current_table:
                            changed[key] = None
                    elif (
                        key not in current_table
                        or type(current_table[key]) is not type(value)
                        or current_table[key] != value
                    ):
                        changed[key] = value
                if changed:
                    text = codex_title.patch_config(text, table, changed)
        else:
            for key, value in grouped.get("", {}).items():
                if value is None:
                    data.pop(key, None)
                else:
                    data[key] = value
            if json.dumps(json.loads(text), sort_keys=True) != json.dumps(data, sort_keys=True):
                text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        plan.write_text(path, text)

    if uninstall:
        for name, record in list(manifest["profiles"].items()):
            if Path(name).is_file():
                profile(Path(name), record["kind"], [
                    (entry["table"], entry["key"], None) for entry in record["fields"].values()
                ])
            else:
                manifest["profiles"].pop(name, None)
        for name, record in manifest["files"].items():
            path = Path(name)
            if plan.current(path) == record["installed"]:
                plan.set(path, record["before"])
            else:
                notices.append(f"Preserved later edit: {path}")
        if manifest["source_added"]:
            path = plan.follow(home / ".tmux.conf")
            if path.is_file():
                text = plan.text(path).replace(SOURCE_BLOCK, "")
                if not text and not manifest.get("source_existed", True):
                    plan.set(path, {"kind": "absent"})
                else:
                    plan.write_text(path, text)
    else:
        codex = sorted(home.glob(".codex*/config.toml")) if profiles is None else [
            directory / "config.toml" for directory in profiles["codex"]
        ]
        for path in codex:
            if not path.is_file():
                notices.append(f"Profile not installed: {path}")
                continue
            data = codex_title.load_toml(plan.text(plan.follow(path)))
            if not known_callback(data.get("notify"), home):
                notices.append(f"Preserved custom notify callback: {path}")
                continue
            enabled = data.get("tui", {}).get("notifications", True)
            if isinstance(enabled, list):
                enabled = [event for event in enabled if event != "agent-turn-complete"]
            elif enabled is not False:
                enabled = WAIT_NOTIFICATIONS
            profile(path, "codex", [
                ("", "notify", [CALLBACK_PYTHON, str(home / ".config/tmux/agent-notify.py"),
                                 "--codex-home", str(path.parent), "codex"]),
                ("tui", "notifications", enabled),
                ("tui", "notification_method", "bel"),
                ("tui", "notification_condition", "always"),
            ])
        agy = sorted(home.glob(".gemini/antigravity-cli*/settings.json")) if profiles is None else [
            directory / "settings.json" for directory in profiles["agy"]
        ]
        for path in agy:
            if not path.is_file():
                notices.append(f"Profile not installed: {path}")
                continue
            current = json.loads(plan.text(plan.follow(path)))
            profile(path, "agy", [("", "notifications", current.get("notifications", True))])
        for name, source in {
            "agent-notify.py": RUNTIME,
            "agent-notify.conf": ROOT / "tmux/agent-notify.conf",
            "focus-iterm.applescript": ROOT / "iterm2_tmux_tree/focus-iterm.applescript",
        }.items():
            resource(home / ".config/tmux" / name, {"kind": "link", "target": str(source)})
        tmux_config = plan.follow(home / ".tmux.conf")
        text = plan.text(tmux_config, "")
        if not source_is_present(text, home):
            manifest["source_added"] = True
            manifest.setdefault("source_existed", tmux_config.exists())
            plan.write_text(tmux_config, text + SOURCE_BLOCK)
        plist_path = home / "Library/LaunchAgents" / (EXPIRY_LABEL + ".plist")
        if sys.platform == "darwin" or plist_path.exists():
            plist = plistlib.dumps({
                "Label": EXPIRY_LABEL,
                "ProgramArguments": [
                    launchd_python(),
                    str(home / ".config/tmux/agent-notify.py"),
                    "expire",
                    str(EXPIRY_MINUTES),
                ],
                "RunAtLoad": True,
                "StartCalendarInterval": [
                    {"Minute": minute} for minute in range(0, 60, EXPIRY_MINUTES)
                ],
            })
            resource(plist_path, file_value(plist))

    manifest["status"] = "uninstalled" if uninstall else "installed"
    plan.write_json(state_path, manifest)


def configure(home, *, uninstall=False):
    """Compatibility API backed by the shared transaction engine."""
    plan = Plan(home)
    plan_configuration(plan, home, uninstall=uninstall)
    changes = plan.changes
    apply(plan, operation="notifications-uninstall" if uninstall else "notifications-install")
    verb = "Restored" if uninstall else "Configured"
    return [f"{verb}: {change.path}" for change in changes] + plan.notes


def activate(home):
    """Reload notification hooks and replace the existing cleanup job in place."""
    tmux = shutil.which("tmux")
    if tmux and subprocess.run([tmux, "list-sessions"], capture_output=True).returncode == 0:
        config = home / ".config/tmux/agent-notify.conf"
        if config.exists():
            subprocess.run([tmux, "source-file", str(config)], check=True)
        else:
            # Fresh uninstall: best-effort live tmux cleanup so option quirks never block removal.
            hooks = (
                "alert-bell",
                "session-window-changed",
                "client-session-changed",
                "client-attached",
            )
            for hook in hooks:
                value = subprocess.run(
                    [tmux, "show-hooks", "-g", hook], capture_output=True, text=True
                ).stdout
                if "agent-notify.py" in value:
                    subprocess.run([tmux, "set-hook", "-gu", hook + "[90]"], capture_output=True)
            bindings = subprocess.run(
                [tmux, "list-keys", "-T", "prefix"], capture_output=True, text=True
            ).stdout
            for line in bindings.splitlines():
                if "agent-notify.py" not in line and "@agent_notify_tree_format" not in line:
                    continue
                words = shlex.split(line)
                key = words[words.index("-T") + 2]
                if key in ("a", "A"):
                    subprocess.run([tmux, "unbind-key", key], capture_output=True)
                elif key in ("s", "w"):
                    subprocess.run(
                        [tmux, "bind-key", key, "choose-tree", "-Z" + key],
                        capture_output=True,
                    )
            right = subprocess.run(
                [tmux, "show-options", "-gqv", "status-right"],
                capture_output=True,
                text=True,
            ).stdout
            if "@agent_notify_original_status_right" in right:
                subprocess.run(
                    [tmux, "set-option", "-gF", "status-right",
                     "#{@agent_notify_original_status_right}"],
                    capture_output=True,
                )
                saved_length = subprocess.run(
                    [tmux, "show-options", "-gqv", "@agent_notify_original_status_right_length"],
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                if saved_length.isdigit():
                    subprocess.run(
                        [tmux, "set-option", "-g", "status-right-length", saved_length],
                        capture_output=True,
                    )
            for option in (
                "original_status_right",
                "original_status_right_length",
                "tree_format",
                "working_windows",
                "working_badge",
                "desktop",
                "terminal",
            ):
                subprocess.run(
                    [tmux, "set-option", "-gu", "@agent_notify_" + option],
                    capture_output=True,
                )
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        service = domain + "/" + EXPIRY_LABEL
        probe = subprocess.run(["launchctl", "print", service], capture_output=True)
        if probe.returncode == 0:
            bootout = subprocess.run(["launchctl", "bootout", service], capture_output=True)
            if bootout.returncode != 0:
                still_loaded = subprocess.run(["launchctl", "print", service], capture_output=True)
                if still_loaded.returncode == 0:
                    raise subprocess.CalledProcessError(
                        bootout.returncode, bootout.args, bootout.stdout, bootout.stderr
                    )
        plist = home / "Library/LaunchAgents" / (EXPIRY_LABEL + ".plist")
        if plist.exists():
            result = subprocess.run(
                ["launchctl", "bootstrap", domain, str(plist)], capture_output=True
            )
            if result.returncode != 0:
                for delay in (0.05, 0.1, 0.2, 0.4, 0.8):
                    time.sleep(delay)
                    result = subprocess.run(
                        ["launchctl", "bootstrap", domain, str(plist)],
                        capture_output=True,
                    )
                    if result.returncode == 0:
                        break
                else:
                    raise subprocess.CalledProcessError(
                        result.returncode, result.args, result.stdout, result.stderr
                    )


def main():
    """Delegate notification installation commands to the unified configuration manager."""
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--install", action="store_true")
    action.add_argument("--uninstall", action="store_true")
    action.add_argument("--check", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--skip-runtime", action="store_true", help="Do not reload tmux or launchd")
    args = parser.parse_args()
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from iterm2_tmux_tree import manage
    command = "check" if args.check else "uninstall" if args.uninstall else "install"
    options = ["--home", str(args.home), "--component", "notifications"]
    if args.skip_runtime:
        options.append("--skip-runtime")
    options.append(command)
    if args.dry_run and command != "check":
        options.append("--dry-run")
    raise SystemExit(manage.main(options))


if __name__ == "__main__":
    main()
