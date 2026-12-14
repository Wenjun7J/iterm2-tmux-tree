"""Notification routing and acknowledgement must stay within the target connection."""

import unittest
from unittest.mock import AsyncMock

from iterm2_tmux_tree.bridge import TmuxTreeBridge
from iterm2_tmux_tree.parser import LIST_PANES_FIELDS, SEP
from test_bridge import FakeApp, FakeIterm2Module, FakeSession, FakeTab, FakeTmuxConnection, FakeWindow


def pane_output(window="@7", pane="%7"):
    values = {"session_id": "$0", "session_name": "synthetic", "window_id": window,
              "pane_id": pane, "pane_active": "1", "pane_current_command": "codex"}
    return SEP.join(values.get(field[2:-1], "") for field in LIST_PANES_FIELDS)


class TestNotificationActivation(unittest.IsolatedAsyncioTestCase):
    def connection(self, name, identity, session):
        conn = FakeTmuxConnection(
            name, attached_session="$0", panes_output=pane_output(), server_id=identity
        )
        groups = ['["agent-notify-test"]']

        def on_command(command):
            if command.startswith("show-options -wqv"):
                return groups[0]
            if command.startswith("run-shell"):
                self.assertTrue(session.activated_calls, "Must focus before acknowledging")
                groups[0] = ""
                return ""
            return None

        conn.on_command = on_command
        return conn

    async def test_same_ids_and_socket_metadata_on_two_servers_route_by_uuid(self):
        local = FakeSession("local-pane", {"tmuxWindowPane": 7})
        remote = FakeSession("remote-pane", {"tmuxWindowPane": 7})
        local_tab = FakeTab("local-tab", "local", "@7", [local])
        remote_tab = FakeTab("remote-tab", "ssh", "@7", [remote])
        app = FakeApp([FakeWindow([local_tab, remote_tab], current_tab=local_tab)])
        local_conn = self.connection("local", "a" * 32, local)
        remote_conn = self.connection("ssh", "b" * 32, remote)
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [local_conn, remote_conn]))
        bridge._unread_panes.add(("ssh", "%7"))
        before = AsyncMock()
        result = await bridge.activate_notification(server_id="b" * 32, window_id="@7", pane_id="%7",
                                                    before_activate=before)
        self.assertTrue(result["handled"])
        self.assertTrue(result["ok"])
        before.assert_awaited_once()
        self.assertEqual(len(local.activated_calls), 0)
        self.assertEqual(len(remote.activated_calls), 1)
        self.assertFalse(any(c.startswith(("select-", "run-shell", "switch-client")) for c in local_conn.commands))
        self.assertTrue(any(c.startswith("run-shell") and "seen @7" in c for c in remote_conn.commands))
        # Verify server-ID probe used separate commands (never `;`-chained) with no reply shift.
        self.assertFalse(any(" ; " in c for c in local_conn.commands + remote_conn.commands))
        self.assertEqual(local_conn._queued_replies, [])
        self.assertEqual(remote_conn._queued_replies, [])
        self.assertNotIn(("ssh", "%7"), bridge._unread_panes)
        snapshot = await bridge.collect_snapshot()
        self.assertEqual(snapshot.total_sessions, 2)
        self.assertEqual({s.connection_id for s in snapshot.sessions}, {"local", "ssh"})

    async def test_already_current_window_explicitly_acks_once_without_a_change_hook(self):
        pane = FakeSession("pane", {"tmuxWindowPane": 7})
        tab = FakeTab("tab", "local", "@7", [pane])
        conn = self.connection("local", "a" * 32, pane)
        app = FakeApp([FakeWindow([tab])])
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))
        for _ in range(2):
            result = await bridge.activate_target(connection_id="local", session_id="$0", window_id="@7", pane_id="%7")
            self.assertTrue(result["ok"])
        self.assertEqual(sum(c.startswith("run-shell") for c in conn.commands), 1)

    async def test_unmatched_server_or_missing_pane_never_acks(self):
        pane = FakeSession("pane", {"tmuxWindowPane": 7})
        tab = FakeTab("tab", "local", "@7", [pane])
        conn = self.connection("local", "a" * 32, pane)
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(FakeApp([FakeWindow([tab])]), [conn]))
        before = AsyncMock()
        result = await bridge.activate_notification(server_id="b" * 32, window_id="@7", before_activate=before)
        self.assertFalse(result["handled"])
        result = await bridge.activate_notification(server_id="a" * 32, window_id="@7", pane_id="%999",
                                                    before_activate=before)
        self.assertTrue(result["handled"])
        self.assertFalse(result["ok"])
        before.assert_not_awaited()
        self.assertFalse(pane.activated_calls)
        self.assertFalse(any(c.startswith("run-shell") for c in conn.commands))

    async def test_failed_native_materialization_keeps_notification_unread(self):
        pane = FakeSession("pane", {"tmuxWindowPane": 7})
        conn = self.connection("local", "a" * 32, pane)
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(FakeApp([FakeWindow([])]), [conn]))
        bridge._wait_for_target = AsyncMock(return_value=(None, None))
        bridge._unread_panes.add(("local", "%7"))
        with self.assertRaisesRegex(RuntimeError, "acknowledgement skipped"):
            await bridge.activate_notification(server_id="a" * 32, window_id="@7", pane_id="%7")
        self.assertIn(("local", "%7"), bridge._unread_panes)
        self.assertFalse(any(c.startswith(("run-shell", "select-window")) for c in conn.commands))

    async def test_verified_local_notification_avoids_stalled_control_channel_and_rechecks_uuid(self):
        pane = FakeSession("pane", {"tmuxWindowPane": 7})
        tab = FakeTab("tab", "local", "@7", [pane])
        conn = self.connection("local", "a" * 32, pane)
        conn.owning_session = FakeSession("gateway", {"tty": "/dev/ttys001"})
        conn.async_send_command = AsyncMock(side_effect=AssertionError("Unexpected control command"))
        server_id = "a" * 32
        calls = []

        async def run_local(args):
            calls.append(args)
            if args[0] == "list-clients":
                return SEP.join(("/dev/ttys001", "1", "client", "$0", server_id, "9", "/tmp/tmux"))
            return pane_output() if args[0] == "list-panes" else ""

        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([FakeWindow([tab])]), [conn]),
            local_run_fn=run_local,
        )
        result = await bridge.activate_notification(server_id=server_id, window_id="@7")
        self.assertTrue(result["ok"])
        self.assertIn(["select-window", "-t", "$0:@7"], calls)
        calls.clear()

        async def restart():
            nonlocal server_id
            server_id = "b" * 32

        result = await bridge.activate_notification(server_id=server_id, window_id="@7", before_activate=restart)
        self.assertFalse(result["ok"])
        self.assertEqual([args[0] for args in calls], ["list-clients", "list-panes", "list-clients"])
        self.assertEqual(len(pane.activated_calls), 1)
        conn.async_send_command.assert_not_awaited()

    async def test_closed_requested_connection_does_not_fall_back_to_another_server(self):
        pane = FakeSession("pane", {"tmuxWindowPane": 7})
        conn = self.connection("local", "a" * 32, pane)
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(FakeApp([FakeWindow([])]), [conn]))
        result = await bridge.activate_target(connection_id="gone-ssh", session_id="$0", window_id="@7")
        self.assertFalse(result["ok"])
        self.assertFalse(conn.commands)

    async def test_server_restart_between_resolution_and_activation_is_rejected(self):
        pane = FakeSession("pane", {"tmuxWindowPane": 7})
        tab = FakeTab("tab", "local", "@7", [pane])
        conn = self.connection("local", "a" * 32, pane)
        old_command = conn.on_command
        identity_reads = 0

        def on_command(command):
            nonlocal identity_reads
            if command == "show-options -gqv @iterm2_tmux_tree_server_id":
                identity_reads += 1
                return ("a" if identity_reads == 1 else "b") * 32
            return old_command(command)

        conn.on_command = on_command
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(FakeApp([FakeWindow([tab])]), [conn]))
        result = await bridge.activate_notification(server_id="a" * 32, window_id="@7", pane_id="%7")
        self.assertTrue(result["handled"])
        self.assertFalse(result["ok"])
        self.assertFalse(pane.activated_calls)
        self.assertFalse(any(c.startswith("run-shell") for c in conn.commands))

    async def test_single_pane_with_delayed_iterm_variable_can_still_activate(self):
        pane = FakeSession("pane", {})
        pane.async_get_variable = AsyncMock(side_effect=RuntimeError("Variable is not ready"))
        tab = FakeTab("tab", "local", "@7", [pane])
        conn = self.connection("local", "a" * 32, pane)
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(FakeApp([FakeWindow([tab])]), [conn]))
        await bridge._focus_and_ack(conn, "local", tab, None, "@7", "%7")
        self.assertEqual(len(pane.activated_calls), 1)
        self.assertTrue(any(c.startswith("run-shell") for c in conn.commands))

    async def test_fake_connection_models_chained_command_reply_desync(self):
        conn = FakeTmuxConnection(
            "local", attached_session="$0", panes_output=pane_output(), server_id="a" * 32
        )
        first = await conn.async_send_command(
            "set-option -gqo @iterm2_tmux_tree_server_id " + ("f" * 32)
            + " ; show-options -gqv @iterm2_tmux_tree_server_id"
        )
        # First reply belongs to set-option (""), leaving the UUID reply queued for the next command.
        self.assertEqual(first, "")
        shifted = await conn.async_send_command("list-panes -a -F '#{pane_id}'")
        self.assertEqual(shifted, "a" * 32)
