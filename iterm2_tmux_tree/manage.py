"""Unified profile, installation, checkpoint and runtime management."""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
from pathlib import Path
import plistlib
import subprocess
import sys

if __package__:
    from . import agy_title, codex_title, notification_setup
    from .installation import Plan, apply, restore_backup, state_directory
else:
    import agy_title
    import codex_title
    import notification_setup
    from installation import Plan, apply, restore_backup, state_directory


ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ("agy", "codex", "notifications", "iterm")
PREFERENCES = {"OpenTmuxWindowsIn": 2, "AutoHideTmuxClientSession": True,
               "TmuxDashboardLimit": 100, "OpenTmuxDashboardIfHiddenWindows": False}


def default_components(platform=None):
    """Return the default component set for the target platform."""
    target = sys.platform if platform is None else platform
    if target == "darwin":
        return COMPONENTS
    return ("agy", "codex", "notifications")


def _plist_fragment(value):
    xml = plistlib.dumps(value).decode("utf-8")
    body = xml.split('<plist version="1.0">\n', 1)[1]
    return body.rsplit("\n</plist>", 1)[0]


def preference_value(value):
    """Serialize a preference value into a JSON-safe, type-preserving record."""
    if type(value) in (str, bool, int):
        return {"present": True, "type": type(value).__name__, "value": value}
    if type(value) is float and math.isfinite(value):
        return {"present": True, "type": "float", "value": value}
    return {"present": True, "type": "plist", "value": _plist_fragment(value)}


class MacPreferences:
    """Read and write iTerm2 preferences via macOS ``defaults``."""

    domain = "com.googlecode.iterm2"

    def read(self, key):
        """Read a single preference key from the iTerm2 defaults domain."""
        result = subprocess.run(
            ["defaults", "export", self.domain, "-"], capture_output=True
        )
        if result.returncode:
            if b"does not exist" in result.stderr:
                return {"present": False}
            raise RuntimeError("Could not read iTerm2 preferences")
        values = plistlib.loads(result.stdout)
        if not isinstance(values, dict):
            raise ValueError("Invalid iTerm2 preference domain")
        if key not in values:
            return {"present": False}
        return preference_value(values[key])

    def write(self, key, state):
        """Write or delete a preference key from its recorded state."""
        if not state["present"]:
            if self.read(key)["present"]:
                subprocess.run(
                    ["defaults", "delete", self.domain, key],
                    check=True,
                    capture_output=True,
                )
            return
        kind = state["type"]
        if kind == "plist":
            subprocess.run(
                ["defaults", "write", self.domain, key, state["value"]],
                check=True,
                capture_output=True,
            )
            return
        flag = {
            "bool": "-bool",
            "int": "-int",
            "float": "-float",
            "str": "-string",
        }[kind]
        value = str(state["value"]).lower() if kind == "bool" else str(state["value"])
        subprocess.run(
            ["defaults", "write", self.domain, key, flag, value],
            check=True,
            capture_output=True,
        )


def _unique_paths(directories):
    result = []
    seen = set()
    for directory in directories:
        path = Path(directory)
        resolved = path.resolve()
        if resolved not in seen:
            result.append(path)
            seen.add(resolved)
    return result


def discover_profiles(home):
    """Find existing Codex and agy profile directories using legacy glob patterns."""
    codex = [path.parent for path in sorted(home.glob(".codex*/config.toml"))]
    agy_root = home / ".gemini"
    agy = (
        [path.parent for path in sorted(agy_root.glob("antigravity-cli*/settings.json"))]
        if agy_root.is_dir()
        else []
    )
    return {"codex": codex, "agy": agy}


def _has_legacy_ownership(directory, kind, plan):
    if (directory / agy_title.BACKUP_NAME).is_file():
        return True
    filename = "config.toml" if kind == "codex" else "settings.json"
    notify_state = plan.json(plan.state / "notifications-install.json", {})
    if notify_state.get("status") not in ("installed", "installing"):
        return False
    recorded = notify_state.get("profiles", {})
    entry = recorded.get(str((directory / filename).resolve()))
    return bool(isinstance(entry, dict) and entry.get("fields"))


def load_profiles(path, home, plan=None):
    """Load and deduplicate Codex and agy profile directories from a JSON catalog."""
    text = plan.text(plan.follow(path)) if plan else path.read_text()
    data = json.loads(text)
    if not isinstance(data, dict) or set(data) - {"codex", "agy"}:
        raise ValueError("Profiles must be an object with codex and agy directory lists")
    result = {}
    for kind in ("codex", "agy"):
        names = data.get(kind, [])
        invalid = not isinstance(names, list) or any(
            not isinstance(name, str) or not name for name in names
        )
        if invalid:
            raise ValueError(f"Invalid {kind} profile list")
        directories = []
        seen = set()
        for name in names:
            directory = home / name[2:] if name.startswith("~/") else Path(name)
            if not directory.is_absolute():
                directory = home / directory
            # Keep the profile directory spelling for callback arguments; deduplicate aliases.
            if directory.resolve() not in seen:
                directories.append(directory)
                seen.add(directory.resolve())
        result[kind] = directories
    return result


def build_plan(home, *, state=None, catalog=None, components=COMPONENTS, profiles=None,
               preferences=None, uninstall=False):
    """Build a read-only installation or uninstallation plan for selected components."""
    plan = Plan(home, state=state, preferences=preferences)
    explicit_profiles = profiles is not None
    explicit_catalog = catalog is not None
    path = plan.state / "installation.json"
    previous = plan.json(path, {})
    keep_previous = (
        previous.get("status") == "installed"
        or (uninstall and previous.get("status") == "uninstalled")
    )
    manifest = copy.deepcopy(previous) if keep_previous else {
        "version": 1,
        "components": [],
        "profiles": {"codex": [], "agy": []},
        "files": {},
        "preferences": {},
    }
    if explicit_profiles:
        profiles = {
            kind: _unique_paths(profiles.get(kind, ())) for kind in ("codex", "agy")
        }
    else:
        catalog_path = catalog or (ROOT / "profiles.json")
        if explicit_catalog and not catalog_path.is_file():
            raise ValueError(f"Explicit profile catalog does not exist: {catalog_path}")
        if catalog_path.is_file():
            profiles = load_profiles(catalog_path, home, plan)
        else:
            profiles = discover_profiles(home)
        discovered = discover_profiles(home)
        if uninstall:
            # Include recorded and legacy-glob profiles so removed or pre-manifest
            # installations are cleaned up; unmanaged profiles have no ownership marker.
            for kind in ("codex", "agy"):
                profiles[kind] = _unique_paths([
                    *profiles[kind],
                    *previous.get("profiles", {}).get(kind, []),
                    *discovered[kind],
                ])
        else:
            for kind in ("codex", "agy"):
                known = {directory.resolve() for directory in profiles[kind]}
                filename = "config.toml" if kind == "codex" else "settings.json"
                for directory in discovered[kind]:
                    if directory.resolve() in known:
                        continue
                    if (
                        not previous
                        and not explicit_catalog
                        and _has_legacy_ownership(directory, kind, plan)
                    ):
                        profiles[kind].append(directory)
                        known.add(directory.resolve())
                    elif kind in components or "notifications" in components:
                        plan.notes.append(f"Skipped uncataloged profile: {directory / filename}")
    if "notifications" in components:
        notification_setup.plan_configuration(plan, home, uninstall=uninstall, profiles=profiles)
    if "agy" in components:
        agy_title.plan_profiles(plan, home, uninstall=uninstall, profiles=profiles["agy"])
    if "codex" in components:
        codex_title.plan_profiles(plan, home, uninstall=uninstall, profiles=profiles["codex"])
    if "iterm" in components:
        target = home / "Library/Application Support/iTerm2/Scripts/AutoLaunch/iterm2_tmux_tree.py"
        source = ROOT / "tmux_tree_autolaunch.py"
        if not source.is_file():
            raise ValueError(f"Missing AutoLaunch entrypoint: {source}")
        desired = {"kind": "link", "target": str(source)}
        current = plan.current(target)
        record = manifest["files"].get(str(target))
        if uninstall:
            if record and current == record["installed"]:
                plan.set(target, record["before"])
            elif not record and current == desired:
                # Adopt the AutoLaunch link created by earlier install.sh versions.
                plan.set(target, {"kind": "absent"})
        else:
            before = record["before"] if record and current == record["installed"] else current
            if record is None and current == desired:
                before = {"kind": "absent"}
            manifest["files"][str(target)] = {"before": before, "installed": desired}
            plan.set(target, desired)
        if preferences is not None:
            for key, value in PREFERENCES.items():
                desired = preference_value(value)
                current = plan.current_preference(key)
                record = manifest["preferences"].get(key)
                if uninstall:
                    if record and current == record["installed"]:
                        plan.set_preference(key, record["before"])
                else:
                    if record and current == record["installed"]:
                        before = record["before"]
                    else:
                        before = current
                    manifest["preferences"][key] = {"before": before, "installed": desired}
                    plan.set_preference(key, desired)
    if uninstall:
        if explicit_profiles:
            for kind in ("codex", "agy"):
                if not profiles[kind]:
                    continue
                removed = {str(p) for p in profiles[kind]} | {
                    str(p.resolve()) for p in profiles[kind]
                }
                manifest["profiles"][kind] = [
                    p
                    for p in manifest["profiles"].get(kind, [])
                    if p not in removed and str(Path(p).resolve()) not in removed
                ]
            manifest["components"] = [
                c
                for c in manifest["components"]
                if c not in components or bool(manifest["profiles"].get(c))
            ]
        else:
            manifest["components"] = [c for c in manifest["components"] if c not in components]
            for kind in ("codex", "agy"):
                if (
                    kind not in manifest["components"]
                    and "notifications" not in manifest["components"]
                ):
                    manifest["profiles"][kind] = []
    else:
        manifest["components"] = sorted(set(manifest["components"]) | set(components))
        for kind in profiles:
            if kind in components or "notifications" in components:
                manifest["profiles"][kind] = sorted(
                    set(manifest["profiles"][kind]) | {str(p) for p in profiles[kind]}
                )
    manifest["status"] = "installed" if manifest["components"] else "uninstalled"
    if previous or not uninstall or plan.changes:
        plan.write_json(path, manifest)
    return plan


def runtime_callbacks(home, enabled):
    """Build activate and rollback callbacks for live tmux and launchd updates."""
    if not enabled:
        return None, None
    loaded = False
    service = f"gui/{os.getuid()}/{notification_setup.EXPIRY_LABEL}"
    if sys.platform == "darwin":
        probe = subprocess.run(["launchctl", "print", service], capture_output=True)
        loaded = probe.returncode == 0

    def activate():
        notification_setup.activate(home)

    def rollback():
        notification_setup.activate(home)
        if sys.platform == "darwin" and not loaded:
            check = subprocess.run(["launchctl", "print", service], capture_output=True)
            if check.returncode == 0:
                subprocess.run(
                    ["launchctl", "bootout", service], check=True, capture_output=True
                )

    return activate, rollback


def describe(plan):
    """Print planned file actions, preference updates, and notes without private values."""
    for change in plan.changes:
        kind = change.after["kind"]
        action = "remove" if kind == "absent" else "link" if kind == "link" else "update"
        print(f"{action}: {change.path}")
    for key in plan.preference_changes:
        print(f"preference: {key}")
    for note in dict.fromkeys(plan.notes):
        print(f"note: {note}")


def main(argv=None):
    """Run the unified configuration management CLI."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--profiles", type=Path, default=argparse.SUPPRESS)
    common.add_argument(
        "--component", choices=COMPONENTS, action="append", default=argparse.SUPPRESS
    )
    common.add_argument(
        "--profile",
        type=Path,
        action="append",
        default=argparse.SUPPRESS,
        help="Explicit directory for a single agy/codex component",
    )
    common.add_argument("--skip-runtime", action="store_true", default=argparse.SUPPRESS)
    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("check", "profiles", "reload", "restart"):
        sub.add_parser(command, parents=[common])
    for command in ("install", "uninstall"):
        sub.add_parser(command, parents=[common]).add_argument("--dry-run", action="store_true")
    restorer = sub.add_parser("restore", parents=[common])
    restorer.add_argument("backup", type=Path)
    args = parser.parse_args(argv)
    if sys.version_info < (3, 11):
        parser.error("Configuration management requires Python 3.11 or newer")
    try:
        home = getattr(args, "home", Path.home()).expanduser().resolve()
        state = getattr(args, "state_dir", state_directory(home)).expanduser().resolve()
        if args.command == "restore":
            backup = args.backup.expanduser().resolve()
            receipt = json.loads((backup / "manifest.json").read_text())
            if "home" not in receipt:
                raise ValueError(
                    "This is a legacy agent-dev backup; "
                    "use agent_dev.py restore for that checkpoint"
                )
            recorded_home = Path(receipt["home"]).resolve()
            if hasattr(args, "home") and recorded_home != home:
                raise ValueError("Checkpoint belongs to a different home")
            home = recorded_home
            recorded_state = Path(receipt.get("state", str(state_directory(home))))
            state = getattr(args, "state_dir", recorded_state).expanduser().resolve()
        if state == ROOT or ROOT in state.parents:
            raise ValueError("Installation state and backups must be outside the repository")
        live = home == Path.home().resolve() and not getattr(args, "skip_runtime", False)
        components = tuple(getattr(args, "component", default_components()))
        catalog = args.profiles.expanduser().resolve() if hasattr(args, "profiles") else None
        if args.command == "profiles":
            catalog_path = catalog or (ROOT / "profiles.json")
            if catalog is not None and not catalog_path.is_file():
                raise ValueError(f"Explicit profile catalog does not exist: {catalog_path}")
            listed = (
                load_profiles(catalog_path, home)
                if catalog_path.is_file()
                else discover_profiles(home)
            )
            discovered = discover_profiles(home)
            for kind, directories in listed.items():
                filename = "config.toml" if kind == "codex" else "settings.json"
                seen = {directory.resolve() for directory in directories}
                for directory in directories:
                    status = "installed" if (directory / filename).is_file() else "missing"
                    print(f"{kind}: {directory} ({status})")
                for directory in discovered[kind]:
                    if directory.resolve() not in seen:
                        print(f"{kind}: {directory} (uncataloged)")
            return 0
        if args.command in ("reload", "restart"):
            if not live:
                print("Runtime activation skipped for this home or --skip-runtime.")
                return 0
            if args.command == "reload":
                notification_setup.activate(home)
            else:
                subprocess.run([str(ROOT / "restart.sh")], check=True)
            return 0
        use_mac_prefs = home == Path.home().resolve() and sys.platform == "darwin"
        preferences = MacPreferences() if use_mac_prefs else None
        if args.command == "restore":
            activate, rollback = runtime_callbacks(home, live)
            restored = restore_backup(
                backup,
                state=state,
                preferences=preferences,
                activate=activate,
                rollback_runtime=rollback,
            )
            print(f"Restored checkpoint: {backup}")
            if restored:
                print(f"Restore checkpoint: {restored}")
            return 0
        profiles = None
        if hasattr(args, "profile"):
            if len(components) != 1 or components[0] not in ("agy", "codex"):
                raise ValueError("--profile requires a single --component agy or codex")
            profiles = {"agy": [], "codex": []}
            profiles[components[0]] = [p.expanduser().resolve() for p in args.profile]
        plan = build_plan(
            home,
            state=state,
            catalog=catalog,
            components=components,
            profiles=profiles,
            preferences=preferences,
            uninstall=args.command == "uninstall",
        )
        describe(plan)
        count = len(plan.changes) + len(plan.preference_changes)
        if args.command == "check":
            summary = (
                f"{count} changes needed."
                if count
                else "All managed configuration is up to date."
            )
            print(summary)
            return int(bool(count))
        if args.dry_run:
            print(f"Dry run: {count} changes; no files or runtime settings written.")
            return 0
        activate, rollback = runtime_callbacks(home, live and "notifications" in components)
        backup = apply(plan, operation=args.command, activate=activate, rollback_runtime=rollback)
        if backup:
            print(f"{args.command.capitalize()} completed. Backup: {backup}")
        else:
            print("No configuration changes; no backup created.")
        if args.command == "uninstall":
            print("Stop the Tree script in iTerm2 Scripts -> Manage to unload the sidebar.")
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"tmux-tree: {error}", file=sys.stderr)
        return 2
