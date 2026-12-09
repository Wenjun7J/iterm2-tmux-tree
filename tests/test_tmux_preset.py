"""The native tmux preset must sever old repo links without losing user settings."""

from pathlib import Path
import base64
import json
import tempfile
import unittest

from iterm2_tmux_tree import installation as engine, notification_setup, tmux_preset


class TestTmuxPreset(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tree-tmux-preset-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.state = self.home / "state"
        self.config = self.home / ".tmux.conf"

    def plan(self, uninstall=False):
        plan = engine.Plan(self.home, state=self.state)
        tmux_preset.plan_configuration(plan, self.home, uninstall=uninstall)
        tmux_preset.finalize_plan(plan, self.home, uninstall=uninstall)
        return plan

    def legacy(self, extra=""):
        path = self.home / "agent-dev/tmux/tmux.conf"
        path.parent.mkdir(parents=True)
        path.write_text(tmux_preset.BASE.read_text() + '\nsource-file ~/.config/tmux/agent-notify.conf\n' + extra)
        self.config.symlink_to(path)
        return path

    def combined(self, uninstall=False):
        plan = engine.Plan(self.home, state=self.state)
        tmux_preset.plan_configuration(plan, self.home, uninstall=uninstall)
        notification_setup.plan_configuration(plan, self.home, uninstall=uninstall, profiles={"agy": [], "codex": []})
        tmux_preset.finalize_plan(plan, self.home, uninstall=uninstall)
        return plan

    def test_standard_legacy_link_migrates_and_uninstalls_without_editing_old_repo(self):
        old = self.legacy()
        before = old.read_bytes()
        self.assertTrue(tmux_preset.should_manage(engine.Plan(self.home, state=self.state), self.home))
        engine.apply(self.plan())
        self.assertEqual(self.config.resolve(), tmux_preset.ENTRYPOINT)
        self.assertEqual(old.read_bytes(), before)
        self.assertEqual(self.plan().changes, [])
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(self.config.resolve(), old)
        self.assertFalse((self.home / ".config/tmux/tmux-tree-base.conf").exists())
        self.assertEqual(self.plan(uninstall=True).changes, [])

    def test_custom_legacy_settings_are_copied_intact(self):
        old = self.legacy('set -g history-limit 12345\n')
        before = old.read_bytes()
        engine.apply(self.plan())
        self.assertFalse(self.config.is_symlink())
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(old.read_bytes(), before)
        self.assertEqual(self.plan().changes, [])
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(self.config.resolve(), old)

    def test_optional_preset_preserves_user_overrides_and_later_edits(self):
        self.config.write_text('set -g mouse off\n')
        self.assertFalse(tmux_preset.should_manage(engine.Plan(self.home, state=self.state), self.home))
        engine.apply(self.plan())
        self.assertTrue(self.config.read_text().endswith('set -g mouse off\n'))
        self.config.write_text(self.config.read_text() + 'set -g history-limit 500\n')
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(self.config.read_text(), 'set -g mouse off\nset -g history-limit 500\n')

    def test_uninstall_does_not_replace_a_later_user_config(self):
        self.legacy()
        engine.apply(self.plan())
        self.config.unlink()
        self.config.write_text('set -g mouse off\n')
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(self.config.read_text(), 'set -g mouse off\n')

    def test_custom_symlink_is_not_overwritten(self):
        custom = self.home / "custom.conf"
        custom.write_text('set -g mouse off\n')
        self.config.symlink_to(custom)
        with self.assertRaisesRegex(ValueError, "not owned"):
            self.plan()
        self.assertEqual(self.config.resolve(), custom)
        self.assertFalse(self.state.exists())

    def test_custom_legacy_copy_fingerprint_includes_later_notification_fragment(self):
        old = self.legacy()
        old.write_text('set -g mouse off\nset -g history-limit 12345\n')
        before = old.read_bytes()
        engine.apply(self.combined())
        self.assertIn(notification_setup.SOURCE_BLOCK, self.config.read_text())
        ownership = json.loads((self.state / tmux_preset.STATE_NAME).read_text())
        self.assertEqual(ownership["installed"], engine.fingerprint(engine.snapshot(self.config)))
        self.assertEqual(old.read_bytes(), before)
        self.assertEqual(self.combined().changes, [])
        engine.apply(self.combined(uninstall=True), operation="uninstall")
        self.assertEqual(self.config.resolve(), old)
        self.assertEqual(old.read_bytes(), before)

    def test_later_user_edit_is_not_claimed_by_reinstallation(self):
        old = self.legacy()
        old.write_text('set -g mouse off\n')
        before = old.read_bytes()
        engine.apply(self.combined())
        self.config.write_text(self.config.read_text() + 'set -g history-limit 77777\n')
        plan = self.combined()
        engine.apply(plan)
        engine.apply(self.combined(uninstall=True), operation="uninstall")
        self.assertFalse(self.config.is_symlink())
        self.assertIn('set -g history-limit 77777\n', self.config.read_text())
        self.assertNotIn(notification_setup.SOURCE_BLOCK, self.config.read_text())
        self.assertEqual(old.read_bytes(), before)

    def test_custom_preset_resource_is_never_overwritten_or_copied_into_metadata(self):
        resource = self.home / '.config/tmux/tmux-tree-base.conf'
        resource.parent.mkdir(parents=True)
        secret = b'run-shell "synthetic-private-command"\n'
        resource.write_bytes(secret)
        self.config.write_text('set -g mouse off\n')
        with self.assertRaisesRegex(ValueError, "preset resource is not owned"):
            self.plan()
        self.assertEqual(resource.read_bytes(), secret)
        self.assertFalse((self.state / tmux_preset.STATE_NAME).exists())
        resource.unlink()
        engine.apply(self.plan())
        resource.unlink()
        resource.write_bytes(secret)
        engine.apply(self.plan())
        self.assertEqual(resource.read_bytes(), secret)
        metadata = (self.state / tmux_preset.STATE_NAME).read_bytes()
        self.assertNotIn(secret, metadata)
        self.assertNotIn(base64.b64encode(secret), metadata)
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertEqual(resource.read_bytes(), secret)

    def test_partial_preset_uninstall_keeps_active_notifications_locally(self):
        old = self.legacy()
        old.write_text('set -g mouse off\n')
        before = old.read_bytes()
        engine.apply(self.combined())
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertFalse(self.config.is_symlink())
        self.assertIn(notification_setup.SOURCE_BLOCK, self.config.read_text())
        self.assertEqual(old.read_bytes(), before)
        plan = engine.Plan(self.home, state=self.state)
        notification_setup.plan_configuration(plan, self.home, uninstall=True)
        engine.apply(plan, operation="uninstall")
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(old.read_bytes(), before)

    def test_adopted_entrypoint_keeps_notification_source_until_notifications_uninstall(self):
        self.config.symlink_to(tmux_preset.ENTRYPOINT)
        engine.apply(self.combined())
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        self.assertFalse(self.config.is_symlink())
        self.assertEqual(self.config.read_text(), notification_setup.SOURCE_BLOCK)
        plan = engine.Plan(self.home, state=self.state)
        notification_setup.plan_configuration(plan, self.home, uninstall=True)
        engine.apply(plan, operation="uninstall")
        self.assertFalse(self.config.exists())

    def test_wrong_planner_order_cannot_write_through_the_legacy_link(self):
        old = self.legacy()
        old.write_text('set -g mouse off\n')
        before = old.read_bytes()
        plan = engine.Plan(self.home, state=self.state)
        notification_setup.plan_configuration(plan, self.home, profiles={"agy": [], "codex": []})
        tmux_preset.plan_configuration(plan, self.home)
        with self.assertRaisesRegex(ValueError, "source repository"):
            tmux_preset.finalize_plan(plan, self.home)
        self.assertEqual(old.read_bytes(), before)
        self.assertEqual(self.config.resolve(), old)

    def test_finalize_without_a_selected_preset_is_a_noop(self):
        plan = engine.Plan(self.home, state=self.state)
        tmux_preset.finalize_plan(plan, self.home)
        tmux_preset.finalize_plan(plan, self.home, uninstall=True)
        self.assertEqual(plan.changes, [])


if __name__ == "__main__":
    unittest.main()
