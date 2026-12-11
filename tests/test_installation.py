"""Global installation plans, dry-runs, rollback and conflict-safe recovery."""

import base64
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from iterm2_tmux_tree import codex_title, installation as engine, manage, notification_setup
from iterm2_tmux_tree.codex_title import load_toml, TITLE_ITEMS


class FakePreferences:
    def __init__(self):
        self.values = {"OpenTmuxWindowsIn": manage.preference_value(1)}
        self.writes = []

    def read(self, key):
        return copy.deepcopy(self.values.get(key, {"present": False}))

    def write(self, key, value):
        self.writes.append((key, value))
        if value["present"]:
            self.values[key] = copy.deepcopy(value)
        else:
            self.values.pop(key, None)


def files_under(root):
    return {str(path.relative_to(root)): engine.snapshot(path)
            for path in root.rglob("*") if path.is_file() or path.is_symlink()}


@unittest.skipIf(sys.version_info < (3, 11), "Installer requires stdlib tomllib")
class TestInstallation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tree-installation-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.state = self.root / "private-state"
        self.codex = self.home / ".codex/config.toml"
        self.codex.parent.mkdir(parents=True)
        self.codex.write_text('''# Preserve account configuration.
model = "synthetic-model"
approval_policy = "on-request"
api_token = "synthetic-private-value"
[tui]
status_line = ["model"]
terminal_title = ["project"]
''')
        self.agy = self.home / ".gemini/antigravity-cli/settings.json"
        self.agy.parent.mkdir(parents=True)
        self.agy.write_text(json.dumps({"title": {"command": "old-title"}, "toolPermission": "strict",
                                        "statusLine": {"command": "old-footer"}}))
        self.catalog = self.root / "profiles.json"
        self.catalog.write_text(json.dumps({"codex": [".codex"], "agy": [".gemini/antigravity-cli"]}))
        self.preferences = FakePreferences()

    def plan(self, **kwargs):
        kwargs.setdefault("components", manage.DEFAULT_COMPONENTS)
        kwargs.setdefault("preferences", self.preferences)
        return manage.build_plan(self.home, state=self.state, catalog=self.catalog, **kwargs)

    def test_check_and_dry_run_are_read_only_and_do_not_print_values(self):
        before = files_under(self.root)
        directories = set(self.root.rglob("*"))
        output = io.StringIO()
        common = ["--home", str(self.home), "--state-dir", str(self.state), "--profiles", str(self.catalog)]
        with patch.object(manage.subprocess, "run", side_effect=AssertionError("No runtime calls during preview")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(manage.main(["check", *common]), 1)
            self.assertEqual(manage.main([*common, "install", "--dry-run"]), 0)
            self.assertEqual(manage.main(["uninstall", "--dry-run", *common]), 0)
        self.assertEqual(files_under(self.root), before)
        self.assertEqual(set(self.root.rglob("*")), directories)
        self.assertNotIn("synthetic-private-value", output.getvalue())
        self.assertFalse(self.state.exists())

    def test_one_transaction_composes_title_and_notification_changes_and_restores(self):
        original = files_under(self.home)
        old_preferences = copy.deepcopy(self.preferences.values)
        plan = self.plan()
        self.assertEqual(sum(c.path == self.codex for c in plan.changes), 1)
        backup = engine.apply(plan)
        data = load_toml(self.codex.read_text())
        self.assertEqual(data["tui"]["terminal_title"], TITLE_ITEMS)
        self.assertEqual(data["tui"]["notification_method"], "bel")
        self.assertEqual(data["approval_policy"], "on-request")
        self.assertEqual(data["api_token"], "synthetic-private-value")
        self.assertIn("--codex-home", data["notify"])
        footer = json.loads(self.agy.read_text())["statusLine"]
        self.assertIn("token_statusline.py", footer["command"])
        self.assertIn("--settings", footer["command"])
        self.assertEqual(footer["type"], "command")
        self.assertTrue(footer["enabled"])
        self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
        self.assertEqual((backup / "manifest.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.plan().changes, [])
        self.assertEqual(self.plan().preference_changes, {})
        self.assertIsNone(engine.apply(self.plan()))
        self.assertEqual(len(list((self.state / "backups").iterdir())), 1)
        inverse = engine.restore_backup(backup, state=self.state, preferences=self.preferences)
        self.assertIsNotNone(inverse)
        self.assertEqual(files_under(self.home), original)
        self.assertEqual(self.preferences.values, old_preferences)
        with self.assertRaisesRegex(ValueError, "already been restored"):
            engine.restore_backup(backup, state=self.state, preferences=self.preferences)

    def test_cli_restore_rejects_consumed_or_rolled_back_checkpoint(self):
        checkpoint_a = engine.apply(self.plan(preferences=None))
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = manage.main(
                ["restore", str(checkpoint_a), "--state-dir", str(self.state), "--skip-runtime"]
            )
        self.assertEqual(rc, 0, stderr.getvalue())
        receipt_a = json.loads((checkpoint_a / "manifest.json").read_text())
        checkpoint_b = Path(receipt_a["restored_by"])
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = manage.main(
                ["restore", str(checkpoint_b), "--state-dir", str(self.state), "--skip-runtime"]
            )
        self.assertEqual(rc, 0, stderr.getvalue())
        self.assertEqual(load_toml(self.codex.read_text())["tui"]["terminal_title"], TITLE_ITEMS)

        # Re-running restore on consumed checkpoint A must fail non-zero, not report success.
        out_again, err_again = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_again), contextlib.redirect_stderr(err_again):
            rc = manage.main(
                ["restore", str(checkpoint_a), "--state-dir", str(self.state), "--skip-runtime"]
            )
        self.assertEqual(rc, 2)
        self.assertEqual(out_again.getvalue(), "")
        self.assertIn("already been restored", err_again.getvalue())
        self.assertIn(str(checkpoint_b), err_again.getvalue())
        self.assertEqual(load_toml(self.codex.read_text())["tui"]["terminal_title"], TITLE_ITEMS)

        # A rolled-back checkpoint also exits non-zero if passed to restore.
        rolled_back = self.state / "backups/20200101-000001-rolled-back"
        rolled_back.mkdir(parents=True)
        (rolled_back / "manifest.json").write_text(
            json.dumps({
                "version": 1,
                "operation": "install",
                "status": "rolled_back",
                "home": str(self.home),
                "state": str(self.state),
                "entries": [],
            })
        )
        out_rb, err_rb = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_rb), contextlib.redirect_stderr(err_rb):
            rc = manage.main(
                ["restore", str(rolled_back), "--state-dir", str(self.state), "--skip-runtime"]
            )
        self.assertEqual(rc, 2)
        self.assertEqual(out_rb.getvalue(), "")
        self.assertIn("already rolled back", err_rb.getvalue())

    def test_late_write_failure_rolls_back_every_component(self):
        original = files_under(self.home)
        plan = self.plan()
        failed = False

        def fail_once(path, value):
            nonlocal failed
            if path == self.state / "installation.json" and not failed:
                failed = True
                raise OSError("synthetic late failure")
            engine.restore(path, value)

        with self.assertRaisesRegex(OSError, "synthetic"):
            engine.apply(plan, writer=fail_once)
        self.assertEqual(files_under(self.home), original)
        self.assertEqual(self.preferences.writes, [])
        self.assertFalse((self.state / "notifications-install.json").exists())
        receipt = next((self.state / "backups").glob("*/manifest.json"))
        self.assertEqual(json.loads(receipt.read_text())["status"], "rolled_back")

    def test_runtime_failure_restores_files_preferences_and_reloads_prior_runtime(self):
        original = files_under(self.home)
        old_preferences = copy.deepcopy(self.preferences.values)
        recover = Mock()
        with self.assertRaisesRegex(RuntimeError, "synthetic runtime"):
            engine.apply(self.plan(), activate=Mock(side_effect=RuntimeError("synthetic runtime")), rollback_runtime=recover)
        self.assertEqual(files_under(self.home), original)
        self.assertEqual(self.preferences.values, old_preferences)
        recover.assert_called_once()

    def test_restore_rejects_later_edits_before_touching_anything(self):
        backup = engine.apply(self.plan())
        self.codex.write_text(self.codex.read_text() + "\n# later user edit\n")
        before = files_under(self.root)
        with self.assertRaisesRegex(ValueError, "file changed"):
            engine.restore_backup(backup, state=self.state, preferences=self.preferences)
        self.assertEqual(files_under(self.root), before)

    def test_restore_rejects_preference_conflicts_and_corrupt_backup(self):
        with patch.object(manage.sys, "platform", "linux"):
            backup = engine.apply(self.plan())
        self.preferences.write("OpenTmuxWindowsIn", manage.preference_value(7))
        before = files_under(self.home)
        with self.assertRaisesRegex(ValueError, "preference changed"):
            engine.restore_backup(backup, state=self.state, preferences=self.preferences)
        self.assertEqual(files_under(self.home), before)
        receipt = backup / "manifest.json"
        data = json.loads(receipt.read_text())
        entry = next(e for e in data["entries"] if e["before"]["kind"] == "file")
        entry["before"]["data"] = base64.b64encode(b"corrupted").decode()
        receipt.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "backup content changed"):
            engine.restore_backup(backup, state=self.state, preferences=self.preferences)
        self.assertEqual(files_under(self.home), before)

    def test_preflight_detects_retargeted_profile_symlink(self):
        actual = self.root / "actual.toml"
        self.codex.rename(actual)
        self.codex.symlink_to(actual)
        plan = self.plan()
        alternate = self.root / "alternate.toml"
        alternate.write_text('model = "other"\n')
        self.codex.unlink()
        self.codex.symlink_to(alternate)
        with self.assertRaisesRegex(ValueError, "changed during planning"):
            engine.apply(plan)
        self.assertFalse(self.state.exists())
        self.assertNotIn("notify", actual.read_text())

    def test_catalog_is_authoritative_and_uninstall_remembers_removed_profiles(self):
        ignored = self.home / ".codex-unmanaged/config.toml"
        ignored.parent.mkdir()
        ignored.write_text('model = "untouched"\n')
        before = load_toml(self.codex.read_text())
        engine.apply(self.plan())
        self.assertEqual(ignored.read_text(), 'model = "untouched"\n')
        self.catalog.write_text('{"codex": [], "agy": []}')
        self.codex.write_text(self.codex.read_text().replace('"synthetic-model"', '"later-model"'))
        engine.apply(self.plan(uninstall=True), operation="uninstall")
        expected = dict(before, model="later-model")
        self.assertEqual(load_toml(self.codex.read_text()), expected)
        self.assertFalse((self.home / ".tmux.conf").exists())
        self.assertEqual(ignored.read_text(), 'model = "untouched"\n')
        self.assertIsNone(engine.apply(self.plan(uninstall=True), operation="uninstall"))

    def test_native_json_formatting_does_not_cause_false_drift(self):
        engine.apply(self.plan())
        self.agy.write_text(json.dumps(json.loads(self.agy.read_text()), separators=(",", ":")))
        self.assertEqual(self.plan().changes, [])

    def test_legacy_shell_entrypoint_uses_unified_dry_run(self):
        before = files_under(self.root)
        result = subprocess.run(
            [
                "bash",
                str(manage.ROOT / "install.sh"),
                "--home",
                str(self.home),
                "--profiles",
                str(self.catalog),
                "--state-dir",
                str(self.state),
                "--dry-run",
                "--skip-runtime",
            ],
            text=True,
            capture_output=True,
        )
        if sys.platform == "darwin":
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Dry run:", result.stdout)
        else:
            self.assertEqual(result.returncode, 1)
            self.assertIn("requires macOS", result.stderr)
        self.assertEqual(files_under(self.root), before)

    def test_uninstall_single_profile_preserves_other_profiles_and_component(self):
        account2 = self.home / ".codex-account2/config.toml"
        account2.parent.mkdir()
        account2.write_text('[tui]\nterminal_title = ["account2-title"]\n')
        agy2 = self.home / ".gemini/antigravity-cli2/settings.json"
        agy2.parent.mkdir(parents=True)
        agy2.write_text(json.dumps({"title": {"command": "agy2-old"}}))
        self.catalog.write_text(
            json.dumps({
                "codex": [".codex", ".codex-account2"],
                "agy": [".gemini/antigravity-cli", ".gemini/antigravity-cli2"],
            })
        )
        engine.apply(self.plan())
        common = [
            "--home",
            str(self.home),
            "--state-dir",
            str(self.state),
            "--profiles",
            str(self.catalog),
            "--skip-runtime",
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = manage.main(
                [*common, "--component", "codex", "--profile", str(account2.parent), "uninstall"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(load_toml(account2.read_text())["tui"]["terminal_title"], ["account2-title"])
        self.assertFalse((account2.parent / codex_title.BACKUP_NAME).exists())
        self.assertEqual(load_toml(self.codex.read_text())["tui"]["terminal_title"], TITLE_ITEMS)
        manifest = json.loads((self.state / "installation.json").read_text())
        self.assertIn("codex", manifest["components"])
        self.assertEqual(manifest["component_profiles"]["codex"]["codex"], [str(self.codex.parent)])
        self.assertEqual(set(manifest["profiles"]["codex"]), {str(self.codex.parent), str(account2.parent)})
        with contextlib.redirect_stdout(output):
            rc = manage.main(
                [*common, "--component", "codex", "--profile", str(self.codex.parent), "uninstall"]
            )
        self.assertEqual(rc, 0)
        manifest = json.loads((self.state / "installation.json").read_text())
        self.assertNotIn("codex", manifest["components"])
        self.assertNotIn("codex", manifest["component_profiles"])
        self.assertEqual(set(manifest["profiles"]["codex"]), {str(self.codex.parent), str(account2.parent)})
        with contextlib.redirect_stdout(output):
            rc = manage.main(
                [*common, "--component", "agy", "--profile", str(agy2.parent), "uninstall"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(agy2.read_text())["title"], {"command": "agy2-old"})
        self.assertEqual(json.loads(self.agy.read_text())["title"]["type"], "command")

    def test_legacy_profiles_discovered_on_uninstall_and_uncataloged_reported_on_install(self):
        legacy_work = self.home / ".codex-work/config.toml"
        legacy_work.parent.mkdir()
        legacy_work.write_text(
            'model = "work"\n[tui]\nterminal_title = ' + json.dumps(TITLE_ITEMS) + "\n"
        )
        (legacy_work.parent / codex_title.BACKUP_NAME).write_text(
            json.dumps({
                "had_title": True,
                "previous": ["work-title"],
                "installed": TITLE_ITEMS,
            })
        )
        unowned = self.home / ".codex-other/config.toml"
        unowned.parent.mkdir()
        unowned.write_text('model = "untouched"\n')

        # Default catalog adopts legacy-owned profiles and reports unowned ones.
        default_plan = manage.build_plan(self.home, state=self.state, components=("codex",))
        self.assertTrue(
            any("Skipped uncataloged profile:" in note and ".codex-other" in note
                for note in default_plan.notes)
        )
        self.assertFalse(any(change.path == unowned for change in default_plan.changes))

        # Uninstall without installation.json cleans up legacy-installed profiles outside catalog.
        uninstall_plan = manage.build_plan(
            self.home,
            state=self.state,
            catalog=self.catalog,
            components=("codex",),
            uninstall=True,
        )
        engine.apply(uninstall_plan, operation="uninstall")
        self.assertEqual(load_toml(legacy_work.read_text())["tui"]["terminal_title"], ["work-title"])
        self.assertFalse((legacy_work.parent / codex_title.BACKUP_NAME).exists())
        self.assertEqual(unowned.read_text(), 'model = "untouched"\n')

    def test_backups_exclude_private_values_and_prune_old_checkpoints(self):
        original = files_under(self.home)
        backup = engine.apply(self.plan())
        receipt_text = (backup / "manifest.json").read_text()
        self.assertNotIn("synthetic-private-value", receipt_text)
        self.assertNotIn(base64.b64encode(b"synthetic-private-value").decode(), receipt_text)
        engine.restore_backup(backup, state=self.state, preferences=self.preferences)
        self.assertEqual(files_under(self.home), original)

        failed_dir = self.state / "backups/20200101-000000-failed"
        failed_dir.mkdir(parents=True)
        (failed_dir / "manifest.json").write_text(
            json.dumps({"version": 1, "status": "rollback_failed", "created_at": 1})
        )
        for index in range(engine.MAX_BACKUPS + 3):
            plan = self.plan(uninstall=bool(index % 2))
            if plan.changes or plan.preference_changes:
                engine.apply(plan, operation="uninstall" if index % 2 else "install")
        backups_root = self.state / "backups"
        completed = [
            d
            for d in backups_root.iterdir()
            if json.loads((d / "manifest.json").read_text())["status"] != "rollback_failed"
        ]
        self.assertLessEqual(len(completed), engine.MAX_BACKUPS)
        self.assertTrue(failed_dir.is_dir())

    def test_install_sh_rejects_non_macos_and_linux_skips_macos_artifacts(self):
        before = files_under(self.root)
        fake_bin = self.root / "fake-bin"
        fake_bin.mkdir()
        fake_uname = fake_bin / "uname"
        fake_uname.write_text("#!/bin/sh\necho Linux\n")
        os.chmod(fake_uname, 0o755)
        env = dict(os.environ, PATH=f"{fake_bin}:{os.environ.get('PATH', '')}")
        result = subprocess.run(
            [
                "bash",
                str(manage.ROOT / "install.sh"),
                "--home",
                str(self.home),
                "--profiles",
                str(self.catalog),
                "--state-dir",
                str(self.state),
                "--skip-runtime",
            ],
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("requires macOS", result.stderr)
        self.assertEqual(files_under(self.home), files_under(self.home))
        self.assertFalse(self.state.exists())
        self.assertEqual(manage.default_components("linux"),
                         ("agy", "codex", "agy-footer", "codex-display", "notifications"))
        self.assertEqual(manage.default_components("darwin"), manage.DEFAULT_COMPONENTS)
        with patch.object(notification_setup.sys, "platform", "linux"):
            plan = engine.Plan(self.home, state=self.state)
            notification_setup.plan_configuration(plan, self.home)
        self.assertFalse(
            any("LaunchAgents" in str(change.path) for change in plan.changes)
        )
        self.assertEqual(files_under(self.home), {
            k.removeprefix("home/"): v for k, v in before.items() if k.startswith("home/")
        })

    def test_mac_preferences_replaces_and_restores_nonstandard_plist_types(self):
        store = {"TmuxDashboardLimit": 42.5, "OpenTmuxWindowsIn": ["odd", 1]}

        def fake_defaults(command, **kwargs):
            action = command[1]
            if action == "export":
                return subprocess.CompletedProcess(command, 0, stdout=plistlib.dumps(store), stderr=b"")
            key = command[3]
            if action == "delete":
                store.pop(key, None)
                return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")
            if action == "write":
                if len(command) == 5:
                    xml = (
                        '<?xml version="1.0" encoding="UTF-8"?>\n'
                        '<plist version="1.0">\n'
                        f"{command[4]}\n"
                        "</plist>\n"
                    )
                    store[key] = plistlib.loads(xml.encode("utf-8"))
                else:
                    flag, raw = command[4], command[5]
                    if flag == "-int":
                        store[key] = int(raw)
                    elif flag == "-float":
                        store[key] = float(raw)
                    elif flag == "-bool":
                        store[key] = raw == "true"
                    elif flag == "-string":
                        store[key] = raw
                return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")
            raise AssertionError(f"Unexpected defaults command: {command}")

        prefs = manage.MacPreferences()
        with patch.object(manage.subprocess, "run", side_effect=fake_defaults):
            plan = manage.build_plan(
                self.home,
                state=self.state,
                catalog=self.catalog,
                components=("iterm",),
                preferences=prefs,
            )
            backup = engine.apply(plan)
            self.assertEqual(store["TmuxDashboardLimit"], 100)
            self.assertIs(type(store["TmuxDashboardLimit"]), int)
            self.assertEqual(store["OpenTmuxWindowsIn"], 2)
            engine.restore_backup(backup, state=self.state, preferences=prefs)
            self.assertEqual(store["TmuxDashboardLimit"], 42.5)
            self.assertIs(type(store["TmuxDashboardLimit"]), float)
            self.assertEqual(store["OpenTmuxWindowsIn"], ["odd", 1])

    def test_noop_apply_does_not_mask_activate_error_or_run_uninstall_activate(self):
        engine.apply(self.plan())
        rollback = Mock(side_effect=RuntimeError("second rollback error"))
        activate = Mock(side_effect=RuntimeError("first tmux error"))
        with self.assertRaisesRegex(RuntimeError, "first tmux error"):
            engine.apply(self.plan(), operation="install", activate=activate, rollback_runtime=rollback)
        activate.assert_called_once()
        rollback.assert_not_called()

        engine.apply(self.plan(uninstall=True), operation="uninstall")
        uninstall_activate = Mock()
        self.assertIsNone(
            engine.apply(
                self.plan(uninstall=True),
                operation="uninstall",
                activate=uninstall_activate,
            )
        )
        uninstall_activate.assert_not_called()

    def test_uninstalled_profile_is_not_readopted_by_subsequent_default_install(self):
        removed = self.home / ".codex-removed/config.toml"
        removed.parent.mkdir()
        removed.write_text('model = "keep-me"\n')
        catalog = self.home / "default-profiles.json"
        catalog.write_text(json.dumps({"codex": [".codex", ".codex-removed"], "agy": []}))

        # 1. Install with both profiles, then remove `.codex-removed` from catalog and uninstall.
        engine.apply(
            manage.build_plan(
                self.home,
                state=self.state,
                catalog=catalog,
                components=("codex", "notifications"),
            )
        )
        engine.apply(
            manage.build_plan(
                self.home,
                state=self.state,
                catalog=catalog,
                components=("codex", "notifications"),
                uninstall=True,
            ),
            operation="uninstall",
        )
        self.assertEqual(removed.read_text(), 'model = "keep-me"\n')

        # 2. Simulate default `install` (no --profiles): `.codex-removed` must NOT be re-adopted
        # even when installation.json exists or notifications-install.json recorded it earlier.
        plan = manage.build_plan(
            self.home,
            state=self.state,
            components=("codex", "notifications"),
        )
        self.assertFalse(any(change.path == removed.resolve() for change in plan.changes))
        self.assertTrue(
            any("Skipped uncataloged profile:" in note and ".codex-removed" in note
                for note in plan.notes)
        )

        # Even if installation.json is removed, an uninstalled notifications-install.json must
        # not count as legacy ownership.
        (self.state / "installation.json").unlink()
        plan_without_manifest = manage.build_plan(
            self.home,
            state=self.state,
            components=("codex", "notifications"),
        )
        self.assertFalse(
            any(change.path == removed.resolve() for change in plan_without_manifest.changes)
        )

    def test_restore_absent_does_not_create_missing_parent_directories(self):
        missing_parent = self.home / "nonexistent/nested"
        engine.restore(missing_parent / "file.txt", {"kind": "absent"})
        self.assertFalse((self.home / "nonexistent").exists())

    def test_state_directory_honors_xdg_state_home_with_symlinked_home(self):
        symlink_home = self.root / "symlink-home"
        symlink_home.symlink_to(self.home, target_is_directory=True)
        xdg_dir = self.root / "custom-xdg-state"
        resolved_home = symlink_home.resolve()
        with patch.object(engine.Path, "home", return_value=symlink_home):
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_dir)}):
                self.assertEqual(
                    engine.state_directory(resolved_home),
                    xdg_dir / "iterm2-tmux-tree",
                )
                other_home = self.root / "other-home"
                self.assertEqual(
                    engine.state_directory(other_home),
                    other_home / ".local/state/iterm2-tmux-tree",
                )
            with patch.dict(os.environ, {"XDG_STATE_HOME": ""}):
                self.assertEqual(
                    engine.state_directory(resolved_home),
                    resolved_home / ".local/state/iterm2-tmux-tree",
                )


if __name__ == "__main__":
    unittest.main()
