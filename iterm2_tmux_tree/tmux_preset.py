"""Migrate the known agent-dev tmux preset without rewriting either repository."""

from __future__ import annotations

import copy
from pathlib import Path
import shlex

from .installation import file_value, fingerprint
from . import notification_setup


ROOT = Path(__file__).resolve().parents[1]
STATE_NAME = "tmux-preset-install.json"
BASE = ROOT / "tmux/base.conf"
ENTRYPOINT = ROOT / "tmux/tmux.conf"
SOURCE_BLOCK = ('# BEGIN iterm2-tmux-tree base preset\n'
                'source-file ~/.config/tmux/tmux-tree-base.conf\n'
                '# END iterm2-tmux-tree base preset\n')


def _legacy_link(path, home):
    return path.is_symlink() and path.resolve() in {
        (home / "agent-dev/tmux/tmux.conf").resolve(),
        (ROOT.parent / "agent-dev/tmux/tmux.conf").resolve(),
    }


def should_manage(plan, home):
    state = plan.json(plan.state / STATE_NAME, {})
    return state.get("status") == "installed" or _legacy_link(home / ".tmux.conf", home)


def _commands(text):
    return [words for line in text.splitlines() if (words := shlex.split(line, comments=True))]


def _link_target(path, value):
    target = Path(value["target"])
    return (target if target.is_absolute() else path.parent / target).resolve()


def _remember(plan, target, context):
    # Transient composition state stays in memory, never in the ownership metadata.
    contexts = getattr(plan, "_tmux_preset_context", None)
    if contexts is None:
        contexts = {}
        plan._tmux_preset_context = contexts
    contexts[str(target)] = context


def plan_configuration(plan, home, *, uninstall=False):
    """Plan before notifications; call finalize_plan after all other planners."""
    state_path = plan.state / STATE_NAME
    previous = plan.json(state_path, {})
    if uninstall and previous.get("status") != "installed":
        return
    record = copy.deepcopy(previous) if previous.get("status") == "installed" else {"version": 1}
    target = home / ".tmux.conf"
    preset_link = home / ".config/tmux/tmux-tree-base.conf"
    desired_link = {"kind": "link", "target": str(BASE)}
    desired_entry = {"kind": "link", "target": str(ENTRYPOINT)}
    current = plan.current(target)
    context = {"capture": False, "restore_to": None, "protected": {BASE.resolve(), ENTRYPOINT.resolve()}}
    if target.is_symlink():
        context["protected"].add(target.resolve())
    if record.get("before", {}).get("kind") == "link":
        context["protected"].add(_link_target(target, record["before"]))

    if uninstall:
        mode = record["mode"]
        if mode in ("linked", "copied"):
            if fingerprint(current) == record["installed"]:
                # Do not restore the legacy symlink yet: notifications must remove
                # its own block from the current local config, not the old repo.
                context["restore_to"] = record["before"]
            else:
                plan.notes.append(f"Preserved later tmux configuration edit: {target}")
        elif mode == "fragment" and current["kind"] == "file":
            text = plan.text(target)
            if SOURCE_BLOCK in text:
                text = text.replace(SOURCE_BLOCK, "", 1)
                if not text and not record["source_existed"]:
                    plan.set(target, {"kind": "absent"})
                else:
                    plan.write_text(target, text)
        if plan.current(preset_link) == record["preset_installed"]:
            plan.set(preset_link, record["preset_before"])
        record["status"] = "uninstalled"
        plan.write_json(state_path, record)
        _remember(plan, target, context)
        return

    if not BASE.is_file() or not ENTRYPOINT.is_file():
        raise ValueError("Bundled tmux preset is missing")
    preset_current = plan.current(preset_link)
    resource_owned = preset_current == record.get("preset_installed")
    resource_known = (preset_current["kind"] == "link" and
                      _link_target(preset_link, preset_current) == BASE.resolve())
    if not record.get("preset_installed") and preset_current["kind"] != "absent" and not resource_known:
        raise ValueError(f"Custom tmux preset resource is not owned by this project: {preset_link}")

    legacy = _legacy_link(target, home)
    already_owned = record.get("mode") in ("linked", "copied") and fingerprint(current) == record["installed"]
    if already_owned:
        context["capture"] = True
        if record["mode"] == "linked":
            plan.set(target, desired_entry)
    elif legacy and current["kind"] == "link":
        source = plan.follow(target)
        context["protected"].add(source)
        text = plan.text(source)
        expected = _commands(BASE.read_text()) + [["source-file", "~/.config/tmux/agent-notify.conf"]]
        try:
            standard = _commands(text) == expected
        except ValueError:
            standard = False
        record["before"] = current
        if standard:
            record["mode"] = "linked"
            plan.set(target, desired_entry)
        else:
            record["mode"] = "copied"
            plan.set(target, file_value(text.encode(), plan.current(source)["mode"]))
            plan.notes.append(f"Copied customized legacy tmux configuration without changing its content: {target}")
        record["installed"] = fingerprint(plan.current(target))
        context["capture"] = True
    elif record.get("mode") in ("linked", "copied"):
        # A later custom config is not silently claimed as our original copy.
        plan.notes.append(f"Preserved customized tmux configuration: {target}")
    elif current["kind"] == "link" and _link_target(target, current) == ENTRYPOINT.resolve():
        record.update(mode="linked", before={"kind": "absent"}, installed=fingerprint(desired_entry))
        plan.set(target, desired_entry)
        context["capture"] = True
    elif current["kind"] in ("absent", "file"):
        text = plan.text(target, "")
        try:
            present = any(words[0] in ("source", "source-file") and
                          words[-1] in ("~/.config/tmux/tmux-tree-base.conf", str(preset_link))
                          for words in _commands(text))
        except ValueError:
            present = False
        if not present:
            record.setdefault("source_existed", plan.original[target]["kind"] != "absent")
            record["mode"] = "fragment"
            # Later user settings retain precedence over the optional preset.
            plan.write_text(target, SOURCE_BLOCK + text)
        else:
            record.setdefault("mode", "existing-source")
    else:
        raise ValueError(f"Custom tmux configuration symlink is not owned by this project: {target}")

    if "preset_before" not in record:
        record["preset_before"] = preset_current
    if resource_owned or resource_known or preset_current["kind"] == "absent":
        record["preset_installed"] = desired_link
        plan.set(preset_link, desired_link)
    else:
        # Keep user replacement content out of both the plan and metadata backup.
        plan.notes.append(f"Preserved customized tmux preset resource: {preset_link}")
    record["status"] = "installed"
    plan.write_json(state_path, record)
    _remember(plan, target, context)


def finalize_plan(plan, home, *, uninstall=False):
    """Finish shared-config ownership after notification planning, without source writes."""
    target = home / ".tmux.conf"
    context = getattr(plan, "_tmux_preset_context", {}).pop(str(target), None)
    if context is None:
        return
    state_path = plan.state / STATE_NAME
    record = plan.json(state_path, {})
    if not uninstall and context["capture"]:
        current = plan.current(target)
        expected_kind = "file" if record["mode"] == "copied" else "link"
        if current["kind"] != expected_kind:
            raise ValueError(f"Conflicting pending tmux configuration change: {target}")
        # Include a notification source block appended after the preset planner.
        record["installed"] = fingerprint(current)
    elif uninstall and context["restore_to"] is not None:
        before = context["restore_to"]
        notify_path = plan.state / "notifications-install.json"
        notify = plan.json(notify_path, {})
        old_text = ""
        if before["kind"] == "link":
            source = _link_target(target, before)
            if source.is_file():
                old_text = plan.text(source)
        if notify.get("status") == "installed" and not notification_setup.source_is_present(old_text, home):
            # Partial uninstall must not remove another still-active component's
            # source line. Keep an owned fragment locally instead of editing agent-dev.
            current = plan.current(target)
            text = plan.text(target) if current["kind"] == "file" else old_text
            if not notification_setup.source_is_present(text, home):
                text += notification_setup.SOURCE_BLOCK
            plan.set(target, file_value(text.encode(), current.get("mode", 0o600)))
            notify["source_added"] = True
            notify["source_existed"] = before["kind"] != "absent"
            plan.write_json(notify_path, notify)
            plan.notes.append(f"Kept local tmux configuration for active notifications: {target}")
        else:
            plan.set(target, before)
    for source in context["protected"]:
        if source in plan.pending and plan.pending[source] != plan.original[source]:
            raise ValueError(f"Refusing to modify a preset source repository: {source}")
    plan.write_json(state_path, record)
