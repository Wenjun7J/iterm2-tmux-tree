"""Exercise click -> HTTP -> native activation -> seen with isolated tmux and notifier."""

import asyncio
import functools
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from iterm2_tmux_tree.bridge import TmuxTreeBridge
from iterm2_tmux_tree import notification_ipc as ipc, notifications
from iterm2_tmux_tree.server import TreeHttpServer
from test_bridge import FakeApp, FakeIterm2Module, FakeSession, FakeTab, FakeWindow


@unittest.skipUnless(shutil.which("tmux"), "Requires tmux")
class TestNotificationFlow(unittest.IsolatedAsyncioTestCase):
    async def test_current_window_click_focuses_origin_pane_and_withdraws_banner(self):
        temporary = tempfile.TemporaryDirectory(prefix="tree-notify-flow-", dir="/tmp")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        socket = root / "tmux.sock"
        command = [shutil.which("tmux"), "-S", str(socket), "-f", "/dev/null"]

        def tmux(*args):
            return subprocess.check_output([*command, *args], text=True).strip()

        tmux("new-session", "-d", "-s", "synthetic", "sleep 60")
        self.addCleanup(lambda: subprocess.run([*command, "kill-server"], capture_output=True))
        pane1 = tmux("display-message", "-p", "#{pane_id}")
        pane2 = tmux("split-window", "-h", "-P", "-F", "#{pane_id}", "sleep 60")
        window_id = tmux("display-message", "-p", "#{window_id}")
        tmux("select-pane", "-t", pane1)
        group = "agent-notify-synthetic-flow"
        tmux("set-option", "-w", "-t", window_id, "@agent_notify_groups", json.dumps([group]))
        removed = root / "removed.jsonl"
        notifier = root / "notifier.py"
        notifier.write_text(f"#!{sys.executable}\nimport json,sys\n"
                            f"with open({str(removed)!r}, 'a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')\n")
        notifier.chmod(0o755)
        driver = root / "ack.py"
        driver.write_text(
            "import importlib.util\n"
            f"spec=importlib.util.spec_from_file_location('notify_test', {notifications.__file__!r})\n"
            "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            f"m.NOTIFIER={str(notifier)!r}\nm.__file__={str(driver)!r}\n"
            f"m.LOG=m.Path({str(root / 'handler.log')!r})\nm.main()\n"
        )

        class Connection:
            connection_id = "isolated-local"

            async def async_send_command(self, text):
                if text.startswith("run-shell"):
                    # Keep the real tmux command parser/quoting, but substitute only
                    # the acknowledgement executable so no real desktop API is used.
                    original = r"\$HOME/.config/tmux/agent-notify.py"
                    if original not in text:
                        raise AssertionError("Unexpected acknowledgement command")
                    text = text.replace(original, str(driver))
                process = await asyncio.create_subprocess_exec(
                    *command, "source-file", "-", stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(process.communicate((text + "\n").encode()), 5)
                if process.returncode:
                    raise RuntimeError(stderr.decode())
                return stdout.decode()

            async def async_set_tmux_window_visible(self, window_id, visible):
                pass

        first = FakeSession("first", {"tmuxWindowPane": pane1})
        second = FakeSession("second", {"tmuxWindowPane": pane2})
        tab = FakeTab("tab", "isolated-local", window_id, [first, second], current_session=first)
        connection = Connection()
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(
            FakeApp([FakeWindow([tab])]), [connection]))
        bridge._unread_panes.add((connection.connection_id, pane2))

        async def activate(payload):
            result = await bridge.activate_notification(**payload)
            server.update_state((await bridge.collect_snapshot()).to_dict())
            return result

        token = ipc.new_token()
        endpoint = root / "endpoint.json"
        server = TreeHttpServer(html_path=Path(__file__), action_handler=activate,
                                notification_handler=activate, notification_token=token)
        await server.start()
        self.addAsyncCleanup(server.stop)
        ipc.publish_endpoint(server.port, token, endpoint)
        local = notifications.Tmux(str(socket))
        identity = local.server_id()
        with patch.object(notifications, "open_in_tree", functools.partial(ipc.open_in_tree, path=endpoint)), \
                patch.object(notifications, "LOG", root / "click.log"):
            await asyncio.to_thread(local.open_window, window_id, pane_id=pane2, expected_server_id=identity)
        self.assertEqual(len(first.activated_calls), 0)
        self.assertEqual(len(second.activated_calls), 1)
        self.assertEqual(tmux("display-message", "-p", "#{pane_id}"), pane2)
        self.assertEqual(tmux("show-options", "-wqv", "-t", window_id, "@agent_notify_groups"), "")
        self.assertNotIn((connection.connection_id, pane2), bridge._unread_panes)
        self.assertEqual(server._state["total_attention_windows"], 0)
        self.assertEqual([json.loads(line) for line in removed.read_text().splitlines()], [["-remove", group]])
        await bridge.activate_target(connection_id=connection.connection_id, session_id="$0",
                                     window_id=window_id, pane_id=pane2)
        self.assertEqual(len(removed.read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
