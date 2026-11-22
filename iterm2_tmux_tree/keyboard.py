"""iTerm2 KeystrokeMonitor/KeystrokeFilter controller for `Ctrl+b w/s/a/A` emulation."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Optional, Tuple

from .bridge import TmuxTreeBridge
from .models import TreeSnapshot
from .nav import TreeNavController

logger = logging.getLogger("iterm2_tmux_tree.keyboard")

PREFIX_TIMEOUT_SECONDS = 2.5
NAV_IDLE_TIMEOUT_SECONDS = 30.0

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

    keycode_obj = getattr(keystroke, "keycode", None)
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
    """Intercepts `Ctrl+b` chords inside iTerm2 and drives `TreeNavController`."""

    def __init__(
        self,
        *,
        connection: Any,
        iterm2_module: Any,
        bridge: TmuxTreeBridge,
        nav: TreeNavController,
        get_snapshot: Callable[[], Awaitable[TreeSnapshot]],
        broadcast_state: Callable[[], Awaitable[None]],
    ) -> None:
        self._connection = connection
        self._iterm2 = iterm2_module
        self._bridge = bridge
        self._nav = nav
        self._get_snapshot = get_snapshot
        self._broadcast_state = broadcast_state
        self._prefix_changed = asyncio.Event()
        self._modal_active = asyncio.Event()
        self._modal_changed = asyncio.Event()

    def notify_prefix_setting_changed(self) -> None:
        self._prefix_changed.set()
        if not self._nav.prefix_enabled and (self._nav.prefix_pending or self._nav.active):
            self._nav.close_nav()
            self._sync_modal_flag()

    def notify_nav_closed(self) -> None:
        self._sync_modal_flag()

    def _sync_modal_flag(self) -> None:
        if self._nav.prefix_pending or self._nav.active:
            self._modal_active.set()
        else:
            self._modal_active.clear()
        self._modal_changed.set()

    def _build_ctrl_b_pattern(self) -> Any:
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
        return pattern

    def _build_modal_pattern(self) -> Any:
        it = self._iterm2
        pattern = it.KeystrokePattern()
        pattern.keycodes.extend(list(it.Keycode))
        pattern.forbidden_modifiers.extend([it.Modifier.COMMAND])
        return pattern

    async def _send_to_active_session(self, text: str) -> None:
        if not text:
            return
        try:
            app = await self._iterm2.async_get_app(self._connection)
            win = getattr(app, "current_terminal_window", None)
            tab = getattr(win, "current_tab", None) if win else None
            sess = getattr(tab, "current_session", None) if tab else None
            if sess is not None:
                await sess.async_send_text(text)
        except Exception as exc:
            logger.debug("Could not forward keystroke to active session: %s", exc)

    async def register_rpcs(self) -> None:
        """Register `@iterm2.RPC` actions for optional custom iTerm2 key bindings."""
        it = self._iterm2

        @it.RPC
        async def tmux_tree_choose_windows() -> None:
            snap = await self._get_snapshot()
            self._nav.open_nav(snap, "windows")
            self._sync_modal_flag()
            await self._broadcast_state()

        @it.RPC
        async def tmux_tree_choose_sessions() -> None:
            snap = await self._get_snapshot()
            self._nav.open_nav(snap, "sessions")
            self._sync_modal_flag()
            await self._broadcast_state()

        @it.RPC
        async def tmux_tree_next_attention() -> None:
            self._nav.close_nav()
            self._sync_modal_flag()
            await self._bridge.jump_next_attention()
            await self._broadcast_state()

        for rpc in (
            tmux_tree_choose_windows,
            tmux_tree_choose_sessions,
            tmux_tree_next_attention,
        ):
            try:
                await rpc.async_register(self._connection)
            except Exception as exc:
                logger.warning("Failed to register RPC %s: %s", rpc, exc)

    async def _prefix_filter_loop(self) -> None:
        """Hold a `KeystrokeFilter` for `Ctrl+b` whenever prefix interception is enabled."""
        it = self._iterm2
        while True:
            self._prefix_changed.clear()
            if not self._nav.prefix_enabled:
                await self._prefix_changed.wait()
                continue
            try:
                pattern = self._build_ctrl_b_pattern()
                async with it.KeystrokeFilter(self._connection, [pattern]):
                    while self._nav.prefix_enabled:
                        await self._prefix_changed.wait()
                        self._prefix_changed.clear()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Prefix KeystrokeFilter paused: %s", exc)
                await asyncio.sleep(2.0)

    async def _modal_filter_loop(self) -> None:
        """Swallow terminal input while `PREFIX_PENDING` or `TREE_NAV` mode is active."""
        it = self._iterm2
        while True:
            await self._modal_active.wait()
            try:
                pattern = self._build_modal_pattern()
                async with it.KeystrokeFilter(self._connection, [pattern]):
                    while self._modal_active.is_set():
                        self._modal_changed.clear()
                        await self._modal_changed.wait()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Modal KeystrokeFilter error: %s", exc)
                self._nav.close_nav()
                self._sync_modal_flag()
                await asyncio.sleep(1.0)

    async def _monitor_loop(self) -> None:
        """Process incoming iTerm2 keystrokes for prefix chords and `choose-tree` navigation."""
        it = self._iterm2
        while True:
            try:
                async with it.KeystrokeMonitor(self._connection) as monitor:
                    while True:
                        timeout: Optional[float] = None
                        if self._nav.prefix_pending:
                            timeout = PREFIX_TIMEOUT_SECONDS
                        elif self._nav.active:
                            timeout = NAV_IDLE_TIMEOUT_SECONDS

                        try:
                            keystroke = (
                                await asyncio.wait_for(monitor.async_get(), timeout=timeout)
                                if timeout is not None
                                else await monitor.async_get()
                            )
                        except asyncio.TimeoutError:
                            if self._nav.prefix_pending or self._nav.active:
                                self._nav.close_nav()
                                self._sync_modal_flag()
                                await self._broadcast_state()
                            continue

                        await self._handle_keystroke(keystroke)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("KeystrokeMonitor unavailable (Toolbelt UI still active): %s", exc)
                self._nav.close_nav()
                self._sync_modal_flag()
                await asyncio.sleep(5.0)

    async def _handle_keystroke(self, keystroke: Any) -> None:
        key, ctrl, shift, alt, cmd, raw_chars = decode_keystroke(keystroke, self._iterm2)

        # Never interfere with macOS Command shortcuts.
        if cmd:
            return

        # State 1: Normal -> detect `Ctrl+b` prefix.
        if not self._nav.prefix_pending and not self._nav.active:
            if self._nav.prefix_enabled and ctrl and not alt and not shift and key.lower() == "b":
                self._nav.enter_prefix()
                self._sync_modal_flag()
                await self._broadcast_state()
            return

        # State 2: Waiting for the single key after `Ctrl+b`.
        if self._nav.prefix_pending:
            self._nav.cancel_prefix()

            # `Ctrl+b Ctrl+b` -> forward literal Ctrl+b (\x02) to the active terminal pane.
            if ctrl and key.lower() == "b":
                self._sync_modal_flag()
                await self._broadcast_state()
                await self._send_to_active_session("\x02")
                return

            if key == "Escape":
                self._sync_modal_flag()
                await self._broadcast_state()
                return

            if not ctrl and not alt:
                if key == "w":
                    snap = await self._get_snapshot()
                    self._nav.open_nav(snap, "windows")
                    self._sync_modal_flag()
                    await self._broadcast_state()
                    return
                if key == "s":
                    snap = await self._get_snapshot()
                    self._nav.open_nav(snap, "sessions")
                    self._sync_modal_flag()
                    await self._broadcast_state()
                    return
                if key == "a":
                    self._sync_modal_flag()
                    await self._bridge.jump_next_attention()
                    await self._broadcast_state()
                    return
                if key == "A":
                    snap = await self._get_snapshot()
                    self._nav.open_nav(snap, "attention")
                    self._sync_modal_flag()
                    await self._broadcast_state()
                    return

            # Any other follow-up key: exit prefix cleanly and replay `\x02 + chars`
            # so non-tree `Ctrl+b <key>` chords keep working in nested remote tmux.
            self._sync_modal_flag()
            await self._broadcast_state()
            if raw_chars:
                await self._send_to_active_session("\x02" + raw_chars)
            return

        # State 3: Modal `choose-tree` keyboard navigation.
        if self._nav.active:
            snap = await self._get_snapshot()
            outcome = self._nav.handle_nav_key(snap, key, ctrl=ctrl)
            self._sync_modal_flag()
            if outcome.kind == "activate" and outcome.target:
                await self._bridge.activate_target(**outcome.target)
                await self._broadcast_state()
            elif outcome.kind in {"render", "cancel"}:
                await self._broadcast_state()

    async def run(self) -> None:
        """Register RPCs and run keyboard filter/monitor tasks until cancelled."""
        await self.register_rpcs()
        prefix_task = asyncio.create_task(self._prefix_filter_loop())
        modal_task = asyncio.create_task(self._modal_filter_loop())
        monitor_task = asyncio.create_task(self._monitor_loop())
        try:
            await asyncio.gather(prefix_task, modal_task, monitor_task)
        finally:
            for task in (prefix_task, modal_task, monitor_task):
                task.cancel()
            await asyncio.gather(prefix_task, modal_task, monitor_task, return_exceptions=True)
