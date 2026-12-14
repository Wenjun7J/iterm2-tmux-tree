"""Native WebKit regression for the shared HTTP/1.1 connection limit on macOS."""

import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

from iterm2_tmux_tree.models import PaneNode, SessionNode, TreeSnapshot, WindowNode
from iterm2_tmux_tree.server import TreeHttpServer


@unittest.skipUnless(sys.platform == "darwin", "Requires macOS WebKit")
class TestWebKitSidebars(unittest.IsolatedAsyncioTestCase):
    async def test_eight_sidebars_can_activate_and_receive_subsequent_updates(self):
        root = Path(__file__).resolve().parent
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        binary = Path(temp.name) / "sidebar-test"
        compiler = await asyncio.create_subprocess_exec(
            "clang", "-fobjc-arc", "-framework", "Cocoa", "-framework", "WebKit",
            str(root / "fixtures" / "sidebar_webkit.m"), "-o", str(binary),
        )
        try:
            self.assertEqual(await asyncio.wait_for(compiler.wait(), timeout=60), 0)
        finally:
            if compiler.returncode is None:
                compiler.kill()
                await compiler.wait()

        pane = PaneNode("%230", 0, "@227", "$0", "zsh", "/tmp", "shell", "shell")
        window = WindowNode("@227", 1, "$0", "revision-0", panes=[pane])
        session = SessionNode("$0", "demo", connection_id="local", windows=[window])
        tree = TreeSnapshot("tmux-cc", total_sessions=1, sessions=[session])
        clicks = []

        async def activate(payload):
            clicks.append(payload)
            window.name = f"revision-{len(clicks)}"
            server.update_state(tree.to_dict())
            return {"ok": True}

        server = TreeHttpServer(
            html_path=root.parent / "iterm2_tmux_tree" / "web" / "index.html",
            action_handler=activate, initial_payload=tree.to_dict(),
        )
        await server.start()
        self.addAsyncCleanup(server.stop)
        webkit = await asyncio.create_subprocess_exec(str(binary), stdin=asyncio.subprocess.PIPE)
        try:
            await asyncio.wait_for(webkit.communicate((server.url + "\n").encode()), timeout=60)
        finally:
            if webkit.returncode is None:
                webkit.kill()
                await webkit.wait()
        self.assertEqual(webkit.returncode, 0)
        self.assertEqual(clicks, [{
            "action": "activate", "connection_id": "local", "session_id": "$0",
            "window_id": "@227", "pane_id": "%230",
        }] * 2)
