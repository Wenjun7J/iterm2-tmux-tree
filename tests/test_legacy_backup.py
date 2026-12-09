"""Synthetic legacy checkpoints must restore safely without consuming originals."""

import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from iterm2_tmux_tree import legacy_backup as legacy


class TestLegacyBackup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tree-legacy-backup-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.state = self.root / "private-state"
        self.backup = self.root / "legacy-checkpoint"
        self.backup.mkdir()
        self.renamed = self.home / ".config/agy"
        self.renamed.parent.mkdir(parents=True)
        self.modern = self.root / "modern-scripts"
        self.modern.mkdir()
        (self.modern / "unchanged.py").write_text("synthetic modern implementation\n")
        self.renamed.symlink_to(self.modern, target_is_directory=True)
        old_directory = self.backup / "before-00"
        (old_directory / ".git").mkdir(parents=True)
        (old_directory / ".git/HEAD").write_text("ref: refs/heads/synthetic\n")
        (old_directory / "token_statusline.py").write_bytes(b"synthetic old code\x00\xff")
        (old_directory / "token_statusline.py").chmod(0o750)
        (old_directory / "token_statusline.p").symlink_to("token_statusline.py")
        (old_directory / "dangling").symlink_to("missing")
        old_directory.chmod(0o750)
        self.config = self.home / ".codex/config.toml"
        self.config.parent.mkdir()
        self.config.write_text('model = "installed-synthetic-model"\n')
        self.config.chmod(0o600)
        (self.backup / "before-01").write_text('model = "original-synthetic-model"\n')
        (self.backup / "before-01").chmod(0o640)
        self.new_link = self.home / "new-entry"
        self.new_link.symlink_to("does-not-exist")
        self.targets = [self.renamed, self.config, self.new_link]
        self.manifest = {"version": 1, "status": "installed", "entries": [
            {"path": str(path), "saved": f"before-{index:02d}",
             "before": legacy.fingerprint(self.backup / f"before-{index:02d}"),
             "after": legacy.fingerprint(path), "status": "installed"}
            for index, path in enumerate(self.targets)
        ]}
        self.write_manifest()

    def write_manifest(self):
        (self.backup / "manifest.json").write_text(json.dumps(self.manifest, ensure_ascii=False, indent=2))

    def target_state(self):
        return {str(path): legacy.fingerprint(path) for path in self.targets}

    def test_directory_file_link_absence_and_inverse_restore(self):
        source_before = legacy.fingerprint(self.backup)
        installed_before = self.target_state()
        self.assertTrue(legacy.is_legacy_backup(self.backup))
        inverse = legacy.restore_legacy(self.backup, home=self.home, state=self.state)
        self.assertIsNotNone(inverse)
        self.assertEqual(inverse.stat().st_mode & 0o777, 0o700)
        self.assertEqual((inverse / "manifest.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual([legacy.fingerprint(p) for p in self.targets], [e["before"] for e in self.manifest["entries"]])
        self.assertFalse(self.renamed.is_symlink())
        self.assertTrue((self.renamed / ".git/HEAD").exists())
        self.assertEqual((self.renamed / "token_statusline.py").read_bytes(), b"synthetic old code\x00\xff")
        self.assertEqual(self.renamed.stat().st_mode & 0o777, 0o750)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(os.readlink(self.renamed / "dangling"), "missing")
        self.assertFalse(self.new_link.is_symlink())
        self.assertEqual(legacy.fingerprint(self.backup), source_before)
        self.assertEqual((self.modern / "unchanged.py").read_text(), "synthetic modern implementation\n")
        self.assertTrue(legacy.is_legacy_backup(inverse))
        redo = legacy.restore_legacy(inverse, home=self.home, state=self.state)
        self.assertIsNotNone(redo)
        self.assertEqual(self.target_state(), installed_before)
        self.assertEqual(legacy.fingerprint(self.backup), source_before)
        self.assertTrue((inverse / "before-00").is_symlink())

    def test_dry_run_and_repeated_completed_restore_do_not_write(self):
        original = self.target_state()
        backup_before = legacy.fingerprint(self.backup)
        self.assertIsNone(legacy.restore_legacy(self.backup, home=self.home, state=self.state, dry_run=True))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.target_state(), original)
        self.assertEqual(legacy.fingerprint(self.backup), backup_before)
        legacy.restore_legacy(self.backup, home=self.home, state=self.state)
        journals = list((self.state / "legacy-restores").iterdir())
        self.assertIsNone(legacy.restore_legacy(self.backup, home=self.home, state=self.state))
        self.assertEqual(list((self.state / "legacy-restores").iterdir()), journals)

    def test_any_target_conflict_or_missing_file_rejects_every_entry(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    self.config.unlink()
                else:
                    self.config.write_text('model = "later-user-edit"\n')
                before = self.target_state()
                with self.assertRaisesRegex(ValueError, "target changed"):
                    legacy.restore_legacy(self.backup, home=self.home, state=self.state)
                self.assertEqual(self.target_state(), before)
                self.assertFalse(self.state.exists())

    def test_missing_or_corrupt_backup_is_rejected_before_target_writes(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                saved = self.backup / "before-01"
                if missing:
                    saved.unlink()
                else:
                    saved.write_text("corrupted\n")
                before = self.target_state()
                with self.assertRaisesRegex(ValueError, "backup content changed or missing"):
                    legacy.restore_legacy(self.backup, home=self.home, state=self.state)
                self.assertEqual(self.target_state(), before)
                self.assertFalse(self.state.exists())

    def test_bad_paths_and_overlapping_targets_are_rejected(self):
        original = copy.deepcopy(self.manifest)
        variants = []
        for saved in ("../outside", "/outside", "before-00"):
            data = copy.deepcopy(original)
            data["entries"][1]["saved"] = saved
            variants.append(data)
        for target in (str(self.root / "outside-home"), str(self.renamed), str(self.backup / "manifest.json")):
            data = copy.deepcopy(original)
            data["entries"][1]["path"] = target
            variants.append(data)
        for data in variants:
            with self.subTest(entry=data["entries"][1]):
                self.manifest = data
                self.write_manifest()
                before = self.target_state()
                with self.assertRaises(ValueError):
                    legacy.restore_legacy(self.backup, home=self.home, state=self.state)
                self.assertEqual(self.target_state(), before)
                self.assertFalse(self.state.exists())

    def test_parent_symlink_and_recovery_state_cannot_escape_or_overlap(self):
        outside = self.root / "outside"
        outside.mkdir()
        alias = self.home / "alias"
        alias.symlink_to(outside, target_is_directory=True)
        self.manifest["entries"][1]["path"] = str(alias / "config.toml")
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "outside the selected home"):
            legacy.restore_legacy(self.backup, home=self.home, state=self.state)
        self.assertFalse(self.state.exists())
        self.manifest["entries"][1]["path"] = str(self.config)
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "must not overlap"):
            legacy.restore_legacy(self.backup, home=self.home, state=self.home)
        self.assertFalse((self.home / "legacy-restores").exists())

    def test_late_failure_rolls_back_prior_directory_replacement(self):
        original = self.target_state()
        source_before = legacy.fingerprint(self.backup)
        real_replace = legacy._replace
        calls = 0

        def fail_second(entry, workspace):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("synthetic late failure")
            return real_replace(entry, workspace)

        with patch.object(legacy, "_replace", fail_second), self.assertRaisesRegex(RuntimeError, "was rolled back"):
            legacy.restore_legacy(self.backup, home=self.home, state=self.state)
        self.assertEqual(self.target_state(), original)
        self.assertEqual(legacy.fingerprint(self.backup), source_before)
        self.assertEqual(list(self.home.rglob(".tmux-tree-legacy-*")), [])
        receipt = next((self.state / "legacy-restores").glob("*/manifest.json"))
        self.assertEqual(json.loads(receipt.read_text())["status"], "rolled_back")

    def test_failure_after_removing_a_target_restores_the_held_original(self):
        original = self.target_state()
        real_replace = os.replace
        failed = False

        def fail_once(source, target):
            nonlocal failed
            if Path(source).name == "desired" and Path(target) == self.config and not failed:
                failed = True
                raise OSError("synthetic rename failure")
            return real_replace(source, target)

        with patch.object(legacy.os, "replace", fail_once), self.assertRaisesRegex(RuntimeError, "was rolled back"):
            legacy.restore_legacy(self.backup, home=self.home, state=self.state)
        self.assertEqual(self.target_state(), original)

    def test_rollback_never_overwrites_a_later_user_edit(self):
        real_replace = legacy._replace
        calls = 0

        def fail_after_user_edit(entry, workspace):
            nonlocal calls
            calls += 1
            if calls == 2:
                (self.renamed / "later.txt").write_text("keep this user edit\n")
                raise OSError("synthetic concurrent edit")
            return real_replace(entry, workspace)

        with patch.object(legacy, "_replace", fail_after_user_edit), self.assertRaisesRegex(RuntimeError, "needs attention"):
            legacy.restore_legacy(self.backup, home=self.home, state=self.state)
        self.assertEqual((self.renamed / "later.txt").read_text(), "keep this user edit\n")
        receipt_path = next((self.state / "legacy-restores").glob("*/manifest.json"))
        self.assertEqual(json.loads(receipt_path.read_text())["status"], "rollback_failed")
        before = self.target_state()
        with self.assertRaisesRegex(ValueError, "target changed"):
            legacy.restore_legacy(receipt_path.parent, home=self.home, state=self.state)
        self.assertEqual(self.target_state(), before)
        # Once the conflict is resolved, the retained inverse checkpoint can undo
        # only the entries that had been applied before the failure.
        (self.renamed / "later.txt").unlink()
        legacy.restore_legacy(receipt_path.parent, home=self.home, state=self.state)
        self.assertEqual([legacy.fingerprint(p) for p in self.targets], [e["after"] for e in self.manifest["entries"]])

    def test_rollback_does_not_follow_a_parent_redirected_outside_home(self):
        outside = self.root / "moved-outside-home"
        external_before = []
        source_before = legacy.fingerprint(self.backup)
        real_replace = legacy._replace
        calls = 0

        def redirect_parent_then_fail(entry, workspace):
            nonlocal calls
            calls += 1
            if calls == 2:
                parent = self.renamed.parent
                parent.rename(outside)
                parent.symlink_to(outside, target_is_directory=True)
                external_before.append(legacy.fingerprint(outside))
                raise OSError("synthetic failure after parent relocation")
            return real_replace(entry, workspace)

        with patch.object(legacy, "_replace", redirect_parent_then_fail), \
                patch.object(legacy, "_remove", wraps=legacy._remove) as remove, \
                self.assertRaisesRegex(RuntimeError, "needs attention"):
            legacy.restore_legacy(self.backup, home=self.home, state=self.state)
        remove.assert_not_called()
        self.assertTrue((outside / "agy").is_dir())
        self.assertFalse((outside / "agy").is_symlink())
        self.assertEqual(legacy.fingerprint(outside), external_before[0])
        self.assertEqual(legacy.fingerprint(self.backup), source_before)
        self.assertTrue(list(outside.glob(".tmux-tree-legacy-*")))
        receipt_path = next((self.state / "legacy-restores").glob("*/manifest.json"))
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["status"], "rollback_failed")
        self.assertIn(str(self.renamed), receipt["rollback_conflicts"])
        self.assertTrue(receipt["recovery_workspaces"])
        self.assertTrue((receipt_path.parent / "before-00").is_symlink())

    def test_preparation_failure_does_not_clean_a_relocated_workspace(self):
        self.manifest["entries"] = self.manifest["entries"][:1]
        self.write_manifest()
        outside = self.root / "prepared-outside-home"
        external_before = []
        real_copy = legacy._copy

        def relocate_after_preparing(source, target):
            real_copy(source, target)
            if target.name == "desired":
                parent = self.renamed.parent
                parent.rename(outside)
                parent.symlink_to(outside, target_is_directory=True)
                external_before.append(legacy.fingerprint(outside))

        with patch.object(legacy, "_copy", relocate_after_preparing), \
                patch.object(legacy, "_replace", wraps=legacy._replace) as replace, \
                self.assertRaisesRegex(RuntimeError, "needs attention"):
            legacy.restore_legacy(self.backup, home=self.home, state=self.state)
        replace.assert_not_called()
        self.assertTrue((outside / "agy").is_symlink())
        self.assertEqual(legacy.fingerprint(outside), external_before[0])
        self.assertEqual(len(list(outside.glob(".tmux-tree-legacy-*"))), 1)
        receipt_path = next((self.state / "legacy-restores").glob("*/manifest.json"))
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["status"], "rollback_failed")
        self.assertTrue(receipt["recovery_workspaces"])

    def test_preparation_stops_before_creating_later_workspaces_outside_home(self):
        nested = self.renamed.parent / "tmux/agent-notify.py"
        nested.parent.mkdir()
        self.new_link.rename(nested)
        self.new_link = nested
        self.targets[2] = nested
        self.manifest["entries"][2]["path"] = str(nested)
        self.write_manifest()
        outside = self.root / "multi-entry-outside-home"
        external_before = []
        real_copy = legacy._copy

        def relocate_after_first_preparation(source, target):
            real_copy(source, target)
            if target.name == "desired" and not external_before:
                parent = self.renamed.parent
                parent.rename(outside)
                parent.symlink_to(outside, target_is_directory=True)
                external_before.append(legacy.fingerprint(outside))

        with patch.object(legacy, "_copy", relocate_after_first_preparation), \
                patch.object(legacy, "_replace", wraps=legacy._replace) as replace, \
                self.assertRaisesRegex(RuntimeError, "needs attention"):
            legacy.restore_legacy(self.backup, home=self.home, state=self.state)
        replace.assert_not_called()
        self.assertEqual(legacy.fingerprint(outside), external_before[0])
        self.assertEqual(list((outside / "tmux").glob(".tmux-tree-legacy-*")), [])
        self.assertEqual(len(list(outside.glob(".tmux-tree-legacy-*"))), 1)
        receipt_path = next((self.state / "legacy-restores").glob("*/manifest.json"))
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["status"], "rollback_failed")
        self.assertTrue(receipt["recovery_workspaces"])


if __name__ == "__main__":
    unittest.main()
