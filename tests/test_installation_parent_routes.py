"""Configuration transactions must never follow a parent redirected mid-operation."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from iterm2_tmux_tree import installation as engine


class TestInstallationParentRoutes(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tree-parent-route-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.directory = self.home / "profile"
        self.directory.mkdir(parents=True)
        self.first = self.directory / "config"
        self.first.write_text("original first")
        self.second = self.home / "second"
        self.second.write_text("original second")
        self.state = self.root / "state"
        self.external = self.root / "external"
        self.external.mkdir()
        self.moved = self.root / "moved-profile"

    def plan(self):
        plan = engine.Plan(self.home, state=self.state)
        plan.write_text(self.first, "installed first")
        plan.write_text(self.second, "installed second")
        return plan

    def redirect(self, content):
        self.directory.rename(self.moved)
        (self.external / self.first.name).write_text(content)
        self.directory.symlink_to(self.external, target_is_directory=True)

    def test_rollback_does_not_overwrite_a_redirected_parent_with_matching_after_bytes(self):
        failed = False

        def write(path, value):
            nonlocal failed
            if path == self.second and not failed:
                failed = True
                self.redirect("installed first")
                raise OSError("later write failed")
            engine.restore(path, value)

        with self.assertRaisesRegex(RuntimeError, "Rollback needs attention") as ctx:
            engine.apply(self.plan(), writer=write)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertIn("later write failed", str(ctx.exception.__cause__))
        self.assertEqual((self.external / self.first.name).read_text(), "installed first")
        self.assertEqual((self.moved / self.first.name).read_text(), "installed first")
        receipt_data = json.loads(next((self.state / "backups").glob("*/manifest.json")).read_text())
        self.assertEqual(receipt_data["status"], "rollback_failed")
        self.assertEqual(receipt_data["failure"], "OSError: later write failed")

    def test_each_write_rechecks_parent_after_global_preflight(self):
        plan = engine.Plan(self.home, state=self.state)
        plan.write_text(self.second, "installed second")
        plan.write_text(self.first, "installed first")

        def write(path, value):
            engine.restore(path, value)
            if path == self.second and value == plan.pending[path]:
                self.redirect("original first")

        with self.assertRaisesRegex(ValueError, "Parent directory changed"):
            engine.apply(plan, writer=write)
        self.assertEqual((self.external / self.first.name).read_text(), "original first")
        self.assertEqual(self.second.read_text(), "original second")

    def test_new_checkpoint_refuses_a_new_parent_even_when_file_fingerprint_matches(self):
        backup = engine.apply(self.plan())
        self.redirect("installed first")
        with self.assertRaisesRegex(ValueError, "Parent directory changed"):
            engine.restore_backup(backup, state=self.state)
        self.assertEqual((self.external / self.first.name).read_text(), "installed first")
        self.assertEqual(self.second.read_text(), "installed second")

    def test_restore_rollback_also_rejects_parent_redirection(self):
        backup = engine.apply(self.plan())
        original_restore = engine.restore

        def write(path, value):
            if path == self.second and value == engine.file_value(b"original second", self.second.stat().st_mode & 0o777):
                self.redirect("original first")
                raise OSError("restore write failed")
            original_restore(path, value)

        with patch.object(engine, "restore", side_effect=write), \
                self.assertRaisesRegex(RuntimeError, "Rollback needs attention") as ctx:
            engine.restore_backup(backup, state=self.state)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertIn("restore write failed", str(ctx.exception.__cause__))
        self.assertEqual((self.external / self.first.name).read_text(), "original first")
        self.assertEqual((self.moved / self.first.name).read_text(), "original first")
        self.assertEqual(json.loads((backup / "manifest.json").read_text())["status"], "applied")

    def test_existing_external_parent_symlink_and_new_directories_are_supported(self):
        alias = self.home / "external-profile"
        alias.symlink_to(self.external, target_is_directory=True)
        existing = self.external / "existing"
        existing.write_text("old")
        target = alias / "existing"
        new = self.home / "new/nested/config"
        plan = engine.Plan(self.home, state=self.state)
        plan.write_text(target, "new")
        plan.write_text(new, "new directory")
        backup = engine.apply(plan)
        self.assertEqual(existing.read_text(), "new")
        self.assertEqual(new.read_text(), "new directory")
        engine.restore_backup(backup, state=self.state)
        self.assertEqual(existing.read_text(), "old")
        self.assertFalse(new.exists())
        self.assertTrue(alias.is_symlink())

    def test_legacy_checkpoint_without_parent_metadata_still_freezes_restore_routes(self):
        backup = engine.apply(self.plan())
        manifest = backup / "manifest.json"
        value = json.loads(manifest.read_text())
        for entry in value["entries"]:
            entry.pop("parent_route")
        manifest.write_text(json.dumps(value))
        engine.restore_backup(backup, state=self.state)
        self.assertEqual(self.first.read_text(), "original first")
        self.assertEqual(self.second.read_text(), "original second")


if __name__ == "__main__":
    unittest.main()
