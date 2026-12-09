"""Scoped Codex display migration must preserve account and notification settings."""

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

from iterm2_tmux_tree import codex_display, codex_title, installation


EXPECTED = {
    "disable_paste_burst": True,
    "status_line": ["model-with-reasoning", "current-dir", "git-branch", "branch-changes",
                    "run-state", "permissions", "approval-mode", "context-remaining", "weekly-limit"],
    "status_line_use_colors": True,
}


@unittest.skipIf(sys.version_info < (3, 11), "Installer requires stdlib tomllib")
class TestCodexDisplay(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tree-codex-display-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.state = self.home / "state"
        self.profile = self.home / ".codex"
        self.profile.mkdir()
        self.config = self.profile / "config.toml"
        self.original = '''# Account settings remain unchanged.
model = "synthetic-model"
approval_policy = "on-request"
notify = ["python3", "custom-notification.py"]
[tui]
status_line = ["model"]
status_line_use_colors = false
disable_paste_burst = false
terminal_title = ["spinner", "status"]
notifications = ["approval-requested"]
notification_method = "bel"
notification_condition = "always"
[model_providers.synthetic]
base_url = "http://127.0.0.1:1234"
'''
        self.config.write_text(self.original)

    def plan(self, *, uninstall=False, profiles=None):
        plan = installation.Plan(self.home, state=self.state)
        codex_display.plan_configuration(plan, self.home, uninstall=uninstall, profiles=profiles)
        return plan

    def test_template_matches_existing_display_fields_only(self):
        parsed = codex_title.load_toml(codex_display.TEMPLATE_PATH.read_text())
        self.assertEqual(parsed, {"tui": EXPECTED})
        self.assertEqual(set(codex_display.OWNED_KEYS), set(EXPECTED))

    def test_installs_and_uninstalls_only_owned_fields(self):
        before = codex_title.load_toml(self.original)
        expected = copy.deepcopy(before)
        expected["tui"].update(EXPECTED)
        plan = self.plan()
        self.assertEqual(self.config.read_text(), self.original)
        installation.apply(plan)
        self.assertEqual(codex_title.load_toml(self.config.read_text()), expected)
        self.assertIn("# Account settings remain unchanged.", self.config.read_text())
        record_path = self.profile / codex_display.BACKUP_NAME
        record = json.loads(record_path.read_text())
        self.assertEqual(set(record["fields"]), set(EXPECTED))
        self.assertNotIn("synthetic-model", record_path.read_text())
        self.assertEqual(record_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.plan().changes, [])
        installation.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(codex_title.load_toml(self.config.read_text()), before)
        self.assertFalse(record_path.exists())
        self.assertEqual(self.plan(uninstall=True).changes, [])

    def test_missing_fields_are_removed_on_uninstall(self):
        original = 'model = "synthetic"\n'
        self.config.write_text(original)
        installation.apply(self.plan())
        self.assertEqual(codex_title.load_toml(self.config.read_text())["tui"], EXPECTED)
        installation.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(codex_title.load_toml(self.config.read_text()), {"model": "synthetic"})

    def test_already_matching_config_keeps_formatting_and_is_adopted(self):
        text = 'model = "synthetic"\n[tui]\nstatus_line = [\n' + ",\n".join(
            '  "' + item + '"' for item in EXPECTED["status_line"]
        ) + '\n]\nstatus_line_use_colors=true # preserve inline comment\ndisable_paste_burst=true\n'
        self.config.write_text(text)
        plan = self.plan()
        self.assertFalse(any(change.path == self.config for change in plan.changes))
        installation.apply(plan)
        self.assertEqual(self.config.read_text(), text)
        self.assertTrue((self.profile / codex_display.BACKUP_NAME).is_file())
        self.assertEqual(self.plan().changes, [])
        installation.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(self.config.read_text(), text)

    def test_user_changes_are_preserved_and_later_retry_can_restore_original(self):
        installation.apply(self.plan())
        text = codex_title.patch_config(self.config.read_text(), "tui", {"status_line": ["custom-item"]})
        self.config.write_text(text.replace('model = "synthetic-model"', 'model = "later-model"'))
        plan = self.plan(uninstall=True)
        self.assertTrue(any("[tui].status_line" in note for note in plan.notes))
        installation.apply(plan, operation="uninstall")
        result = codex_title.load_toml(self.config.read_text())
        self.assertEqual(result["model"], "later-model")
        self.assertEqual(result["tui"]["status_line"], ["custom-item"])
        self.assertFalse(result["tui"]["status_line_use_colors"])
        self.assertFalse(result["tui"]["disable_paste_burst"])
        record_path = self.profile / codex_display.BACKUP_NAME
        self.assertEqual(set(json.loads(record_path.read_text())["fields"]), {"status_line"})
        self.assertEqual(self.plan(uninstall=True).changes, [])
        self.config.write_text(codex_title.patch_config(self.config.read_text(), "tui", {"status_line": EXPECTED["status_line"]}))
        installation.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(codex_title.load_toml(self.config.read_text())["tui"]["status_line"], ["model"])
        self.assertFalse(record_path.exists())

    def test_checkpoint_restore_and_late_failure_roll_back(self):
        backup = installation.apply(self.plan())
        installation.restore_backup(backup, state=self.state)
        self.assertEqual(self.config.read_text(), self.original)
        self.assertFalse((self.profile / codex_display.BACKUP_NAME).exists())
        plan = self.plan()
        sentinel = self.home / "late-step"
        plan.write_text(sentinel, "synthetic")
        failed = False

        def write(path, value):
            nonlocal failed
            if path == sentinel and not failed:
                failed = True
                raise OSError("synthetic failure")
            installation.restore(path, value)

        with self.assertRaisesRegex(OSError, "synthetic failure"):
            installation.apply(plan, writer=write)
        self.assertEqual(self.config.read_text(), self.original)
        self.assertFalse((self.profile / codex_display.BACKUP_NAME).exists())
        self.assertFalse(sentinel.exists())

    def test_uninstall_does_not_confuse_integer_user_edit_with_installed_boolean(self):
        installation.apply(self.plan())
        self.config.write_text(codex_title.patch_config(self.config.read_text(), "tui", {"status_line_use_colors": 1}))
        installation.apply(self.plan(uninstall=True), operation="uninstall")
        value = codex_title.load_toml(self.config.read_text())["tui"]["status_line_use_colors"]
        self.assertIs(type(value), int)
        self.assertEqual(value, 1)

    def test_explicit_profiles_preserve_others_and_profile_symlinks(self):
        other = self.home / "custom profile"
        other.mkdir()
        actual = self.home / "external-config.toml"
        actual.write_text(self.original)
        (other / "config.toml").symlink_to(actual)
        installation.apply(self.plan(profiles=[other]))
        self.assertEqual(self.config.read_text(), self.original)
        self.assertTrue((other / "config.toml").is_symlink())
        self.assertEqual(codex_title.load_toml(actual.read_text())["tui"]["status_line"], EXPECTED["status_line"])
        installation.apply(self.plan(profiles=[other], uninstall=True), operation="uninstall")
        self.assertEqual(codex_title.load_toml(actual.read_text()), codex_title.load_toml(self.original))


if __name__ == "__main__":
    unittest.main()
