"""iTerm2 KeystrokeMonitor/KeystrokeFilter and `@iterm2.RPC` controller for `choose-tree`."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from .bridge import TmuxTreeBridge
from .models import SessionNode, TreeSnapshot, WindowNode
from .nav import TreeNavController
from .parser import normalize_window_id

logger = logging.getLogger("iterm2_tmux_tree.keyboard")

PREFIX_TIMEOUT_SECONDS = 2.5
NAV_IDLE_TIMEOUT_SECONDS = 30.0
POST_ACTIVATE_RELEASE_DELAY_SECONDS = 0.08

# Standard macOS virtual keycodes (matching `iterm2.Keycode` values).
VK_ANSI_B = 11
VK_RETURN = 36
VK_TAB = 48
VK_SPACE = 49
VK_DELETE = 51
VK_ESCAPE = 53
VK_KEYPAD_ENTER = 76
VK_FORWARD_DELETE = 117
VK_LEFT = 123
VK_RIGHT = 124
VK_DOWN = 125
VK_UP = 126


def decode_keystroke(
    keystroke: Any,
    iterm2_module: Any,
) -> Tuple[str, bool, bool, bool, bool, str]:
    """Decode an `iterm2.Keystroke` into `(logical_key, ctrl, shift, alt, cmd, raw_chars)`."""
    mods = set(getattr(keystroke, "modifiers", []) or [])
    mod_cls = getattr(iterm2_module, "Modifier", None)

    ctrl = bool(mod_cls and getattr(mod_cls, "CONTROL", None) in mods)
    shift = bool(mod_cls and getattr(mod_cls, "SHIFT", None) in mods)
    alt = bool(mod_cls and getattr(mod_cls, "OPTION", None) in mods)
    cmd = bool(mod_cls and getattr(mod_cls, "COMMAND", None) in mods)

    raw_chars = getattr(keystroke, "characters", "") or ""
    ign_chars = getattr(keystroke, "characters_ignoring_modifiers", "") or ""

    try:
        keycode_obj = getattr(keystroke, "keycode", None)
    except ValueError:
        keycode_obj = None
    vk = getattr(keycode_obj, "value", keycode_obj)

    if vk == VK_ESCAPE or raw_chars == "\x1b":
        return ("Escape", ctrl, shift, alt, cmd, raw_chars)
    if vk in {VK_RETURN, VK_KEYPAD_ENTER} or raw_chars in {"\r", "\n"}:
        return ("Enter", ctrl, shift, alt, cmd, raw_chars)
    if vk == VK_UP:
        return ("ArrowUp", ctrl, shift, alt, cmd, raw_chars)
    if vk == VK_DOWN:
        return ("ArrowDown", ctrl, shift, alt, cmd, raw_chars)
    if vk == VK_LEFT:
        return ("ArrowLeft", ctrl, shift, alt, cmd, raw_chars)
    if vk == VK_RIGHT:
        return ("ArrowRight", ctrl, shift, alt, cmd, raw_chars)
    if vk in {VK_DELETE, VK_FORWARD_DELETE} or raw_chars in {"\x7f", "\x08"}:
        return ("Backspace", ctrl, shift, alt, cmd, raw_chars)
    if vk == VK_SPACE or raw_chars == " ":
        return (" ", ctrl, shift, alt, cmd, raw_chars)
    if vk == VK_TAB or raw_chars == "\t":
        return ("Tab", ctrl, shift, alt, cmd, raw_chars)
    if vk == VK_ANSI_B:
        return ("B" if shift else "b", ctrl, shift, alt, cmd, raw_chars)

    if ctrl and ign_chars:
        return (ign_chars, ctrl, shift, alt, cmd, raw_chars)
    return (raw_chars or ign_chars, ctrl, shift, alt, cmd, raw_chars)


class ItermKeyboardController:
    """Handles `@iterm2.RPC` entrypoints and `Ctrl+b` navigation with one exclusive KeystrokeFilter.

    iTerm2 allows only a single global (`session="all"`) `KEYSTROKE_FILTER` subscription
    per connection (and `iterm2.notifications` keys it globally by `(None, KEYSTROKE_FILTER)`
    while silently swallowing `ALREADY_SUBSCRIBED`). Keeping at most one active
    `KeystrokeFilter` at a time and always exiting the previous filter before entering
    the next ensures modal filtering (`s`, `c`, `j`/`k`, `0-9`, `Enter`) actually activates
    and swallows every keystroke while operating the sidebar.
    """

    def __init__(
        self,
        *,
        connection: Any,
        iterm2_module: Any,
        bridge: TmuxTreeBridge,
        nav: TreeNavController,
        get_snapshot: Callable[[], Awaitable[TreeSnapshot]],
        broadcast_state: Callable[[], Awaitable[None]],
        refresh_state: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        self._connection = connection
        self._iterm2 = iterm2_module
        self._bridge = bridge
        self._nav = nav
        self._get_snapshot = get_snapshot
        self._broadcast_state = broadcast_state
        self._refresh_state = refresh_state or broadcast_state
        self._filter_lock = asyncio.Lock()
        self._wake_event = asyncio.Event()
        self._active_filter: Optional[Any] = None
        self._active_filter_mode: str = "none"  # "none" | "prefix" | "modal"
        self._ctrl_b_pattern_cache: Optional[Any] = None
        self._modal_pattern_cache: Optional[Any] = None
        self._ignore_keystrokes_until: float = 0.0
        self._background_tasks: set[asyncio.Task[Any]] = set()

    def _spawn_sync_filter(self) -> None:
        try:
            task = asyncio.create_task(self.sync_filter_state())
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        except RuntimeError:
            pass

    def notify_prefix_setting_changed(self) -> None:
        if not self._nav.prefix_enabled and (self._nav.prefix_pending or self._nav.active):
            self._nav.close_nav()
        self._spawn_sync_filter()

    def notify_nav_closed(self) -> None:
        if not self._nav.prefix_pending and not self._nav.active:
            self._spawn_sync_filter()

    def _desired_filter_mode(self) -> str:
        if self._nav.prefix_pending or self._nav.active:
            return "modal"
        if self._nav.prefix_enabled:
            return "prefix"
        return "none"

    def _build_ctrl_b_pattern(self) -> Any:
        if self._ctrl_b_pattern_cache is not None:
            return self._ctrl_b_pattern_cache
        it = self._iterm2
        pattern = it.KeystrokePattern()
        pattern.required_modifiers.extend([it.Modifier.CONTROL])
        pattern.forbidden_modifiers.extend(
            [it.Modifier.COMMAND, it.Modifier.OPTION, it.Modifier.SHIFT]
        )
        ansi_b = getattr(it.Keycode, "ANSI_B", None)
        if ansi_b is not None:
            pattern.keycodes.extend([ansi_b])
        else:
            pattern.characters.extend(["\x02"])
        self._ctrl_b_pattern_cache = pattern
        return pattern

    def _build_modal_pattern(self) -> Any:
        if self._modal_pattern_cache is not None:
            return self._modal_pattern_cache
        it = self._iterm2
        pattern = it.KeystrokePattern()
        pattern.keycodes.extend(list(it.Keycode))
        pattern.forbidden_modifiers.extend([it.Modifier.COMMAND])
        self._modal_pattern_cache = pattern
        return pattern

    async def _set_filter_mode_unlocked(self, target_mode: str) -> bool:
        """Transition the single global `KeystrokeFilter` to `none`, `prefix`, or `modal`."""
        if self._active_filter_mode == target_mode and (
            target_mode == "none" or self._active_filter is not None
        ):
            return True

        prev_mode = self._active_filter_mode
        if self._active_filter is not None:
            prev = self._active_filter
            self._active_filter = None
            self._active_filter_mode = "none"
            try:
                await prev.__aexit__(None, None, None)
            except Exception as exc:
                logger.warning("Error exiting %s KeystrokeFilter: %s", prev_mode, exc)

        if target_mode == "none":
            if prev_mode != "none":
                logger.info("KeystrokeFilter mode: %s -> none", prev_mode)
            return True

        patterns = (
            [self._build_modal_pattern()]
            if target_mode == "modal"
            else [self._build_ctrl_b_pattern()]
        )
        try:
            flt = self._iterm2.KeystrokeFilter(self._connection, patterns)
            await flt.__aenter__()
            self._active_filter = flt
            self._active_filter_mode = target_mode
            logger.info("KeystrokeFilter mode: %s -> %s", prev_mode, target_mode)
            return True
        except Exception as exc:
            logger.warning("Could not acquire %s KeystrokeFilter: %s", target_mode, exc)
            return False

    async def sync_filter_state(self, *, delay: float = 0.0) -> bool:
        """Synchronize the single global `KeystrokeFilter` with current `TreeNavController` state."""
        if delay > 0:
            await asyncio.sleep(delay)
        async with self._filter_lock:
            desired = self._desired_filter_mode()
            acquired = await self._set_filter_mode_unlocked(desired)
        self._wake_event.set()
        return acquired

    def _flash_bridge_error(self, exc: BaseException, fallback: str) -> None:
        logger.warning("%s: %s", fallback, exc)
        if isinstance(exc, asyncio.TimeoutError):
            msg = "Tmux command timed out"
        else:
            msg = str(exc).split(";", 1)[0].strip().rstrip(".") or fallback
        self._nav.set_flash(msg)

    async def _safe_refresh_state(self) -> None:
        try:
            await self._refresh_state()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Failed to refresh state after keyboard action: %s", exc)
            try:
                await self._broadcast_state()
            except Exception:
                pass

    async def _send_literal_ctrl_b(self) -> None:
        """Forward a single literal Ctrl+b (`\\x02`) only when the user presses Ctrl+b twice."""
        try:
            app = await self._iterm2.async_get_app(self._connection)
            win = getattr(app, "current_terminal_window", None)
            tab = getattr(win, "current_tab", None) if win else None
            sess = getattr(tab, "current_session", None) if tab else None
            if sess is not None:
                await sess.async_send_text("\x02")
        except Exception as exc:
            logger.debug("Could not forward literal Ctrl+b to active session: %s", exc)

    async def _get_host_window_and_tab(
        self,
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Return `(host_window_id, tab_connection_id, normalized_tmux_window_id)`."""
        try:
            app = await self._iterm2.async_get_app(self._connection)
            win = getattr(app, "current_terminal_window", None) or getattr(
                app, "current_window", None
            )
            if win is None:
                windows = getattr(app, "terminal_windows", None) or []
                win = windows[0] if windows else None
            host_window_id = getattr(win, "window_id", None) if win is not None else None
            tab = getattr(win, "current_tab", None) if win is not None else None
            tab_conn_id = getattr(tab, "tmux_connection_id", None) if tab is not None else None
            tab_win_id = (
                normalize_window_id(getattr(tab, "tmux_window_id", None))
                if tab is not None
                else None
            )
            return (host_window_id, tab_conn_id, tab_win_id)
        except Exception as exc:
            logger.debug("Could not inspect active iTerm2 host window/tab: %s", exc)
            return (None, None, None)

    @staticmethod
    def _pick_session_window(sess: SessionNode) -> Optional[WindowNode]:
        for win in sess.windows:
            if win.tmux_active:
                return win
        return sess.windows[0] if sess.windows else None

    @classmethod
    def _resolve_active_target(
        cls,
        snap: TreeSnapshot,
        tab_conn_id: Optional[str],
        tab_win_id: Optional[str],
    ) -> Tuple[Optional[SessionNode], Optional[WindowNode]]:
        """Resolve the currently active `(session, window)` from iTerm2 tab and snapshot."""
        if not snap.sessions:
            return (None, None)

        # 1. Exact current iTerm2 tmux tab window match (preferring same connection).
        if tab_win_id:
            if tab_conn_id:
                for sess in snap.sessions:
                    if sess.connection_id != tab_conn_id:
                        continue
                    for win in sess.windows:
                        if win.window_id == tab_win_id:
                            return (sess, win)
            for sess in snap.sessions:
                for win in sess.windows:
                    if win.window_id == tab_win_id:
                        return (sess, win)

        # 2. Pane explicitly marked as focused in iTerm2.
        for sess in snap.sessions:
            for win in sess.windows:
                for pane in win.panes:
                    if pane.iterm_focused:
                        return (sess, win)

        # 3. Attached session (preferring current tmux connection).
        if tab_conn_id:
            for sess in snap.sessions:
                if sess.connection_id == tab_conn_id and (sess.iterm_attached or sess.attached):
                    return (sess, cls._pick_session_window(sess))
        for sess in snap.sessions:
            if sess.iterm_attached or sess.attached:
                return (sess, cls._pick_session_window(sess))

        # 4. Fallback to first session.
        first = snap.sessions[0]
        return (first, cls._pick_session_window(first))

    async def _run_rename_prompt(
        self,
        *,
        connection_id: Optional[str],
        target_type: str,
        target_id: str,
        current_name: str,
        subtitle: str,
        host_window_id: Optional[str],
    ) -> None:
        """Close modal nav, open native `TextInputAlert`, and rename on confirmation."""
        self._nav.close_nav()
        await self.sync_filter_state()
        await self._broadcast_state()

        alert_cls = getattr(self._iterm2, "TextInputAlert", None)
        if alert_cls is None:
            logger.warning("iterm2.TextInputAlert is unavailable; cannot open rename prompt")
            return

        title = "Rename tmux Session" if target_type == "session" else "Rename tmux Window"
        placeholder = (
            "Enter session name" if target_type == "session" else "Enter window name"
        )
        new_name: Optional[str] = None
        try:
            alert = alert_cls(
                title,
                subtitle,
                placeholder,
                current_name,
                window_id=host_window_id,
            )
            new_name = await alert.async_run(self._connection)
        except Exception as exc:
            logger.warning("Rename prompt failed for %s %s: %s", target_type, target_id, exc)
            return
        finally:
            self._ignore_keystrokes_until = (
                time.monotonic() + POST_ACTIVATE_RELEASE_DELAY_SECONDS
            )
            await self.sync_filter_state()

        if new_name is None:
            logger.info("Cancelled rename prompt for %s %s", target_type, target_id)
            return

        clean_name = new_name.strip()
        if not clean_name or clean_name == current_name:
            return

        logger.info(
            "Renaming tmux %s %s (%r -> %r)",
            target_type,
            target_id,
            current_name,
            clean_name,
        )
        try:
            res = await self._bridge.rename_target(
                connection_id=connection_id,
                target_type=target_type,
                target_id=target_id,
                new_name=clean_name,
            )
            if isinstance(res, dict) and not res.get("ok", True):
                err = str(res.get("error") or "").strip().rstrip(".")
                self._nav.set_flash(err or f"Failed to rename {target_type}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._flash_bridge_error(exc, f"Failed to rename {target_type}")
        finally:
            await self._safe_refresh_state()

    async def prompt_rename_active(self, target_type: str) -> None:
        """Prompt to rename the active tmux window (`Ctrl+b ,`) or session (`Ctrl+b $`)."""
        try:
            snap = await self._get_snapshot()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._nav.close_nav()
            self._flash_bridge_error(exc, "Failed to query tmux sessions")
            await self.sync_filter_state()
            await self._broadcast_state()
            return
        if not snap.sessions:
            self._nav.close_nav()
            await self.sync_filter_state()
            await self._broadcast_state()
            return

        host_window_id, tab_conn_id, tab_win_id = await self._get_host_window_and_tab()
        sess, win = self._resolve_active_target(snap, tab_conn_id, tab_win_id)
        if sess is None:
            self._nav.close_nav()
            await self.sync_filter_state()
            await self._broadcast_state()
            return

        if target_type == "session":
            target_id = sess.session_id
            current_name = sess.name
            subtitle = f"Session {sess.session_id}"
        else:
            if win is None:
                self._nav.close_nav()
                await self.sync_filter_state()
                await self._broadcast_state()
                return
            target_id = win.window_id
            current_name = win.name
            subtitle = f"{sess.name} · window {win.window_index} ({win.window_id})"

        await self._run_rename_prompt(
            connection_id=sess.connection_id,
            target_type=target_type,
            target_id=target_id,
            current_name=current_name,
            subtitle=subtitle,
            host_window_id=host_window_id,
        )

    async def prompt_rename_nav_target(
        self,
        snap: TreeSnapshot,
        target: Dict[str, Optional[str]],
    ) -> None:
        """Prompt to rename the highlighted session or window from `choose-tree`."""
        conn_id = target.get("connection_id")
        target_type = target.get("target_type") or ""
        target_id = target.get("target_id") or ""
        if target_type not in {"session", "window"} or not target_id:
            self._nav.close_nav()
            await self.sync_filter_state()
            await self._broadcast_state()
            return

        current_name = ""
        subtitle = (
            f"Session {target_id}" if target_type == "session" else f"Window {target_id}"
        )

        if target_type == "session":
            matched_sess: Optional[SessionNode] = None
            for sess in snap.sessions:
                if sess.session_id != target_id:
                    continue
                if matched_sess is None:
                    matched_sess = sess
                if sess.connection_id == conn_id:
                    matched_sess = sess
                    break
            if matched_sess is not None:
                current_name = matched_sess.name
                subtitle = f"Session {matched_sess.session_id}"
        else:
            matched_pair: Optional[Tuple[SessionNode, WindowNode]] = None
            for sess in snap.sessions:
                for win in sess.windows:
                    if win.window_id != target_id:
                        continue
                    if matched_pair is None:
                        matched_pair = (sess, win)
                    if sess.connection_id == conn_id:
                        matched_pair = (sess, win)
                        break
                if matched_pair is not None and matched_pair[0].connection_id == conn_id:
                    break
            if matched_pair is not None:
                m_sess, m_win = matched_pair
                current_name = m_win.name
                subtitle = f"{m_sess.name} · window {m_win.window_index} ({m_win.window_id})"

        host_window_id, _, _ = await self._get_host_window_and_tab()
        await self._run_rename_prompt(
            connection_id=conn_id,
            target_type=target_type,
            target_id=target_id,
            current_name=current_name,
            subtitle=subtitle,
            host_window_id=host_window_id,
        )

    async def trigger_next_attention(self) -> None:
        """Jump to the oldest unread `ATTN` window, or flash footer notice on empty/failure."""
        self._nav.close_nav()
        try:
            res = await self._bridge.jump_next_attention()
            if not res.get("ok"):
                error = str(res.get("error") or "").strip()
                if (
                    res.get("empty")
                    or not error
                    or "no sessions currently need attention" in error.lower()
                ):
                    self._nav.set_flash("No windows need attention")
                else:
                    self._nav.set_flash(error.rstrip("."))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._flash_bridge_error(exc, "Failed to switch to attention window")
        finally:
            await self.sync_filter_state(delay=POST_ACTIVATE_RELEASE_DELAY_SECONDS)
            await self._safe_refresh_state()

    async def open_choose_tree(self, mode: str) -> None:
        """Activate modal filter first, then broadcast `choose-tree` navigation."""
        try:
            snap = await self._get_snapshot()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._nav.close_nav()
            self._flash_bridge_error(exc, "Failed to query tmux sessions")
            await self.sync_filter_state()
            await self._broadcast_state()
            return
        if mode == "attention" and not any(s.attention_count > 0 for s in snap.sessions):
            logger.info("No attention windows available for choose-tree (mode=attention)")
            self._nav.close_nav()
            self._nav.set_flash("No windows need attention")
            await self.sync_filter_state()
            await self._broadcast_state()
            return
        self._nav.open_nav(snap, mode)
        acquired = await self.sync_filter_state()
        if not acquired:
            self._nav.close_nav()
            await self.sync_filter_state()
            return
        logger.info("Opened choose-tree navigation (mode=%s, cursor=%s)", mode, self._nav.cursor_key)
        await self._broadcast_state()

    async def register_rpcs(self) -> None:
        """Register `@iterm2.RPC` actions for native iTerm2 Leader / Key Bindings."""
        it = self._iterm2

        @it.RPC
        async def tmux_tree_choose_windows() -> None:
            logger.info("RPC invoked: tmux_tree_choose_windows()")
            await self.open_choose_tree("windows")

        @it.RPC
        async def tmux_tree_choose_sessions() -> None:
            logger.info("RPC invoked: tmux_tree_choose_sessions()")
            await self.open_choose_tree("sessions")

        @it.RPC
        async def tmux_tree_choose_attention() -> None:
            logger.info("RPC invoked: tmux_tree_choose_attention()")
            await self.open_choose_tree("attention")

        @it.RPC
        async def tmux_tree_next_attention() -> None:
            logger.info("RPC invoked: tmux_tree_next_attention()")
            await self.trigger_next_attention()

        @it.RPC
        async def tmux_tree_new_window() -> None:
            logger.info("RPC invoked: tmux_tree_new_window()")
            self._nav.close_nav()
            await self.sync_filter_state()
            try:
                res = await self._bridge.create_window_in_current_session()
                if isinstance(res, dict) and not res.get("ok", True):
                    err = str(res.get("error") or "").strip().rstrip(".")
                    self._nav.set_flash(err or "Failed to create tmux window")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._flash_bridge_error(exc, "Failed to create tmux window")
            finally:
                await self._safe_refresh_state()

        @it.RPC
        async def tmux_tree_rename_window() -> None:
            logger.info("RPC invoked: tmux_tree_rename_window()")
            await self.prompt_rename_active("window")

        @it.RPC
        async def tmux_tree_rename_session() -> None:
            logger.info("RPC invoked: tmux_tree_rename_session()")
            await self.prompt_rename_active("session")

        for rpc in (
            tmux_tree_choose_windows,
            tmux_tree_choose_sessions,
            tmux_tree_choose_attention,
            tmux_tree_next_attention,
            tmux_tree_new_window,
            tmux_tree_rename_window,
            tmux_tree_rename_session,
        ):
            try:
                await rpc.async_register(self._connection)
            except Exception as exc:
                logger.warning("Failed to register RPC %s: %s", rpc, exc)

    async def _monitor_loop(self) -> None:
        """Process incoming iTerm2 keystrokes during modal `choose-tree` or `^B:ON`."""
        it = self._iterm2
        while True:
            try:
                async with it.KeystrokeMonitor(self._connection) as monitor:
                    await self.sync_filter_state()
                    key_task: Optional[asyncio.Task[Any]] = None
                    try:
                        while True:
                            self._wake_event.clear()
                            remaining: Optional[float] = None
                            if self._nav.prefix_pending:
                                elapsed = (
                                    max(0.0, time.monotonic() - self._nav.last_activity_at)
                                    if self._nav.last_activity_at > 0
                                    else 0.0
                                )
                                remaining = max(0.0, PREFIX_TIMEOUT_SECONDS - elapsed)
                            elif self._nav.active:
                                elapsed = (
                                    max(0.0, time.monotonic() - self._nav.last_activity_at)
                                    if self._nav.last_activity_at > 0
                                    else 0.0
                                )
                                remaining = max(0.0, NAV_IDLE_TIMEOUT_SECONDS - elapsed)

                            if key_task is None:
                                key_task = asyncio.create_task(monitor.async_get())
                            wake_task = asyncio.create_task(self._wake_event.wait())
                            try:
                                done, _ = await asyncio.wait(
                                    {key_task, wake_task},
                                    timeout=remaining,
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                            finally:
                                if not wake_task.done():
                                    wake_task.cancel()
                                    try:
                                        await wake_task
                                    except asyncio.CancelledError:
                                        pass
                                else:
                                    wake_task.exception()

                            if key_task in done:
                                keystroke = key_task.result()
                                key_task = None
                                await self._handle_keystroke(keystroke)
                                continue

                            if not done and (self._nav.prefix_pending or self._nav.active):
                                logger.info(
                                    "Keyboard navigation timed out; restoring resting filter"
                                )
                                self._nav.close_nav()
                                await self.sync_filter_state()
                                await self._broadcast_state()
                    finally:
                        if key_task is not None:
                            key_task.cancel()
                            try:
                                await key_task
                            except BaseException:
                                pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("KeystrokeMonitor unavailable (Toolbelt UI still active): %s", exc)
                self._nav.close_nav()
                async with self._filter_lock:
                    await self._set_filter_mode_unlocked("none")
                await asyncio.sleep(5.0)

    async def _handle_keystroke(self, keystroke: Any) -> None:
        if time.monotonic() < self._ignore_keystrokes_until:
            return

        key, ctrl, shift, alt, cmd, _raw_chars = decode_keystroke(keystroke, self._iterm2)

        # Never interfere with macOS Command shortcuts.
        if cmd:
            return

        # State 1: Normal -> detect `Ctrl+b` prefix when `^B:ON`.
        if not self._nav.prefix_pending and not self._nav.active:
            if self._nav.prefix_enabled and ctrl and not alt and not shift and key.lower() == "b":
                self._nav.enter_prefix()
                acquired = await self.sync_filter_state()
                if not acquired:
                    self._nav.cancel_prefix()
                    await self.sync_filter_state()
                    return
                logger.info("Entered Ctrl+b prefix pending state")
                await self._broadcast_state()
            return

        # State 2: Waiting for the single key after `Ctrl+b`.
        if self._nav.prefix_pending:
            self._nav.cancel_prefix()

            # `Ctrl+b Ctrl+b` -> forward literal Ctrl+b (\x02) to the active terminal pane.
            if ctrl and not shift and not alt and key.lower() == "b":
                await self.sync_filter_state()
                await self._broadcast_state()
                await self._send_literal_ctrl_b()
                return

            # `Ctrl+b c` -> create & focus a new tmux window in the active session.
            # Require `not ctrl` so `Ctrl+b Ctrl+c` continues to cancel prefix safely.
            if not ctrl and not shift and not alt and key == "c":
                logger.info("Ctrl+b c: creating new window in current session")
                try:
                    res = await self._bridge.create_window_in_current_session()
                    if isinstance(res, dict) and not res.get("ok", True):
                        err = str(res.get("error") or "").strip().rstrip(".")
                        self._nav.set_flash(err or "Failed to create tmux window")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._flash_bridge_error(exc, "Failed to create tmux window")
                finally:
                    await self.sync_filter_state(delay=POST_ACTIVATE_RELEASE_DELAY_SECONDS)
                    await self._safe_refresh_state()
                return

            # `Ctrl+b ,` -> rename active tmux window (standard tmux `rename-window`).
            if not ctrl and not shift and not alt and key == ",":
                logger.info("Ctrl+b ,: renaming active window")
                await self.prompt_rename_active("window")
                return

            # `Ctrl+b $` -> rename active tmux session (standard tmux `rename-session`).
            # `$` requires Shift on US keyboards, so do not require `not shift`.
            if not ctrl and not alt and key == "$":
                logger.info("Ctrl+b $: renaming active session")
                await self.prompt_rename_active("session")
                return

            # Tolerate `Control` still being held slightly late during rapid `Ctrl+b s/w/a` chords.
            if not alt:
                lower = key.lower()
                if lower == "w" and not shift:
                    await self.open_choose_tree("windows")
                    return
                if lower == "s" and not shift:
                    await self.open_choose_tree("sessions")
                    return
                if key == "A" or (lower == "a" and shift):
                    await self.open_choose_tree("attention")
                    return
                if lower == "a" and not shift:
                    logger.info("Ctrl+b a: jumping to next attention window")
                    await self.trigger_next_attention()
                    return

            # Escape or any unrecognized key: cancel cleanly WITHOUT injecting characters into PTY.
            if ctrl and not alt and not shift and key == "c":
                self._nav.set_flash("Cancelled. Release Ctrl before c to create a window.")
            logger.info(
                "Cancelled Ctrl+b prefix on key=%r (ctrl=%s, shift=%s, alt=%s)",
                key, ctrl, shift, alt,
            )
            await self.sync_filter_state()
            await self._broadcast_state()
            return

        # State 3: Modal `choose-tree` keyboard navigation.
        if self._nav.active:
            try:
                snap = await self._get_snapshot()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._nav.close_nav()
                self._flash_bridge_error(exc, "Failed to query tmux sessions")
                await self.sync_filter_state()
                await self._broadcast_state()
                return
            outcome = self._nav.handle_nav_key(snap, key, ctrl=ctrl)
            if outcome.kind == "activate" and outcome.target:
                logger.info("choose-tree activating target=%s via key=%r", outcome.target, key)
                try:
                    res = await self._bridge.activate_target(**outcome.target)
                    if isinstance(res, dict) and not res.get("ok", True):
                        err = str(res.get("error") or "").strip().rstrip(".")
                        self._nav.set_flash(err or "Failed to switch tmux target")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._flash_bridge_error(exc, "Failed to switch tmux target")
                finally:
                    await self.sync_filter_state(delay=POST_ACTIVATE_RELEASE_DELAY_SECONDS)
                    await self._safe_refresh_state()
            elif outcome.kind == "rename" and outcome.target:
                logger.info("choose-tree renaming target=%s via key=%r", outcome.target, key)
                await self.prompt_rename_nav_target(snap, outcome.target)
            elif outcome.kind == "next_attention":
                logger.info("choose-tree jumping to next attention via key=%r", key)
                await self.trigger_next_attention()
            elif outcome.kind == "cancel":
                logger.info("choose-tree cancelled via key=%r", key)
                await self.sync_filter_state()
                await self._broadcast_state()
            elif outcome.kind == "render":
                await self._broadcast_state()

    async def run(self) -> None:
        """Register RPCs, install initial resting filter, and monitor keystrokes."""
        await self.register_rpcs()
        await self.sync_filter_state()
        try:
            await self._monitor_loop()
        finally:
            async with self._filter_lock:
                await self._set_filter_mode_unlocked("none")
