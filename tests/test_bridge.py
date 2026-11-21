"""Unit tests for TmuxTreeBridge using lightweight mock iTerm2 objects."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Optional

from iterm2_tmux_tree.bridge import TmuxTreeBridge
from iterm2_tmux_tree.models import NodeStatus
from iterm2_tmux_tree.parser import SEP


class FakeSession:
    def __init__(self, session_id: str, vars_map: Dict[str, Any]) -> None:
        self.session_id = session_id
        self.vars_map = dict(vars_map)
        self.activated_calls: List[Dict[str, bool]] = []
        self.sent_texts: List[str] = []

    async def async_get_variable(self, name: str) -> Any:
        return self.vars_map.get(name)

    async def async_activate(self, select_tab: bool = True, order_window_front: bool = True) -> None:
        self.activated_calls.append(
            {"select_tab": select_tab, "order_window_front": order_window_front}
        )

    async def async_send_text(self, text: str) -> None:
        self.sent_texts.append(text)


class FakeTab:
    def __init__(
        self,
        tab_id: str,
        tmux_connection_id: Optional[str],
        tmux_window_id: Optional[str],
        sessions: List[FakeSession],
        current_session: Optional[FakeSession] = None,
    ) -> None:
        self.tab_id = tab_id
        self.tmux_connection_id = tmux_connection_id
        self.tmux_window_id = tmux_window_id
        self.sessions = sessions
        self.current_session = current_session or (sessions[0] if sessions else None)
        self.activated = 0

    async def async_activate(self, order_window_front: bool = True) -> None:
        self.activated += 1


class FakeWindow:
    def __init__(self, tabs: List[FakeTab], current_tab: Optional[FakeTab] = None) -> None:
        self.tabs = tabs
        self.current_tab = current_tab or (tabs[0] if tabs else None)
        self.created_tabs: List[FakeTab] = []

    async def async_create_tab(self) -> FakeTab:
        sess = FakeSession("new-shell-sess", {})
        tab = FakeTab("new-tab", None, None, [sess], sess)
        self.tabs.append(tab)
        self.created_tabs.append(tab)
        return tab


class FakeApp:
    def __init__(self, windows: List[FakeWindow]) -> None:
        self.terminal_windows = windows
        self.current_terminal_window = windows[0] if windows else None


class FakeTmuxConnection:
    def __init__(
        self,
        connection_id: str,
        *,
        attached_session: str,
        panes_output: str,
        server_pid: str = "999",
        socket_path: str = "/tmp/tmux-501/default",
        client_name: str = "/dev/ttys001",
    ) -> None:
        self.connection_id = connection_id
        self.attached_session = attached_session
        self.panes_output = panes_output
        self.server_pid = server_pid
        self.socket_path = socket_path
        self.client_name = client_name
        self.commands: List[str] = []
        self.visibility_calls: List[tuple[str, bool]] = []
        self.on_command = None

    async def async_send_command(self, command: str) -> str:
        self.commands.append(command)
        if self.on_command is not None:
            self.on_command(command)
        if command.startswith("display-message -p "):
            return SEP.join((self.server_pid, self.socket_path, self.attached_session, self.client_name))
        if command.startswith("list-panes -a"):
            return self.panes_output
        return ""

    async def async_set_tmux_window_visible(self, window_id: str, visible: bool) -> None:
        self.visibility_calls.append((window_id, visible))


class FakeIterm2Module:
    def __init__(self, app: FakeApp, conns: List[FakeTmuxConnection]) -> None:
        self.app = app
        self.conns = conns

    async def async_get_app(self, _connection: Any) -> FakeApp:
        return self.app

    async def async_get_tmux_connections(self, _connection: Any) -> List[FakeTmuxConnection]:
        return self.conns


def _sample_panes_output() -> str:
    return "\n".join(
        [
            SEP.join(
                (
                    "$0", "main", "1", "", "@1", "1", "code", "1", "0", "0", "", "",
                    "%1", "1", "1", "101", "zsh", "/Users/dev/app", "app",
                )
            ),
            SEP.join(
                (
                    "$0", "main", "1", "", "@2", "2", "tests", "0", "0", "0", "", "",
                    "%2", "1", "1", "102", "pytest", "/Users/dev/app", "pytest",
                )
            ),
            SEP.join(
                (
                    "$1", "other", "0", "1!", "@3", "1", "agent", "1", "1", "0",
                    '["agent-notify-x"]', "1700000010.0",
                    "%3", "1", "1", "103", "codex", "/Users/dev/other", "done",
                )
            ),
        ]
    )


class TestBridge(unittest.IsolatedAsyncioTestCase):
    async def test_bell_count_delta_marks_unfocused_pane_as_attention(self) -> None:
        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        s2 = FakeSession("iterm-2", {"tmuxWindowPane": 2, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], s1)
        t2 = FakeTab("tab-2", "local", "@2", [s2], s2)
        win = FakeWindow([t1, t2], current_tab=t1)
        app = FakeApp([win])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        # First scan sets baseline bellCount.
        snap1 = await bridge.collect_snapshot()
        main_sess = next(s for s in snap1.sessions if s.session_id == "$0")
        self.assertEqual(main_sess.attention_count, 0)
        self.assertEqual(main_sess.working_count, 1)

        # Unfocused pane s2 rings a bell -> should become ATTENTION.
        s2.vars_map["bellCount"] = 1
        snap2 = await bridge.collect_snapshot()
        main_sess2 = next(s for s in snap2.sessions if s.session_id == "$0")
        self.assertEqual(main_sess2.attention_count, 1)
        win2 = next(w for w in main_sess2.windows if w.window_id == "@2")
        self.assertEqual(win2.status, NodeStatus.ATTENTION.value)
        self.assertEqual(win2.panes[0].status, NodeStatus.ATTENTION.value)

        # Focusing t2 clears unread bell on s2.
        win.current_tab = t2
        snap3 = await bridge.collect_snapshot()
        main_sess3 = next(s for s in snap3.sessions if s.session_id == "$0")
        self.assertEqual(main_sess3.attention_count, 0)

    async def test_direct_activate_focuses_pane_and_selects_tmux_target(self) -> None:
        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        s2 = FakeSession("iterm-2", {"tmuxWindowPane": 2, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], s1)
        t2 = FakeTab("tab-2", "local", "@2", [s2], s2)
        app = FakeApp([FakeWindow([t1, t2], current_tab=t1)])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        res = await bridge.activate_target(
            connection_id="local", session_id="$0", window_id="@2", pane_id="%2"
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "direct")
        self.assertEqual(len(s2.activated_calls), 1)
        self.assertIn("select-window -t @2", conn.commands)
        self.assertIn("select-pane -t %2", conn.commands)

    async def test_switch_client_in_place_for_other_session(self) -> None:
        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], s1)
        win = FakeWindow([t1], current_tab=t1)
        app = FakeApp([win])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())

        s3 = FakeSession("iterm-3", {"tmuxWindowPane": 3, "bellCount": 0})
        t3 = FakeTab("tab-3", "local", "@3", [s3], s3)

        def _simulate_session_changed(cmd: str) -> None:
            if cmd.startswith("switch-client"):
                conn.attached_session = "$1"
                win.tabs[:] = [t3]
                win.current_tab = t3

        conn.on_command = _simulate_session_changed
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        res = await bridge.jump_next_attention()
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "switch-client")
        self.assertTrue(any("switch-client" in c and "$1" in c for c in conn.commands))
        self.assertEqual(len(s3.activated_calls), 1)

    async def test_toggle_visibility_and_rename(self) -> None:
        app = FakeApp([FakeWindow([])])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        vis = await bridge.toggle_window_visibility(
            connection_id="local", window_id="@2", visible=False
        )
        self.assertTrue(vis["ok"])
        self.assertEqual(conn.visibility_calls, [("@2", False)])

        ren = await bridge.rename_target(
            connection_id="local", target_type="window", target_id="@2", new_name="my tests"
        )
        self.assertTrue(ren["ok"])
        self.assertIn('rename-window -t @2 "my tests"', conn.commands)


if __name__ == "__main__":
    unittest.main()
