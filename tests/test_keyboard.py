"""Unit tests for modal KeystrokeFilter ordering and zero printable character replay."""

from __future__ import annotations

import enum
import unittest
from typing import Any, Dict, List

from iterm2_tmux_tree.keyboard import ItermKeyboardController
from iterm2_tmux_tree.models import PaneNode, SessionNode, TreeSnapshot, WindowNode
from iterm2_tmux_tree.nav import TreeNavController


class _Modifier(enum.Enum):
    CONTROL = 1
    OPTION = 2
    COMMAND = 3
    SHIFT = 4


class _Keycode(enum.Enum):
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
    def __init__(self, sess: _FakeSession) -> None:
        self.current_session = sess


class _FakeWindow:
    def __init__(self, sess: _FakeSession) -> None:
        self.current_tab = _FakeTab(sess)


class _FakeApp:
    def __init__(self, sess: _FakeSession) -> None:
        self.current_terminal_window = _FakeWindow(sess)


class _FakeIterm2:
    Modifier = _Modifier
    Keycode = _Keycode
    KeystrokePattern = _KeystrokePattern

    def __init__(self, events: List[str], active_session: _FakeSession) -> None:
        self.events = events
        self.active_session = active_session

    def KeystrokeFilter(self, _conn: Any, _patterns: Any) -> Any:
        events = self.events

        class _FilterCtx:
            async def __aenter__(self) -> "_FilterCtx":
                events.append("filter_enter")
                return self

            async def __aexit__(self, _t: Any, _v: Any, _tb: Any) -> None:
                events.append("filter_exit")

        return _FilterCtx()

    async def async_get_app(self, _conn: Any) -> _FakeApp:
        return _FakeApp(self.active_session)


class _FakeBridge:
    def __init__(self, events: List[str]) -> None:
        self.events = events
        self.activated: List[Dict[str, Any]] = []

    async def activate_target(self, **kwargs: Any) -> Dict[str, Any]:
        self.events.append("activate_target")
        self.activated.append(kwargs)
        return {"ok": True}

    async def jump_next_attention(self) -> Dict[str, Any]:
        self.events.append("jump_next_attention")
        return {"ok": True}

    async def create_window_in_current_session(self, *, name: str | None = None) -> Dict[str, Any]:
        self.events.append("create_window_in_current_session")
        return {"ok": True, "window_id": "@99"}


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
                "refresh",
            ],
        )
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
        self.assertIn("filter_exit", events)
        self.assertFalse(nav.prefix_pending)
        self.assertEqual(active_sess.sent_texts, [])


if __name__ == "__main__":
    unittest.main()
