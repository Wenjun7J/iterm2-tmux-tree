#!/usr/bin/env python3
"""Regression checks using synthetic metadata and an isolated tmux server."""

import concurrent.futures
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


from iterm2_tmux_tree import notifications as notify

ROOT = Path(__file__).resolve().parents[1] / "tmux"
TMUX = shutil.which("tmux")



class Notifications(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-notify-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "codex"
        self.home.mkdir()
        self.db = self.home / "state_5.sqlite"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, name TEXT, title TEXT)")
            db.executemany("INSERT INTO threads VALUES (?, ?, ?)", [
                ("thread-a", "校验结果 #{session_name}", "old title"),
                ("thread-b", "生成报告", "old title"),
            ])

    def test_names_and_missing_temporary_thread(self):
        self.assertEqual(notify.codex_title(self.home, "thread-a"), "校验结果 #{session_name}")
        self.assertEqual(notify.codex_title(self.home, "temporary-12345678"), "Codex 会话 12345678")
        self.assertTrue(notify.codex_title(self.home, "' OR 1=1 --").startswith("Codex 会话 "))
        self.assertEqual(notify.clean_title("name\x1b\x07\n next"), "name next")

    def test_older_metadata_schema(self):
        self.db.unlink()
        with closing(sqlite3.connect(self.home / "state_4.sqlite")) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT)")
            db.execute("INSERT INTO threads VALUES ('thread-a', '旧版标题')")
        self.assertEqual(notify.codex_title(self.home, "thread-a"), "旧版标题")

    def test_expire_cutoff_is_the_last_sweep_before_24_hours(self):
        with patch.object(sys, "argv", ["agent-notify.py", "expire", "10"]), \
             patch.object(time, "time", return_value=172800 + 301), \
             patch.object(notify, "remove_notifications_before") as remove:
            notify.main()
        remove.assert_called_once_with(86400 + 600)

    def tmux(self, *args):
        return subprocess.check_output([TMUX, "-S", str(self.socket), *args],
                                       text=True, stderr=subprocess.PIPE).rstrip("\n")

    def wait_until(self, predicate):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("timed out waiting for tmux notification")

    @unittest.skipUnless(TMUX, "Requires tmux")
    def test_session_picker_marks_unread_windows_and_clears_after_visiting(self):
        self.socket = self.root / "picker.sock"
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "viewer",
                  "-x", "140", "-y", "40", "sleep 120")
        self.addCleanup(lambda: subprocess.run(
            [TMUX, "-S", str(self.socket), "kill-server"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.tmux("source-file", str(ROOT / "agent-notify.conf"))
        self.tmux("source-file", str(ROOT / "agent-notify.conf"))
        # This test only needs native bell flags; do not launch a desktop notifier.
        self.tmux("set-option", "-g", "@agent_notify_desktop", "off")
        self.tmux("set-hook", "-gu", "alert-bell[90]")
        self.tmux("new-session", "-d", "-s", "work", "-n", "result", "sleep 120")
        tty = self.tmux("display-message", "-p", "-t", "work:0", "#{pane_tty}")
        self.tmux("select-pane", "-t", "work:0", "-T", "⠋ Synthetic task result")
        # The active window is quiet: the session badge must include other windows.
        self.tmux("new-window", "-t", "work:1", "-n", "quiet", "sleep 120")
        self.tmux("new-session", "-d", "-s", "idle", "sleep 120")
        client = subprocess.Popen([TMUX, "-S", str(self.socket),
                                   "-C", "attach-session", "-t", "viewer"],
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        def close_client():
            client.terminate()
            client.wait(timeout=5)
            client.stdin.close()
        self.addCleanup(close_client)
        self.wait_until(lambda: bool(self.tmux("list-clients", "-F", "#{client_name}")))
        client_id = self.tmux("list-clients", "-F", "#{client_name}")
        with open(tty, "wb", buffering=0) as stream:
            stream.write(b"\a")
        self.wait_until(lambda: self.tmux("display-message", "-p", "-t", "work:",
                                          "#{session_bell_flag}") == "1")
        self.assertEqual(self.tmux("display-message", "-p", "-t", "work:",
                                   "#{window_bell_flag}"), "0")

        right = self.tmux("display-message", "-p", "-t", "viewer:", "#{E:status-right}")
        self.assertIn("[work 0!]", right)
        self.assertIn("⚙ working [0]", right)

        def picker(key):
            # Run the configured binding against the isolated client.
            bindings = [shlex.split(line) for line in
                        self.tmux("list-keys", "-T", "prefix").splitlines()]
            arguments = next(binding for binding in bindings
                             if binding[binding.index("-T") + 2] == key)
            command = arguments[arguments.index("choose-tree"):]
            self.tmux(*command, "-t", "viewer:")
            self.assertEqual(self.tmux("display-message", "-p", "-t", "viewer:",
                                       "#{pane_mode}"), "tree-mode")
            # tmux 3.7 cannot capture tree-mode screens. Evaluate the binding's
            # format with tmux's equivalent native session/window contexts.
            row_format = command[command.index("-F") + 1]
            rows = self.tmux("list-sessions", "-F", "#{session_name}: " + row_format)
            if key == "w":
                rows += "\n" + self.tmux("list-windows", "-t", "work", "-F", row_format)
            return rows

        for key in ("s", "w"):
            with self.subTest(key=key):
                screen = picker(key)
                marked = [line for line in screen.splitlines() if "● 待查看" in line]
                self.assertEqual(len(marked), 1, screen)
                self.assertIn("work:", marked[0])
                self.assertIn("[0!]", marked[0])
                self.assertIn("⚙ working [0]", marked[0])
                self.assertIn("2 windows", marked[0])
                if key == "w":
                    self.assertIn("Synthetic task result", screen)
                self.tmux("send-keys", "-t", "viewer:", "q")

        self.tmux("switch-client", "-c", client_id, "-t", "work:0")
        self.tmux("switch-client", "-c", client_id, "-t", "viewer:")
        self.assertNotIn("● 待查看", picker("s"))
        self.tmux("send-keys", "-t", "viewer:", "q")

    @unittest.skipUnless(TMUX, "Requires tmux")
    def test_working_badges_track_all_panes_and_session_local_indexes(self):
        self.socket = self.root / "working.sock"
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "work", "sleep 120")
        self.addCleanup(lambda: subprocess.run(
            [TMUX, "-S", str(self.socket), "kill-server"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.tmux("set-option", "-g", "status-right", "Original #{session_name}")
        self.tmux("new-session", "-d", "-s", "linked", "sleep 120")
        self.tmux("new-session", "-d", "-s", "idle", "sleep 120")
        for index in (5, 4):
            self.tmux("new-window", "-d", "-t", f"work:{index}", "sleep 120")
        marker = self.root / "unexpected-job"
        self.tmux("select-pane", "-t", "work:4.0", "-T", f"⠙ #{{pane_id}} #(touch {marker})")
        self.tmux("split-window", "-t", "work:4", "sleep 120")
        self.tmux("select-pane", "-t", "work:4.1", "-T", "✳ Synthetic idle title")
        self.tmux("select-pane", "-t", "work:5", "-T", "⠋ Synthetic busy title")
        self.tmux("split-window", "-d", "-t", "work:5", "sleep 120")
        self.tmux("select-pane", "-t", "work:5.1", "-T", "⠸ Another busy pane")
        self.tmux("link-window", "-d", "-s", "work:4", "-t", "linked:7")

        def working(session):
            return self.tmux("display-message", "-p", "-t", session + ":",
                             "#{E:@agent_notify_working_windows}")

        def right():
            return self.tmux("display-message", "-p", "-t", "work:", "#{E:status-right}")

        self.tmux("source-file", str(ROOT / "agent-notify.conf"))
        first = right()
        self.tmux("source-file", str(ROOT / "agent-notify.conf"))
        self.assertEqual(first, right())
        self.assertEqual(working("work"), "4,5")
        self.assertEqual(working("linked"), "7")
        self.assertEqual(working("idle"), "")
        self.assertIn("[work]", first)
        self.assertIn("⚙ working [4,5]", first)
        self.assertIn("⚙ working [7]", first)
        self.assertTrue(first.endswith("Original work"), first)
        self.assertNotIn("unexpected-job", first)
        self.assertFalse(marker.exists())

        # Exercise both Claude title styles and the transitions back to idle.
        for glyph, expected in (("◐", "0"), ("◑", "0"), ("✳", ""), ("⠂", "0"),
                                ("⠄", "0"), ("✱", ""), ("⣿", "0"), ("⠀", "")):
            with self.subTest(glyph=glyph):
                self.tmux("select-pane", "-t", "idle:0", "-T", glyph + " Synthetic title")
                self.assertEqual(working("idle"), expected)
        for title in ("◐No separator", "Idle ⠂ title"):
            self.tmux("select-pane", "-t", "idle:0", "-T", title)
            self.assertEqual(working("idle"), "")

        self.tmux("select-pane", "-t", "work:4.0", "-T", "Idle title")
        self.assertEqual(working("work"), "5")
        self.assertEqual(working("linked"), "")
        self.tmux("move-window", "-s", "work:5", "-t", "work:2")
        self.assertEqual(working("work"), "2")
        self.tmux("kill-window", "-t", "work:2")
        self.assertEqual(working("work"), "")
        self.assertNotIn("⚙ working", right())

    @unittest.skipUnless(TMUX, "Requires tmux")
    def test_callbacks_native_flags_concurrency_and_navigation(self):
        self.socket = self.root / "tmux.sock"
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "viewer", "sleep 120")
        self.addCleanup(lambda: subprocess.run(
            [TMUX, "-S", str(self.socket), "kill-server"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.tmux("source-file", str(ROOT / "agent-notify.conf"))
        self.tmux("source-file", str(ROOT / "agent-notify.conf"))
        self.tmux("new-session", "-d", "-s", "work", "sleep 120")
        pane, window = self.tmux("display-message", "-p", "-t", "work:",
                                 "#{pane_id}\t#{window_id}").split("\t")
        self.tmux("new-session", "-d", "-s", "linked", "sleep 120")
        self.tmux("link-window", "-s", window, "-t", "linked:1")
        records = self.root / "notifications.jsonl"
        driver = self.root / "driver.py"
        removed = self.root / "removed.txt"
        notifier = self.root / "notifier.py"
        notifier.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "args = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
            "if '-list' in args:\n"
            "    print('GroupID\\tTitle\\tSubtitle\\tMessage\\tDelivered At')\n"
            "    print('agent-notify-stale\\ttmux Agent 提醒\\ts\\tm\\t2000-01-01 00:00:00 +0000')\n"
            "    print('agent-notify-fresh\\ttmux Agent 提醒\\ts\\tm\\t2999-01-01 00:00:00 +0000')\n"
            "    print('unrelated\\ttmux Agent 提醒\\ts\\tm\\t2000-01-01 00:00:00 +0000')\n"
            "    print('agent-notify-other\\tUnrelated app\\ts\\tm\\t2000-01-01 00:00:00 +0000')\n"
            "elif '-remove' in args:\n"
            f"    with open({str(removed)!r}, 'a') as f: print(*sys.argv[1:], file=f)\n"
            "else:\n"
            "    record = [args[k] for k in ('-subtitle', '-message', '-group', '-execute')]\n"
            f"    with open({str(records)!r}, 'a') as f: print(json.dumps(record), file=f)\n")
        notifier.chmod(0o755)
        driver.write_text(
            "import importlib.util\n"
            f"spec = importlib.util.spec_from_file_location('bridge', {notify.__file__!r})\n"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            f"m.NOTIFIER = {str(notifier)!r}\n"
            f"m.__file__ = {str(driver)!r}\n"
            "m.open_in_tree = lambda *args: None\n"
            "m.main()\n"
        )
        command = shlex.join([sys.executable, str(driver), "--socket", str(self.socket), "bell", window])
        self.tmux("set-hook", "-g", "alert-bell[90]", "run-shell -b " + shlex.quote(command))
        seen = shlex.join([sys.executable, str(driver), "--socket", str(self.socket), "seen"])
        for hook in ("session-window-changed", "client-session-changed", "client-attached"):
            self.assertIn("seen #{q:window_id}", self.tmux("show-hooks", "-g", hook))
            self.tmux("set-hook", "-g", hook + "[90]",
                      f"if-shell -F '#{{{notify.GROUPS}}}' \"run-shell -b '{seen} #{{q:window_id}}'\"")
        client = subprocess.Popen([TMUX, "-S", str(self.socket),
                                   "-C", "attach-session", "-t", "viewer"],
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        def close_client():
            client.terminate()
            client.wait(timeout=5)
            client.stdin.close()
        self.addCleanup(close_client)
        self.wait_until(lambda: bool(self.tmux("list-clients", "-F", "#{client_name}")))
        client_id = self.tmux("list-clients", "-F", "#{client_name}")
        env = dict(os.environ, TMUX=f"{self.socket},0,0", TMUX_PANE=pane)

        def complete(thread, turn="turn-1"):
            payload = {"type": "agent-turn-complete", "thread-id": thread, "turn-id": turn,
                       "input-messages": ["must never be used as the title"],
                       "last-assistant-message": "must never be logged"}
            subprocess.run([sys.executable, str(driver), "--codex-home", str(self.home),
                            "codex", json.dumps(payload)], env=env, check=True, timeout=10)

        def notices():
            return [json.loads(line) for line in records.read_text().splitlines()] if records.exists() else []

        # Two internal threads finish together; repeated callbacks and linked
        # sessions must not create duplicates or swallow the second thread.
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(complete, ["thread-a", "thread-b", "thread-a", "thread-b"]))
        self.wait_until(lambda: len(notices()) >= 2)
        time.sleep(0.2)
        self.assertEqual(len(notices()), 2)
        commands = [shlex.split(row[3]) for row in notices()]
        self.assertEqual(len({cmd[cmd.index("--server-id") + 1] for cmd in commands}), 1)
        self.assertTrue(all(cmd[cmd.index("--pane") + 1] == pane for cmd in commands))
        self.assertEqual({line[0].split(" · ")[-1] for line in notices()},
                         {"校验结果 #{session_name}", "生成报告"})
        self.assertTrue(all("linked:1" in line[0] and "work:" in line[0] for line in notices()))
        self.assertEqual(self.tmux("display-message", "-p", "-t", "work:", "#{window_bell_flag}"), "1")
        self.assertIn("work", self.tmux("display-message", "-p",
                                        "#{S:#{?session_alerts, [#S #{session_alerts}] ,}}"))

        # Each thread has its own banner group, so neither replaces the other.
        groups = {line[2] for line in notices()}
        self.assertEqual(len(groups), 2)
        self.assertEqual(set(json.loads(self.tmux("show-options", "-wqv", "-t", window, notify.GROUPS))),
                         groups)

        # The scheduled job needs neither a tmux socket nor another notification.
        subprocess.run([sys.executable, str(driver), "--socket", "", "expire", "10"], check=True)
        self.assertEqual(set(removed.read_text().splitlines()), {"-remove agent-notify-stale"})

        # The existing next action selects the outer window without detaching.
        subprocess.run([sys.executable, str(driver), "--socket", str(self.socket),
                        "next", client_id], check=True)
        self.assertEqual(self.tmux("list-clients", "-F", "#{window_id}"), window)
        self.assertEqual(self.tmux("list-clients", "-F", "#{window_bell_flag}"), "0")
        # Visiting the window withdraws both banners.
        self.wait_until(lambda: {"-remove " + g for g in groups} <= set(removed.read_text().splitlines()))
        self.wait_until(lambda: not self.tmux("show-options", "-wqv", "-t", window, notify.GROUPS))
        complete("thread-a", "turn-2")
        self.wait_until(lambda: len(notices()) == 3)
        # A later turn of the same thread reuses its group and replaces the banner.
        self.assertIn(notices()[-1][2], groups)
        self.assertEqual(self.tmux("list-clients", "-F", "#{window_bell_flag}"), "0")

        # Temporary side conversations still get their own identity.
        complete("temporary-12345678")
        self.wait_until(lambda: len(notices()) == 4)
        self.assertIn("Codex 会话 12345678", notices()[-1][0])

        # Agy and generic approval bells keep their previous behavior.
        self.tmux("switch-client", "-c", client_id, "-t", "viewer:")
        self.tmux("set-option", "-wu", "-t", window, notify.BELL_TIME)
        tty = self.tmux("display-message", "-p", "-t", pane, "#{pane_tty}")
        with open(tty, "wb", buffering=0) as stream:
            stream.write(b"\a")
        self.wait_until(lambda: len(notices()) == 5)
        self.assertIn("有新结果或需要你的反馈", notices()[-1][1])
        self.assertEqual(self.tmux("display-message", "-p", "-t", "work:", "#{window_bell_flag}"), "1")
        self.assertFalse(self.tmux("show-options", "-wqv", "-t", window, notify.EVENTS))

        # A click selects an inactive, renumbered window. A linked window
        # stays in the client's current session whenever that link exists.
        self.tmux("set-option", "-g", "@agent_notify_terminal", "")
        self.tmux("move-window", "-s", "linked:1", "-t", "linked:7")
        self.tmux("select-window", "-t", "linked:0")
        def click():
            # terminal-notifier invokes the stored command through /bin/sh.
            subprocess.run(["/bin/sh", "-c", notices()[-1][3]], check=True)
            return self.tmux("list-clients", "-F", "#{session_name}:#{window_id}")

        self.assertEqual(click(), f"linked:{window}")
        self.tmux("switch-client", "-c", client_id, "-t", "work:")
        self.tmux("select-window", "-t", "linked:0")
        self.tmux("new-window", "-t", "work:", "sleep 120")
        self.assertEqual(click(), f"work:{window}")
        self.assertEqual(self.tmux("display-message", "-p", "-t", "linked:", "#{window_index}"), "0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
