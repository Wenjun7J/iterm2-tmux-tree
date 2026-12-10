"""Unified profile, installation, checkpoint and runtime management."""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

if __package__:
    from . import agy_footer, agy_title, codex_display, codex_title, legacy_backup, notification_setup, tmux_preset
    from .installation import Plan, apply, restore_backup, state_directory
else:
    # Native title commands execute a package file directly. Import the other
    # planners under the package name so their relative imports keep working.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from iterm2_tmux_tree import agy_footer, agy_title, codex_display, codex_title, legacy_backup, notification_setup, tmux_preset
    from iterm2_tmux_tree.installation import Plan, apply, restore_backup, state_directory


ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ("agy", "codex", "agy-footer", "codex-display", "notifications", "iterm", "tmux")
DEFAULT_COMPONENTS = tuple(component for component in COMPONENTS if component != "tmux")
PROFILE_COMPONENTS = {"agy": "agy", "agy-footer": "agy", "codex": "codex", "codex-display": "codex"}
COMPONENT_FAMILIES = {component: (kind,) for component, kind in PROFILE_COMPONENTS.items()}
COMPONENT_FAMILIES["notifications"] = ("codex", "agy")
PREFERENCES = {"OpenTmuxWindowsIn": 2, "AutoHideTmuxClientSession": True,
               "TmuxDashboardLimit": 100, "OpenTmuxDashboardIfHiddenWindows": False}


def default_components(platform=None):
    """Return the default component set for the target platform."""
    target = sys.platform if platform is None else platform
    if target == "darwin":
        return DEFAULT_COMPONENTS
    return tuple(component for component in DEFAULT_COMPONENTS if component != "iterm")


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
    if kind == "codex" and (directory / codex_display.BACKUP_NAME).is_file():
        return True
    if kind == "agy":
        footer = plan.json(plan.state / agy_footer.STATE_NAME, {})
        if footer.get("status") == "installed":
            for record in footer.get("profiles", {}).values():
                if record.get("active", True) and Path(record["profile"]).resolve() == directory.resolve():
                    return True
    filename = "config.toml" if kind == "codex" else "settings.json"
    notify_state = plan.json(plan.state / "notifications-install.json", {})
    if notify_state.get("status") not in ("installed", "installing"):
        return False
    recorded = notify_state.get("profiles", {})
    entry = recorded.get(str((directory / filename).resolve()))
    return bool(isinstance(entry, dict) and entry.get("fields"))


def _legacy_footer_profiles(plan):
    """The footer ledger also covers custom profiles outside legacy glob locations."""
    footer = plan.json(plan.state / agy_footer.STATE_NAME, {})
    if footer.get("status") != "installed":
        return []
    return [Path(record["profile"]) for record in footer.get("profiles", {}).values()
            if record.get("active", True)]


def _component_profile_records(manifest):
    records = copy.deepcopy(manifest.get("component_profiles"))
    if records is None:
        # Older manifests only retained the family union. Conservatively assign it
        # to each active component so a partial uninstall never loses another owner.
        records = {
            component: {kind: list(manifest.get("profiles", {}).get(kind, [])) for kind in kinds}
            for component, kinds in COMPONENT_FAMILIES.items() if component in manifest["components"]
        }
    if not isinstance(records, dict):
        raise ValueError("Invalid component profile ownership record")
    for families in records.values():
        if not isinstance(families, dict) or set(families) - {"agy", "codex"}:
            raise ValueError("Invalid component profile ownership record")
        for directories in families.values():
            if not isinstance(directories, list) or any(not isinstance(value, str) for value in directories):
                raise ValueError("Invalid component profile ownership record")
    return records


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


def build_plan(home, *, state=None, catalog=None, components=None, profiles=None,
               preferences=None, uninstall=False):
    """Build a read-only installation or uninstallation plan for selected components."""
    plan = Plan(home, state=state, preferences=preferences)
    selected = list(dict.fromkeys(default_components() if components is None else components))
    if any(component not in COMPONENTS for component in selected):
        raise ValueError("Unknown installation component")
    if components is None and tmux_preset.should_manage(plan, home):
        selected.append("tmux")
    components = tuple(selected)
    # Runtime policy follows this operation, not every historically installed component.
    plan.components = components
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
    component_profiles = _component_profile_records(manifest)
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
        discovered["agy"] = _unique_paths([*discovered["agy"], *_legacy_footer_profiles(plan)])
        if uninstall:
            # Include recorded and legacy-glob profiles so removed or pre-manifest
            # installations are cleaned up; unmanaged profiles have no ownership marker.
            for kind in ("codex", "agy"):
                profiles[kind] = _unique_paths([
                    *profiles[kind],
                    *previous.get("profiles", {}).get(kind, []),
                    *(directory for families in component_profiles.values() for directory in families.get(kind, [])),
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
                    elif any(kind in COMPONENT_FAMILIES.get(component, ()) for component in components):
                        plan.notes.append(f"Skipped uncataloged profile: {directory / filename}")
    # Preset replacement/removal must precede notification source-block handling.
    if "tmux" in components:
        tmux_preset.plan_configuration(plan, home, uninstall=uninstall)
    if "notifications" in components:
        notification_setup.plan_configuration(plan, home, uninstall=uninstall, profiles=profiles)
    if "agy" in components:
        agy_title.plan_profiles(plan, home, uninstall=uninstall, profiles=profiles["agy"])
    if "codex" in components:
        codex_title.plan_profiles(plan, home, uninstall=uninstall, profiles=profiles["codex"])
    if "agy-footer" in components:
        agy_footer.plan_configuration(plan, home, uninstall=uninstall, profiles=profiles["agy"])
    if "codex-display" in components:
        codex_display.plan_configuration(plan, home, uninstall=uninstall, profiles=profiles["codex"])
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
    active_components = set(manifest["components"])
    for component in components:
        families = COMPONENT_FAMILIES.get(component, ())
        if uninstall:
            if explicit_profiles and families:
                record = component_profiles.get(component, {})
                for kind in families:
                    removed = {p.resolve() for p in profiles[kind]}
                    record[kind] = [p for p in record.get(kind, []) if Path(p).resolve() not in removed]
                if not any(record.values()):
                    component_profiles.pop(component, None)
                    active_components.discard(component)
            else:
                component_profiles.pop(component, None)
                active_components.discard(component)
        else:
            active_components.add(component)
            if families:
                record = component_profiles.setdefault(component, {})
                for kind in families:
                    record[kind] = sorted(set(record.get(kind, [])) | {str(p) for p in profiles[kind]})
    manifest["components"] = sorted(active_components)
    manifest["profiles"] = {
        kind: sorted({directory for component, families in component_profiles.items()
                      if component in active_components for directory in families.get(kind, [])})
        for kind in ("codex", "agy")
    }
    # Avoid turning a legacy no-op uninstall into a metadata-only runtime reload.
    if component_profiles or not uninstall or "component_profiles" in previous or plan.changes:
        manifest["component_profiles"] = component_profiles
    if "tmux" in components:
        tmux_preset.finalize_plan(plan, home, uninstall=uninstall)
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


def reload_runtime(home, state):
    """Reload notifications first, then the complete installed preset/user config."""
    notification_setup.activate(home)
    path = state / tmux_preset.STATE_NAME
    record = json.loads(path.read_text()) if path.is_file() else {}
    config = home / ".tmux.conf"
    if record.get("status") != "installed" or not config.is_file():
        return
    tmux = shutil.which("tmux")
    if tmux and subprocess.run([tmux, "list-sessions"], capture_output=True).returncode == 0:
        # Sourcing the full file last preserves custom settings below the preset block.
        subprocess.run([tmux, "source-file", str(config)], check=True)


def restore_legacy_with_runtime(backup, *, home, state, activate=None, rollback=None):
    """Use the adapter's inverse checkpoint if runtime reload fails after restoration."""
    inverse = legacy_backup.restore_legacy(backup, home=home, state=state)
    if inverse is not None and activate:
        try:
            activate()
        except BaseException:
            try:
                legacy_backup.restore_legacy(inverse, home=home, state=state)
                if rollback:
                    rollback()
            except Exception:
                raise RuntimeError(f"Legacy restore rollback needs attention; inverse checkpoint: {inverse}") from None
            raise
    return inverse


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
        help="Explicit directory for a single title/footer component",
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
        legacy = False
        if args.command == "restore":
            backup = args.backup.expanduser().resolve()
            receipt = json.loads((backup / "manifest.json").read_text())
            legacy = legacy_backup.is_legacy_backup(backup)
            if not legacy:
                if "home" not in receipt:
                    raise ValueError("Unsupported checkpoint format")
                recorded_home = Path(receipt["home"]).resolve()
                if hasattr(args, "home") and recorded_home != home:
                    raise ValueError("Checkpoint belongs to a different home")
                home = recorded_home
                recorded_state = Path(receipt.get("state", str(state_directory(home))))
                state = getattr(args, "state_dir", recorded_state).expanduser().resolve()
        if state == ROOT or ROOT in state.parents:
            raise ValueError("Installation state and backups must be outside the repository")
        live = home == Path.home().resolve() and not getattr(args, "skip_runtime", False)
        explicit_components = tuple(dict.fromkeys(args.component)) if hasattr(args, "component") else None
        components = explicit_components or default_components()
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
                reload_runtime(home, state)
            else:
                subprocess.run([str(ROOT / "restart.sh")], check=True)
            return 0
        use_mac_prefs = home == Path.home().resolve() and sys.platform == "darwin"
        preferences = MacPreferences() if use_mac_prefs else None
        if args.command == "restore":
            activate, rollback = runtime_callbacks(home, live)
            if legacy:
                inverse = restore_legacy_with_runtime(backup, home=home, state=state,
                                                      activate=activate, rollback=rollback)
                print(f"Restored legacy checkpoint: {backup}")
                if inverse:
                    print(f"Reverse checkpoint: {inverse}")
                else:
                    print("Legacy targets already match; no files changed.")
                return 0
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
            else:
                print("Checkpoint targets already match; no files changed.")
            return 0
        profiles = None
        if hasattr(args, "profile"):
            if len(components) != 1 or components[0] not in PROFILE_COMPONENTS:
                raise ValueError("--profile requires a single title/footer --component")
            profiles = {"agy": [], "codex": []}
            profiles[PROFILE_COMPONENTS[components[0]]] = [p.expanduser().resolve() for p in args.profile]
        plan = build_plan(
            home,
            state=state,
            catalog=catalog,
            components=explicit_components,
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
        activate, rollback = runtime_callbacks(home, live and "notifications" in plan.components)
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
