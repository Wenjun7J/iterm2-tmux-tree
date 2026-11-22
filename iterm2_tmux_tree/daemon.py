"""Main iTerm2 AutoLaunch daemon registering the Tmux Tree Toolbelt panel."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, Optional

from . import __version__
from .bridge import TmuxTreeBridge
from .keyboard import ItermKeyboardController
from .models import TreeSnapshot
from .nav import TreeNavController
from .server import TreeHttpServer

try:
    import iterm2
except ImportError:
    iterm2 = None

TOOL_DISPLAY_NAME = "Tmux Tree"
TOOL_IDENTIFIER = "com.wenjun.iterm2.tmux-tree"
DEFAULT_PORT = 17987
POLL_INTERVAL_SECONDS = 1.0
SNAPSHOT_CACHE_TTL_SECONDS = 1.5

logger = logging.getLogger("iterm2_tmux_tree")


def _snapshot_fingerprint(payload: Dict[str, Any]) -> str:
    """Compute a deterministic JSON string excluding volatile timestamps."""
    stable = dict(payload)
    stable.pop("timestamp", None)
    return json.dumps(stable, sort_keys=True, separators=(",", ":"))


async def run_daemon(connection: Any) -> None:
    """Start the local WebView server, register the Toolbelt panel, and sync state."""
    if iterm2 is None:
        raise RuntimeError(
            "The `iterm2` Python module is unavailable. Launch this script via iTerm2 AutoLaunch."
        )

    bridge = TmuxTreeBridge(connection, iterm2_module=iterm2)
    nav = TreeNavController(prefix_enabled=True)
    refresh_event = asyncio.Event()
    refresh_lock = asyncio.Lock()
    last_fingerprint: Optional[str] = None
    last_snapshot: Optional[TreeSnapshot] = None

    def _serialize_snapshot(snapshot: TreeSnapshot) -> Dict[str, Any]:
        snapshot.version = __version__
        snapshot.nav = nav.to_dict(snapshot)
        return snapshot.to_dict()

    async def sync_now(*, force_broadcast: bool = False) -> Dict[str, Any]:
        nonlocal last_fingerprint, last_snapshot
        async with refresh_lock:
            snapshot = await bridge.collect_snapshot()
            last_snapshot = snapshot
            payload = _serialize_snapshot(snapshot)
            fp = _snapshot_fingerprint(payload)
            changed = force_broadcast or fp != last_fingerprint
            if changed:
                last_fingerprint = fp
                server.update_state(payload, broadcast=True)
            else:
                server.update_state(payload, broadcast=False)
            return payload

    async def get_cached_snapshot() -> TreeSnapshot:
        nonlocal last_snapshot
        if (
            last_snapshot is not None
            and (time.time() - last_snapshot.timestamp) <= SNAPSHOT_CACHE_TTL_SECONDS
        ):
            return last_snapshot
        await sync_now(force_broadcast=False)
        assert last_snapshot is not None
        return last_snapshot

    async def broadcast_nav_now() -> None:
        nonlocal last_fingerprint
        snap = await get_cached_snapshot()
        payload = _serialize_snapshot(snap)
        last_fingerprint = _snapshot_fingerprint(payload)
        server.update_state(payload, broadcast=True)

    keyboard = ItermKeyboardController(
        connection=connection,
        iterm2_module=iterm2,
        bridge=bridge,
        nav=nav,
        get_snapshot=get_cached_snapshot,
        broadcast_state=broadcast_nav_now,
    )

    async def handle_action(payload: Dict[str, Any]) -> Dict[str, Any]:
        action = payload.get("action", "")
        try:
            if action == "activate":
                nav.close_nav()
                keyboard.notify_nav_closed()
                result = await bridge.activate_target(
                    connection_id=payload.get("connection_id"),
                    session_id=payload.get("session_id"),
                    window_id=payload.get("window_id"),
                    pane_id=payload.get("pane_id"),
                )
            elif action == "toggle_visibility":
                result = await bridge.toggle_window_visibility(
                    connection_id=payload.get("connection_id"),
                    window_id=str(payload.get("window_id", "")),
                    visible=bool(payload.get("visible", True)),
                )
            elif action == "new_window":
                result = await bridge.create_window(
                    connection_id=payload.get("connection_id"),
                    session_id=str(payload.get("session_id", "")),
                    name=payload.get("name"),
                )
            elif action == "rename":
                result = await bridge.rename_target(
                    connection_id=payload.get("connection_id"),
                    target_type=str(payload.get("target_type", "")),
                    target_id=str(payload.get("target_id", "")),
                    new_name=str(payload.get("new_name", "")),
                )
            elif action == "next_attention":
                nav.close_nav()
                keyboard.notify_nav_closed()
                result = await bridge.jump_next_attention()
            elif action == "set_prefix_enabled":
                nav.prefix_enabled = bool(payload.get("enabled", True))
                keyboard.notify_prefix_setting_changed()
                await broadcast_nav_now()
                return {"ok": True, "prefix_enabled": nav.prefix_enabled}
            elif action == "nav_mode":
                snap = await get_cached_snapshot()
                mode = str(payload.get("mode", "windows"))
                nav.set_view_mode(snap, mode)
                await broadcast_nav_now()
                return {"ok": True, "mode": nav.mode}
            elif action == "nav_cancel":
                nav.close_nav()
                keyboard.notify_nav_closed()
                await broadcast_nav_now()
                return {"ok": True}
            elif action == "refresh":
                await sync_now(force_broadcast=True)
                return {"ok": True}
            else:
                return {"ok": False, "error": f"Unknown action: {action}"}
        except Exception as exc:
            logger.exception("Action %s failed", action)
            return {"ok": False, "error": str(exc)}

        # Immediately push updated state after every mutating/navigation action.
        try:
            await sync_now(force_broadcast=True)
        except Exception:
            refresh_event.set()
        return result

    html_path = Path(__file__).resolve().parent / "web" / "index.html"
    server = TreeHttpServer(html_path=html_path, action_handler=handle_action)
    await server.start(port=DEFAULT_PORT, fallback_ephemeral=True)

    try:
        # Initial snapshot before exposing the WebView.
        try:
            await sync_now(force_broadcast=False)
        except Exception as exc:
            logger.warning("Initial tmux scan failed: %s", exc)

        # Use positional args matching official iTerm2 Python API signature.
        await iterm2.tool.async_register_web_view_tool(
            connection,
            TOOL_DISPLAY_NAME,
            TOOL_IDENTIFIER,
            True,
            server.url,
        )

        async def poll_loop() -> None:
            while True:
                try:
                    await asyncio.wait_for(refresh_event.wait(), timeout=POLL_INTERVAL_SECONDS)
                    refresh_event.clear()
                except asyncio.TimeoutError:
                    pass
                try:
                    await sync_now()
                except Exception as exc:
                    logger.debug("Poll refresh error: %s", exc)

        async def focus_loop() -> None:
            while True:
                try:
                    async with iterm2.FocusMonitor(connection) as monitor:
                        while True:
                            await monitor.async_get_next_update()
                            refresh_event.set()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("FocusMonitor restarted after error: %s", exc)
                    await asyncio.sleep(1.0)

        poll_task = asyncio.create_task(poll_loop())
        focus_task = asyncio.create_task(focus_loop())
        keyboard_task = asyncio.create_task(keyboard.run())
        try:
            await asyncio.gather(poll_task, focus_task, keyboard_task)
        finally:
            for task in (poll_task, focus_task, keyboard_task):
                task.cancel()
            await asyncio.gather(poll_task, focus_task, keyboard_task, return_exceptions=True)
    finally:
        await server.stop()


def main() -> None:
    """Entrypoint invoked by `tmux_tree_autolaunch.py` inside iTerm2."""
    logging.basicConfig(level=logging.INFO, format="[iterm2-tmux-tree] %(levelname)s: %(message)s")
    if iterm2 is None:
        raise SystemExit(
            "Error: `iterm2` module not found. Run this plugin through iTerm2 Scripts -> AutoLaunch."
        )
    iterm2.run_forever(run_daemon)
