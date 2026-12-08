"""An explicit catalog is a management boundary, never a discovery hint."""

import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from iterm2_tmux_tree import manage


class TestExplicitProfileCatalog(unittest.TestCase):
    def test_missing_explicit_catalog_never_discovers_or_writes_profiles(self):
        with tempfile.TemporaryDirectory(prefix="tree-catalog-boundary-") as temporary:
            home = Path(temporary)
            for name in (".codex", ".codex-personal"):
                path = home / name / "config.toml"
                path.parent.mkdir()
                path.write_text('model = "synthetic"\n')
            missing = home / "typo-profiles.json"
            before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
            with patch.object(manage, "discover_profiles", side_effect=AssertionError("Must not discover")):
                with self.assertRaisesRegex(ValueError, "Explicit profile catalog"):
                    manage.build_plan(home, catalog=missing, components=("codex",))
                for command in ("profiles", "check", "install", "uninstall"):
                    output, error = io.StringIO(), io.StringIO()
                    with self.subTest(command=command), contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                        result = manage.main([command, "--home", str(home), "--profiles", str(missing), "--skip-runtime"])
                        self.assertEqual(result, 2)
                        self.assertIn("Explicit profile catalog", error.getvalue())
                        self.assertEqual(output.getvalue(), "")
            self.assertEqual({p: p.read_bytes() for p in home.rglob("*") if p.is_file()}, before)
            self.assertFalse((home / ".local").exists())

    def test_missing_default_catalog_still_supports_discovery(self):
        with tempfile.TemporaryDirectory(prefix="tree-catalog-default-") as temporary:
            home = Path(temporary)
            path = home / ".codex/config.toml"
            path.parent.mkdir()
            path.write_text('model = "synthetic"\n')
            with patch.object(manage, "ROOT", home / "no-bundled-catalog"):
                plan = manage.build_plan(home, components=("codex",))
            self.assertIn(path.resolve(), [c.path for c in plan.changes])


if __name__ == "__main__":
    unittest.main()
