"""Notification handoff must be authenticated, discoverable and safe to fall back."""

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from iterm2_tmux_tree import notification_ipc as ipc
from iterm2_tmux_tree import notifications
from iterm2_tmux_tree.server import TreeHttpServer


class TestNotificationEndpoint(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tree-notification-endpoint-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "endpoint.json"
        self.token = ipc.new_token()
        self.calls = []
        self.result = {"handled": True, "ok": True}

        async def handle(payload):
            self.calls.append(payload)
            return self.result

        self.server = TreeHttpServer(html_path=Path(__file__), action_handler=handle,
                                     notification_handler=handle, notification_token=self.token)
        await self.server.start()
        self.addAsyncCleanup(self.server.stop)
        ipc.publish_endpoint(self.server.port, self.token, self.path)

    async def test_handoff_uses_published_port_and_includes_server_and_pane(self):
        result = await asyncio.to_thread(ipc.open_in_tree, "a" * 32, "@7", "%9", path=self.path)
        self.assertEqual(result, self.result)
        self.assertEqual(self.calls, [{"server_id": "a" * 32, "window_id": "@7", "pane_id": "%9"}])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        ipc.remove_endpoint(ipc.new_token(), self.path)
        self.assertTrue(self.path.exists())
        ipc.remove_endpoint(self.token, self.path)
        self.assertFalse(self.path.exists())

    async def test_wrong_token_does_not_dispatch_and_allows_fallback(self):
        ipc.publish_endpoint(self.server.port, ipc.new_token(), self.path)
        result = await asyncio.to_thread(ipc.open_in_tree, "a" * 32, "@7", path=self.path)
        self.assertIsNone(result)
        self.assertEqual(self.calls, [])

    async def test_unmatched_server_allows_fallback_but_failed_activation_does_not(self):
        self.result = {"handled": False, "ok": False}
        self.assertIsNone(await asyncio.to_thread(ipc.open_in_tree, "a" * 32, "@7", path=self.path))
        self.result = {"handled": True, "ok": False, "error": "Pane disappeared"}
        self.assertEqual(await asyncio.to_thread(ipc.open_in_tree, "a" * 32, "@7", path=self.path), self.result)

    async def test_missing_or_stale_endpoint_and_uncertain_timeout(self):
        self.assertIsNone(ipc.open_in_tree("a" * 32, "@7", path=self.path.with_name("missing")))
        connection = MagicMock()
        with patch.object(ipc.http.client, "HTTPConnection", return_value=connection):
            connection.connect.side_effect = ConnectionRefusedError
            self.assertIsNone(ipc.open_in_tree("a" * 32, "@7", path=self.path))
            connection.connect.side_effect = None
            connection.getresponse.side_effect = TimeoutError
            result = ipc.open_in_tree("a" * 32, "@7", path=self.path)
            self.assertTrue(result["handled"])
            self.assertFalse(result["ok"])


class TestNotificationClick(unittest.TestCase):
    def test_successful_tree_handoff_does_not_use_legacy_navigation(self):
        tmux = notifications.Tmux("/synthetic/socket")
        with patch.object(tmux, "server_id", return_value="a" * 32), \
                patch.object(notifications, "open_in_tree", return_value={"handled": True, "ok": True}) as open_tree, \
                patch.object(tmux, "run") as run:
            tmux.open_window("@7", pane_id="%9", expected_server_id="a" * 32)
        open_tree.assert_called_once_with("a" * 32, "@7", "%9")
        run.assert_not_called()

    def test_tree_failure_and_old_server_generation_do_not_switch_or_ack(self):
        tmux = notifications.Tmux("/synthetic/socket")
        with patch.object(tmux, "server_id", return_value="a" * 32), \
                patch.object(notifications, "open_in_tree", return_value={"handled": True, "ok": False}) as open_tree, \
                patch.object(notifications, "log_line"), patch.object(tmux, "run") as run:
            tmux.open_window("@7", expected_server_id="b" * 32)
            open_tree.assert_not_called()
            tmux.open_window("@7", expected_server_id="a" * 32)
            open_tree.assert_called_once()
        run.assert_not_called()
