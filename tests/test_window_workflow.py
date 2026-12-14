"""Keyboard -> bridge -> real, isolated tmux. Only iTerm2's native tabs are simulated."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock

from iterm2_tmux_tree.bridge import TmuxTreeBridge
from iterm2_tmux_tree.keyboard import ItermKeyboardController
from iterm2_tmux_tree.local_tmux import run_local_tmux
from iterm2_tmux_tree.nav import TreeNavController
from test_bridge import FakeApp, FakeIterm2Module, FakeSession, FakeTab, FakeTmuxConnection, FakeWindow
from test_keyboard import _FakeIterm2, _FakeKeystroke, _Keycode, _Modifier


@unittest.skipUnless(shutil.which("tmux"), "Requires tmux")
class TestWindowWorkflow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(prefix="tree-cc-", dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.env = dict(HOME=temp.name, PATH=os.environ["PATH"], SHELL="/bin/sh", TERM="xterm-256color")
        self.options = ["-S", str(Path(temp.name) / "server"), "-f", "/dev/null"]
        self.tmux("new-session", "-d", "-s", "first", "sleep 60")
        self.addCleanup(subprocess.run, ["tmux", *self.options, "kill-server"],
                        env=self.env, capture_output=True, timeout=5)
        self.tmux("set-option", "-g", "default-command", "sleep 60")
        self.tmux("new-session", "-d", "-s", "second", "sleep 60")

        # A real control-mode tty is required for the local/SSH routing decision.
        self.client = None
        self.addCleanup(self.close_client)
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        try:
            tty = os.ttyname(slave)
            self.client = subprocess.Popen(
                ["tmux", *self.options, "-CC", "attach-session", "-t", "first"],
                stdin=slave, stdout=slave, stderr=slave, start_new_session=True, env=self.env,
            )
        finally:
            os.close(slave)
        for _ in range(100):
            if self.tmux("list-clients", "-F", "#{client_tty}:#{client_control_mode}") == tty + ":1":
                break
            await asyncio.sleep(0.02)
        else:
            self.fail("The isolated control client did not attach")

        self.conn = FakeTmuxConnection("local", attached_session="$0", panes_output="")
        self.conn.owning_session = FakeSession("gateway", {"tty": tty})
        self.conn.async_send_command = AsyncMock(side_effect=AssertionError("Blocked control channel"))
        self.conn.on_visibility = self.set_visible
        self.host = FakeWindow([])
        self.open_current_tab()
        self.hidden = set()
        self.lose_open = False
        self.created = []
        sdk = FakeIterm2Module(FakeApp([self.host]), [self.conn])
        self.bridge = TmuxTreeBridge(
            object(), iterm2_module=sdk, local_run_fn=self.local_command,
            local_query_fn=AsyncMock(side_effect=AssertionError("Unexpected default socket lookup")),
        )
        self.keys = _FakeIterm2([], self.host.current_tab.current_session)
        self.keys.async_get_app = sdk.async_get_app
        self.nav = TreeNavController(prefix_enabled=True)
        self.keyboard = ItermKeyboardController(
            connection=object(), iterm2_module=self.keys, bridge=self.bridge, nav=self.nav,
            get_snapshot=self.bridge.collect_snapshot, broadcast_state=AsyncMock(),
            refresh_state=self.bridge.collect_snapshot,
        )
        await self.keyboard.sync_filter_state()

    def tmux(self, *args):
        return subprocess.check_output(
            ["tmux", *self.options, *args], env=self.env, text=True, timeout=5,
        ).strip()

    def close_client(self):
        if self.client is None:
            return
        try:
            self.client.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.client.kill()
            self.client.wait(timeout=2)

    def open_current_tab(self):
        window, pane = self.tmux("list-clients", "-F", "#{window_id} #{pane_id}").split()
        session = FakeSession(pane, {"tmuxWindowPane": pane})
        self.host.current_tab = FakeTab(window, "local", window, [session])
        self.host.tabs.append(self.host.current_tab)

    async def local_command(self, args):
        result = await run_local_tmux([*self.options, *args])
        if result is None:
            self.fail(f"tmux {args[0]} failed")
        if "switch-client" in args:
            self.host.tabs[:] = [t for t in self.host.tabs if not t.tmux_connection_id]
            self.open_current_tab()
        # Drop %window-add. tmux now knows the window, iTerm2 does not.
        if args[0] == "new-window":
            self.created.append(result.strip())
        return result

    def set_visible(self, number, visible):
        self.assertTrue(number.isdecimal())
        window = "@" + number
        if not visible:
            self.hidden.add(window)
            self.host.tabs[:] = [t for t in self.host.tabs if t.tmux_window_id != window]
        elif window not in self.hidden:
            raise RuntimeError("INVALID_WINDOW_ID")
        else:
            self.hidden.remove(window)
            if not self.lose_open:
                self.open_current_tab()

    async def chord(self, key):
        await self.keyboard._handle_keystroke(_FakeKeystroke(
            "\x02", keycode=_Keycode.ANSI_B, modifiers=[_Modifier.CONTROL],
        ))
        await self.keyboard._handle_keystroke(_FakeKeystroke(key))

    def assert_keyboard_released(self):
        self.assertFalse(self.nav.active)
        self.assertFalse(self.nav.prefix_pending)
        self.assertEqual(len(self.keys.active_filters), 1)
        self.assertEqual(self.keys.effective_patterns[0].keycodes, [_Keycode.ANSI_B])
        self.assertEqual(self.keys.max_concurrent_filters, 1)
        self.conn.async_send_command.assert_not_awaited()

    async def test_switch_then_create_recovers_tab_and_preserves_navigation(self):
        before = await self.bridge.collect_snapshot()
        first = next(s for s in before.sessions if s.name == "first")
        second = next(s for s in before.sessions if s.name == "second")
        target = second.windows[0]
        switched = await self.bridge.activate_target(
            connection_id=second.connection_id, session_id=second.session_id,
            window_id=target.window_id, pane_id=target.panes[0].pane_id,
        )
        self.assertTrue(switched["ok"])
        await self.chord("c")
        self.assert_keyboard_released()
        self.assertEqual(len(self.created), 1)
        new_id = self.created[0]
        self.assertEqual(self.tmux("list-clients", "-F", "#{session_id}:#{window_id}"),
                         f"{second.session_id}:{new_id}")
        self.assertEqual(self.tmux("list-windows", "-t", "first", "-F", "#{window_id}"),
                         first.windows[0].window_id)
        self.assertEqual([tab.tmux_window_id for tab in self.host.tabs], [new_id])
        self.assertEqual(len(self.host.current_tab.current_session.activated_calls), 1)
        self.assertIn(target.window_id, self.hidden)
        await self.chord("w")
        self.assertTrue(self.nav.active)
        await self.keyboard._handle_keystroke(_FakeKeystroke("\x1b"))
        self.assert_keyboard_released()
        self.assertEqual(self.host.current_tab.current_session.sent_texts, [])

    async def test_failed_open_then_retry_uses_same_window_and_next_creation_works(self):
        original = self.host.current_tab
        self.lose_open = True
        await self.chord("c")
        self.assert_keyboard_released()
        self.assertEqual(self.host.tabs, [original])
        self.assertEqual(len(self.created), 1)
        self.assertIn(self.created[0], self.nav.get_flash_message())

        self.lose_open = False
        await self.chord("c")
        self.assert_keyboard_released()
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.host.current_tab.tmux_window_id, self.created[0])
        self.assertEqual(self.tmux("display-message", "-p", "-t", "first:", "#{session_windows}"), "2")

        await self.chord("c")
        self.assert_keyboard_released()
        self.assertEqual(len(set(self.created)), 2)
        self.assertEqual([tab.tmux_window_id for tab in self.host.tabs], [self.created[1]])
        self.assertEqual(self.tmux("display-message", "-p", "-t", "first:", "#{session_windows}"), "3")

    async def test_notification_and_digit_navigation_follow_reordered_session_ids(self):
        # Digit shortcuts follow row order. Notification targets retain their IDs.
        identity = "a" * 32
        self.tmux("set-option", "-g", "@iterm2_tmux_tree_server_id", identity)
        first = self.host.current_tab
        snapshot = await self.bridge.collect_snapshot()
        first_session, second_session = snapshot.sessions
        order = [{"connection_id": s.connection_id, "session_id": s.session_id}
                 for s in (second_session, first_session)]
        self.assertTrue((await self.bridge.reorder_sessions(order))["ok"])
        await self.chord("s")
        await self.keyboard._handle_keystroke(_FakeKeystroke("0"))
        self.assert_keyboard_released()
        self.assertEqual(self.tmux("list-clients", "-F", "#{session_name}"), "second")

        result = await self.bridge.activate_notification(
            server_id=identity, window_id=first.tmux_window_id,
            pane_id=first.current_session.vars_map["tmuxWindowPane"],
        )
        self.assertTrue(result["ok"])
        self.assertEqual(self.tmux("list-clients", "-F", "#{session_name}"), "first")
        self.assertEqual(self.host.current_tab.tmux_window_id, first.tmux_window_id)
        after = await self.bridge.collect_snapshot()
        self.assertEqual([s.name for s in after.sessions], ["second", "first"])
        self.assertEqual([s.name for s in after.sessions if s.iterm_attached], ["first"])
        self.assert_keyboard_released()

    async def test_switching_away_discards_retry_for_a_missing_window(self):
        self.lose_open = True
        await self.chord("c")
        self.assert_keyboard_released()
        self.assertEqual(len(self.created), 1)
        missed = self.created[0]
        self.assertIn(missed, self.nav.get_flash_message())

        # The user changed the active tmux window before pressing Ctrl+b c again.
        self.tmux("select-window", "-t", self.host.current_tab.tmux_window_id)
        self.lose_open = False
        await self.chord("c")
        self.assert_keyboard_released()
        self.assertEqual(len(self.created), 2)
        self.assertNotEqual(self.host.current_tab.tmux_window_id, missed)
        self.assertEqual(self.host.current_tab.tmux_window_id, self.created[1])
        self.assertIn(missed, self.tmux("list-windows", "-t", "first", "-F", "#{window_id}").splitlines())
