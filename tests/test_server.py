"""Unit tests for the pure-stdlib asyncio HTTP + SSE Toolbelt server."""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from typing import Any, Dict, List

from iterm2_tmux_tree.server import TreeHttpServer


async def _raw_http_request(
    port: int,
    method: str,
    path: str,
    body: bytes = b"",
    extra_headers: str = "",
) -> tuple[int, str, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        req = (
            f"{method} {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"{extra_headers}"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii") + body
        writer.write(req)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=5.0)
    finally:
        writer.close()
        await writer.wait_closed()

    head, _, payload = raw.partition(b"\r\n\r\n")
    status_line = head.decode("iso-8859-1").splitlines()[0]
    status_code = int(status_line.split(" ")[1])
    return status_code, head.decode("iso-8859-1"), payload


class TestServer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.received_actions: List[Dict[str, Any]] = []
        html_path = Path(__file__).resolve().parent.parent / "iterm2_tmux_tree" / "web" / "index.html"

        async def _handle_action(payload: Dict[str, Any]) -> Dict[str, Any]:
            self.received_actions.append(payload)
            return {"ok": True, "echo": payload["action"]}

        self.server = TreeHttpServer(html_path=html_path, action_handler=_handle_action)
        await self.server.start()

    async def asyncTearDown(self) -> None:
        await self.server.stop()

    async def test_index_and_tree_endpoints(self) -> None:
        code, headers, body = await _raw_http_request(self.server.port, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers)
        self.assertIn(b"Tmux Tree", body)

        self.server.update_state({"source": "tmux-cc", "total_sessions": 2, "sessions": []})
        code2, _, body2 = await _raw_http_request(self.server.port, "GET", "/api/tree")
        self.assertEqual(code2, 200)
        data = json.loads(body2.decode("utf-8"))
        self.assertEqual(data["source"], "tmux-cc")
        self.assertEqual(data["total_sessions"], 2)

    async def test_index_html_avoids_focus_rerender_click_trap(self) -> None:
        code, _headers, body = await _raw_http_request(self.server.port, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b'id="treeContainer" class="tree-scroll">', body)
        self.assertNotIn(b"webviewHasKeyFocus", body)
        self.assertIn(b"pendingSnapshotRender", body)
        self.assertIn(b"isPointerHeld", body)

    async def test_index_html_uses_private_session_drag_mime_type(self) -> None:
        code, _headers, body = await _raw_http_request(self.server.port, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"application/x-tmux-tree-session", body)
        self.assertNotIn(b'setData("text/plain"', body)
        self.assertNotIn(b"setData('text/plain'", body)

    async def test_index_html_coalesces_activate_clicks_and_supports_action_query(self) -> None:
        code, _headers, body = await _raw_http_request(self.server.port, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"queuedActivateTarget", body)
        self.assertIn(b"AbortController", body)
        self.assertIn(b"clearStaleDragState", body)

        payload = json.dumps({"action": "activate", "window_id": "@2"}).encode("utf-8")
        post_code, _, post_body = await _raw_http_request(
            self.server.port,
            "POST",
            "/api/action?_=42",
            body=payload,
            extra_headers="Content-Type: application/json\r\n",
        )
        self.assertEqual(post_code, 200)
        self.assertEqual(json.loads(post_body.decode("utf-8"))["echo"], "activate")
        self.assertEqual(self.received_actions[-1]["window_id"], "@2")

    async def test_action_post_and_validation(self) -> None:
        payload = json.dumps({"action": "activate", "session_id": "$0"}).encode("utf-8")
        code, _, body = await _raw_http_request(
            self.server.port,
            "POST",
            "/api/action",
            body=payload,
            extra_headers="Content-Type: application/json\r\n",
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["echo"], "activate")
        self.assertEqual(len(self.received_actions), 1)

        # Reject invalid JSON.
        bad_code, _, _ = await _raw_http_request(
            self.server.port, "POST", "/api/action", body=b"{bad-json"
        )
        self.assertEqual(bad_code, 400)

        # Reject non-localhost Origin header.
        forbid_code, _, _ = await _raw_http_request(
            self.server.port,
            "POST",
            "/api/action",
            body=payload,
            extra_headers="Origin: https://evil.example\r\n",
        )
        self.assertEqual(forbid_code, 403)

    async def test_sse_stream_pushes_initial_and_updated_state(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.server.port)
        try:
            writer.write(
                f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{self.server.port}\r\n\r\n".encode(
                    "ascii"
                )
            )
            await writer.drain()

            header_block = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3.0)
            self.assertIn(b"text/event-stream", header_block)

            first_event = await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout=3.0)
            self.assertTrue(first_event.startswith(b"data: "))

            self.server.update_state({"source": "tmux-cc", "total_sessions": 5, "sessions": []})
            second_event = await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout=3.0)
            parsed = json.loads(second_event.decode("utf-8").removeprefix("data: ").strip())
            self.assertEqual(parsed["total_sessions"], 5)
        finally:
            writer.close()
            await writer.wait_closed()


if __name__ == "__main__":
    unittest.main()
