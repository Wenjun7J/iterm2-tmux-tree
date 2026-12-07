"""Native Codex state recognition and narrowly scoped TOML installation."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

from iterm2_tmux_tree import codex_title, installation, manage
from iterm2_tmux_tree.parser import LIST_PANES_FIELDS, SEP, build_tree_snapshot, classify_pane_status


class TestCodexStatus(unittest.TestCase):
    def test_native_run_states_with_and_without_animation(self):
        for command in ("codex", "node", "ssh", "python3"):
            for state in ("Starting", "Working", "Thinking", "Waiting", "Ready"):
                for prefix in ("", "⠋ ", "● ⠹ ", "| "):
                    with self.subTest(command=command, state=state, prefix=prefix):
                        title = f"{prefix}codex | {state} | Synthetic task | project"
                        status, _, working, attention = classify_pane_status(command, title, False, False)
                        expected = state != "Ready"
                        self.assertEqual(working, expected)
                        self.assertEqual(status, "working" if expected else "idle")
                        self.assertFalse(attention)

    def test_action_required_both_blink_phases_and_legacy_titles(self):
        for prefix in ("[ ! ]", "[ . ]", "● [ ! ]", "● [ . ]"):
            for tail in ("codex | Synthetic task", "Legacy task name"):
                with self.subTest(prefix=prefix, tail=tail):
                    result = classify_pane_status("python3", f"{prefix} Action Required | {tail}", False, False)
                    self.assertEqual(result, ("attention", "waiting for input", False, True))

    def test_ready_title_does_not_interpret_thread_name_as_status(self):
        result = classify_pane_status("codex", "codex | Ready | Waiting for input bug", False, False)
        self.assertEqual(result, ("idle", "", False, False))
        # A normal title mentioning these words must not look like native metadata.
        result = classify_pane_status("zsh", "Notes: codex | Working | task", False, False)
        self.assertEqual(result, ("idle", "", False, False))

    def test_completion_bell_remains_attention_and_work_can_coexist(self):
        for state, expected_work in (("Ready", False), ("Working", True)):
            result = classify_pane_status("codex", f"codex | {state} | task", True, False)
            self.assertEqual(result[0], "attention")
            self.assertEqual(result[2], expected_work)

    def test_detached_window_and_session_rollups(self):
        for title, status, working, attention in (
            ("codex | Waiting | task", "working", 1, 0),
            ("[ . ] Action Required | codex | task", "attention", 0, 1),
            ("codex | Ready | task", "idle", 0, 0),
        ):
            values = {
                "session_id": "$1", "session_name": "codex", "window_id": "@7",
                "pane_id": "%9", "pane_current_command": "codex", "pane_title": title,
            }
            line = SEP.join(values.get(field[2:-1], "") for field in LIST_PANES_FIELDS)
            snap = build_tree_snapshot([line], source="tmux-cc", connection_id="ssh-test")
            session = snap.sessions[0]
            self.assertFalse(session.iterm_attached)
            self.assertEqual(session.status, status)
            self.assertEqual(session.windows[0].status, status)
            self.assertEqual(snap.working_sessions, working)
            self.assertEqual(snap.attention_sessions, attention)


@unittest.skipIf(sys.version_info < (3, 11), "Codex configuration uses stdlib tomllib")
class TestCodexTitleInstallation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tmux-tree-codex-test-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.path = self.home / ".codex-account2/config.toml"
        self.path.parent.mkdir()
        self.text = '''# Retain the user's notification callback and permissions.
model = "synthetic-model"
notify = ["python3", "original-callback.py"]
approval_policy = "on-request"
[tui]
status_line = ["model", "run-state"]
notifications = ["approval-requested"]
terminal_title = [
  "project", # multiline title config
]
[model_providers.synthetic]
name = "Synthetic provider"
base_url = "http://127.0.0.1:1234"
'''
        self.path.write_text(self.text)

    def _configure(self, *, uninstall: bool = False, profiles=None):
        explicit = {"agy": [], "codex": list(profiles)} if profiles is not None else None
        plan = manage.build_plan(
            self.home, components=("codex",), profiles=explicit, uninstall=uninstall
        )
        changed = {change.path for change in plan.changes}
        installation.apply(plan, operation="uninstall" if uninstall else "install")
        candidates = (
            [profile / "config.toml" for profile in profiles]
            if profiles is not None
            else sorted(self.home.glob(".codex*/config.toml"))
        )
        return [path for path in candidates if path.resolve() in changed]

    def test_install_preserves_callbacks_permissions_comments_and_uninstall(self):
        expected = codex_title.load_toml(self.text)
        expected["tui"]["terminal_title"] = codex_title.TITLE_ITEMS
        self.assertEqual(self._configure(), [self.path])
        self.assertEqual(codex_title.load_toml(self.path.read_text()), expected)
        self.assertIn("# Retain the user's", self.path.read_text())
        backup = self.path.parent / codex_title.BACKUP_NAME
        saved = backup.read_bytes()
        self.assertEqual(json.loads(saved)["previous"], ["project"])
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self._configure(), [])
        self.assertEqual(backup.read_bytes(), saved)
        self.path.write_text(self.path.read_text().replace('model = "synthetic-model"', 'model = "later-choice"'))
        self._configure(uninstall=True)
        original = codex_title.load_toml(self.text)
        original["model"] = "later-choice"
        self.assertEqual(codex_title.load_toml(self.path.read_text()), original)
        self.assertFalse(backup.exists())

    def test_uninstall_preserves_user_title_changes(self):
        self._configure()
        self.path.write_text(codex_title.patch_terminal_title(self.path.read_text(), []))
        before = self.path.read_bytes()
        self.assertEqual(self._configure(uninstall=True), [])
        self.assertEqual(self.path.read_bytes(), before)

    def test_absent_key_multiple_profiles_and_symlinks(self):
        self.path.write_text('[tui]\nnotifications = true\n')
        primary = self.home / ".codex/config.toml"
        primary.parent.mkdir()
        actual = self.home / "linked config.toml"
        actual.write_text('model = "synthetic"\n')
        primary.symlink_to(actual)
        changed = self._configure()
        self.assertEqual(set(changed), {self.path, primary})
        self.assertTrue(primary.is_symlink())
        self._configure(uninstall=True)
        self.assertEqual(codex_title.load_toml(self.path.read_text()), {"tui": {"notifications": True}})
        self.assertEqual(codex_title.load_toml(actual.read_text()), {"model": "synthetic"})
        self.assertEqual(actual.read_text(), 'model = "synthetic"\n')

    def test_uninstall_removes_created_empty_tui_header_and_preserves_commented_tui(self):
        minimal = self.home / ".codex-minimal/config.toml"
        minimal.parent.mkdir()
        minimal.write_text('model = "m"\n')
        commented = self.home / ".codex-commented/config.toml"
        commented.parent.mkdir()
        commented.write_text('[tui]\n# keep user comment\n')

        self._configure(profiles=[minimal.parent, commented.parent])
        self.assertIn("[tui]", minimal.read_text())
        self._configure(uninstall=True, profiles=[minimal.parent, commented.parent])
        self.assertEqual(minimal.read_text(), 'model = "m"\n')
        self.assertEqual(commented.read_text(), '[tui]\n# keep user comment\n')

    def test_explicit_profile_and_multiline_strings_with_fake_headers(self):
        custom = self.home / "custom profile"
        custom.mkdir()
        path = custom / "config.toml"
        path.write_text('''description = """
[tui]
terminal_title = ["not a setting"]
"""
["tui"]
status_line = ["model"]''')
        expected = codex_title.load_toml(path.read_text())
        expected["tui"]["terminal_title"] = codex_title.TITLE_ITEMS
        self.assertEqual(self._configure(profiles=[custom]), [path])
        self.assertEqual(codex_title.load_toml(path.read_text()), expected)
        self.assertEqual(self.path.read_text(), self.text)

    def test_unsupported_inline_layout_is_rejected_without_writes(self):
        text = 'tui = {terminal_title = ["project"]}\n'
        self.path.write_text(text)
        with self.assertRaises(ValueError):
            self._configure()
        self.assertEqual(self.path.read_text(), text)
        self.assertFalse((self.path.parent / codex_title.BACKUP_NAME).exists())


if __name__ == "__main__":
    unittest.main()
