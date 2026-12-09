"""agy footer migration must not write through legacy directory symlinks."""

import copy
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from iterm2_tmux_tree import agy_footer
from iterm2_tmux_tree.installation import Plan, apply


class TestAgyFooterInstallation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agy-footer-test-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.legacy = self.home / "agent-dev/agy"
        self.legacy.mkdir(parents=True)
        (self.legacy / "token_statusline.py").write_text("# synthetic old footer\n")
        (self.legacy / "terminal_title.py").write_text("# synthetic old title\n")
        self.compat = self.home / ".config/agy"
        self.compat.parent.mkdir()
        self.compat.symlink_to(self.legacy, target_is_directory=True)
        self.directory = self.home / ".gemini/antigravity-cli2"
        self.directory.mkdir(parents=True)
        self.settings = self.directory / "settings.json"
        self.original = {
            "model": "Synthetic model", "toolPermission": "strict", "notifications": False,
            "permissions": {"deny": ["command(synthetic-delete)"]},
            "title": {"command": "existing-title"},
            "statusLine": {"command": "old-footer", "type": "command", "enabled": False,
                           "padding": 2, "stack_with_default": True},
        }
        self.settings.write_text(json.dumps(self.original))

    def plan(self, *, uninstall=False, profiles=None):
        plan = Plan(self.home)
        agy_footer.plan_configuration(plan, self.home, uninstall=uninstall, profiles=profiles)
        return plan

    def test_planning_is_read_only_and_migration_keeps_legacy_files_and_other_fields(self):
        before = self.settings.read_bytes()
        old_footer = (self.legacy / "token_statusline.py").read_bytes()
        old_title = (self.legacy / "terminal_title.py").read_bytes()
        plan = self.plan(profiles=[self.directory])
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(self.compat.resolve(), self.legacy)
        self.assertFalse(plan.state.exists())
        apply(plan)
        self.assertEqual(self.compat.resolve(), agy_footer.COMPAT_DIRECTORY)
        self.assertEqual((self.legacy / "token_statusline.py").read_bytes(), old_footer)
        self.assertEqual((self.legacy / "terminal_title.py").read_bytes(), old_title)
        current = json.loads(self.settings.read_text())
        self.assertEqual({k: v for k, v in current.items() if k != "statusLine"},
                         {k: v for k, v in self.original.items() if k != "statusLine"})
        self.assertEqual(current["statusLine"]["padding"], 2)
        self.assertTrue(current["statusLine"]["stack_with_default"])
        self.assertTrue(current["statusLine"]["enabled"])
        command = shlex.split(current["statusLine"]["command"])
        self.assertEqual(command[1], str(self.compat / "token_statusline.py"))
        self.assertEqual(command[-2:], ["--settings", str(self.settings)])
        state_path = plan.state / agy_footer.STATE_NAME
        saved = state_path.read_bytes()
        self.assertEqual(self.plan().changes, [])
        self.assertEqual(state_path.read_bytes(), saved)
        apply(self.plan(uninstall=True))
        self.assertEqual(json.loads(self.settings.read_text()), self.original)
        self.assertEqual(self.compat.resolve(), self.legacy)
        self.assertEqual(self.plan(uninstall=True).changes, [])

    def test_cached_py_p_and_title_entrypoints_run_with_synthetic_input(self):
        apply(self.plan())
        data = {"session_id": "synthetic-new-session", "model": {"display_name": "Synthetic model"},
                "cycle_mode": "plan", "sandbox": {"enabled": False}}
        before = self.settings.read_bytes()
        for name in ("token_statusline.py", "token_statusline.p"):
            result = subprocess.run([sys.executable, str(self.compat / name), "--settings", str(self.settings)],
                                    input=json.dumps(data), text=True, capture_output=True, check=True, timeout=5)
            self.assertIn("Synthetic model", result.stdout)
            self.assertIn("Ask for every tool (config)", result.stdout)
            self.assertIn("Out:0", result.stdout)
        title = subprocess.run([sys.executable, str(self.compat / "terminal_title.py")],
                               input='{"agent_state":"working","conversation_title":"Synthetic task"}',
                               text=True, capture_output=True, check=True, timeout=5)
        self.assertEqual(title.stdout, "⠋ agy · Synthetic task\n")
        self.assertEqual(self.settings.read_bytes(), before)

    def test_interpreter_change_does_not_cause_configuration_drift(self):
        apply(self.plan())
        self.assertEqual(shlex.split(json.loads(self.settings.read_text())["statusLine"]["command"])[0], "python3")
        with patch.object(sys, "executable", "/synthetic/another-venv/bin/python3"):
            self.assertEqual(self.plan().changes, [])

    def test_empty_or_missing_profiles_do_not_take_over_an_unrelated_directory(self):
        apply(self.plan())
        state = Plan(self.home).state / agy_footer.STATE_NAME
        original_state = state.read_bytes()
        self.compat.unlink()
        self.compat.mkdir()
        custom = self.compat / "unrelated.txt"
        custom.write_text("preserve")
        for profiles in ([], [self.home / "not-installed"]):
            with self.subTest(profiles=profiles):
                plan = self.plan(profiles=profiles)
                self.assertEqual(plan.changes, [])
                self.assertEqual(state.read_bytes(), original_state)
                self.assertEqual(custom.read_text(), "preserve")
        self.settings.unlink()
        self.assertEqual(self.plan().changes, [])

    def test_uninstall_preserves_later_field_edits(self):
        apply(self.plan())
        current = json.loads(self.settings.read_text())
        current["statusLine"]["command"] = "user-footer-after-install"
        current["statusLine"]["padding"] = 4
        current["statusLine"]["enabled"] = False
        current["model"] = "Later model choice"
        self.settings.write_text(json.dumps(current))
        apply(self.plan(uninstall=True))
        restored = json.loads(self.settings.read_text())
        self.assertEqual(restored["statusLine"]["command"], "user-footer-after-install")
        self.assertEqual(restored["statusLine"]["padding"], 4)
        self.assertFalse(restored["statusLine"]["enabled"])
        self.assertEqual(restored["model"], "Later model choice")

    def test_absent_footer_is_removed_without_losing_later_layout_options(self):
        original = copy.deepcopy(self.original)
        original.pop("statusLine")
        self.settings.write_text(json.dumps(original))
        apply(self.plan())
        current = json.loads(self.settings.read_text())
        current["statusLine"]["padding"] = 3
        self.settings.write_text(json.dumps(current))
        apply(self.plan(uninstall=True))
        self.assertEqual(json.loads(self.settings.read_text())["statusLine"], {"padding": 3})

    def test_custom_real_directory_and_unknown_symlink_are_rejected_without_writes(self):
        self.compat.unlink()
        self.compat.mkdir()
        keep = self.compat / "custom.txt"
        keep.write_text("keep me")
        before = self.settings.read_bytes()
        with self.assertRaisesRegex(ValueError, "custom agy directory"):
            self.plan()
        self.assertEqual(keep.read_text(), "keep me")
        self.assertEqual(self.settings.read_bytes(), before)
        keep.unlink()
        self.compat.rmdir()
        custom = self.home / "custom-agy"
        custom.mkdir()
        self.compat.symlink_to(custom, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "custom agy directory"):
            self.plan()
        self.assertEqual(self.compat.resolve(), custom)

    def test_uninstall_keeps_a_directory_replaced_after_install(self):
        apply(self.plan())
        self.compat.unlink()
        self.compat.mkdir()
        keep = self.compat / "user.txt"
        keep.write_text("later content")
        plan = self.plan(uninstall=True)
        apply(plan)
        self.assertEqual(keep.read_text(), "later content")
        self.assertTrue(any("Preserved later custom" in note for note in plan.notes))

    def test_partial_uninstall_keeps_the_shared_link_until_the_last_profile(self):
        other = self.home / ".gemini/antigravity-cli3"
        other.mkdir()
        other_settings = other / "settings.json"
        other_settings.write_text("{}")
        apply(self.plan(profiles=[self.directory, other]))
        apply(self.plan(uninstall=True, profiles=[self.directory]))
        self.assertEqual(self.compat.resolve(), agy_footer.COMPAT_DIRECTORY)
        self.assertEqual(json.loads(self.settings.read_text()), self.original)
        self.assertIn("statusLine", json.loads(other_settings.read_text()))
        apply(self.plan(uninstall=True, profiles=[other]))
        self.assertEqual(self.compat.resolve(), self.legacy)
        self.assertEqual(json.loads(other_settings.read_text()), {})

    def test_profile_symlink_is_preserved_and_shared_settings_are_rejected(self):
        actual = self.home / "shared-settings.json"
        self.settings.rename(actual)
        self.settings.symlink_to(actual)
        apply(self.plan(profiles=[self.directory]))
        self.assertTrue(self.settings.is_symlink())
        apply(self.plan(uninstall=True))
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(actual.read_text()), self.original)
        other = self.home / ".gemini/antigravity-cli3"
        other.mkdir()
        (other / "settings.json").symlink_to(actual)
        with self.assertRaisesRegex(ValueError, "share one settings file"):
            self.plan(profiles=[self.directory, other])
        self.assertEqual(json.loads(actual.read_text()), self.original)


if __name__ == "__main__":
    unittest.main()
