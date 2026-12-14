"""Unit tests for modal KeystrokeFilter ordering and zero printable character replay."""

from __future__ import annotations

import asyncio
import enum
import unittest
from typing import Any, Dict, List
from unittest.mock import patch

from iterm2_tmux_tree.keyboard import ItermKeyboardController, decode_keystroke
from iterm2_tmux_tree.models import PaneNode, SessionNode, TreeSnapshot, WindowNode
from iterm2_tmux_tree.nav import TreeNavController


class _Modifier(enum.Enum):
    CONTROL = 1
    OPTION = 2
    COMMAND = 3
    SHIFT = 4


class _Keycode(enum.Enum):
    ANSI_S = 1
    ANSI_C = 8
    ANSI_B = 11
    RETURN = 36
    ESCAPE = 53


class _KeystrokePattern:
    def __init__(self) -> None:
        self.required_modifiers: List[Any] = []
        self.forbidden_modifiers: List[Any] = []
        self.keycodes: List[Any] = []
        self.characters: List[str] = []


class _FakeKeystroke:
    def __init__(
        self,
        characters: str,
        *,
        keycode: Any = None,
        modifiers: List[Any] | None = None,
        characters_ignoring_modifiers: str = "",
    ) -> None:
        self.characters = characters
        self.characters_ignoring_modifiers = characters_ignoring_modifiers or characters
        self.keycode = keycode
        self.modifiers = modifiers or []


class _FakeSession:
    def __init__(self) -> None:
        self.sent_texts: List[str] = []

    async def async_send_text(self, text: str) -> None:
        self.sent_texts.append(text)


class _FakeTab:
    def __init__(
        self,
        sess: _FakeSession,
        *,
        tmux_connection_id: str | None = None,
        tmux_window_id: str | None = None,
    ) -> None:
        self.current_session = sess
        self.tmux_connection_id = tmux_connection_id
        self.tmux_window_id = tmux_window_id


class _FakeWindow:
    def __init__(
        self,
        sess: _FakeSession,
        *,
        window_id: str = "pty-HOST-WIN",
        tmux_connection_id: str | None = None,
        tmux_window_id: str | None = None,
    ) -> None:
        self.window_id = window_id
        self.current_tab = _FakeTab(
            sess,
            tmux_connection_id=tmux_connection_id,
            tmux_window_id=tmux_window_id,
        )


class _FakeApp:
    def __init__(
        self,
        sess: _FakeSession,
        *,
        window_id: str = "pty-HOST-WIN",
        tmux_connection_id: str | None = None,
        tmux_window_id: str | None = None,
    ) -> None:
        self.current_terminal_window = _FakeWindow(
            sess,
            window_id=window_id,
            tmux_connection_id=tmux_connection_id,
            tmux_window_id=tmux_window_id,
        )


class _FakeIterm2:
    Modifier = _Modifier
    Keycode = _Keycode
    KeystrokePattern = _KeystrokePattern

    def __init__(
        self,
        events: List[str],
        active_session: _FakeSession,
        *,
        tmux_connection_id: str | None = None,
        tmux_window_id: str | None = None,
    ) -> None:
        self.events = events
        self.active_session = active_session
        self.tmux_connection_id = tmux_connection_id
        self.tmux_window_id = tmux_window_id
        self.active_filters: List[Any] = []
        self.max_concurrent_filters = 0
        self.already_subscribed_count = 0
        self.effective_patterns: List[Any] = []
        self.alert_calls: List[Dict[str, Any]] = []
        self.next_alert_result: Any = None

    def TextInputAlert(
        self,
        title: str,
        subtitle: str,
        placeholder: str,
        default_value: str,
        window_id: str | None = None,
    ) -> Any:
        parent = self

        class _Alert:
            async def async_run(self, _conn: Any) -> Any:
                parent.events.append("alert_run")
                parent.alert_calls.append(
                    {
                        "title": title,
                        "subtitle": subtitle,
                        "placeholder": placeholder,
                        "default_value": default_value,
                        "window_id": window_id,
                        "active_keycodes": (
                            list(parent.effective_patterns[0].keycodes)
                            if parent.effective_patterns
                            else []
                        ),
                    }
                )
                return parent.next_alert_result

        return _Alert()

    def KeystrokeFilter(self, _conn: Any, patterns: Any) -> Any:
        parent = self
        pat_list = list(patterns)

        class _FilterCtx:
            async def __aenter__(self) -> "_FilterCtx":
                parent.active_filters.append(self)
                if len(parent.active_filters) > parent.max_concurrent_filters:
                    parent.max_concurrent_filters = len(parent.active_filters)
                if len(parent.active_filters) == 1:
                    parent.effective_patterns = pat_list
                else:
                    # Mirrors iTerm2 `ALREADY_SUBSCRIBED`: new patterns are ignored while an older filter is open.
                    parent.already_subscribed_count += 1
                parent.events.append("filter_enter")
                return self

            async def __aexit__(self, _t: Any, _v: Any, _tb: Any) -> None:
                if self in parent.active_filters:
                    parent.active_filters.remove(self)
                if not parent.active_filters:
                    parent.effective_patterns = []
                parent.events.append("filter_exit")

        return _FilterCtx()

    async def async_get_app(self, _conn: Any) -> _FakeApp:
        return _FakeApp(
            self.active_session,
            tmux_connection_id=self.tmux_connection_id,
            tmux_window_id=self.tmux_window_id,
        )


class _FakeBridge:
    def __init__(self, events: List[str]) -> None:
        self.events = events
        self.activated: List[Dict[str, Any]] = []
        self.renamed: List[Dict[str, Any]] = []
        self.next_attention_ok: bool = True
        self.next_attention_response: Dict[str, Any] | None = None
        self.next_attention_exc: Exception | None = None

    async def activate_target(self, **kwargs: Any) -> Dict[str, Any]:
        self.events.append("activate_target")
        self.activated.append(kwargs)
        return {"ok": True}

    async def jump_next_attention(self) -> Dict[str, Any]:
        self.events.append("jump_next_attention")
        if self.next_attention_exc is not None:
            raise self.next_attention_exc
        if self.next_attention_response is not None:
            return self.next_attention_response
        if self.next_attention_ok:
            return {"ok": True}
        return {"ok": False, "empty": True, "error": "No sessions currently need attention."}

    async def create_window_in_current_session(self, *, name: str | None = None) -> Dict[str, Any]:
        self.events.append("create_window_in_current_session")
        return {"ok": True, "window_id": "@99"}

    async def rename_target(self, **kwargs: Any) -> Dict[str, Any]:
        self.events.append("rename_target")
        self.renamed.append(kwargs)
        return {"ok": True}


def _make_snapshot() -> TreeSnapshot:
    return TreeSnapshot(
        source="tmux-cc",
        total_sessions=1,
        sessions=[
            SessionNode(
                session_id="$2",
                name="agy",
                attached=True,
                iterm_attached=True,
                connection_id="local",
                windows=[
                    WindowNode(
                        window_id="@210",
                        window_index=4,
                        session_id="$2",
                        name="agy",
                        tmux_active=True,
                        panes=[
                            PaneNode(
                                pane_id="%211",
                                pane_index=1,
                                window_id="@210",
                                session_id="$2",
                                command="agy",
                                path="/Users/dev",
                                title="agy",
                                display_title="~",
                                tmux_active=True,
                            )
                        ],
                    )
                ],
            )
        ],
    )


class TestKeyboardSafety(unittest.IsolatedAsyncioTestCase):
    def test_prefix_capture_defaults_to_enabled(self) -> None:
        nav = TreeNavController()
        self.assertTrue(nav.prefix_enabled)

    async def test_modal_filter_acquired_before_broadcast_and_held_through_activate(self) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        bridge = _FakeBridge(events)
        nav = TreeNavController(prefix_enabled=False)
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append(f"broadcast(active={nav.active})")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
        )

        # Opening via RPC acquires the modal filter BEFORE broadcasting UI state.
        await ctrl.open_choose_tree("windows")
        self.assertEqual(events, ["filter_enter", "broadcast(active=True)"])

        # Pressing Enter executes activate_target WHILE modal filter is STILL held,
        # and only releases filter afterward.
        await ctrl._handle_keystroke(_FakeKeystroke("\r", keycode=_Keycode.RETURN))
        self.assertEqual(
            events,
            [
                "filter_enter",
                "broadcast(active=True)",
                "activate_target",
                "filter_exit",
                "broadcast(active=False)",
            ],
        )
        self.assertEqual(active_sess.sent_texts, [])

    async def test_unrecognized_followup_after_ctrl_b_never_injects_characters(self) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        bridge = _FakeBridge(events)
        nav = TreeNavController(prefix_enabled=True)
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append("broadcast")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
        )

        # Press Ctrl+b -> acquires modal filter synchronously.
        await ctrl._handle_keystroke(
            _FakeKeystroke("\x02", keycode=_Keycode.ANSI_B, modifiers=[_Modifier.CONTROL], characters_ignoring_modifiers="b")
        )
        self.assertTrue(nav.prefix_pending)
        self.assertEqual(events[0], "filter_enter")

        # Press an unrecognized follow-up key (`z`) -> cancels cleanly, NEVER sends text to PTY.
        await ctrl._handle_keystroke(_FakeKeystroke("z"))
        self.assertFalse(nav.prefix_pending)
        self.assertFalse(nav.active)
        self.assertEqual(active_sess.sent_texts, [])
        self.assertIn("filter_exit", events)

    async def test_ctrl_b_s_opens_sessions_mode_even_with_held_ctrl(self) -> None:
        for followup in (
            _FakeKeystroke("s"),
            _FakeKeystroke("\x13", modifiers=[_Modifier.CONTROL], characters_ignoring_modifiers="s"),
        ):
            events: List[str] = []
            active_sess = _FakeSession()
            fake_it = _FakeIterm2(events, active_sess)
            bridge = _FakeBridge(events)
            nav = TreeNavController()
            snap = _make_snapshot()

            async def _get_snap() -> TreeSnapshot:
                return snap

            async def _broadcast() -> None:
                events.append(f"broadcast(active={nav.active},mode={nav.mode})")

            ctrl = ItermKeyboardController(
                connection=object(),
                iterm2_module=fake_it,
                bridge=bridge,
                nav=nav,
                get_snapshot=_get_snap,
                broadcast_state=_broadcast,
            )

            await ctrl._handle_keystroke(
                _FakeKeystroke(
                    "\x02",
                    keycode=_Keycode.ANSI_B,
                    modifiers=[_Modifier.CONTROL],
                    characters_ignoring_modifiers="b",
                )
            )
            self.assertEqual(events[0], "filter_enter")
            self.assertTrue(nav.prefix_pending)

            await ctrl._handle_keystroke(followup)
            self.assertFalse(nav.prefix_pending)
            self.assertTrue(nav.active)
            self.assertEqual(nav.mode, "sessions")
            self.assertEqual(active_sess.sent_texts, [])
            self.assertEqual(events[-1], "broadcast(active=True,mode=sessions)")

    async def test_ctrl_b_c_creates_window_while_ctrl_b_ctrl_c_cancels(self) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        bridge = _FakeBridge(events)
        nav = TreeNavController()
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append("broadcast")

        async def _refresh() -> None:
            events.append("refresh")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
            refresh_state=_refresh,
        )

        # `Ctrl+b` then `c`: acquires modal filter first, creates window while held, then releases & refreshes.
        await ctrl._handle_keystroke(
            _FakeKeystroke(
                "\x02",
                keycode=_Keycode.ANSI_B,
                modifiers=[_Modifier.CONTROL],
                characters_ignoring_modifiers="b",
            )
        )
        await ctrl._handle_keystroke(_FakeKeystroke("c"))
        self.assertEqual(
            events,
            [
                "filter_enter",
                "broadcast",
                "create_window_in_current_session",
                "filter_exit",
                "filter_enter",
                "refresh",
            ],
        )
        self.assertEqual(fake_it.already_subscribed_count, 0)
        self.assertEqual(fake_it.max_concurrent_filters, 1)
        self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])
        self.assertFalse(nav.prefix_pending)
        self.assertFalse(nav.active)
        self.assertEqual(active_sess.sent_texts, [])

        # `Ctrl+b` then `Ctrl+c`: must cancel cleanly WITHOUT creating a window or sending SIGINT.
        events.clear()
        await ctrl._handle_keystroke(
            _FakeKeystroke(
                "\x02",
                keycode=_Keycode.ANSI_B,
                modifiers=[_Modifier.CONTROL],
                characters_ignoring_modifiers="b",
            )
        )
        await ctrl._handle_keystroke(
            _FakeKeystroke(
                "\x03",
                modifiers=[_Modifier.CONTROL],
                characters_ignoring_modifiers="c",
            )
        )
        self.assertNotIn("create_window_in_current_session", events)
        self.assertIn("Release Ctrl", nav.get_flash_message())
        self.assertIn("filter_exit", events)
        self.assertEqual(fake_it.already_subscribed_count, 0)
        self.assertEqual(fake_it.max_concurrent_filters, 1)
        self.assertFalse(nav.prefix_pending)
        self.assertEqual(active_sess.sent_texts, [])

    async def test_full_ctrl_b_s_and_enter_lifecycle_swallows_s_and_enter_without_double_subscribe(
        self,
    ) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        observed_patterns_during_activate: List[List[Any]] = []

        class _InspectingBridge(_FakeBridge):
            async def activate_target(self, **kwargs: Any) -> Dict[str, Any]:
                observed_patterns_during_activate.append(
                    list(fake_it.effective_patterns[0].keycodes) if fake_it.effective_patterns else []
                )
                return await super().activate_target(**kwargs)

        bridge = _InspectingBridge(events)
        nav = TreeNavController(prefix_enabled=True)
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append(f"broadcast(active={nav.active})")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
        )

        # 1. Startup installs the resting Ctrl+b prefix filter.
        await ctrl.sync_filter_state()
        self.assertEqual(len(fake_it.effective_patterns), 1)
        self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])

        # 2. Pressing Ctrl+b MUST exit the prefix filter BEFORE entering the modal filter
        # so iTerm2 never returns ALREADY_SUBSCRIBED and actually filters `s` and `Enter`.
        await ctrl._handle_keystroke(
            _FakeKeystroke(
                "\x02",
                keycode=_Keycode.ANSI_B,
                modifiers=[_Modifier.CONTROL],
                characters_ignoring_modifiers="b",
            )
        )
        self.assertEqual(fake_it.already_subscribed_count, 0)
        self.assertEqual(fake_it.max_concurrent_filters, 1)
        self.assertIn(_Keycode.ANSI_S, fake_it.effective_patterns[0].keycodes)
        self.assertIn(_Keycode.RETURN, fake_it.effective_patterns[0].keycodes)

        # 3. Pressing `s` opens sessions mode while modal filter stays active.
        await ctrl._handle_keystroke(_FakeKeystroke("s", keycode=_Keycode.ANSI_S))
        self.assertTrue(nav.active)
        self.assertEqual(nav.mode, "sessions")
        self.assertIn(_Keycode.RETURN, fake_it.effective_patterns[0].keycodes)

        # 4. Pressing `Enter` runs activate_target WHILE RETURN is still filtered,
        # then exits modal filter and cleanly restores the resting Ctrl+b filter.
        await ctrl._handle_keystroke(_FakeKeystroke("\r", keycode=_Keycode.RETURN))
        self.assertEqual(len(observed_patterns_during_activate), 1)
        self.assertIn(_Keycode.RETURN, observed_patterns_during_activate[0])
        self.assertEqual(fake_it.already_subscribed_count, 0)
        self.assertEqual(fake_it.max_concurrent_filters, 1)
        self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])
        self.assertEqual(active_sess.sent_texts, [])

    def test_decode_keystroke_ignores_unmapped_keycode_value_error(self) -> None:
        class _BadKeycodeStroke:
            characters = "x"
            characters_ignoring_modifiers = "x"
            modifiers: List[Any] = []

            @property
            def keycode(self) -> Any:
                raise ValueError("10 is not a valid Keycode")

        key, ctrl, shift, alt, cmd, raw = decode_keystroke(_BadKeycodeStroke(), _FakeIterm2)
        self.assertEqual((key, ctrl, shift, alt, cmd, raw), ("x", False, False, False, False, "x"))

    async def test_ctrl_b_comma_and_dollar_rename_active_window_and_session(self) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(
            events,
            active_sess,
            tmux_connection_id="local",
            tmux_window_id="210",
        )
        bridge = _FakeBridge(events)
        nav = TreeNavController(prefix_enabled=True)
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append("broadcast")

        async def _refresh() -> None:
            events.append("refresh")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
            refresh_state=_refresh,
        )
        await ctrl.sync_filter_state()
        ctrl_b = _FakeKeystroke(
            "\x02",
            keycode=_Keycode.ANSI_B,
            modifiers=[_Modifier.CONTROL],
            characters_ignoring_modifiers="b",
        )

        # 1. `Ctrl+b ,`: releases modal filter before TextInputAlert, renames active window.
        events.clear()
        fake_it.next_alert_result = "work-win"
        await ctrl._handle_keystroke(ctrl_b)
        await ctrl._handle_keystroke(_FakeKeystroke(","))

        self.assertEqual(len(fake_it.alert_calls), 1)
        self.assertEqual(fake_it.alert_calls[0]["title"], "Rename tmux Window")
        self.assertEqual(fake_it.alert_calls[0]["default_value"], "agy")
        self.assertEqual(fake_it.alert_calls[0]["window_id"], "pty-HOST-WIN")
        # Modal filter MUST be released back to resting Ctrl+b filter before the alert opens.
        self.assertEqual(fake_it.alert_calls[0]["active_keycodes"], [_Keycode.ANSI_B])
        self.assertEqual(
            bridge.renamed,
            [
                {
                    "connection_id": "local",
                    "target_type": "window",
                    "target_id": "@210",
                    "new_name": "work-win",
                }
            ],
        )
        self.assertLess(events.index("alert_run"), events.index("rename_target"))
        self.assertLess(events.index("rename_target"), events.index("refresh"))
        self.assertEqual(active_sess.sent_texts, [])

        # Immediate stray keystroke right after alert dismissal is debounced.
        await ctrl._handle_keystroke(ctrl_b)
        self.assertFalse(nav.prefix_pending)

        # 2. `Ctrl+b $` (with Shift modifier): renames active session.
        ctrl._ignore_keystrokes_until = 0.0
        fake_it.next_alert_result = "work-sess"
        await ctrl._handle_keystroke(ctrl_b)
        await ctrl._handle_keystroke(
            _FakeKeystroke("$", modifiers=[_Modifier.SHIFT], characters_ignoring_modifiers="4")
        )
        self.assertEqual(len(fake_it.alert_calls), 2)
        self.assertEqual(fake_it.alert_calls[1]["title"], "Rename tmux Session")
        self.assertEqual(fake_it.alert_calls[1]["default_value"], "agy")
        self.assertEqual(fake_it.alert_calls[1]["window_id"], "pty-HOST-WIN")
        self.assertEqual(
            bridge.renamed[1],
            {
                "connection_id": "local",
                "target_type": "session",
                "target_id": "$2",
                "new_name": "work-sess",
            },
        )

        # 3. Cancelling TextInputAlert (returns None) performs no rename.
        ctrl._ignore_keystrokes_until = 0.0
        fake_it.next_alert_result = None
        await ctrl._handle_keystroke(ctrl_b)
        await ctrl._handle_keystroke(_FakeKeystroke(","))
        self.assertEqual(len(bridge.renamed), 2)
        self.assertEqual(fake_it.already_subscribed_count, 0)
        self.assertEqual(fake_it.max_concurrent_filters, 1)
        self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])

    async def test_ctrl_b_s_then_comma_renames_selected_session(self) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        bridge = _FakeBridge(events)
        nav = TreeNavController(prefix_enabled=True)
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append("broadcast")

        async def _refresh() -> None:
            events.append("refresh")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
            refresh_state=_refresh,
        )
        await ctrl.sync_filter_state()
        fake_it.next_alert_result = "renamed-agy"

        await ctrl._handle_keystroke(
            _FakeKeystroke(
                "\x02",
                keycode=_Keycode.ANSI_B,
                modifiers=[_Modifier.CONTROL],
                characters_ignoring_modifiers="b",
            )
        )
        await ctrl._handle_keystroke(_FakeKeystroke("s", keycode=_Keycode.ANSI_S))
        self.assertTrue(nav.active)
        self.assertEqual(nav.mode, "sessions")

        await ctrl._handle_keystroke(_FakeKeystroke(","))
        self.assertFalse(nav.active)
        self.assertEqual(len(fake_it.alert_calls), 1)
        self.assertEqual(fake_it.alert_calls[0]["title"], "Rename tmux Session")
        self.assertEqual(fake_it.alert_calls[0]["default_value"], "agy")
        self.assertEqual(fake_it.alert_calls[0]["window_id"], "pty-HOST-WIN")
        self.assertEqual(fake_it.alert_calls[0]["active_keycodes"], [_Keycode.ANSI_B])
        self.assertEqual(
            bridge.renamed,
            [
                {
                    "connection_id": "local",
                    "target_type": "session",
                    "target_id": "$2",
                    "new_name": "renamed-agy",
                }
            ],
        )
        self.assertEqual(fake_it.already_subscribed_count, 0)
        self.assertEqual(fake_it.max_concurrent_filters, 1)
        self.assertEqual(active_sess.sent_texts, [])

    async def test_ctrl_b_a_and_shift_a_flash_notice_without_modal_trap_when_no_attention(
        self,
    ) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        bridge = _FakeBridge(events)
        bridge.next_attention_ok = False
        nav = TreeNavController(prefix_enabled=True)
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append(f"broadcast(active={nav.active},flash={nav.get_flash_message()})")

        async def _refresh() -> None:
            events.append(f"refresh(active={nav.active},flash={nav.get_flash_message()})")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
            refresh_state=_refresh,
        )
        await ctrl.sync_filter_state()
        ctrl_b = _FakeKeystroke(
            "\x02",
            keycode=_Keycode.ANSI_B,
            modifiers=[_Modifier.CONTROL],
            characters_ignoring_modifiers="b",
        )

        # 1. `Ctrl+b a` with 0 ATTN windows flashes footer notice and restores resting filter.
        await ctrl._handle_keystroke(ctrl_b)
        await ctrl._handle_keystroke(_FakeKeystroke("a"))
        self.assertFalse(nav.active)
        self.assertFalse(nav.prefix_pending)
        self.assertEqual(nav.get_flash_message(), "No windows need attention")
        self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])
        self.assertEqual(fake_it.already_subscribed_count, 0)
        self.assertEqual(fake_it.max_concurrent_filters, 1)

        # 2. `Ctrl+b A` with 0 ATTN windows flashes notice WITHOUT trapping keyboard in modal mode.
        await ctrl._handle_keystroke(ctrl_b)
        await ctrl._handle_keystroke(
            _FakeKeystroke("A", modifiers=[_Modifier.SHIFT], characters_ignoring_modifiers="a")
        )
        self.assertFalse(nav.active)
        self.assertFalse(nav.prefix_pending)
        self.assertEqual(nav.get_flash_message(), "No windows need attention")
        self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])
        self.assertEqual(fake_it.already_subscribed_count, 0)
        self.assertEqual(fake_it.max_concurrent_filters, 1)
        self.assertEqual(active_sess.sent_texts, [])

    async def test_ctrl_b_a_flashes_actual_error_when_attention_switch_fails(self) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        bridge = _FakeBridge(events)
        bridge.next_attention_response = {
            "ok": False,
            "error": "Target tmux connection is no longer available.",
        }
        nav = TreeNavController(prefix_enabled=True)
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append("broadcast")

        async def _refresh() -> None:
            events.append("refresh")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
            refresh_state=_refresh,
        )
        await ctrl.sync_filter_state()
        ctrl_b = _FakeKeystroke(
            "\x02",
            keycode=_Keycode.ANSI_B,
            modifiers=[_Modifier.CONTROL],
            characters_ignoring_modifiers="b",
        )

        await ctrl._handle_keystroke(ctrl_b)
        await ctrl._handle_keystroke(_FakeKeystroke("a"))
        self.assertEqual(
            nav.get_flash_message(),
            "Target tmux connection is no longer available",
        )
        self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])

        bridge.next_attention_response = None
        bridge.next_attention_exc = RuntimeError(
            "Target native tab did not become visible; acknowledgement skipped."
        )
        await ctrl._handle_keystroke(ctrl_b)
        await ctrl._handle_keystroke(_FakeKeystroke("a"))
        self.assertEqual(
            nav.get_flash_message(),
            "Target native tab did not become visible",
        )
        self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])

    async def test_bridge_errors_flash_without_tearing_down_keystroke_monitor(self) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        key_queue: asyncio.Queue[Any] = asyncio.Queue()
        monitor_entries = 0

        class _FakeMonitor:
            async def __aenter__(self) -> "_FakeMonitor":
                nonlocal monitor_entries
                monitor_entries += 1
                return self

            async def __aexit__(self, _t: Any, _v: Any, _tb: Any) -> None:
                pass

            async def async_get(self) -> Any:
                return await key_queue.get()

        fake_it.KeystrokeMonitor = lambda _conn: _FakeMonitor()  # type: ignore[attr-defined]

        bridge = _FakeBridge(events)
        nav = TreeNavController(prefix_enabled=True)
        snap = _make_snapshot()

        async def _timeout_create() -> Dict[str, Any]:
            raise asyncio.TimeoutError()

        async def _timeout_activate(**_kwargs: Any) -> Dict[str, Any]:
            raise asyncio.TimeoutError()

        async def _error_rename(**_kwargs: Any) -> Dict[str, Any]:
            raise RuntimeError("tmux connection lost")

        bridge.create_window_in_current_session = _timeout_create  # type: ignore[method-assign]
        bridge.activate_target = _timeout_activate  # type: ignore[method-assign]
        bridge.rename_target = _error_rename  # type: ignore[method-assign]

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append("broadcast")

        async def _refresh() -> None:
            events.append("refresh")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
            refresh_state=_refresh,
        )
        with patch("iterm2_tmux_tree.keyboard.POST_ACTIVATE_RELEASE_DELAY_SECONDS", 0.0):
            task = asyncio.create_task(ctrl._monitor_loop())
            try:
                ctrl_b = _FakeKeystroke(
                    "\x02",
                    keycode=_Keycode.ANSI_B,
                    modifiers=[_Modifier.CONTROL],
                    characters_ignoring_modifiers="b",
                )
                # 1. `Ctrl+b c` times out -> flashes notice, monitor stays up with prefix filter.
                await key_queue.put(ctrl_b)
                await key_queue.put(_FakeKeystroke("c", keycode=_Keycode.ANSI_C))
                for _ in range(50):
                    if nav.get_flash_message():
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(nav.get_flash_message(), "Tmux command timed out")
                self.assertEqual(monitor_entries, 1)
                self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])

                # 2. Immediate `Ctrl+b w` + `Enter` times out -> still same monitor, no 5s stall.
                await key_queue.put(ctrl_b)
                await key_queue.put(_FakeKeystroke("w"))
                await key_queue.put(_FakeKeystroke("\r", keycode=_Keycode.RETURN))
                for _ in range(50):
                    if not nav.active and nav.get_flash_message() == "Tmux command timed out":
                        break
                    await asyncio.sleep(0.01)
                self.assertFalse(nav.active)
                self.assertEqual(monitor_entries, 1)
                self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])

                # 3. `Ctrl+b ,` rename error -> flashes notice, monitor stays up.
                fake_it.next_alert_result = "new-name"
                await key_queue.put(ctrl_b)
                await key_queue.put(_FakeKeystroke(","))
                for _ in range(50):
                    if nav.get_flash_message() == "tmux connection lost":
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(nav.get_flash_message(), "tmux connection lost")
                self.assertEqual(monitor_entries, 1)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def test_monitor_failure_releases_filter_during_backoff_and_restores_on_recovery(
        self,
    ) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        attempts = 0
        backoff_filter_count: List[int] = []
        recovered = asyncio.Event()

        real_sleep = asyncio.sleep

        class _FlakyMonitor:
            async def __aenter__(self) -> "_FlakyMonitor":
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("transient monitor failure")
                return self

            async def __aexit__(self, _t: Any, _v: Any, _tb: Any) -> None:
                pass

            async def async_get(self) -> Any:
                recovered.set()
                await real_sleep(10.0)
                return _FakeKeystroke("x")

        fake_it.KeystrokeMonitor = lambda _conn: _FlakyMonitor()  # type: ignore[attr-defined]
        bridge = _FakeBridge(events)
        nav = TreeNavController(prefix_enabled=True)
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _noop() -> None:
            pass

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_noop,
            refresh_state=_noop,
        )
        await ctrl.sync_filter_state()
        self.assertEqual(len(fake_it.active_filters), 1)

        async def _inspecting_sleep(delay: float) -> None:
            if delay >= 5.0:
                backoff_filter_count.append(len(fake_it.active_filters))
                await real_sleep(0.01)
            else:
                await real_sleep(delay)

        with patch("iterm2_tmux_tree.keyboard.asyncio.sleep", side_effect=_inspecting_sleep):
            task = asyncio.create_task(ctrl._monitor_loop())
            try:
                await asyncio.wait_for(recovered.wait(), timeout=2.0)
                self.assertEqual(backoff_filter_count, [0])
                self.assertEqual(len(fake_it.active_filters), 1)
                self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def test_rpc_opened_choose_tree_respects_nav_idle_timeout(self) -> None:
        events: List[str] = []
        active_sess = _FakeSession()
        fake_it = _FakeIterm2(events, active_sess)
        monitor_waiting = asyncio.Event()

        class _IdleMonitor:
            async def __aenter__(self) -> "_IdleMonitor":
                return self

            async def __aexit__(self, _t: Any, _v: Any, _tb: Any) -> None:
                pass

            async def async_get(self) -> Any:
                monitor_waiting.set()
                await asyncio.sleep(10.0)
                return _FakeKeystroke("x")

        fake_it.KeystrokeMonitor = lambda _conn: _IdleMonitor()  # type: ignore[attr-defined]
        bridge = _FakeBridge(events)
        nav = TreeNavController(prefix_enabled=True)
        snap = _make_snapshot()

        async def _get_snap() -> TreeSnapshot:
            return snap

        async def _broadcast() -> None:
            events.append(f"broadcast(active={nav.active})")

        ctrl = ItermKeyboardController(
            connection=object(),
            iterm2_module=fake_it,
            bridge=bridge,
            nav=nav,
            get_snapshot=_get_snap,
            broadcast_state=_broadcast,
            refresh_state=_broadcast,
        )

        with patch("iterm2_tmux_tree.keyboard.NAV_IDLE_TIMEOUT_SECONDS", 0.08):
            task = asyncio.create_task(ctrl._monitor_loop())
            try:
                await asyncio.wait_for(monitor_waiting.wait(), timeout=1.0)
                # Loop is now blocked waiting with nav inactive; open choose-tree via RPC.
                await ctrl.open_choose_tree("windows")
                self.assertTrue(nav.active)
                for _ in range(50):
                    if not nav.active:
                        break
                    await asyncio.sleep(0.02)
                self.assertFalse(nav.active)
                self.assertEqual(fake_it.effective_patterns[0].keycodes, [_Keycode.ANSI_B])
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass


if __name__ == "__main__":
    unittest.main()
