"""Bridge between iTerm2 Python API (`tmux -CC`) and the tmux session tree."""

from __future__ import annotations

import asyncio
import logging
import shlex
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .local_tmux import query_local_tmux_lines, run_local_tmux
from .models import NodeStatus, SessionNode, TreeSnapshot
from .notification_ipc import SERVER_ID_OPTION, valid_server_id
from .parser import (
    LIST_PANES_FORMAT,
    SEP,
    SESSION_ORDER_OPTION,
    build_tree_snapshot,
    normalize_pane_id,
    normalize_session_id,
    normalize_window_id,
    session_sort_key,
)

try:
    import iterm2 as _default_iterm2
except ImportError:  # Allows running unit tests outside iTerm2's bundled runtime.
    _default_iterm2 = None


logger = logging.getLogger("iterm2_tmux_tree.bridge")
AUTO_ACK_COOLDOWN_SECONDS = 2.0
TMUX_QUERY_TIMEOUT_SECONDS = 3.5
TMUX_ACTION_CMD_TIMEOUT_SECONDS = 5.0
# Leave time for cleanup and the HTTP response before the WebView's 8-second deadline.
ACTIVATION_TIMEOUT_SECONDS = 6.0
# How long a failed tmux -CC poll may keep showing the last good tree before reporting the error.
TMUX_STALE_SNAPSHOT_GRACE_SECONDS = 10.0


def _has_control_chars(value: str) -> bool:
    """Return True if `value` contains ASCII control characters (including CR/LF/NUL)."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _escape_tmux_format(value: str) -> str:
    """Escape `#` so tmux does not format-expand window or session names."""
    return value.replace("#", "##")


def quote_tmux_arg(value: str) -> str:
    """Safely double-quote an argument for tmux's internal command parser."""
    if _has_control_chars(value):
        raise ValueError("Control characters are not allowed in tmux arguments.")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return f'"{escaped}"'


def _numeric_window_ids(window_ids: Sequence[str]) -> List[str]:
    result: List[str] = []
    seen: Set[str] = set()
    for raw in window_ids:
        norm = normalize_window_id(raw)
        if not norm:
            continue
        num = norm[1:]
        if num and num not in seen:
            seen.add(num)
            result.append(num)
    return result


def encode_iterm_affinities(window_ids: Sequence[str], iterm_window_id: str) -> str:
    """Encode tmux `@affinities` pinning all listed tmux windows to one iTerm2 window."""
    nums = _numeric_window_ids(window_ids)
    parts = [*nums, iterm_window_id] if iterm_window_id else nums
    raw = ",".join(parts) + ";"
    return "a_" + raw.encode("utf-8").hex()


def encode_iterm_hidden(window_ids: Sequence[str]) -> str:
    """Encode tmux `@hidden` listing tmux window IDs to keep collapsed out of the tab bar."""
    nums = _numeric_window_ids(window_ids)
    raw = ",".join(nums)
    return "i_" + raw.encode("utf-8").hex()


@dataclass
class _ItermState:
    """Live mapping of native iTerm2 windows, tabs, and sessions."""

    visible_tabs: Dict[Tuple[Optional[str], str], Any]
    tab_ids: Dict[Tuple[Optional[str], str], str]
    pane_sessions: Dict[Tuple[Optional[str], str], Any]
    pane_info: Dict[Tuple[Optional[str], str], Tuple[str, bool]]
    focused_session_id: Optional[str]


class TmuxTreeBridge:
    """Queries tmux state over `-CC` (or local CLI) and drives native iTerm2 navigation."""

    def __init__(
        self,
        connection: Any,
        *,
        iterm2_module: Any = None,
        local_query_fn: Optional[Callable[[], Any]] = None,
        local_run_fn: Optional[Callable[[List[str]], Any]] = None,
    ) -> None:
        self.connection = connection
        self._iterm2 = iterm2_module if iterm2_module is not None else _default_iterm2
        self._local_query_fn = local_query_fn or query_local_tmux_lines
        self._local_run_fn = local_run_fn or run_local_tmux
        self._last_bell_counts: Dict[str, int] = {}
        self._unread_panes: Set[Tuple[Optional[str], str]] = set()
        self._auto_ack_cooldown: Dict[Tuple[Optional[str], str], float] = {}
        self._conn_meta_cache: Dict[str, Tuple[str, str, str]] = {}
        self._server_snapshot_cache: Dict[str, TreeSnapshot] = {}
        self._last_snapshot: Optional[TreeSnapshot] = None
        self._activate_lock = asyncio.Lock()
        self._activate_seq: int = 0

    async def _send_conn_cmd(
        self,
        tmux_conn: Any,
        command: str,
        *,
        timeout: float = TMUX_ACTION_CMD_TIMEOUT_SECONDS,
    ) -> str:
        """Send a command over `tmux -CC` with a bounded timeout."""
        return await asyncio.wait_for(tmux_conn.async_send_command(command), timeout=timeout)

    @property
    def last_snapshot(self) -> Optional[TreeSnapshot]:
        return self._last_snapshot

    async def _get_app(self) -> Any:
        return await self._iterm2.async_get_app(self.connection)

    async def _get_tmux_connections(self) -> List[Any]:
        conns = await self._iterm2.async_get_tmux_connections(self.connection)
        return list(conns or [])

    @staticmethod
    def _iter_windows(app: Any) -> List[Any]:
        windows = getattr(app, "terminal_windows", None)
        if windows is None:
            windows = getattr(app, "windows", None)
        return list(windows or [])

    @staticmethod
    def _current_window(app: Any) -> Any:
        win = getattr(app, "current_terminal_window", None)
        if win is None:
            win = getattr(app, "current_window", None)
        return win

    async def _scan_iterm_state(self, app: Any) -> _ItermState:
        """Scan open iTerm2 tabs/panes and update per-pane unread bell deltas."""
        visible_tabs: Dict[Tuple[Optional[str], str], Any] = {}
        tab_ids: Dict[Tuple[Optional[str], str], str] = {}
        pane_sessions: Dict[Tuple[Optional[str], str], Any] = {}
        pane_info: Dict[Tuple[Optional[str], str], Tuple[str, bool]] = {}

        app_active = getattr(app, "app_active", None)
        app_is_active = app_active is not False

        focused_session_id: Optional[str] = None
        current_win = self._current_window(app)
        if current_win is None:
            all_wins = self._iter_windows(app)
            if len(all_wins) == 1:
                current_win = all_wins[0]
        if current_win is not None:
            win_tabs = list(getattr(current_win, "tabs", []) or [])
            current_tab = getattr(current_win, "current_tab", None)
            if current_tab is None or (win_tabs and current_tab not in win_tabs):
                sel_tab_id = getattr(current_win, "selected_tab_id", None)
                if sel_tab_id:
                    current_tab = next(
                        (t for t in win_tabs if getattr(t, "tab_id", None) == sel_tab_id),
                        None,
                    )
                if current_tab is None and len(win_tabs) == 1:
                    current_tab = win_tabs[0]
            if current_tab is not None:
                tab_sessions = list(getattr(current_tab, "sessions", []) or [])
                current_sess = getattr(current_tab, "current_session", None)
                if current_sess is None:
                    active_sid = getattr(current_tab, "active_session_id", None)
                    if active_sid:
                        current_sess = next(
                            (
                                s
                                for s in tab_sessions
                                if getattr(s, "session_id", None) == active_sid
                            ),
                            None,
                        )
                    if current_sess is None and len(tab_sessions) == 1:
                        current_sess = tab_sessions[0]
                if current_sess is not None:
                    focused_session_id = getattr(current_sess, "session_id", None)

        seen_iterm_sessions: Set[str] = set()
        seen_pane_keys: Set[Tuple[Optional[str], str]] = set()
        session_entries: List[Tuple[Optional[str], Any, str, bool]] = []

        for window in self._iter_windows(app):
            for tab in getattr(window, "tabs", []) or []:
                conn_id = getattr(tab, "tmux_connection_id", None) or None
                norm_win = normalize_window_id(getattr(tab, "tmux_window_id", None))
                tab_id = getattr(tab, "tab_id", None)
                if norm_win and tab_id:
                    visible_tabs[(conn_id, norm_win)] = tab
                    tab_ids[(conn_id, norm_win)] = tab_id

                for session in getattr(tab, "sessions", []) or []:
                    sess_id = getattr(session, "session_id", None)
                    if not sess_id:
                        continue
                    seen_iterm_sessions.add(sess_id)
                    is_focused = bool(
                        app_is_active and focused_session_id and sess_id == focused_session_id
                    )
                    session_entries.append((conn_id, session, sess_id, is_focused))

        async def _probe_session_vars(session: Any) -> Tuple[Optional[str], int]:
            pane_res, bell_res = await asyncio.gather(
                session.async_get_variable("tmuxWindowPane"),
                session.async_get_variable("bellCount"),
                return_exceptions=True,
            )
            raw_pane = None if isinstance(pane_res, BaseException) else pane_res
            norm_pane = normalize_pane_id(raw_pane)
            if not norm_pane:
                return (None, 0)
            if isinstance(bell_res, BaseException) or bell_res is None:
                bell_count = 0
            else:
                try:
                    bell_count = int(bell_res)
                except (TypeError, ValueError):
                    bell_count = 0
            return (norm_pane, bell_count)

        probe_results = await asyncio.gather(
            *(_probe_session_vars(session) for _conn_id, session, _sess_id, _focused in session_entries)
        )

        for (conn_id, session, sess_id, is_focused), (norm_pane, bell_count) in zip(
            session_entries, probe_results
        ):
            if norm_pane:
                pane_key = (conn_id, norm_pane)
                seen_pane_keys.add(pane_key)
                pane_sessions[pane_key] = session
                pane_info[pane_key] = (sess_id, is_focused)

                prev_bell = self._last_bell_counts.get(sess_id)
                self._last_bell_counts[sess_id] = bell_count
                if is_focused:
                    self._unread_panes.discard(pane_key)
                    self._unread_panes.discard((None, norm_pane))
                elif prev_bell is not None and bell_count > prev_bell:
                    self._unread_panes.add(pane_key)

        # Prune closed iTerm2 sessions from bell tracking.
        for stale_id in list(self._last_bell_counts):
            if stale_id not in seen_iterm_sessions:
                del self._last_bell_counts[stale_id]

        # Keep unread markers only for panes still tracked or in background sessions.
        if seen_pane_keys:
            # Focused panes were already discarded above; keep background unread markers intact.
            pass

        return _ItermState(
            visible_tabs=visible_tabs,
            tab_ids=tab_ids,
            pane_sessions=pane_sessions,
            pane_info=pane_info,
            focused_session_id=focused_session_id,
        )

    async def _query_connection_identity(self, tmux_conn: Any) -> Tuple[str, Optional[str], str]:
        """Return `(server_key, attached_session_id, client_name)` for a `TmuxConnection`."""
        conn_id = getattr(tmux_conn, "connection_id", "") or ""
        fmt = SEP.join(("#{pid}", "#{socket_path}", "#{session_id}", "#{client_name}", "#{" + SERVER_ID_OPTION + "}"))
        try:
            raw = await self._send_conn_cmd(
                tmux_conn,
                f"display-message -p '{fmt}'",
                timeout=TMUX_QUERY_TIMEOUT_SECONDS,
            )
        except Exception:
            cached = self._conn_meta_cache.get(conn_id)
            if cached is not None:
                cached_srv, cached_sess, cached_client = cached
                return (cached_srv, cached_sess or None, cached_client)
            return (f"conn:{conn_id}", None, "")

        line = (raw or "").strip().splitlines()[0] if raw and raw.strip() else ""
        parts = line.split(SEP)
        if len(parts) < 4:
            return (f"conn:{conn_id}", None, "")
        server_pid, socket_path, raw_sess, client_name = (p.strip() for p in parts[:4])
        server_key = f"{server_pid}:{socket_path}" if (server_pid or socket_path) else f"conn:{conn_id}"
        if len(parts) >= 5 and valid_server_id(parts[4].strip()):
            server_key = parts[4].strip()
        sess_id = normalize_session_id(raw_sess)
        self._conn_meta_cache[conn_id] = (server_key, sess_id or "", client_name)
        return (server_key, sess_id, client_name)

    async def _find_local_client(self, tmux_conn: Any) -> Optional[Tuple[str, str, str]]:
        """Match the native gateway's tty to a control client on the local tmux server."""
        gateway = getattr(tmux_conn, "owning_session", None)
        if gateway is None:
            return None
        try:
            tty = await asyncio.wait_for(gateway.async_get_variable("tty"), timeout=0.5)
        except Exception:
            return None
        if not isinstance(tty, str) or not tty.startswith("/dev/"):
            return None
        fields = SEP.join((
            "#{client_tty}", "#{client_control_mode}", "#{client_name}",
            "#{session_id}", "#{" + SERVER_ID_OPTION + "}",
        ))
        raw = await self._local_run_fn(["list-clients", "-F", fields])
        for line in (raw or "").splitlines():
            parts = line.split(SEP)
            if len(parts) != 5 or parts[0] != tty or parts[1] != "1" or not parts[2]:
                continue
            session_id = normalize_session_id(parts[3])
            if session_id:
                return parts[4], session_id, parts[2]
        return None

    async def _ensure_conn_server_id(
        self,
        tmux_conn: Any,
        *,
        timeout: float = TMUX_ACTION_CMD_TIMEOUT_SECONDS,
    ) -> str:
        """Ensure and read `@iterm2_tmux_tree_server_id` using two separate `-CC` commands."""
        await self._send_conn_cmd(
            tmux_conn,
            f"set-option -gqo {SERVER_ID_OPTION} {uuid.uuid4().hex}",
            timeout=timeout,
        )
        return (
            await self._send_conn_cmd(
                tmux_conn,
                f"show-options -gqv {SERVER_ID_OPTION}",
                timeout=timeout,
            )
        ).strip()

    async def _auto_ack_focused_window(
        self,
        tmux_conn: Any,
        *,
        conn_id: Optional[str],
        window_id: str,
        clear_bell: bool,
        clear_groups: bool,
    ) -> None:
        """Clear tmux bell flag and `@agent_notify_groups` for an actively viewed window."""
        norm_win = normalize_window_id(window_id)
        if not norm_win:
            return
        ack_key = (conn_id, norm_win)
        now_mono = time.monotonic()
        if now_mono - self._auto_ack_cooldown.get(ack_key, -999.0) < AUTO_ACK_COOLDOWN_SECONDS:
            return
        self._auto_ack_cooldown[ack_key] = now_mono
        logger.info(
            "Auto-acknowledging focused tmux window %s on conn=%s (bell=%s, groups=%s)",
            norm_win,
            conn_id,
            clear_bell,
            clear_groups,
        )
        try:
            if clear_bell:
                await self._send_conn_cmd(
                    tmux_conn,
                    f"select-window -t {norm_win}",
                    timeout=TMUX_QUERY_TIMEOUT_SECONDS,
                )
            if clear_groups:
                command = (
                    'python3 "$HOME/.config/tmux/agent-notify.py" '
                    f'--socket #{{q:socket_path}} seen {norm_win}'
                )
                await self._send_conn_cmd(
                    tmux_conn,
                    "run-shell " + quote_tmux_arg(command),
                    timeout=TMUX_QUERY_TIMEOUT_SECONDS,
                )
        except Exception as exc:
            logger.debug("Auto-ack failed for focused window %s: %s", norm_win, exc)

    async def collect_snapshot(self) -> TreeSnapshot:
        """Build a complete live `TreeSnapshot` across active `-CC` connections or local tmux."""
        app = await self._get_app()
        iterm_state = await self._scan_iterm_state(app)
        tmux_conns = await self._get_tmux_connections()

        if tmux_conns:
            snapshot = await self._collect_from_tmux_connections(tmux_conns, iterm_state)
            self._last_snapshot = snapshot
            return snapshot

        # Fallback to local tmux CLI so detached local sessions can be attached in 1 click.
        local_lines = await self._local_query_fn()
        if local_lines:
            snapshot = build_tree_snapshot(
                local_lines,
                source="local-cli",
                message="",
            )
        else:
            snapshot = TreeSnapshot(
                source="none",
                timestamp=time.time(),
                message="No active tmux -CC connection or local tmux session found. Run `tmux -CC new -A -s main`.",
            )
        self._last_snapshot = snapshot
        return snapshot

    async def _collect_from_tmux_connections(
        self,
        tmux_conns: List[Any],
        iterm_state: _ItermState,
    ) -> TreeSnapshot:
        # Group connections by underlying tmux server so each server is listed once,
        # while distinct servers (e.g., local + SSH remote) are both rendered.
        servers: Dict[str, Dict[str, Any]] = {}
        all_conn_ids: List[str] = []

        identities = await asyncio.gather(
            *(self._query_connection_identity(conn) for conn in tmux_conns)
        )
        for conn, (server_key, attached_sess, _client_name) in zip(tmux_conns, identities):
            conn_id = getattr(conn, "connection_id", "") or ""
            if conn_id:
                all_conn_ids.append(conn_id)
            entry = servers.get(server_key)
            if entry is None:
                entry = {
                    "primary_conn": conn,
                    "primary_conn_id": conn_id,
                    "attached_sessions": {},
                }
                servers[server_key] = entry
            if attached_sess and conn_id:
                entry["attached_sessions"][attached_sess] = conn_id

        for stale_key in list(self._server_snapshot_cache):
            if stale_key not in servers:
                del self._server_snapshot_cache[stale_key]

        server_items = list(servers.items())
        pane_results = await asyncio.gather(
            *(
                self._send_conn_cmd(
                    entry["primary_conn"],
                    f"list-panes -a -F '{LIST_PANES_FORMAT}'",
                    timeout=TMUX_QUERY_TIMEOUT_SECONDS,
                )
                for _server_key, entry in server_items
            ),
            return_exceptions=True,
        )

        combined_sessions: List[SessionNode] = []
        working_sessions = 0
        attention_sessions = 0
        total_attention_windows = 0
        errors: List[str] = []
        succeeded_servers = 0
        now = time.time()

        for (server_key, entry), raw_or_exc in zip(server_items, pane_results):
            conn = entry["primary_conn"]
            primary_conn_id = entry["primary_conn_id"]
            attached_map: Dict[str, str] = entry["attached_sessions"]

            if isinstance(raw_or_exc, BaseException):
                if isinstance(raw_or_exc, asyncio.CancelledError):
                    raise raw_or_exc
                # `TimeoutError` stringifies to "", which would leave the UI message blank.
                errors.append(
                    f"{primary_conn_id or 'tmux'}: {str(raw_or_exc) or type(raw_or_exc).__name__}"
                )
                cached = self._server_snapshot_cache.get(server_key)
                if cached is not None:
                    ref_ts = cached.timestamp
                    if self._last_snapshot is not None and self._last_snapshot.source == "tmux-cc":
                        ref_ts = min(ref_ts, self._last_snapshot.timestamp)
                    if now - ref_ts <= TMUX_STALE_SNAPSHOT_GRACE_SECONDS:
                        combined_sessions.extend(cached.sessions)
                        working_sessions += cached.working_sessions
                        attention_sessions += cached.attention_sessions
                        total_attention_windows += cached.total_attention_windows
                continue

            succeeded_servers += 1
            lines = [ln for ln in (raw_or_exc or "").splitlines() if ln.strip()]
            sub = build_tree_snapshot(
                lines,
                source="tmux-cc",
                connection_id=primary_conn_id or None,
                attached_session_map=attached_map,
                visible_tabs=iterm_state.tab_ids,
                pane_to_iterm=iterm_state.pane_info,
                unread_panes=self._unread_panes,
            )
            sub.timestamp = now
            for sess_node in sub.sessions:
                for win_node in sess_node.windows:
                    window_is_focused = any(p.iterm_focused for p in win_node.panes)
                    has_unfocused_unread_pane = any(
                        (not p.iterm_focused) and p.status_reason == "unread bell"
                        for p in win_node.panes
                    )
                    if (
                        window_is_focused
                        and not has_unfocused_unread_pane
                        and (win_node.bell_flag or win_node.notify_unread)
                    ):
                        await self._auto_ack_focused_window(
                            conn,
                            conn_id=sess_node.connection_id,
                            window_id=win_node.window_id,
                            clear_bell=win_node.bell_flag,
                            clear_groups=win_node.notify_unread,
                        )
                        win_node.bell_flag = False
                        win_node.notify_unread = False
            self._server_snapshot_cache[server_key] = sub
            combined_sessions.extend(sub.sessions)
            working_sessions += sub.working_sessions
            attention_sessions += sub.attention_sessions
            total_attention_windows += sub.total_attention_windows

        combined_sessions.sort(key=session_sort_key)

        if (
            succeeded_servers == 0
            and errors
            and self._last_snapshot is not None
            and self._last_snapshot.source == "tmux-cc"
            and now - self._last_snapshot.timestamp <= TMUX_STALE_SNAPSHOT_GRACE_SECONDS
        ):
            logger.warning(
                "Preserving previous tmux-cc snapshot after transient query failure: %s",
                "; ".join(errors),
            )
            return self._last_snapshot

        msg = "; ".join(errors) if errors else ""
        return TreeSnapshot(
            source="tmux-cc",
            connection_ids=all_conn_ids,
            total_sessions=len(combined_sessions),
            working_sessions=working_sessions,
            attention_sessions=attention_sessions,
            total_attention_windows=total_attention_windows,
            sessions=combined_sessions,
            timestamp=now,
            message=msg,
        )

    async def _find_connection(self, connection_id: Optional[str]) -> Optional[Any]:
        if not connection_id:
            return None
        conns = await self._get_tmux_connections()
        for conn in conns:
            if getattr(conn, "connection_id", None) == connection_id:
                return conn
        return None

    async def _set_window_visible(self, tmux_conn: Any, window_id: str, visible: bool) -> None:
        """Toggle tmux window tab visibility in iTerm2, handling `@1` vs `1` ID formats."""
        norm = normalize_window_id(window_id)
        if not norm:
            raise ValueError(f"Invalid tmux window_id: {window_id!r}")
        candidates = [norm]
        if norm.startswith("@"):
            candidates.append(norm[1:])
        last_err: Optional[Exception] = None
        for candidate in candidates:
            try:
                await asyncio.wait_for(
                    tmux_conn.async_set_tmux_window_visible(candidate, visible),
                    timeout=TMUX_ACTION_CMD_TIMEOUT_SECONDS,
                )
                return
            except Exception as exc:
                last_err = exc
        if last_err is not None:
            raise last_err

    async def _wait_for_target(
        self,
        conn_id: Optional[str],
        window_id: Optional[str],
        pane_id: Optional[str],
        *,
        timeout: float = 1.5,
        interval: float = 0.05,
        reveal_conn: Optional[Any] = None,
        reveal_after: float = 0.9,
    ) -> Tuple[Optional[Any], Optional[Any]]:
        """Poll iTerm2 until the requested tmux tab/pane materializes."""
        norm_win = normalize_window_id(window_id)
        norm_pane = normalize_pane_id(pane_id)
        start = time.monotonic()
        deadline = start + timeout
        revealed = False

        while True:
            app = await self._get_app()
            state = await self._scan_iterm_state(app)

            tab = None
            if norm_win:
                tab = state.visible_tabs.get((conn_id, norm_win)) or state.visible_tabs.get(
                    (None, norm_win)
                )
            session = None
            if norm_pane:
                session = state.pane_sessions.get((conn_id, norm_pane)) or state.pane_sessions.get(
                    (None, norm_pane)
                )

            if session is not None or (norm_pane is None and tab is not None):
                return tab, session

            elapsed = time.monotonic() - start

            # For single-pane windows, don't stall waiting for `tmuxWindowPane` if the tab already exists.
            if tab is not None and session is None and elapsed >= 0.4:
                tab_sessions = list(getattr(tab, "sessions", []) or [])
                if len(tab_sessions) == 1:
                    return tab, tab_sessions[0]

            # Only call `set_window_visible(True)` when the tab itself has STILL not materialized.
            if (
                tab is None
                and reveal_conn is not None
                and norm_win
                and not revealed
                and elapsed >= reveal_after
            ):
                revealed = True
                logger.info(
                    "Window %s did not materialize after %.2fs; revealing via set_window_visible",
                    norm_win,
                    elapsed,
                )
                try:
                    await self._set_window_visible(reveal_conn, norm_win, True)
                except Exception as exc:
                    logger.warning("Fallback set_window_visible(%s, True) failed: %s", norm_win, exc)

            if time.monotonic() >= deadline:
                return tab, session
            await asyncio.sleep(interval)

    async def _run_tmux_cmd(
        self,
        args: List[str],
        *,
        tmux_conn: Optional[Any] = None,
    ) -> Optional[str]:
        """Execute a tmux command over an active `-CC` connection or local tmux CLI."""
        if tmux_conn is not None:
            formatted: List[str] = []
            for arg in args:
                if _has_control_chars(arg):
                    raise ValueError("Control characters are not allowed in tmux arguments.")
                if any(ch in arg for ch in (" ", "\t", '"', "'", ";")):
                    formatted.append(quote_tmux_arg(arg))
                elif "#" in arg:
                    formatted.append(f"'{arg}'")
                else:
                    formatted.append(arg)
            cmd = " ".join(formatted)
            try:
                return await self._send_conn_cmd(
                    tmux_conn, cmd, timeout=TMUX_ACTION_CMD_TIMEOUT_SECONDS
                )
            except Exception as exc:
                logger.debug("tmux -CC command failed (%s): %s", cmd, exc)
                return None
        return await self._local_run_fn(args)

    async def _prepare_session_for_host_window(
        self,
        session_id: Optional[str],
        host_window_id: Optional[str],
        *,
        only_window_id: Optional[str] = None,
        tmux_conn: Optional[Any] = None,
        reset_window_settings: bool = True,
        local_switch: Optional[List[str]] = None,
    ) -> bool:
        """Pin session windows to `host_window_id` and hide unclicked sibling windows.

        iTerm2's `TmuxController` persists per-session `@affinities`, `@origins`,
        `@buried_indexes`, and `@hidden` in tmux options. Clearing stale multi-window
        coordinates and pinning all window IDs to the current iTerm2 `window_id`
        (`pty-...`) prevents `switch-client` or `tmux -CC attach` from spawning
        separate OS windows, while `@hidden` ensures clicking one window does not
        flood the window with every other window in the session.
        """
        if not session_id:
            return False

        raw_wins = await self._run_tmux_cmd(
            ["list-windows", "-t", session_id, "-F", "#{window_id}"],
            tmux_conn=tmux_conn,
        )
        if raw_wins is None:
            return False
        win_ids: List[str] = []
        if raw_wins:
            for line in raw_wins.splitlines():
                norm = normalize_window_id(line)
                if norm and norm not in win_ids:
                    win_ids.append(norm)
        if only_window_id and only_window_id not in win_ids:
            win_ids.append(only_window_id)

        if reset_window_settings:
            for opt in ("@origins", "@buried_indexes", "@per_window_settings"):
                await self._run_tmux_cmd(
                    ["set-option", "-u", "-t", session_id, opt], tmux_conn=tmux_conn
                )

        placement_commands = []
        if host_window_id and win_ids:
            encoded_aff = encode_iterm_affinities(win_ids, host_window_id)
            placement_commands.append(["set-option", "-t", session_id, "@affinities", encoded_aff])

        hidden_ids: List[str] = []
        if only_window_id and win_ids:
            hidden_ids = [w for w in win_ids if w != only_window_id]
            if hidden_ids:
                encoded_hidden = encode_iterm_hidden(hidden_ids)
                placement_commands.append(["set-option", "-t", session_id, "@hidden", encoded_hidden])
            else:
                placement_commands.append(["set-option", "-qu", "-t", session_id, "@hidden"])

        if local_switch:
            # Queue placement and switch together so iTerm2 cannot save its
            # previous window layout between these tmux commands.
            batch: List[str] = []
            for command in placement_commands:
                batch.extend([*command, ";"])
            if await self._local_run_fn([*batch, *local_switch]) is None:
                return False
        else:
            for command in placement_commands:
                if await self._run_tmux_cmd(command, tmux_conn=tmux_conn) is None:
                    return False

        logger.info(
            "Prepared tmux session %s for host_window=%s (target_window=%s, all=%s, hidden=%s)",
            session_id,
            host_window_id,
            only_window_id,
            win_ids,
            hidden_ids,
        )
        return True

    async def _consolidate_tabs_into_host_window(
        self,
        host_window_id: Optional[str],
        conn_id: Optional[str],
        *,
        target_window_id: Optional[str] = None,
    ) -> int:
        """Pull stray tabs belonging to `conn_id` back into `host_window_id`."""
        if not host_window_id or not conn_id:
            return 0
        app = await self._get_app()
        windows = self._iter_windows(app)
        host_window = next(
            (w for w in windows if getattr(w, "window_id", None) == host_window_id),
            None,
        )
        if host_window is None or not hasattr(host_window, "async_set_tabs"):
            return 0

        norm_target = normalize_window_id(target_window_id)
        stray_tabs: List[Any] = []
        for other_win in windows:
            if getattr(other_win, "window_id", None) == host_window_id:
                continue
            for tab in getattr(other_win, "tabs", []) or []:
                tab_conn = getattr(tab, "tmux_connection_id", None) or None
                tab_win = normalize_window_id(getattr(tab, "tmux_window_id", None))
                if tab_conn == conn_id and (norm_target is None or tab_win == norm_target):
                    stray_tabs.append(tab)

        if not stray_tabs:
            return 0

        existing_tabs = list(getattr(host_window, "tabs", []) or [])
        existing_ids = {getattr(t, "tab_id", id(t)) for t in existing_tabs}
        to_add = [t for t in stray_tabs if getattr(t, "tab_id", id(t)) not in existing_ids]
        if not to_add:
            return 0

        try:
            await host_window.async_set_tabs([*existing_tabs, *to_add])
            logger.info(
                "Consolidated %d stray tmux tab(s) into host window %s",
                len(to_add),
                host_window_id,
            )
            return len(to_add)
        except Exception as exc:
            logger.warning("Failed to consolidate stray tabs into %s: %s", host_window_id, exc)
            return 0

    async def _resolve_session_active_window(
        self,
        session_id: Optional[str],
        *,
        tmux_conn: Optional[Any] = None,
    ) -> Optional[str]:
        """Return the active (or first) tmux window ID of `session_id`."""
        if not session_id:
            return None
        raw = await self._run_tmux_cmd(
            ["list-windows", "-t", session_id, "-F", f"#{{window_id}}{SEP}#{{window_active}}"],
            tmux_conn=tmux_conn,
        )
        if not raw:
            return None
        first_win: Optional[str] = None
        for line in raw.splitlines():
            if not line.strip():
                continue
            parts = line.split(SEP, 1)
            wid = normalize_window_id(parts[0])
            if not wid:
                continue
            if first_win is None:
                first_win = wid
            if len(parts) > 1 and parts[1].strip() == "1":
                return wid
        return first_win

    async def _hide_other_visible_windows(
        self,
        tmux_conn: Any,
        conn_id: Optional[str],
        *,
        keep_window_id: Optional[str],
    ) -> int:
        """Auto-hide every visible tmux window on `conn_id` except `keep_window_id`.

        Only hides sibling windows after confirming `keep_window_id` is already open
        as a visible tab on `conn_id`, ensuring the host iTerm2 window never drops
        to zero tabs.
        """
        keep_win = normalize_window_id(keep_window_id)
        if not conn_id or not keep_win or tmux_conn is None:
            return 0

        app = await self._get_app()
        state = await self._scan_iterm_state(app)
        if (conn_id, keep_win) not in state.visible_tabs:
            return 0

        others = sorted(
            w_id
            for (c_id, w_id) in state.visible_tabs
            if c_id == conn_id and w_id != keep_win
        )
        hidden = 0
        for other_win in others:
            try:
                await self._set_window_visible(tmux_conn, other_win, False)
                hidden += 1
                logger.info(
                    "Auto-hid inactive tmux window %s on conn=%s (active=%s)",
                    other_win,
                    conn_id,
                    keep_win,
                )
            except Exception as exc:
                logger.warning("Failed to auto-hide tmux window %s: %s", other_win, exc)
        return hidden

    async def activate_notification(
        self, *, server_id: str, window_id: str, pane_id: Optional[str] = None,
        before_activate: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """Resolve a banner within its exact server generation, then use native navigation."""
        norm_win = normalize_window_id(window_id)
        norm_pane = normalize_pane_id(pane_id)
        if not valid_server_id(server_id) or not norm_win or (pane_id is not None and not norm_pane):
            return {"handled": True, "ok": False, "error": "Invalid notification target."}
        async with self._activate_lock:
            matches = []
            for conn in await self._get_tmux_connections():
                try:
                    identity = await self._ensure_conn_server_id(
                        conn, timeout=TMUX_ACTION_CMD_TIMEOUT_SECONDS
                    )
                except Exception:
                    continue
                if identity == server_id:
                    matches.append(conn)
            if not matches:
                return {"handled": False, "ok": False}

            raw = await self._send_conn_cmd(
                matches[0],
                f"list-panes -a -F '{LIST_PANES_FORMAT}'",
                timeout=TMUX_ACTION_CMD_TIMEOUT_SECONDS,
            )
            snapshot = build_tree_snapshot((raw or "").splitlines(), source="tmux-cc")
            targets = [(sess, win) for sess in snapshot.sessions for win in sess.windows
                       if win.window_id == norm_win]
            if not targets or (norm_pane and not any(p.pane_id == norm_pane for p in targets[0][1].panes)):
                return {"handled": True, "ok": False, "error": "Notification window or pane no longer exists."}
            selected_conn = matches[0]
            selected_session = targets[0][0]
            # Linked windows stay in the attached session when possible.
            for conn in matches:
                _, attached, _ = await self._query_connection_identity(conn)
                target = next((sess for sess, _ in targets if sess.session_id == attached), None)
                if target is not None:
                    selected_conn, selected_session = conn, target
                    break
            if before_activate:
                await before_activate()
            result = await self._activate_target_unlocked(
                connection_id=selected_conn.connection_id, session_id=selected_session.session_id,
                window_id=norm_win, pane_id=norm_pane, expected_server_id=server_id,
            )
            return {"handled": True, **result}

    async def activate_target(
        self,
        *,
        connection_id: Optional[str] = None,
        session_id: Optional[str] = None,
        window_id: Optional[str] = None,
        pane_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Serialize activations and skip stale clicks superseded while waiting."""
        self._activate_seq += 1
        req_seq = self._activate_seq

        async def activate_if_current() -> Dict[str, Any]:
            async with self._activate_lock:
                if req_seq != self._activate_seq:
                    return {"ok": True, "mode": "superseded"}
                return await self._activate_target_unlocked(
                    connection_id=connection_id, session_id=session_id,
                    window_id=window_id, pane_id=pane_id,
                )

        try:
            return await asyncio.wait_for(activate_if_current(), timeout=ACTIVATION_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning(
                "Window activation timed out (conn=%s, session=%s, window=%s, pane=%s)",
                connection_id,
                session_id,
                window_id,
                pane_id,
            )
            return {"ok": False, "error": "iTerm2/tmux did not respond in time. Please try again."}

    async def _activate_target_unlocked(
        self,
        *,
        connection_id: Optional[str] = None,
        session_id: Optional[str] = None,
        window_id: Optional[str] = None,
        pane_id: Optional[str] = None,
        expected_server_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Focus a tmux session, window, or specific split pane natively inside iTerm2."""
        norm_sess: Optional[str] = None
        if session_id is not None and str(session_id).strip() != "":
            norm_sess = normalize_session_id(session_id)
            if norm_sess is None:
                return {"ok": False, "error": f"Invalid session_id: {session_id!r}"}

        norm_win: Optional[str] = None
        if window_id is not None and str(window_id).strip() != "":
            norm_win = normalize_window_id(window_id)
            if norm_win is None:
                return {"ok": False, "error": f"Invalid window_id: {window_id!r}"}

        norm_pane: Optional[str] = None
        if pane_id is not None and str(pane_id).strip() != "":
            norm_pane = normalize_pane_id(pane_id)
            if norm_pane is None:
                return {"ok": False, "error": f"Invalid pane_id: {pane_id!r}"}

        if not norm_sess and not norm_win and not norm_pane:
            return {"ok": False, "error": "Missing target session, window, or pane ID."}

        initial_app = await self._get_app()
        host_window = self._current_window(initial_app)
        if host_window is None:
            wins = self._iter_windows(initial_app)
            host_window = wins[0] if wins else None
        host_window_id = getattr(host_window, "window_id", None)

        logger.info(
            "activate_target(conn=%s, session=%s, window=%s, pane=%s, host_window=%s)",
            connection_id,
            norm_sess,
            norm_win,
            norm_pane,
            host_window_id,
        )

        tmux_conns = await self._get_tmux_connections()
        if not tmux_conns:
            if connection_id is not None:
                return {"ok": False, "error": "Target tmux connection is no longer available."}
            if norm_sess and norm_win is None:
                norm_win = await self._resolve_session_active_window(norm_sess, tmux_conn=None)
            return await self._bootstrap_local_attach(
                norm_sess, norm_win, norm_pane, host_window=host_window
            )

        if not connection_id:
            return {"ok": False, "error": "Tmux connections changed; tree refreshed."}

        # Prefer a connection already attached to `norm_sess`, otherwise the requested conn.
        target_conn = next(
            (conn for conn in tmux_conns if conn.connection_id == connection_id), None
        )
        if target_conn is None:
            return {"ok": False, "error": "Target tmux connection is no longer available."}

        local_client = await self._find_local_client(target_conn)
        local_server_id = None
        if local_client is not None:
            local_server_id, attached_sess_for_conn, client_name_for_conn = local_client
        else:
            _, attached_sess_for_conn, client_name_for_conn = await self._query_connection_identity(
                target_conn
            )
        if expected_server_id is not None:
            current = local_server_id
            if local_client is None:
                current = await self._ensure_conn_server_id(target_conn)
            if current != expected_server_id:
                return {"ok": False, "error": "Tmux server changed before activation."}

        conn_id = getattr(target_conn, "connection_id", None)
        command_conn = None if local_client is not None else target_conn
        if norm_sess and norm_win is None:
            norm_win = await self._resolve_session_active_window(norm_sess, tmux_conn=command_conn)

        different_session = bool(
            norm_sess and attached_sess_for_conn and norm_sess != attached_sess_for_conn
        )
        tab = None
        session = None
        if not different_session:
            state = await self._scan_iterm_state(initial_app)
            if norm_win:
                tab = state.visible_tabs.get((conn_id, norm_win)) or state.visible_tabs.get(
                    (None, norm_win)
                )
            if norm_pane:
                session = state.pane_sessions.get((conn_id, norm_pane)) or state.pane_sessions.get(
                    (None, norm_pane)
                )

        switch_session_id = norm_sess or attached_sess_for_conn
        if switch_session_id and (different_session or (norm_win and tab is None and host_window_id)):
            return await self._switch_client_in_host(
                target_conn,
                client_name_for_conn,
                switch_session_id,
                host_window,
                norm_win,
                norm_pane,
                reset_window_settings=different_session,
                use_local=local_client is not None,
            )

        # Reveal hidden tmux window if not currently visible as an iTerm2 tab.
        if norm_win and tab is None:
            logger.info("Revealing hidden tmux window %s on conn=%s", norm_win, conn_id)
            try:
                await self._set_window_visible(target_conn, norm_win, True)
            except Exception as exc:
                logger.warning("set_window_visible(%s, True) failed: %s", norm_win, exc)
            tab, session = await self._wait_for_target(
                conn_id, norm_win, norm_pane, timeout=1.5, interval=0.05
            )
            moved = await self._consolidate_tabs_into_host_window(
                host_window_id, conn_id, target_window_id=norm_win
            )
            if moved > 0:
                tab, session = await self._wait_for_target(
                    conn_id, norm_win, norm_pane, timeout=0.5, interval=0.05
                )

        await self._focus_and_ack(
            command_conn, conn_id, tab, session, norm_win, norm_pane,
            local_session=attached_sess_for_conn if local_client is not None else None,
        )
        await self._hide_other_visible_windows(target_conn, conn_id, keep_window_id=norm_win)
        return {"ok": True, "mode": "direct"}

    async def _switch_client_in_host(
        self,
        tmux_conn: Any,
        client_name: str,
        session_id: str,
        host_window: Optional[Any],
        window_id: Optional[str],
        pane_id: Optional[str],
        *,
        reset_window_settings: bool,
        use_local: bool = False,
    ) -> Dict[str, Any]:
        conn_id = getattr(tmux_conn, "connection_id", None)
        host_id = getattr(host_window, "window_id", None)
        anchor = None
        command_conn = None if use_local else tmux_conn
        try:
            # iTerm2 closes this client's tabs on %session-changed, even when
            # switching back to the same session. Keep the host itself alive.
            if host_window is not None and all(
                getattr(tab, "tmux_connection_id", None) == conn_id
                for tab in host_window.tabs
            ):
                anchor = await host_window.async_create_tab(command="/bin/sleep 30", select=False)
                if anchor is None:
                    raise RuntimeError("Could not keep the iTerm2 window open during the switch.")

            target = f"{session_id}:{window_id}" if window_id else session_id
            switch_args = ["switch-client"]
            if client_name:
                switch_args.extend(["-c", client_name])
            switch_args.extend(["-t", target])
            logger.info("Switching tmux client to %s on conn=%s (local=%s)", target, conn_id, use_local)
            # Reopen through the initial attachment path so iTerm2 reloads
            # @affinities before displaying the target tab.
            prepared = await self._prepare_session_for_host_window(
                session_id,
                host_id,
                only_window_id=window_id,
                tmux_conn=command_conn,
                reset_window_settings=reset_window_settings,
                local_switch=switch_args if use_local else None,
            )
            if not prepared:
                raise RuntimeError("Could not prepare the tmux session for the iTerm2 window.")
            if not use_local and await self._run_tmux_cmd(switch_args, tmux_conn=tmux_conn) is None:
                raise RuntimeError("Could not switch the tmux client.")
            tab, session = await self._wait_for_target(
                conn_id,
                window_id,
                pane_id,
                timeout=2.0,
                interval=0.06,
                reveal_conn=tmux_conn if not host_id else None,
            )
            moved = await self._consolidate_tabs_into_host_window(
                host_id, conn_id, target_window_id=window_id
            )
            if moved > 0:
                tab, session = await self._wait_for_target(
                    conn_id, window_id, pane_id, timeout=0.5, interval=0.05
                )
            await self._focus_and_ack(
                command_conn, conn_id, tab, session, window_id, pane_id,
                local_session=session_id if use_local else None,
            )
            await self._hide_other_visible_windows(tmux_conn, conn_id, keep_window_id=window_id)
            return {"ok": True, "mode": "switch-client"}
        finally:
            if anchor is not None:
                try:
                    await asyncio.wait_for(anchor.async_close(force=True), timeout=0.5)
                except Exception as exc:
                    logger.warning("Could not close the temporary iTerm2 tab: %s", exc)

    async def _focus_and_ack(
        self,
        tmux_conn: Optional[Any],
        conn_id: Optional[str],
        tab: Optional[Any],
        session: Optional[Any],
        norm_win: Optional[str],
        norm_pane: Optional[str],
        *,
        local_session: Optional[str] = None,
    ) -> None:
        """Activate native iTerm2 tab/pane and clear bell/unread state in tmux."""
        if norm_win and tab is None:
            raise RuntimeError("Target native tab did not become visible; acknowledgement skipped.")
        if tab is not None and not (getattr(tab, "sessions", []) or []):
            raise RuntimeError("Target tab has no terminal panes yet; acknowledgement skipped.")
        if norm_pane and session is None and tab is not None:
            panes = list(getattr(tab, "sessions", []) or [])
            if len(panes) != 1:
                raise RuntimeError("Target native pane did not become available; acknowledgement skipped.")
            session = panes[0]
        if session is None and tab is not None:
            session = getattr(tab, "current_session", None)

        if session is not None:
            if tab is not None and session not in (getattr(tab, "sessions", []) or []):
                raise RuntimeError("Target pane moved to another window; acknowledgement skipped.")
            if norm_pane:
                try:
                    actual_pane = normalize_pane_id(await session.async_get_variable("tmuxWindowPane"))
                except Exception:
                    actual_pane = None  # The native pane variable can lag behind tab creation.
                if actual_pane and actual_pane != norm_pane:
                    raise RuntimeError("Target native pane changed; acknowledgement skipped.")
            await session.async_activate(select_tab=True, order_window_front=True)
        elif tab is not None:
            await tab.async_activate(order_window_front=True)
        else:
            raise RuntimeError("No native target to activate; acknowledgement skipped.")

        async def run(args: List[str]) -> str:
            result = await self._run_tmux_cmd(args, tmux_conn=tmux_conn)
            if result is None:
                raise RuntimeError(f"tmux {args[0]} failed while activating the window.")
            return result

        # Sync tmux active window/pane so `window_bell_flag` and hooks acknowledge cleanly.
        if norm_win:
            target = f"{local_session}:{norm_win}" if local_session else norm_win
            await run(["select-window", "-t", target])
        if norm_pane:
            await run(["select-pane", "-t", norm_pane])

        # Selecting an already-current window need not emit a change hook. Use the
        # same idempotent acknowledgement handler explicitly, on the target server.
        if norm_win:
            groups = await run(["show-options", "-wqv", "-t", norm_win, "@agent_notify_groups"])
            if groups and groups.strip() not in ("", "[]"):
                command = ('python3 "$HOME/.config/tmux/agent-notify.py" '
                           f'--socket #{{q:socket_path}} seen {norm_win}')
                await run(["run-shell", command])

        if norm_pane is None and session is not None:
            try:
                norm_pane = normalize_pane_id(await session.async_get_variable("tmuxWindowPane"))
            except Exception:
                pass
        if norm_pane:
            self._unread_panes.discard((conn_id, norm_pane))
            self._unread_panes.discard((None, norm_pane))

    async def _bootstrap_local_attach(
        self,
        session_id: Optional[str],
        window_id: Optional[str],
        pane_id: Optional[str],
        *,
        host_window: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Attach a detached local tmux session in the current iTerm2 window via `tmux -CC`."""
        if not session_id:
            return {"ok": False, "error": "Missing target tmux session ID."}

        window = host_window
        if window is None:
            app = await self._get_app()
            window = self._current_window(app)
            if window is None:
                windows = self._iter_windows(app)
                window = windows[0] if windows else None
        if window is None:
            return {"ok": False, "error": "No open iTerm2 window found."}

        host_window_id = getattr(window, "window_id", None)
        await self._prepare_session_for_host_window(
            session_id,
            host_window_id,
            only_window_id=window_id,
            tmux_conn=None,
        )

        tab = await window.async_create_tab()
        shell_session = getattr(tab, "current_session", None)
        if shell_session is None:
            return {"ok": False, "error": "Could not open a tab to attach tmux -CC."}

        attach_cmd = f"exec tmux -CC attach-session -t {shlex.quote(session_id)}\n"
        logger.info("Bootstrapping local tmux -CC in host_window=%s: %s", host_window_id, attach_cmd.strip())
        await shell_session.async_send_text(attach_cmd)

        # Wait briefly for the tmux -CC connection and requested tab/pane to appear.
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            conns = await self._get_tmux_connections()
            if conns:
                conn = conns[0]
                conn_id = getattr(conn, "connection_id", None)
                found_tab, found_sess = await self._wait_for_target(
                    conn_id, window_id, pane_id, timeout=1.2, interval=0.06, reveal_conn=conn
                )
                moved = await self._consolidate_tabs_into_host_window(
                    host_window_id, conn_id, target_window_id=window_id
                )
                if moved > 0:
                    found_tab, found_sess = await self._wait_for_target(
                        conn_id, window_id, pane_id, timeout=0.5, interval=0.05
                    )
                await self._focus_and_ack(
                    conn, conn_id, found_tab, found_sess, window_id, pane_id
                )
                await self._hide_other_visible_windows(conn, conn_id, keep_window_id=window_id)
                return {"ok": True, "mode": "bootstrap-local"}
            await asyncio.sleep(0.1)

        return {"ok": True, "mode": "bootstrap-local-pending"}

    async def toggle_window_visibility(
        self,
        *,
        connection_id: Optional[str],
        window_id: str,
        visible: bool,
    ) -> Dict[str, Any]:
        """Show or hide a tmux window as a native tab inside iTerm2."""
        norm_win = normalize_window_id(window_id)
        if not norm_win:
            return {"ok": False, "error": f"Invalid window_id: {window_id!r}"}
        if not connection_id:
            return {"ok": False, "error": "Tmux connections changed; tree refreshed."}
        conn = await self._find_connection(connection_id)
        if conn is None:
            return {"ok": False, "error": "Target tmux connection is no longer available."}
        app = await self._get_app()
        host_win = self._current_window(app)
        host_window_id = getattr(host_win, "window_id", None)
        conn_id = getattr(conn, "connection_id", None)
        await self._set_window_visible(conn, norm_win, visible)
        if visible and host_window_id:
            await self._wait_for_target(conn_id, norm_win, None, timeout=1.0, interval=0.05)
            await self._consolidate_tabs_into_host_window(
                host_window_id, conn_id, target_window_id=norm_win
            )
        return {"ok": True, "visible": visible}

    async def create_window(
        self,
        *,
        connection_id: Optional[str],
        session_id: str,
        name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Serialize window creation with activations so tab visibility updates never race."""
        async with self._activate_lock:
            return await self._create_window_unlocked(
                connection_id=connection_id,
                session_id=session_id,
                name=name,
            )

    async def _create_window_unlocked(
        self,
        *,
        connection_id: Optional[str],
        session_id: str,
        name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a new tmux window inside the specified session."""
        norm_sess = normalize_session_id(session_id)
        if not norm_sess:
            return {"ok": False, "error": f"Invalid session_id: {session_id!r}"}
        clean_name = name.strip() if name is not None else ""
        if clean_name and _has_control_chars(clean_name):
            return {"ok": False, "error": "Window name cannot contain control characters."}
        escaped_name = _escape_tmux_format(clean_name) if clean_name else ""
        win_target = f"{norm_sess}:"

        tmux_conns = await self._get_tmux_connections()
        if tmux_conns:
            if not connection_id:
                return {"ok": False, "error": "Tmux connections changed; tree refreshed."}
            conn = next(
                (c for c in tmux_conns if getattr(c, "connection_id", None) == connection_id),
                None,
            )
            if conn is None:
                return {"ok": False, "error": "Target tmux connection is no longer available."}
            _srv, attached_sess, _client = await self._query_connection_identity(conn)
            app = await self._get_app()
            host_win = self._current_window(app)
            if host_win is None:
                wins = self._iter_windows(app)
                host_win = wins[0] if wins else None
            host_window_id = getattr(host_win, "window_id", None)
            conn_id = getattr(conn, "connection_id", None)
            is_attached_session = attached_sess == norm_sess
            cmd = f"new-window -t {win_target} -P -F '#{{window_id}}'"
            if not is_attached_session:
                cmd = f"new-window -d -t {win_target} -P -F '#{{window_id}}'"
            if escaped_name:
                cmd += f" -n {quote_tmux_arg(escaped_name)}"
            logger.info(
                "Creating new tmux window in session=%s (conn=%s, host_window=%s, attached=%s)",
                norm_sess,
                conn_id,
                host_window_id,
                is_attached_session,
            )
            raw_out = await self._send_conn_cmd(
                conn, cmd, timeout=TMUX_ACTION_CMD_TIMEOUT_SECONDS
            )
            new_win_id = (
                normalize_window_id(raw_out.strip().splitlines()[0])
                if raw_out and raw_out.strip()
                else None
            )
            logger.info("Created tmux window %s in session=%s", new_win_id, norm_sess)
            if is_attached_session and host_window_id:
                if new_win_id:
                    found_tab, found_sess = await self._wait_for_target(
                        conn_id,
                        new_win_id,
                        None,
                        timeout=1.5,
                        interval=0.05,
                        reveal_conn=conn,
                    )
                    moved = await self._consolidate_tabs_into_host_window(
                        host_window_id, conn_id, target_window_id=new_win_id
                    )
                    if moved > 0:
                        found_tab, found_sess = await self._wait_for_target(
                            conn_id, new_win_id, None, timeout=0.5, interval=0.05
                        )
                    await self._focus_and_ack(conn, conn_id, found_tab, found_sess, new_win_id, None)
                    await self._hide_other_visible_windows(conn, conn_id, keep_window_id=new_win_id)
                else:
                    await asyncio.sleep(0.2)
                    await self._consolidate_tabs_into_host_window(host_window_id, conn_id)
            return {"ok": True, "window_id": new_win_id}

        if connection_id is not None:
            return {"ok": False, "error": "Target tmux connection is no longer available."}

        args = ["new-window", "-t", win_target]
        if escaped_name:
            args.extend(["-n", escaped_name])
        res = await self._local_run_fn(args)
        if res is None:
            return {"ok": False, "error": "Failed to create tmux window."}
        return {"ok": True}

    async def create_window_in_current_session(
        self,
        *,
        name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create and focus a new tmux window in the currently active session (`Ctrl+b c`)."""
        clean_name = name.strip() if name is not None else ""
        if clean_name and _has_control_chars(clean_name):
            return {"ok": False, "error": "Window name cannot contain control characters."}

        app = await self._get_app()
        host_win = self._current_window(app)
        if host_win is None:
            wins = self._iter_windows(app)
            host_win = wins[0] if wins else None

        tmux_conns = await self._get_tmux_connections()
        if tmux_conns:
            preferred_conn_id: Optional[str] = None
            if host_win is not None:
                cur_tab = getattr(host_win, "current_tab", None)
                preferred_conn_id = getattr(cur_tab, "tmux_connection_id", None) or None
                if not preferred_conn_id:
                    for tab in getattr(host_win, "tabs", []) or []:
                        cid = getattr(tab, "tmux_connection_id", None) or None
                        if cid:
                            preferred_conn_id = cid
                            break

            target_conn = None
            if preferred_conn_id:
                target_conn = next(
                    (c for c in tmux_conns if getattr(c, "connection_id", None) == preferred_conn_id),
                    None,
                )
            if target_conn is None:
                target_conn = tmux_conns[0]

            conn_id = getattr(target_conn, "connection_id", None)
            _srv, attached_sess, _client = await self._query_connection_identity(target_conn)
            if not attached_sess and self._last_snapshot is not None:
                for sess in self._last_snapshot.sessions:
                    if sess.connection_id == conn_id and (sess.iterm_attached or sess.attached):
                        attached_sess = sess.session_id
                        break
            if not attached_sess:
                return {"ok": False, "error": "Could not determine the active tmux session."}
            return await self.create_window(
                connection_id=conn_id,
                session_id=attached_sess,
                name=name,
            )

        snapshot = self._last_snapshot
        if snapshot is None or snapshot.source != "local-cli":
            snapshot = await self.collect_snapshot()
        if snapshot.source != "local-cli" or not snapshot.sessions:
            return {"ok": False, "error": "No active tmux session found."}
        target_sess_node = next(
            (s for s in snapshot.sessions if s.attached), snapshot.sessions[0]
        )
        sess_id = normalize_session_id(target_sess_node.session_id)
        if not sess_id:
            return {"ok": False, "error": f"Invalid session_id: {target_sess_node.session_id!r}"}
        win_target = f"{sess_id}:"
        args = ["new-window", "-t", win_target, "-P", "-F", "#{window_id}"]
        if clean_name:
            args.extend(["-n", _escape_tmux_format(clean_name)])
        raw_out = await self._local_run_fn(args)
        if raw_out is None:
            return {"ok": False, "error": "Failed to create tmux window."}
        new_win_id = (
            normalize_window_id(raw_out.strip().splitlines()[0])
            if raw_out.strip()
            else None
        )
        async with self._activate_lock:
            return await self._bootstrap_local_attach(
                sess_id, new_win_id, None, host_window=host_win
            )

    async def rename_target(
        self,
        *,
        connection_id: Optional[str],
        target_type: str,
        target_id: str,
        new_name: str,
    ) -> Dict[str, Any]:
        """Rename a tmux session or window."""
        clean_name = new_name.strip()
        if not clean_name:
            return {"ok": False, "error": "Name cannot be empty."}
        if _has_control_chars(clean_name):
            return {"ok": False, "error": "Name cannot contain control characters."}
        if target_type not in {"session", "window"}:
            return {"ok": False, "error": f"Unsupported target_type: {target_type}"}

        subcmd = "rename-session" if target_type == "session" else "rename-window"
        norm_target = (
            normalize_session_id(target_id)
            if target_type == "session"
            else normalize_window_id(target_id)
        )
        if not norm_target:
            return {"ok": False, "error": f"Invalid {target_type} ID: {target_id!r}"}

        escaped_name = _escape_tmux_format(clean_name)
        tmux_conns = await self._get_tmux_connections()
        if tmux_conns:
            if not connection_id:
                return {"ok": False, "error": "Tmux connections changed; tree refreshed."}
            conn = next(
                (c for c in tmux_conns if getattr(c, "connection_id", None) == connection_id),
                None,
            )
            if conn is None:
                return {"ok": False, "error": "Target tmux connection is no longer available."}
            await self._send_conn_cmd(
                conn,
                f"{subcmd} -t {norm_target} {quote_tmux_arg(escaped_name)}",
                timeout=TMUX_ACTION_CMD_TIMEOUT_SECONDS,
            )
            return {"ok": True}

        if connection_id is not None:
            return {"ok": False, "error": "Target tmux connection is no longer available."}

        res = await self._local_run_fn([subcmd, "-t", norm_target, escaped_name])
        if res is None:
            return {"ok": False, "error": f"Failed to run {subcmd}."}
        return {"ok": True}

    async def _list_live_sessions(self, tmux_conn: Optional[Any]) -> Optional[Set[str]]:
        """Return live normalized session IDs on `tmux_conn` (or local CLI), or None on error."""
        raw = await self._run_tmux_cmd(
            ["list-sessions", "-F", "#{session_id}"], tmux_conn=tmux_conn
        )
        if raw is None:
            return None
        live: Set[str] = set()
        for line in raw.splitlines():
            session_id = normalize_session_id(line)
            if session_id is not None:
                live.add(session_id)
        return live

    async def _write_server_session_orders(
        self,
        tmux_conn: Optional[Any],
        updates: List[Tuple[str, int]],
    ) -> List[Tuple[str, int]]:
        """Write `@tmux_tree_order` for one server's sessions.

        Returns:
            The updates that are not confirmed as written (empty on success).

        Over `-CC` every `set-option` is a separate request: tmux answers a
        `;`-chained line with one `%begin/%end` block per command, while iTerm2
        pairs each `async_send_command` with a single block, so chaining would
        shift every later reply on that connection. The local CLI chains them
        in one process; tmux stops at the first failing command there, so a
        failure leaves all updates unconfirmed.
        """
        if not updates:
            return []
        if tmux_conn is not None:
            failed: List[Tuple[str, int]] = []
            for session_id, index in updates:
                cmd = f"set-option -t {session_id} {SESSION_ORDER_OPTION} {index}"
                try:
                    await self._send_conn_cmd(
                        tmux_conn, cmd, timeout=TMUX_ACTION_CMD_TIMEOUT_SECONDS
                    )
                except Exception as exc:
                    logger.debug("tmux -CC set-option failed (%s): %s", cmd, exc)
                    failed.append((session_id, index))
            return failed

        cli_args: List[str] = []
        for session_id, index in updates:
            if cli_args:
                cli_args.append(";")
            cli_args.extend(
                ["set-option", "-t", session_id, SESSION_ORDER_OPTION, str(index)]
            )
        if (await self._local_run_fn(cli_args)) is None:
            return list(updates)
        return []

    async def reorder_sessions(self, sessions: object) -> Dict[str, Any]:
        """Store a user-chosen session order as `@tmux_tree_order` options.

        Args:
            sessions: The full desired order, as a list of
                `{"connection_id": ..., "session_id": ...}` dicts. Each
                session's list index is written to its own tmux server, so
                sessions from several servers can interleave. Sessions that
                no longer exist (including ones killed while writing) are
                skipped.
        """
        if not isinstance(sessions, list) or not sessions:
            return {"ok": False, "error": "sessions must be a non-empty list."}

        # Resolve every target first so a bad entry changes nothing.
        open_conns = await self._get_tmux_connections()
        targets: List[Tuple[Optional[Any], str]] = []
        seen_targets: Set[Tuple[int, str]] = set()
        servers_by_key: Dict[int, Optional[Any]] = {}
        for entry in sessions:
            if not isinstance(entry, dict):
                return {"ok": False, "error": f"Invalid session entry: {entry}"}
            session_id = normalize_session_id(entry.get("session_id"))
            if session_id is None:
                return {"ok": False, "error": f"Invalid session entry: {entry}"}
            connection_id = entry.get("connection_id")
            if not open_conns:
                conn = None
            elif connection_id:
                conn = next(
                    (c for c in open_conns if getattr(c, "connection_id", None) == connection_id),
                    None,
                )
            else:
                return {
                    "ok": False,
                    "error": "Tmux connections changed; tree refreshed.",
                }
            if connection_id and conn is None:
                return {
                    "ok": False,
                    "error": "Target tmux connection is no longer available.",
                }
            server_key = id(conn)
            target_key = (server_key, session_id)
            if target_key in seen_targets:
                continue
            seen_targets.add(target_key)
            servers_by_key.setdefault(server_key, conn)
            targets.append((conn, session_id))

        live_by_server: Dict[int, Set[str]] = {}
        for server_key, conn in servers_by_key.items():
            live = await self._list_live_sessions(conn)
            if live is None:
                return {"ok": False, "error": "Failed to query active tmux sessions."}
            live_by_server[server_key] = live

        live_targets = [
            (conn, session_id)
            for conn, session_id in targets
            if session_id in live_by_server[id(conn)]
        ]
        updates_by_server: Dict[int, List[Tuple[str, int]]] = {}
        for index, (conn, session_id) in enumerate(live_targets):
            updates_by_server.setdefault(id(conn), []).append((session_id, index))

        for server_key, updates in updates_by_server.items():
            conn = servers_by_key[server_key]
            failed = await self._write_server_session_orders(conn, updates)
            if not failed:
                continue
            # A failed write is only acceptable for a session killed since list-sessions.
            refreshed = await self._list_live_sessions(conn)
            if refreshed is None:
                return {"ok": False, "error": "Failed to store session order."}
            still_live = [(sid, idx) for sid, idx in failed if sid in refreshed]
            if len(still_live) == len(failed) or await self._write_server_session_orders(
                conn, still_live
            ):
                return {"ok": False, "error": "Failed to store session order."}
        return {"ok": True}

    async def jump_next_attention(self) -> Dict[str, Any]:
        """Jump to the longest-waiting window/pane that currently needs attention."""
        snapshot = await self.collect_snapshot()
        candidates: List[Tuple[int, float, int, int, Optional[str], str, str, Optional[str]]] = []

        for s_idx, sess in enumerate(snapshot.sessions):
            for w_idx, win in enumerate(sess.windows):
                if win.attention_count <= 0:
                    continue
                target_pane_id: Optional[str] = next(
                    (
                        pane.pane_id
                        for pane in win.panes
                        if pane.status == NodeStatus.ATTENTION.value and not pane.iterm_focused
                    ),
                    None,
                )
                if target_pane_id is None:
                    for pane in win.panes:
                        if pane.status == NodeStatus.ATTENTION.value:
                            target_pane_id = pane.pane_id
                            break
                if target_pane_id is None:
                    active_panes = [p for p in win.panes if p.tmux_active]
                    if active_panes:
                        target_pane_id = active_panes[0].pane_id
                    elif win.panes:
                        target_pane_id = win.panes[0].pane_id

                is_focused_win = any(pane.iterm_focused for pane in win.panes)
                has_unfocused_attn_pane = any(
                    pane.status == NodeStatus.ATTENTION.value and not pane.iterm_focused
                    for pane in win.panes
                )
                already_on_target = is_focused_win and not has_unfocused_attn_pane
                focus_rank = 1 if already_on_target else 0

                has_unread_bell = (
                    win.bell_flag
                    or win.notify_unread
                    or any(pane.status_reason == "unread bell" for pane in win.panes)
                )
                sort_ts = (
                    win.notify_at
                    if (has_unread_bell and win.notify_at > 0)
                    else float("inf")
                )
                candidates.append(
                    (
                        focus_rank,
                        sort_ts,
                        s_idx,
                        w_idx,
                        sess.connection_id,
                        sess.session_id,
                        win.window_id,
                        target_pane_id,
                    )
                )

        if not candidates:
            return {
                "ok": False,
                "empty": True,
                "error": "No sessions currently need attention.",
            }

        candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        _, _, _, _, conn_id, sess_id, win_id, pane_id = candidates[0]
        return await self.activate_target(
            connection_id=conn_id,
            session_id=sess_id,
            window_id=win_id,
            pane_id=pane_id,
        )
