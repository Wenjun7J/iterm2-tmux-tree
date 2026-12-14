"""Zero-dependency localhost HTTP + SSE server for the iTerm2 Toolbelt WebView."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from http import HTTPStatus
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, Set, Tuple
from urllib.parse import parse_qs, urlsplit

MAX_BODY_BYTES = 64 * 1024
MAX_HEADER_BYTES = 16 * 1024
SSE_KEEPALIVE_SECONDS = 15.0
# All iTerm2 WebViews share six HTTP/1.1 connections to this origin. Leave
# room for actions and for loading another sidebar even with many windows.
MAX_SSE_STREAMS = 4
# Allow the bridge's six-second deadline to fire first, and return an error
# before the WebView aborts the request at eight seconds.
ACTION_TIMEOUT_SECONDS = 7.0

logger = logging.getLogger(__name__)

ActionHandler = Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]


class TreeHttpServer:
    """Lightweight pure-stdlib asyncio HTTP/1.1 + SSE server bound to 127.0.0.1."""

    def __init__(
        self,
        *,
        html_path: Path,
        action_handler: ActionHandler,
        initial_payload: Optional[Dict[str, Any]] = None,
        notification_handler: Optional[ActionHandler] = None,
        notification_token: Optional[str] = None,
        ui_token: Optional[str] = None,
    ) -> None:
        self._html_path = html_path
        self._action_handler = action_handler
        self._notification_handler = notification_handler
        self._notification_token = notification_token
        self._ui_token: str = ui_token or secrets.token_hex(32)
        self._state: Dict[str, Any] = initial_payload or {
            "source": "none",
            "connection_ids": [],
            "total_sessions": 0,
            "working_sessions": 0,
            "attention_sessions": 0,
            "total_attention_windows": 0,
            "sessions": [],
            "timestamp": 0.0,
            "message": "Initializing tmux tree...",
        }
        self._state_json: str = json.dumps(self._state, separators=(",", ":"))
        self._subscribers: Set[asyncio.Queue[str]] = set()
        self._sse_writers: Dict[asyncio.StreamWriter, asyncio.StreamReader] = {}
        self._server: Optional[asyncio.AbstractServer] = None
        self._port: int = 0

    @property
    def port(self) -> int:
        return self._port

    @property
    def ui_token(self) -> str:
        return self._ui_token

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}/?token={self._ui_token}"

    async def start(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        fallback_ephemeral: bool = False,
    ) -> None:
        try:
            self._server = await asyncio.start_server(self._handle_client, host=host, port=port)
        except OSError:
            if not fallback_ephemeral or port == 0:
                raise
            self._server = await asyncio.start_server(self._handle_client, host=host, port=0)
        sockets = self._server.sockets or []
        if not sockets:
            raise RuntimeError("Server failed to bind a local TCP socket.")
        self._port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait("")
            except asyncio.QueueFull:
                pass
        self._subscribers.clear()
        for writer in list(self._sse_writers):
            try:
                writer.close()
                transport = getattr(writer, "transport", None)
                if transport is not None:
                    transport.abort()
            except Exception:
                pass
        self._sse_writers.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def update_state(self, payload: Dict[str, Any], *, broadcast: bool = True) -> None:
        """Store latest snapshot dict and notify all connected SSE listeners."""
        self._state = payload
        encoded = json.dumps(payload, separators=(",", ":"))
        self._state_json = encoded
        if not broadcast:
            return
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(encoded)
            except asyncio.QueueFull:
                pass

    def _valid_host(self, headers: Dict[str, str]) -> bool:
        host = headers.get("host", "").strip().lower()
        return host in {f"127.0.0.1:{self._port}", f"localhost:{self._port}"}

    def _valid_ui_token(
        self,
        headers: Dict[str, str],
        query: str,
        *,
        allow_query: bool = False,
    ) -> bool:
        candidate = headers.get("x-tmux-tree-token", "")
        if not candidate and allow_query:
            candidate = parse_qs(query).get("token", [""])[0]
        return bool(candidate) and secrets.compare_digest(candidate, self._ui_token)

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            req = await self._read_request(reader)
            if req is None:
                return
            method, path, query, headers, body = req
            if method == "__TOO_LARGE__":
                await self._send_json(writer, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "Payload too large."})
                return

            if not self._valid_host(headers):
                await self._send_json(
                    writer, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Invalid Host header."}
                )
                return

            if method == "GET" and path == "/":
                await self._serve_index(writer)
                return
            if method == "GET" and path == "/api/health":
                await self._send_json(
                    writer,
                    HTTPStatus.OK,
                    {"ok": True, "version": str(self._state.get("version", ""))},
                )
                return
            if method == "GET" and path == "/api/tree":
                if not self._valid_ui_token(headers, query, allow_query=True):
                    await self._send_json(
                        writer, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Unauthorized."}
                    )
                    return
                await self._send_raw(
                    writer,
                    HTTPStatus.OK,
                    self._state_json.encode("utf-8"),
                    "application/json; charset=utf-8",
                )
                return
            if method == "GET" and path == "/api/events":
                if not self._valid_ui_token(headers, query, allow_query=True):
                    await self._send_json(
                        writer, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Unauthorized."}
                    )
                    return
                await self._serve_sse(reader, writer)
                return
            if method == "POST" and path == "/api/action":
                await self._serve_action(writer, headers, body)
                return
            if method == "POST" and path == "/api/notification" and self._notification_handler:
                await self._serve_notification(writer, headers, body)
                return
            if method == "OPTIONS":
                await self._send_raw(writer, HTTPStatus.NO_CONTENT, b"", "text/plain; charset=utf-8")
                return

            await self._send_json(writer, HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found."})
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        except Exception as exc:
            try:
                await self._send_json(
                    writer,
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": str(exc)},
                )
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _read_request(
        self, reader: asyncio.StreamReader
    ) -> Optional[Tuple[str, str, str, Dict[str, str], bytes]]:
        try:
            header_bytes = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), timeout=10.0
            )
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            return None

        if len(header_bytes) > MAX_HEADER_BYTES:
            return ("__TOO_LARGE__", "/", "", {}, b"")

        header_text = header_bytes.decode("iso-8859-1")
        lines = header_text.split("\r\n")
        if not lines or not lines[0]:
            return None

        request_parts = lines[0].split(" ")
        if len(request_parts) < 2:
            return None
        method = request_parts[0].upper()
        parsed = urlsplit(request_parts[1])
        path = parsed.path
        query = parsed.query

        headers: Dict[str, str] = {}
        for line in lines[1:]:
            if not line or ":" not in line:
                continue
            key, val = line.split(":", 1)
            headers[key.strip().lower()] = val.strip()

        body = b""
        content_len_str = headers.get("content-length")
        if content_len_str:
            try:
                content_len = int(content_len_str)
            except ValueError:
                return None
            if content_len < 0 or content_len > MAX_BODY_BYTES:
                return ("__TOO_LARGE__", path, query, headers, b"")
            if content_len > 0:
                body = await asyncio.wait_for(reader.readexactly(content_len), timeout=10.0)

        return (method, path, query, headers, body)

    async def _serve_index(self, writer: asyncio.StreamWriter) -> None:
        html_bytes = self._html_path.read_bytes()
        await self._send_raw(writer, HTTPStatus.OK, html_bytes, "text/html; charset=utf-8")

    async def _serve_action(
        self,
        writer: asyncio.StreamWriter,
        headers: Dict[str, str],
        body: bytes,
    ) -> None:
        origin = headers.get("origin", "")
        if origin and origin != f"http://127.0.0.1:{self._port}":
            await self._send_json(writer, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Invalid origin."})
            return
        if not self._valid_ui_token(headers, "", allow_query=False):
            await self._send_json(writer, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Unauthorized."})
            return

        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except ValueError:
            await self._send_json(writer, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body."})
            return

        if not isinstance(payload, dict) or not isinstance(payload.get("action"), str):
            await self._send_json(writer, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing action field."})
            return

        try:
            result = await asyncio.wait_for(self._action_handler(payload), timeout=ACTION_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("Sidebar action timed out (action=%r)", payload["action"])
            await self._send_json(
                writer, HTTPStatus.GATEWAY_TIMEOUT,
                {"ok": False, "error": "Action timed out. Check the tree before retrying."},
            )
            return
        status = HTTPStatus.OK if result.get("ok", True) else HTTPStatus.BAD_REQUEST
        await self._send_json(writer, status, result)

    async def _serve_notification(self, writer, headers, body) -> None:
        expected = "Bearer " + (self._notification_token or "")
        if not self._notification_token or not secrets.compare_digest(headers.get("authorization", ""), expected):
            await self._send_json(writer, HTTPStatus.FORBIDDEN, {"ok": False})
            return
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Expected object")
        except ValueError:
            await self._send_json(writer, HTTPStatus.BAD_REQUEST,
                                  {"handled": True, "ok": False, "error": "Invalid notification request."})
            return
        result = await self._notification_handler(payload)
        await self._send_json(writer, HTTPStatus.OK, result)

    async def _serve_sse(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # A closed WebView can still be waiting for the next heartbeat here.
        live = sum(not r.at_eof() for r in self._sse_writers.values())
        if live >= MAX_SSE_STREAMS:
            # A finite event stream releases its HTTP slot immediately. EventSource
            # reconnects after the retry interval and can then take a free slot.
            await self._send_raw(
                writer, HTTPStatus.OK,
                f"retry: 500\ndata: {self._state_json}\n\n".encode("utf-8"),
                "text/event-stream; charset=utf-8",
            )
            return

        headers = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache, no-store\r\n"
            "Connection: keep-alive\r\n"
            "\r\n"
        )
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=4)
        self._sse_writers[writer] = reader
        self._subscribers.add(queue)
        try:
            writer.write(headers.encode("ascii"))
            writer.write(f"data: {self._state_json}\n\n".encode("utf-8"))
            await writer.drain()

            while not reader.at_eof():
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=SSE_KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    writer.write(b": keepalive\n\n")
                    await writer.drain()
                    continue
                if data == "":
                    break
                writer.write(f"data: {data}\n\n".encode("utf-8"))
                await writer.drain()
        finally:
            self._subscribers.discard(queue)
            self._sse_writers.pop(writer, None)

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: HTTPStatus,
        payload: Dict[str, Any],
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        await self._send_raw(writer, status, body, "application/json; charset=utf-8")

    async def _send_raw(
        self,
        writer: asyncio.StreamWriter,
        status: HTTPStatus,
        body: bytes,
        content_type: str,
    ) -> None:
        head = (
            f"HTTP/1.1 {status.value} {status.phrase}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n"
            "\r\n"
        )
        writer.write(head.encode("ascii"))
        if body:
            writer.write(body)
        await writer.drain()
