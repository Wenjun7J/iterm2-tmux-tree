"""Notification migration must preserve accounts, old entrypoints and later edits."""

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from iterm2_tmux_tree import installation, notification_setup as setup
from iterm2_tmux_tree.codex_title import load_toml, patch_config


@unittest.skipIf(sys.version_info < (3, 11), "Installer requires stdlib tomllib")
class NotificationSetup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="notification-migration-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.legacy = self.home / "legacy"
        self.legacy.mkdir()
        self.compat = self.home / ".config/tmux"
        self.compat.mkdir(parents=True)
        for name in ("agent-notify.py", "agent-notify.conf"):
            old = self.legacy / name
            old.write_text("# synthetic old implementation\n")
            (self.compat / name).symlink_to(old)
        self.tmux = self.home / ".tmux.conf"
        self.tmux.write_text("set -g mouse on\nsource-file ~/.config/tmux/agent-notify.conf\n")
        self.codex = self.home / ".codex-account2/config.toml"
        self.codex.parent.mkdir()
        self.codex.write_text(
            '# Keep account settings\nmodel = "synthetic-model"\napproval_policy = "on-request"\n'
            'notify = ' + json.dumps(["python3", str(self.compat / "agent-notify.py"), "codex"]) + '\n'
            '[tui]\nterminal_title = ["status"]\nstatus_line = ["model"]\nnotifications = true\n'
        )
        self.agy = self.home / ".gemini/antigravity-cli2/settings.json"
        self.agy.parent.mkdir(parents=True)
        self.agy.write_text(json.dumps({"toolPermission": "strict", "title": {"command": "old-title"},
                                        "statusLine": {"command": "old-statusline"}}))
        self.plist = self.home / "Library/LaunchAgents" / (setup.EXPIRY_LABEL + ".plist")
        self.plist.parent.mkdir(parents=True)
        self.plist.write_bytes(plistlib.dumps({"Label": setup.EXPIRY_LABEL, "ProgramArguments": ["old-python"]}))

    def test_migrates_callbacks_and_resources_idempotently_without_copying_accounts(self):
        old_codex = load_toml(self.codex.read_text())
        old_agy = json.loads(self.agy.read_text())
        old_tmux = self.tmux.read_bytes()
        old_plist = self.plist.read_bytes()
        changes = setup.configure(self.home)
        self.assertTrue(changes)
        self.assertEqual((self.compat / "agent-notify.py").resolve(), setup.RUNTIME)
        self.assertEqual((self.compat / "agent-notify.conf").resolve(), setup.ROOT / "tmux/agent-notify.conf")
        self.assertTrue((self.compat / "focus-iterm.applescript").exists())
        config = load_toml(self.codex.read_text())
        self.assertEqual(config["notify"][0], "python3")
        self.assertEqual(config["notify"][1], str(self.compat / "agent-notify.py"))
        self.assertIn(str(self.codex.parent), config["notify"])
        self.assertEqual(config["approval_policy"], old_codex["approval_policy"])
        self.assertEqual(config["tui"]["status_line"], old_codex["tui"]["status_line"])
        self.assertEqual(config["tui"]["terminal_title"], old_codex["tui"]["terminal_title"])
        self.assertEqual(config["tui"]["notifications"], setup.WAIT_NOTIFICATIONS)
        self.assertEqual(json.loads(self.agy.read_text()), dict(old_agy, notifications=True))
        self.assertEqual(self.tmux.read_bytes(), old_tmux)
        job = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(job["Label"], setup.EXPIRY_LABEL)
        self.assertEqual(job["ProgramArguments"][1:], [str(self.compat / "agent-notify.py"), "expire", "10"])
        self.assertEqual(len(job["StartCalendarInterval"]), 6)
        self.assertEqual(len(list(self.plist.parent.glob("*.plist"))), 1)
        state = installation.state_directory(self.home) / "notifications-install.json"
        original_backup = state.read_bytes()
        self.assertNotIn(b"synthetic-model", original_backup)
        self.assertNotIn(b"toolPermission", original_backup)
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(setup.configure(self.home), [])
        self.assertEqual(state.read_bytes(), original_backup)
        self.codex.write_text(self.codex.read_text().replace('"synthetic-model"', '"later-model"'))
        setup.configure(self.home, uninstall=True)
        expected = dict(old_codex, model="later-model")
        self.assertEqual(load_toml(self.codex.read_text()), expected)
        self.assertEqual(json.loads(self.agy.read_text()), old_agy)
        self.assertEqual((self.compat / "agent-notify.py").resolve(), self.legacy / "agent-notify.py")
        self.assertEqual(self.plist.read_bytes(), old_plist)

    def test_preserves_custom_callbacks_disabled_notifications_and_later_edits(self):
        self.codex.write_text(patch_config(self.codex.read_text(), "", {"notify": ["custom-program"]}))
        before = self.codex.read_bytes()
        data = json.loads(self.agy.read_text())
        data["notifications"] = False
        self.agy.write_text(json.dumps(data))
        notices = setup.configure(self.home)
        self.assertTrue(any("Preserved custom" in notice for notice in notices))
        self.assertEqual(self.codex.read_bytes(), before)
        self.assertFalse(json.loads(self.agy.read_text())["notifications"])
        self.agy.write_text(json.dumps(dict(data, notifications=True)))
        setup.configure(self.home, uninstall=True)
        self.assertTrue(json.loads(self.agy.read_text())["notifications"])

    def test_fresh_config_source_block_and_old_entrypoint(self):
        for name in ("agent-notify.py", "agent-notify.conf"):
            (self.compat / name).unlink()
        self.tmux.write_text("set -g mouse on\n")
        self.plist.unlink()
        setup.configure(self.home)
        self.assertEqual(self.tmux.read_text().count("source-file"), 1)
        # Cached agent callbacks keep using the old path, now owned by this repo.
        result = subprocess.run([sys.executable, str(self.compat / "agent-notify.py"), "--help"],
                                capture_output=True, text=True, timeout=5, check=True)
        self.assertIn("codex", result.stdout)
        self.tmux.write_text(self.tmux.read_text() + "set -g history-limit 1000\n")
        setup.configure(self.home, uninstall=True)
        self.assertEqual(self.tmux.read_text(), "set -g mouse on\nset -g history-limit 1000\n")
        self.assertFalse((self.compat / "agent-notify.py").exists())
        self.assertFalse(self.plist.exists())

    def test_file_failure_rolls_back_the_migration(self):
        originals = {p: installation.snapshot(p) for p in (self.codex, self.agy, self.plist,
                     self.compat / "agent-notify.py", self.compat / "agent-notify.conf")}
        original_restore = installation.restore
        failed = False

        def fail_once(path, value):
            nonlocal failed
            if path == self.compat / "agent-notify.conf" and not failed:
                failed = True
                raise OSError("synthetic install failure")
            return original_restore(path, value)

        with patch.object(installation, "restore", fail_once), self.assertRaisesRegex(OSError, "synthetic"):
            setup.configure(self.home)
        for path, original in originals.items():
            self.assertEqual(installation.snapshot(path), original)
        self.assertFalse(
            (installation.state_directory(self.home) / "notifications-install.json").exists()
        )

    def test_invalid_profile_is_rejected_before_links_are_changed(self):
        broken = self.home / ".codex4/config.toml"
        broken.parent.mkdir()
        broken.write_text("invalid = [")
        before = self.codex.read_bytes()
        with self.assertRaises(ValueError):
            setup.configure(self.home)
        self.assertEqual(self.codex.read_bytes(), before)
        self.assertEqual((self.compat / "agent-notify.py").resolve(), self.legacy / "agent-notify.py")

    def test_runtime_replaces_the_existing_expiry_job_in_place(self):
        setup.configure(self.home)
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with patch.object(setup.sys, "platform", "darwin"), \
                patch.object(setup.shutil, "which", return_value="tmux"), \
                patch.object(setup.subprocess, "run", side_effect=run):
            setup.activate(self.home)
        bootout = [c for c in calls if c[:2] == ["launchctl", "bootout"]]
        bootstrap = [c for c in calls if c[:2] == ["launchctl", "bootstrap"]]
        self.assertEqual(len(bootout), 1)
        self.assertEqual(len(bootstrap), 1)
        self.assertTrue(bootout[0][-1].endswith("/" + setup.EXPIRY_LABEL))
        self.assertEqual(bootstrap[0][-1], str(self.plist))
        self.assertLess(calls.index(bootout[0]), calls.index(bootstrap[0]))

    def test_fresh_uninstall_removes_only_owned_runtime_hooks_and_bindings(self):
        (self.compat / "agent-notify.conf").unlink()
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            output = ""
            if command[1:3] == ["show-hooks", "-g"]:
                output = 'alert-bell[90] run-shell "python3 agent-notify.py bell"'
            elif command[1:3] == ["list-keys", "-T"]:
                output = ('bind-key -T prefix a run-shell "python3 agent-notify.py next"\n'
                          'bind-key -T prefix s choose-tree -F "#{@agent_notify_tree_format}"\n'
                          'bind-key -T prefix w display-message "user-custom-binding"\n')
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

        with patch.object(setup.sys, "platform", "linux"), \
                patch.object(setup.shutil, "which", return_value="tmux"), \
                patch.object(setup.subprocess, "run", side_effect=run):
            setup.activate(self.home)
        self.assertIn(["tmux", "unbind-key", "a"], calls)
        self.assertIn(["tmux", "bind-key", "s", "choose-tree", "-Zs"], calls)
        self.assertFalse(any(c[1:3] == ["bind-key", "w"] for c in calls))

    def test_callbacks_and_launchd_plist_do_not_bake_ephemeral_sys_executable(self):
        ephemeral = "/tmp/ephemeral-conda/bin/python3"
        with patch.object(setup.sys, "executable", ephemeral):
            setup.configure(self.home)
        config = load_toml(self.codex.read_text())
        self.assertEqual(config["notify"][0], "python3")
        self.assertNotEqual(config["notify"][0], ephemeral)
        job = plistlib.loads(self.plist.read_bytes())
        self.assertNotEqual(job["ProgramArguments"][0], ephemeral)
        self.assertIn(job["ProgramArguments"][0], (*setup.LAUNCHD_PYTHONS, setup.CALLBACK_PYTHON))

    def test_activate_retries_launchctl_bootstrap_after_async_bootout(self):
        setup.configure(self.home)
        bootstrap_attempts = 0

        def run(command, **kwargs):
            nonlocal bootstrap_attempts
            if command[:2] == ["launchctl", "bootstrap"]:
                bootstrap_attempts += 1
                rc = 5 if bootstrap_attempts < 3 else 0
                return subprocess.CompletedProcess(command, rc, stdout=b"", stderr=b"I/O error")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with patch.object(setup.sys, "platform", "darwin"), \
                patch.object(setup.shutil, "which", return_value="tmux"), \
                patch.object(setup.subprocess, "run", side_effect=run), \
                patch.object(setup.time, "sleep") as sleep_mock:
            setup.activate(self.home)
        self.assertEqual(bootstrap_attempts, 3)
        self.assertEqual(sleep_mock.call_count, 2)

    def test_fresh_uninstall_skips_empty_status_right_length_and_restores_saved_length(self):
        (self.compat / "agent-notify.conf").unlink()

        for saved_length, expect_length_restore in (("", False), ("40", True)):
            with self.subTest(saved_length=saved_length):
                calls = []

                def run(command, **kwargs):
                    calls.append(command)
                    output = ""
                    if command[1:4] == ["show-options", "-gqv", "status-right"]:
                        output = "#{@agent_notify_working_badge}#{@agent_notify_original_status_right}"
                    elif command[1:4] == [
                        "show-options",
                        "-gqv",
                        "@agent_notify_original_status_right_length",
                    ]:
                        output = saved_length + "\n" if saved_length else ""
                    return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

                with patch.object(setup.sys, "platform", "linux"), \
                        patch.object(setup.shutil, "which", return_value="tmux"), \
                        patch.object(setup.subprocess, "run", side_effect=run):
                    setup.activate(self.home)
                self.assertIn(
                    ["tmux", "set-option", "-gF", "status-right",
                     "#{@agent_notify_original_status_right}"],
                    calls,
                )
                length_calls = [
                    c for c in calls if len(c) >= 4 and c[3] == "status-right-length"
                ]
                if expect_length_restore:
                    self.assertEqual(
                        length_calls,
                        [["tmux", "set-option", "-g", "status-right-length", "40"]],
                    )
                else:
                    self.assertEqual(length_calls, [])


if __name__ == "__main__":
    unittest.main()
