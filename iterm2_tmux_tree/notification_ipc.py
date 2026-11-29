"""Private local handoff from desktop notification clicks to the Tree daemon."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import uuid
from typing import Any, Dict, Optional


SERVER_ID_OPTION = "@iterm2_tmux_tree_server_id"


def server_id_args():
    # tmux -o is atomic: concurrent callbacks/connections keep the first UUID.
    return ["set-option", "-gqo", SERVER_ID_OPTION, uuid.uuid4().hex, ";",
            "show-options", "-gqv", SERVER_ID_OPTION]


def valid_server_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def endpoint_path() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
    return state / "iterm2-tmux-tree/notification-endpoint.json"


def publish_endpoint(port: int, token: str, path: Optional[Path] = None) -> None:
    path = path or endpoint_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump({"version": 1, "port": port, "token": token}, stream)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def remove_endpoint(token: str, path: Optional[Path] = None) -> None:
    path = path or endpoint_path()
    try:
        if json.loads(path.read_text()).get("token") == token:
            path.unlink()
    except (OSError, ValueError, AttributeError):
        pass


def new_token() -> str:
    return secrets.token_hex(32)


def open_in_tree(server_id: str, window_id: str, pane_id: Optional[str] = None,
                 *, path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """None permits legacy fallback. An uncertain/sent request must not navigate twice."""
    try:
        raw = (path or endpoint_path()).read_text()
        if len(raw) > 4096:
            return None
        endpoint = json.loads(raw)
        port = endpoint["port"]
        token = endpoint["token"]
        if (endpoint.get("version") != 1 or type(port) is not int or not 0 < port < 65536
                or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token)):
            return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        try:
            connection.connect()
        except OSError:
            return None
        connection.sock.settimeout(20)
        body = json.dumps({"server_id": server_id, "window_id": window_id, "pane_id": pane_id})
        connection.request("POST", "/api/notification", body, {
            "Content-Type": "application/json", "Authorization": "Bearer " + token,
        })
        response = connection.getresponse()
        if response.status in (403, 404):
            # Authentication/unsupported endpoint failures occur before dispatch.
            return None
        result = json.loads(response.read(65536))
        if isinstance(result, dict) and result.get("handled") is False:
            return None
        if isinstance(result, dict) and result.get("handled") is True:
            return result
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        connection.close()
    return {"handled": True, "ok": False, "error": "Tree click outcome unknown; fallback suppressed."}
