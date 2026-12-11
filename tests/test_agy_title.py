"""agy titles must drive real sidebar badges and preserve unrelated settings."""

import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from iterm2_tmux_tree import agy_title, installation, manage
from iterm2_tmux_tree.parser import LIST_PANES_FIELDS, SEP, build_tree_snapshot


class TestAgyTitle(unittest.TestCase):
    def test_live_states_roll_up_to_window_and_session_badges(self):
        for state, approval, expected, count in (
            ("working", False, "working", 1),
            ("tool_use", False, "working", 1),
            ("thinking", False, "working", 1),
            ("tool_use", True, "attention", 0),
            ("idle", False, "idle", 0),
            ("reviewing", False, "idle", 0),
            ("authenticating", False, "idle", 0),
            ("initializing", False, "idle", 0),
            ("error", False, "idle", 0),
            ("unknown", False, "idle", 0),
            (None, False, "idle", 0),
        ):
            with self.subTest(state=state, approval=approval):
                title = agy_title.format_title({
                    "agent_state": state, "tool_confirmation_pending": approval,
                    "conversation_title": "Synthetic task",
                })
                values = {
                    "session_id": "$1", "session_name": "agy", "window_id": "@7",
                    "pane_id": "%9", "pane_current_command": "agy", "pane_title": title,
                }
                line = SEP.join(values.get(field[2:-1], "") for field in LIST_PANES_FIELDS)
                # A detached session must still contribute working badges.
                snapshot = build_tree_snapshot([line], source="tmux-cc", connection_id="test")
                session = snapshot.sessions[0]
                window = session.windows[0]
                self.assertFalse(session.iterm_attached)
                self.assertEqual(window.panes[0].status, expected)
                self.assertEqual(window.status, expected)
                self.assertEqual(session.status, expected)
                self.assertEqual(window.working_count, count)
                self.assertEqual(session.working_count, count)
                self.assertEqual(snapshot.working_sessions, count)

    def test_names_cannot_forge_a_leading_spinner(self):
        self.assertEqual(agy_title.format_title({
            "agent_state": "idle", "conversation_title": "⠋  Synthetic\n task\x07",
        }), "agy · ⠋ Synthetic task")
        self.assertEqual(len(agy_title.format_title({"conversation_title": "x" * 1000})),
                         len("agy · ") + 120)

    def test_cwd_fallback_and_missing_or_invalid_fields(self):
        self.assertEqual(agy_title.format_title({
            "agent_state": "working", "cwd": "/tmp/example project/",
        }), "⠋ agy · example project")
        for data in (None, [], {}, {"conversation_title": 1, "cwd": []}):
            with self.subTest(data=data):
                self.assertEqual(agy_title.format_title(data), "agy")

    def test_invalid_json_clears_a_previous_busy_title(self):
        for raw in ("", "{invalid", "null", "[]"):
            with self.subTest(raw=raw):
                output = io.StringIO()
                with patch("sys.argv", ["agy_title.py"]), patch("sys.stdin", io.StringIO(raw)), \
                        contextlib.redirect_stdout(output):
                    agy_title.main()
                self.assertEqual(output.getvalue(), "agy\n")

    def test_management_flags_without_action_exit_with_error_without_reading_stdin(self):
        class ForbiddenStdin:
            def read(self, *args, **kwargs):
                raise AssertionError("stdin must not be read when management flags lack an action")

        for argv in (
            ["agy_title.py", "--dry-run"],
            ["agy_title.py", "--home", "/tmp/synthetic-home"],
            ["agy_title.py", "--profile", "/tmp/synthetic-profile"],
        ):
            with self.subTest(argv=argv):
                stderr = io.StringIO()
                with patch("sys.argv", argv), patch("sys.stdin", ForbiddenStdin()), \
                        contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
                    agy_title.main()
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("require --install, --uninstall, or --check", stderr.getvalue())


class TestAgyTitleInstallation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tmux-tree title test ")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.path = self.home / ".gemini/antigravity-cli2/settings.json"
        self.path.parent.mkdir(parents=True)
        self.original = {
            "model": "synthetic", "toolPermission": "strict",
            "permissions": {"deny": ["command(example-delete)"]},
            "notifications": True,
            "statusLine": {"command": "python3 /example/agent-dev/statusline.py", "padding": 1},
            "title": {"command": "python3 /example/agent-dev/title.py", "enabled": False},
        }
        self.path.write_text(json.dumps(self.original))
        os.chmod(self.path, 0o600)

    def _configure(self, *, uninstall: bool = False, profiles=None):
        explicit = {"agy": list(profiles), "codex": []} if profiles is not None else None
        plan = manage.build_plan(
            self.home, components=("agy",), profiles=explicit, uninstall=uninstall
        )
        changed = {change.path for change in plan.changes}
        installation.apply(plan, operation="uninstall" if uninstall else "install")
        candidates = (
            [profile / "settings.json" for profile in profiles]
            if profiles is not None
            else sorted((self.home / ".gemini").glob("antigravity-cli*/settings.json"))
        )
        return [path for path in candidates if path.resolve() in changed]

    def test_migrates_only_title_and_restores_it_without_losing_later_settings(self):
        self.assertEqual(self._configure(), [self.path])
        installed = json.loads(self.path.read_text())
        self.assertEqual({k: v for k, v in installed.items() if k != "title"},
                         {k: v for k, v in self.original.items() if k != "title"})
        self.assertTrue(installed["title"]["enabled"])
        command = shlex.split(installed["title"]["command"])
        self.assertEqual(command[0], "python3")
        self.assertEqual(Path(command[1]), Path(agy_title.__file__).resolve())
        result = subprocess.run(command, input='{"agent_state":"working"}', text=True,
                                capture_output=True, check=True, timeout=5)
        self.assertEqual(result.stdout, "⠋ agy\n")
        backup = self.path.parent / agy_title.BACKUP_NAME
        saved = backup.read_bytes()
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self._configure(), [])
        self.assertEqual(backup.read_bytes(), saved)
        installed["model"] = "later-user-choice"
        self.path.write_text(json.dumps(installed))
        self.assertEqual(self._configure(uninstall=True), [self.path])
        self.assertEqual(json.loads(self.path.read_text()), dict(self.original, model="later-user-choice"))
        self.assertFalse(backup.exists())
        self.assertEqual(self._configure(uninstall=True), [])

    def test_uninstall_keeps_later_title_edits(self):
        self._configure()
        current = json.loads(self.path.read_text())
        current["title"]["command"] = "my-new-title-command"
        self.path.write_text(json.dumps(current))
        self.assertEqual(self._configure(uninstall=True), [])
        self.assertEqual(json.loads(self.path.read_text()), current)

    def test_absent_title_and_multiple_profiles(self):
        self.original.pop("title")
        self.path.write_text(json.dumps(self.original))
        other = self.home / ".gemini/antigravity-cli/settings.json"
        other.parent.mkdir()
        other.write_text("{}")
        self.assertEqual(set(self._configure()), {self.path, other})
        self._configure(uninstall=True)
        self.assertEqual(json.loads(self.path.read_text()), self.original)
        self.assertEqual(json.loads(other.read_text()), {})

    def test_profile_symlinks_are_preserved(self):
        target = self.home / "linked settings.json"
        self.path.rename(target)
        self.path.symlink_to(target)
        self._configure()
        self.assertTrue(self.path.is_symlink())
        self._configure(uninstall=True)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(json.loads(target.read_text()), self.original)

    def test_title_command_does_not_bake_ephemeral_sys_executable(self):
        with patch.object(agy_title.sys, "executable", "/tmp/ephemeral-conda/bin/python3"):
            self._configure()
        installed = json.loads(self.path.read_text())
        command = shlex.split(installed["title"]["command"])
        self.assertEqual(command[0], "python3")
        self.assertNotIn("ephemeral-conda", installed["title"]["command"])


if __name__ == "__main__":
    unittest.main()
