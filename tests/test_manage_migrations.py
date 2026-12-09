"""Integration coverage for migrated display/footer, tmux preset and legacy recovery."""

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from iterm2_tmux_tree import agy_footer, agy_title, codex_display, codex_title
from iterm2_tmux_tree import installation as engine
from iterm2_tmux_tree import legacy_backup, manage, tmux_preset


class TestManageMigrations(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tree-manage-migrations-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.state = self.root / "state"
        self.codex = self.make_codex(self.home / ".codex")
        self.agy = self.make_agy(self.home / ".gemini/antigravity-cli")
        self.tmux = self.home / ".tmux.conf"
        self.tmux.write_text("set -g mouse off\n")
        self.catalog = self.root / "profiles.json"
        self.catalog.write_text(json.dumps({"codex": [".codex"], "agy": [".gemini/antigravity-cli"]}))

    def make_codex(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "config.toml"
        path.write_text('''model = "synthetic"
approval_policy = "on-request"
notify = ["third-party"]
[tui]
terminal_title = ["project"]
status_line = ["model"]
status_line_use_colors = false
disable_paste_burst = false
notifications = false
''')
        return path

    def make_agy(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "settings.json"
        path.write_text(json.dumps({"title": {"command": "old-title"}, "toolPermission": "strict",
                                    "notifications": False, "statusLine": {"command": "old-footer", "padding": 2}}))
        return path

    def plan(self, **kwargs):
        return manage.build_plan(self.home, state=self.state, catalog=self.catalog, **kwargs)

    def manifest(self):
        return json.loads((self.state / "installation.json").read_text())

    def test_defaults_include_footer_and_display_but_not_custom_tmux_preset(self):
        plan = self.plan()
        self.assertIn("agy-footer", plan.components)
        self.assertIn("codex-display", plan.components)
        self.assertNotIn("tmux", plan.components)
        engine.apply(plan)
        codex = codex_title.load_toml(self.codex.read_text())
        self.assertEqual(codex["notify"], ["third-party"])
        self.assertEqual(codex["approval_policy"], "on-request")
        self.assertEqual(codex["tui"]["terminal_title"], codex_title.TITLE_ITEMS)
        self.assertTrue(codex["tui"]["disable_paste_burst"])
        self.assertTrue(codex["tui"]["status_line_use_colors"])
        self.assertIn("weekly-limit", codex["tui"]["status_line"])
        self.assertFalse(codex["tui"]["notifications"])
        agy = json.loads(self.agy.read_text())
        self.assertEqual(agy["toolPermission"], "strict")
        self.assertFalse(agy["notifications"])
        self.assertEqual(agy["statusLine"]["padding"], 2)
        self.assertIn("--settings", agy["statusLine"]["command"])
        self.assertIn("set -g mouse off", self.tmux.read_text())
        self.assertNotIn(tmux_preset.SOURCE_BLOCK, self.tmux.read_text())
        self.assertEqual(self.plan().changes, [])

    def test_existing_title_components_remain_title_only(self):
        before_codex = codex_title.load_toml(self.codex.read_text())
        before_agy = json.loads(self.agy.read_text())
        engine.apply(self.plan(components=("agy", "codex")))
        after = codex_title.load_toml(self.codex.read_text())
        for key in codex_display.OWNED_KEYS:
            self.assertEqual(after["tui"][key], before_codex["tui"][key])
        self.assertEqual(after["notify"], before_codex["notify"])
        self.assertEqual(json.loads(self.agy.read_text())["statusLine"], before_agy["statusLine"])
        self.assertFalse((self.home / ".config/agy").exists())

    def test_native_agy_title_and_legacy_installer_entrypoints_still_import(self):
        result = subprocess.run([sys.executable, str(manage.ROOT / "iterm2_tmux_tree/agy_title.py")],
                                input='{"agent_state":"working","conversation_title":"Synthetic"}',
                                text=True, capture_output=True, check=True)
        self.assertEqual(result.stdout.strip(), "⠋ agy · Synthetic")
        for script in ("codex_title.py", "notification_setup.py"):
            result = subprocess.run([sys.executable, str(manage.ROOT / "iterm2_tmux_tree" / script), "--help"],
                                    text=True, capture_output=True, check=True)
            self.assertIn("--install", result.stdout)

    def test_partial_title_uninstall_keeps_other_component_custom_profile_history(self):
        external = self.make_codex(self.home / "custom/codex-account")
        profiles = {"agy": [], "codex": [self.codex.parent, external.parent]}
        engine.apply(self.plan(components=("codex", "codex-display"), profiles=profiles))
        engine.apply(self.plan(components=("codex",), profiles={"agy": [], "codex": [external.parent]},
                               uninstall=True), operation="uninstall")
        state = self.manifest()
        self.assertEqual(state["component_profiles"]["codex"]["codex"], [str(self.codex.parent)])
        self.assertIn(str(external.parent), state["component_profiles"]["codex-display"]["codex"])
        self.assertIn(str(external.parent), state["profiles"]["codex"])
        self.assertEqual(codex_title.load_toml(external.read_text())["tui"]["terminal_title"], ["project"])
        self.assertTrue(codex_title.load_toml(external.read_text())["tui"]["disable_paste_burst"])
        # The custom directory is outside both the catalog and discovery globs.
        engine.apply(self.plan(components=("codex-display",), uninstall=True), operation="uninstall")
        self.assertFalse(codex_title.load_toml(external.read_text())["tui"]["disable_paste_burst"])
        self.assertEqual(self.manifest()["profiles"]["codex"], [str(self.codex.parent)])

    def test_partial_agy_title_uninstall_retains_footer_ownership(self):
        engine.apply(self.plan(components=("agy", "agy-footer")))
        engine.apply(self.plan(components=("agy",), profiles={"agy": [self.agy.parent], "codex": []},
                               uninstall=True), operation="uninstall")
        state = self.manifest()
        self.assertNotIn("agy", state["components"])
        self.assertIn("agy-footer", state["components"])
        self.assertEqual(state["profiles"]["agy"], [str(self.agy.parent)])
        self.assertEqual(json.loads(self.agy.read_text())["title"], {"command": "old-title"})
        self.assertTrue((self.home / ".config/agy").is_symlink())

    def test_old_family_only_manifest_preserves_other_owners(self):
        engine.apply(self.plan(components=("codex", "notifications")))
        path = self.state / "installation.json"
        state = json.loads(path.read_text())
        state.pop("component_profiles")
        path.write_text(json.dumps(state))
        engine.apply(self.plan(components=("codex",), profiles={"codex": [self.codex.parent], "agy": []},
                               uninstall=True), operation="uninstall")
        state = self.manifest()
        self.assertEqual(state["profiles"]["codex"], [str(self.codex.parent)])
        self.assertIn(str(self.codex.parent), state["component_profiles"]["notifications"]["codex"])

    def test_new_component_profile_flag_and_legacy_ownership_discovery(self):
        external = self.make_codex(self.home / ".codex-work")
        standalone = engine.Plan(self.home, state=self.state)
        codex_display.plan_configuration(standalone, self.home, profiles=[external.parent])
        engine.apply(standalone)
        legacy_footer = self.make_agy(self.home / "custom/agy-account")
        standalone = engine.Plan(self.home, state=self.state)
        agy_footer.plan_configuration(standalone, self.home, profiles=[legacy_footer.parent])
        engine.apply(standalone)
        default = manage.build_plan(self.home, state=self.state, components=("agy-footer", "codex-display"))
        engine.apply(default)
        state = self.manifest()
        self.assertIn(str(external.parent), state["component_profiles"]["codex-display"]["codex"])
        self.assertIn(str(legacy_footer.parent), state["component_profiles"]["agy-footer"]["agy"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = manage.main(["uninstall", "--component", "codex-display", "--profile", str(external.parent),
                                  "--home", str(self.home), "--state-dir", str(self.state), "--skip-runtime"])
        self.assertEqual(result, 0)
        self.assertFalse((external.parent / codex_display.BACKUP_NAME).exists())
        self.assertIn(str(legacy_footer.parent), self.manifest()["profiles"]["agy"])

    def test_known_legacy_preset_is_adopted_and_ordinary_custom_config_is_opt_in(self):
        self.assertNotIn("tmux", self.plan().components)
        legacy = self.home / "agent-dev/tmux/tmux.conf"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(tmux_preset.BASE.read_text() + "\nsource-file ~/.config/tmux/agent-notify.conf\n")
        original = legacy.read_bytes()
        self.tmux.unlink()
        self.tmux.symlink_to(legacy)
        plan = self.plan()
        self.assertIn("tmux", plan.components)
        engine.apply(plan)
        self.assertEqual(self.tmux.resolve(), tmux_preset.ENTRYPOINT)
        self.assertEqual(legacy.read_bytes(), original)
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(self.tmux.resolve(), legacy)
        self.assertEqual(legacy.read_bytes(), original)

    def test_preset_and_notifications_uninstall_restore_absence(self):
        self.tmux.unlink()
        engine.apply(self.plan(components=("tmux", "notifications")))
        self.assertIn(tmux_preset.SOURCE_BLOCK, self.tmux.read_text())
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertFalse(self.tmux.exists())

    def test_custom_legacy_config_missing_notification_source_is_never_edited(self):
        legacy = self.home / "agent-dev/tmux/tmux.conf"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("set -g mouse off\n# keep legacy source unchanged\n")
        original = legacy.read_bytes()
        self.tmux.unlink()
        self.tmux.symlink_to(legacy)
        engine.apply(self.plan())
        self.assertFalse(self.tmux.is_symlink())
        self.assertIn("source-file ~/.config/tmux/agent-notify.conf", self.tmux.read_text())
        self.assertEqual(legacy.read_bytes(), original)
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertTrue(self.tmux.is_symlink())
        self.assertEqual(self.tmux.resolve(), legacy)
        self.assertEqual(legacy.read_bytes(), original)

    def test_reload_sources_full_custom_configuration_after_notifications(self):
        self.state.mkdir()
        (self.state / tmux_preset.STATE_NAME).write_text('{"status":"installed"}')
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)

        with patch.object(manage.notification_setup, "activate", side_effect=lambda home: calls.append(["notifications"])), \
                patch.object(manage.shutil, "which", return_value="synthetic-tmux"), \
                patch.object(manage.subprocess, "run", side_effect=run):
            manage.reload_runtime(self.home, self.state)
        self.assertEqual(calls[0], ["notifications"])
        self.assertEqual(calls[-1], ["synthetic-tmux", "source-file", str(self.tmux)])
        self.assertFalse(any("select-window" in command for command in calls))

    def make_legacy_backup(self):
        backup = self.root / "legacy-backup"
        backup.mkdir()
        saved = backup / "before-00"
        saved.write_text("before migration\n")
        target = self.home / "legacy-config"
        target.write_text("after migration\n")
        data = {"version": 1, "status": "installed", "entries": [{
            "path": str(target), "saved": "before-00", "before": legacy_backup.fingerprint(saved),
            "after": legacy_backup.fingerprint(target), "status": "installed",
        }]}
        (backup / "manifest.json").write_text(json.dumps(data))
        return backup, target

    def test_restore_routes_legacy_format_and_keeps_original_checkpoint(self):
        backup, target = self.make_legacy_backup()
        original = (backup / "manifest.json").read_bytes()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = manage.main(["restore", str(backup), "--home", str(self.home),
                                  "--state-dir", str(self.state), "--skip-runtime"])
        self.assertEqual(result, 0)
        self.assertEqual(target.read_text(), "before migration\n")
        self.assertIn("Reverse checkpoint:", output.getvalue())
        self.assertEqual((backup / "manifest.json").read_bytes(), original)
        self.assertEqual((backup / "before-00").read_text(), "before migration\n")

    def test_legacy_restore_runtime_failure_uses_inverse_to_roll_back(self):
        backup, target = self.make_legacy_backup()
        original = (backup / "manifest.json").read_bytes()
        activate = Mock(side_effect=RuntimeError("synthetic reload failure"))
        rollback = Mock()
        output = io.StringIO()
        with patch.object(manage, "runtime_callbacks", return_value=(activate, rollback)), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = manage.main(["restore", str(backup), "--home", str(self.home), "--state-dir", str(self.state)])
        self.assertEqual(result, 2)
        self.assertEqual(target.read_text(), "after migration\n")
        self.assertIn("synthetic reload failure", output.getvalue())
        activate.assert_called_once()
        rollback.assert_called_once()
        self.assertEqual((backup / "manifest.json").read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
