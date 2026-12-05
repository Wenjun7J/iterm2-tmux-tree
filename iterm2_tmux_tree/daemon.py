"""Main iTerm2 AutoLaunch daemon registering the Tmux Tree Toolbelt panel."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import logging
import logging.handlers
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from . import __version__
from .bridge import TmuxTreeBridge
from .keyboard import ItermKeyboardController
from .models import TreeSnapshot
from .notification_ipc import new_token, publish_endpoint, remove_endpoint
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
SNAPSHOT_CACHE_TTL_SECONDS = 3.0
LOG_MAX_BYTES = 512 * 1024
LOG_BACKUP_COUNT = 3

logger = logging.getLogger("iterm2_tmux_tree")


def default_log_path() -> Path:
    """Return `~/.local/state/iterm2-tmux-tree/daemon.log` (respecting XDG_STATE_HOME)."""
    state_home = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    return state_home / "iterm2-tmux-tree" / "daemon.log"


def configure_logging() -> Optional[Path]:
    """Configure console + rotating file logging for the AutoLaunch daemon."""
    root = logging.getLogger("iterm2_tmux_tree")
    root.setLevel(logging.INFO)
    root.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)

    log_file = default_log_path()
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
            file_handler = logging.handlers.RotatingFileHandler(
                log_file,
                maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)
        return log_file
    except OSError as exc:
        root.warning("Could not initialize file logger at %s: %s", log_file, exc)
        return None


async def _ensure_iterm2_tmux_preferences(
    connection: Any,
    *,
    iterm2_module: Any = None,
) -> None:
    """Enforce live in-memory iTerm2 preferences using plain string keys for SDK compatibility."""
    it = iterm2_module if iterm2_module is not None else iterm2
    set_pref = getattr(it, "async_set_preference", None)
    pref_key = getattr(it, "PreferenceKey", None)
    if set_pref is None:
        return
    desired = (
        ("OPEN_TMUX_WINDOWS_IN", "OpenTmuxWindowsIn", 2),
        ("AUTO_HIDE_TMUX_CLIENT_SESSION", "AutoHideTmuxClientSession", True),
        ("TMUX_DASHBOARD_LIMIT", "TmuxDashboardLimit", 100),
        (None, "OpenTmuxDashboardIfHiddenWindows", False),
    )
    applied: list[str] = []
    failed: list[str] = []
    for attr, raw_key, value in desired:
        enum_member = getattr(pref_key, attr, None) if (pref_key is not None and attr) else None
        key_val = getattr(enum_member, "value", enum_member) if enum_member is not None else raw_key
        key_str = key_val if isinstance(key_val, str) else raw_key
        try:
            await set_pref(connection, key_str, value)
            applied.append(f"{key_str}={value}")
        except Exception as exc:
            failed.append(key_str)
            logger.warning("Could not set live iTerm2 preference %s=%r: %s", key_str, value, exc)
    if applied:
        logger.info("Applied live iTerm2 tmux preferences: %s", ", ".join(applied))
    if failed:
        logger.warning("Failed to apply live iTerm2 tmux preferences: %s", ", ".join(failed))


def _snapshot_fingerprint(payload: Dict[str, Any]) -> str:
    """Compute a deterministic JSON string excluding volatile timestamps."""
    stable = dict(payload)
    stable.pop("timestamp", None)
    return json.dumps(stable, sort_keys=True, separators=(",", ":"))


class _RefreshCoordinator:
    """Coordinates background polling so interactive user actions get priority."""

    def __init__(self) -> None:
        self.refresh_event = asyncio.Event()
        self.actions_in_flight: int = 0
        self.force_refresh_pending: bool = False

    @contextmanager
    def action_scope(self) -> Iterator[None]:
        self.actions_in_flight += 1
        try:
            yield
        finally:
            self.actions_in_flight = max(0, self.actions_in_flight - 1)

    def schedule_refresh(self, *, force_broadcast: bool = True) -> None:
        if force_broadcast:
            self.force_refresh_pending = True
        self.refresh_event.set()

    def consume_force_flag(self) -> bool:
        force = self.force_refresh_pending
        self.force_refresh_pending = False
        return force


async def run_daemon(connection: Any) -> None:
    """Start the local WebView server, register the Toolbelt panel, and sync state."""
    if iterm2 is None:
        raise RuntimeError(
            "The `iterm2` Python module is unavailable. Launch this script via iTerm2 AutoLaunch."
        )

    bridge = TmuxTreeBridge(connection, iterm2_module=iterm2)
    nav = TreeNavController(prefix_enabled=True)
    coordinator = _RefreshCoordinator()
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

    async def refresh_tree_now() -> None:
        await sync_now(force_broadcast=True)

    keyboard = ItermKeyboardController(
        connection=connection,
        iterm2_module=iterm2,
        bridge=bridge,
        nav=nav,
        get_snapshot=get_cached_snapshot,
        broadcast_state=broadcast_nav_now,
        refresh_state=refresh_tree_now,
    )

    async def handle_action(payload: Dict[str, Any]) -> Dict[str, Any]:
        action = payload.get("action", "")
        logger.info("Action received: %s", payload)
        try:
            if action == "activate":
                with coordinator.action_scope():
                    nav.close_nav()
                    await keyboard.sync_filter_state()
                    result = await bridge.activate_target(
                        connection_id=payload.get("connection_id"),
                        session_id=payload.get("session_id"),
                        window_id=payload.get("window_id"),
                        pane_id=payload.get("pane_id"),
                    )
            elif action == "toggle_visibility":
                with coordinator.action_scope():
                    result = await bridge.toggle_window_visibility(
                        connection_id=payload.get("connection_id"),
                        window_id=str(payload.get("window_id", "")),
                        visible=bool(payload.get("visible", True)),
                    )
            elif action == "new_window":
                with coordinator.action_scope():
                    raw_sess = str(payload.get("session_id") or "").strip()
                    if raw_sess:
                        result = await bridge.create_window(
                            connection_id=payload.get("connection_id"),
                            session_id=raw_sess,
                            name=payload.get("name"),
                        )
                    else:
                        result = await bridge.create_window_in_current_session(
                            name=payload.get("name"),
                        )
            elif action == "rename":
                with coordinator.action_scope():
                    result = await bridge.rename_target(
                        connection_id=payload.get("connection_id"),
                        target_type=str(payload.get("target_type", "")),
                        target_id=str(payload.get("target_id", "")),
                        new_name=str(payload.get("new_name", "")),
                    )
            elif action == "reorder_sessions":
                with coordinator.action_scope():
                    result = await bridge.reorder_sessions(payload.get("sessions"))
            elif action == "next_attention":
                with coordinator.action_scope():
                    nav.close_nav()
                    await keyboard.sync_filter_state()
                    result = await bridge.jump_next_attention()
            elif action == "set_prefix_enabled":
                nav.prefix_enabled = bool(payload.get("enabled", True))
                if not nav.prefix_enabled:
                    nav.close_nav()
                await keyboard.sync_filter_state()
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
                await keyboard.sync_filter_state()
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

        # Push updated state asynchronously over SSE so HTTP responses return immediately.
        logger.info("Action %s result: %s", action, result)
        coordinator.schedule_refresh(force_broadcast=True)
        return result

    await _ensure_iterm2_tmux_preferences(connection)

    async def handle_notification(payload: Dict[str, Any]) -> Dict[str, Any]:
        async def before_activate() -> None:
            nav.close_nav()
            await keyboard.sync_filter_state()
        try:
            with coordinator.action_scope():
                result = await bridge.activate_notification(
                    server_id=payload.get("server_id"),
                    window_id=payload.get("window_id"),
                    pane_id=payload.get("pane_id"),
                    before_activate=before_activate,
                )
        except Exception as exc:
            logger.exception("Notification activation failed")
            result = {"handled": True, "ok": False, "error": str(exc)}
        if result.get("handled"):
            coordinator.schedule_refresh(force_broadcast=True)
        return result

    html_path = Path(__file__).resolve().parent / "web" / "index.html"
    notification_token = new_token()
    server = TreeHttpServer(html_path=html_path, action_handler=handle_action,
                            notification_handler=handle_notification, notification_token=notification_token)
    await server.start(port=DEFAULT_PORT, fallback_ephemeral=True)
    logger.info("Daemon v%s started HTTP server at %s", __version__, server.url)

    try:
        publish_endpoint(server.port, notification_token)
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
                    await asyncio.wait_for(
                        coordinator.refresh_event.wait(), timeout=POLL_INTERVAL_SECONDS
                    )
                    coordinator.refresh_event.clear()
                except asyncio.TimeoutError:
                    pass
                # Yield the tmux -CC channel while an interactive action is running.
                if coordinator.actions_in_flight > 0:
                    await asyncio.sleep(0.05)
                    continue
                force = coordinator.consume_force_flag()
                try:
                    await sync_now(force_broadcast=force)
                except Exception as exc:
                    logger.debug("Poll refresh error: %s", exc)

        async def focus_loop() -> None:
            while True:
                try:
                    async with iterm2.FocusMonitor(connection) as monitor:
                        while True:
                            await monitor.async_get_next_update()
                            coordinator.schedule_refresh(force_broadcast=False)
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
        remove_endpoint(notification_token)
        await server.stop()


def main() -> None:
    """Entrypoint invoked by `tmux_tree_autolaunch.py` inside iTerm2."""
    log_path = configure_logging()
    logger.info("Starting iterm2-tmux-tree v%s (log=%s)", __version__, log_path)
    if iterm2 is None:
        raise SystemExit(
            "Error: `iterm2` module not found. Run this plugin through iTerm2 Scripts -> AutoLaunch."
        )
    iterm2.run_forever(run_daemon)
