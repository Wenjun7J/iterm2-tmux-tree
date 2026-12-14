"""Unit tests for the pure-stdlib asyncio HTTP + SSE Toolbelt server."""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from iterm2_tmux_tree.server import MAX_SSE_STREAMS, TreeHttpServer


async def _raw_http_request(
    port: int,
    method: str,
    path: str,
    body: bytes = b"",
    extra_headers: str = "",
    host_header: str | None = None,
) -> tuple[int, str, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        host = host_header if host_header is not None else f"127.0.0.1:{port}"
        req = (
            f"{method} {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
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

    def _auth_header(self) -> str:
        return f"X-Tmux-Tree-Token: {self.server.ui_token}\r\n"

    async def test_index_health_and_tree_endpoints(self) -> None:
        self.assertEqual(
            self.server.url, f"http://127.0.0.1:{self.server.port}/?token={self.server.ui_token}"
        )
        code, headers, body = await _raw_http_request(self.server.port, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers)
        self.assertIn(b"Tmux Tree", body)
        self.assertIn(b'name="referrer" content="no-referrer"', body)
        self.assertIn(b"X-Tmux-Tree-Token", body)

        self.server.update_state(
            {"source": "tmux-cc", "version": "0.2.17", "total_sessions": 2, "sessions": [{"name": "secret"}]}
        )
        health_code, _, health_body = await _raw_http_request(self.server.port, "GET", "/api/health")
        self.assertEqual(health_code, 200)
        health_data = json.loads(health_body.decode("utf-8"))
        self.assertEqual(health_data, {"ok": True, "version": "0.2.17"})

        code2, _, body2 = await _raw_http_request(
            self.server.port,
            "GET",
            "/api/tree",
            extra_headers=self._auth_header(),
        )
        self.assertEqual(code2, 200)
        data = json.loads(body2.decode("utf-8"))
        self.assertEqual(data["source"], "tmux-cc")
        self.assertEqual(data["total_sessions"], 2)

        unauth_tree, _, _ = await _raw_http_request(self.server.port, "GET", "/api/tree")
        self.assertEqual(unauth_tree, 403)

    async def test_rejects_dns_rebinding_host_headers(self) -> None:
        for method, path in (
            ("GET", "/"),
            ("GET", "/api/health"),
            ("GET", f"/api/tree?token={self.server.ui_token}"),
            ("GET", f"/api/events?token={self.server.ui_token}"),
            ("POST", "/api/action"),
        ):
            code, _, _ = await _raw_http_request(
                self.server.port,
                method,
                path,
                body=b'{"action":"refresh"}' if method == "POST" else b"",
                extra_headers=self._auth_header(),
                host_header="attacker.invalid",
            )
            self.assertEqual(code, 403, f"Expected 403 for {method} {path} with invalid Host")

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
            extra_headers="Content-Type: application/json\r\n" + self._auth_header(),
        )
        self.assertEqual(post_code, 200)
        self.assertEqual(json.loads(post_body.decode("utf-8"))["echo"], "activate")
        self.assertEqual(self.received_actions[-1]["window_id"], "@2")

    async def test_action_post_and_validation(self) -> None:
        payload = json.dumps({"action": "activate", "session_id": "$0"}).encode("utf-8")
        exact_origin = f"Origin: http://127.0.0.1:{self.server.port}\r\n"
        code, _, body = await _raw_http_request(
            self.server.port,
            "POST",
            "/api/action",
            body=payload,
            extra_headers="Content-Type: application/json\r\n" + exact_origin + self._auth_header(),
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["echo"], "activate")
        self.assertEqual(len(self.received_actions), 1)

        # Reject missing token even when Origin is absent.
        no_token_code, _, _ = await _raw_http_request(
            self.server.port,
            "POST",
            "/api/action",
            body=payload,
            extra_headers="Content-Type: application/json\r\n",
        )
        self.assertEqual(no_token_code, 403)

        # Reject query token on POST /api/action (header required).
        query_only_code, _, _ = await _raw_http_request(
            self.server.port,
            "POST",
            f"/api/action?token={self.server.ui_token}",
            body=payload,
            extra_headers="Content-Type: application/json\r\n",
        )
        self.assertEqual(query_only_code, 403)

        # Reject wrong token.
        wrong_token_code, _, _ = await _raw_http_request(
            self.server.port,
            "POST",
            "/api/action",
            body=payload,
            extra_headers="Content-Type: application/json\r\nX-Tmux-Tree-Token: deadbeef\r\n",
        )
        self.assertEqual(wrong_token_code, 403)

        # Reject invalid JSON (when authenticated).
        bad_code, _, _ = await _raw_http_request(
            self.server.port,
            "POST",
            "/api/action",
            body=b"{bad-json",
            extra_headers=self._auth_header(),
        )
        self.assertEqual(bad_code, 400)

        # Reject non-exact Origin headers (remote host, other loopback port, localhost alias).
        for bad_origin in (
            "https://evil.example",
            "http://127.0.0.1:9999",
            f"http://localhost:{self.server.port}",
        ):
            forbid_code, _, _ = await _raw_http_request(
                self.server.port,
                "POST",
                "/api/action",
                body=payload,
                extra_headers=f"Origin: {bad_origin}\r\n" + self._auth_header(),
            )
            self.assertEqual(forbid_code, 403, f"Expected 403 for Origin {bad_origin}")

    async def test_stalled_action_is_cancelled_and_releases_following_actions(self) -> None:
        lock = asyncio.Lock()

        async def handle(payload):
            async with lock:
                if payload["action"] == "reorder_sessions":
                    await asyncio.Event().wait()
                return {"ok": True}

        self.server._action_handler = handle
        with patch("iterm2_tmux_tree.server.ACTION_TIMEOUT_SECONDS", 0.05):
            with self.assertLogs("iterm2_tmux_tree.server", level="WARNING") as logs:
                status, _, body = await _raw_http_request(
                    self.server.port, "POST", "/api/action",
                    b'{"action":"reorder_sessions"}', self._auth_header()
                )
            self.assertEqual(status, 504)
            self.assertIn("timed out", json.loads(body)["error"])
            self.assertIn("reorder_sessions", logs.output[0])
            self.assertFalse(lock.locked())
            status, _, _ = await _raw_http_request(
                self.server.port, "POST", "/api/action", b'{"action":"activate"}', self._auth_header()
            )
            self.assertEqual(status, 200)

    async def test_sse_stream_requires_token_and_pushes_updates(self) -> None:
        unauth_code, _, _ = await _raw_http_request(self.server.port, "GET", "/api/events")
        self.assertEqual(unauth_code, 403)

        reader, writer = await asyncio.open_connection("127.0.0.1", self.server.port)
        try:
            writer.write(
                (
                    f"GET /api/events?token={self.server.ui_token} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.server.port}\r\n\r\n"
                ).encode("ascii")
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

    async def test_overflow_streams_release_http_slots_and_can_rejoin(self) -> None:
        async def subscribe():
            reader, writer = await asyncio.open_connection("127.0.0.1", self.server.port)
            self.addCleanup(writer.close)
            writer.write((
                f"GET /api/events?token={self.server.ui_token} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.server.port}\r\n\r\n"
            ).encode("ascii"))
            await writer.drain()
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=1)
            self.assertIn(b"text/event-stream", headers)
            self.assertTrue((await asyncio.wait_for(reader.readuntil(b"\n\n"), 1)).startswith(b"data: "))
            return reader, writer

        self.assertLessEqual(MAX_SSE_STREAMS, 4)
        streams = [await subscribe() for _ in range(MAX_SSE_STREAMS)]
        for seq in range(2):
            self.server.update_state({"seq": seq})
            status, headers, body = await asyncio.wait_for(_raw_http_request(
                self.server.port, "GET", "/api/events", extra_headers=self._auth_header()
            ), timeout=1)
            self.assertEqual(status, 200)
            self.assertIn("text/event-stream", headers)
            self.assertIn("Connection: close", headers)
            self.assertEqual(body, b'retry: 500\ndata: {"seq":%d}\n\n' % seq)
            self.assertEqual(len(self.server._subscribers), MAX_SSE_STREAMS)

        status, _, _ = await _raw_http_request(
            self.server.port, "POST", "/api/action", b'{"action":"activate"}', self._auth_header()
        )
        self.assertEqual(status, 200)
        streams[0][1].close()
        await streams[0][1].wait_closed()
        # Reclaim a slot without waiting for the 15-second heartbeat.
        reader, _ = await subscribe()
        self.server.update_state({"seq": 3})
        self.assertEqual(await asyncio.wait_for(reader.readuntil(b"\n\n"), 1), b'data: {"seq":3}\n\n')

    async def test_stop_terminates_stuck_sse_clients_promptly(self) -> None:
        _reader, writer = await asyncio.open_connection("127.0.0.1", self.server.port)
        try:
            writer.write(
                (
                    f"GET /api/events?token={self.server.ui_token} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.server.port}\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()

            # Wait until the server registers the SSE subscriber.
            for _ in range(50):
                if self.server._sse_writers:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(self.server._sse_writers)

            # Flood broadcasts without reading from the client socket so queue & buffers fill.
            big_blob = "x" * 262144
            for i in range(12):
                self.server.update_state({"source": "tmux-cc", "seq": i, "blob": big_blob})
            await asyncio.sleep(0.05)

            await asyncio.wait_for(self.server.stop(), timeout=1.0)
            self.assertFalse(self.server._sse_writers)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
