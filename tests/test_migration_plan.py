"""Cross-component link handoffs and legacy archives must remain independent."""

import json
from pathlib import Path
import tempfile
import unittest

from iterm2_tmux_tree import installation as engine


class TestMigrationPlan(unittest.TestCase):
    def test_pending_file_replaces_old_link_without_editing_its_target(self):
        with tempfile.TemporaryDirectory(prefix="tree-plan-handoff-") as temporary:
            home = Path(temporary).resolve()
            old = home / "old.conf"
            old.write_text("original\n")
            target = home / ".tmux.conf"
            target.symlink_to(old)
            plan = engine.Plan(home)
            plan.set(target, engine.file_value(b"copied\n"))
            self.assertEqual(plan.follow(target), target)
            plan.write_text(plan.follow(target), plan.text(plan.follow(target)) + "new source\n")
            self.assertEqual(old.read_text(), "original\n")
            self.assertEqual({c.path for c in plan.changes}, {target})

    def test_pending_parent_link_and_restored_leaf_link_are_resolved(self):
        with tempfile.TemporaryDirectory(prefix="tree-plan-parent-") as temporary:
            home = Path(temporary).resolve()
            old = home / "old"
            new = home / "new"
            old.mkdir(); new.mkdir()
            (old / "settings.json").write_text("{}")
            (new / "settings.json").write_text("{}")
            alias = home / "profile"
            alias.symlink_to(old)
            plan = engine.Plan(home)
            plan.set(alias, {"kind": "link", "target": str(new)})
            self.assertEqual(plan.follow(alias / "settings.json"), new / "settings.json")
            leaf = home / "leaf"
            leaf.write_text("current")
            plan.set(leaf, {"kind": "link", "target": str(old / "settings.json")})
            self.assertEqual(plan.follow(leaf), old / "settings.json")

    def test_pending_cycle_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="tree-plan-cycle-") as temporary:
            home = Path(temporary).resolve()
            plan = engine.Plan(home)
            plan.set(home / "a", {"kind": "link", "target": "b"})
            plan.set(home / "b", {"kind": "link", "target": "a"})
            with self.assertRaisesRegex(ValueError, "cycle"):
                plan.follow(home / "a")

    def test_delta_retention_never_prunes_old_agent_dev_archives(self):
        with tempfile.TemporaryDirectory(prefix="tree-archive-retention-") as temporary:
            root = Path(temporary)
            legacy = root / "legacy-restored"
            legacy.mkdir()
            (legacy / "manifest.json").write_text(json.dumps({"version": 1, "status": "restored", "entries": []}))
            for index in range(3):
                child = root / str(index)
                child.mkdir()
                (child / "manifest.json").write_text(json.dumps({
                    "version": 1, "status": "applied", "operation": "install", "home": str(root), "created_at": index,
                }))
            engine._prune_backups(root, keep=1)
            self.assertTrue(legacy.exists())
            self.assertEqual({p.name for p in root.iterdir()}, {"legacy-restored", "2"})


if __name__ == "__main__":
    unittest.main()
