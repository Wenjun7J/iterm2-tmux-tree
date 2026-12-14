"""Unit tests for TmuxTreeBridge using lightweight mock iTerm2 objects."""

from __future__ import annotations

import asyncio
import time
import unittest
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, patch

from iterm2_tmux_tree.bridge import (
    TMUX_STALE_SNAPSHOT_GRACE_SECONDS,
    TmuxTreeBridge,
    encode_iterm_affinities,
    encode_iterm_hidden,
    quote_tmux_arg,
)
from iterm2_tmux_tree.local_tmux import run_local_tmux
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
    def __init__(
        self,
        tabs: List[FakeTab],
        current_tab: Optional[FakeTab] = None,
        window_id: str = "pty-HOST-WIN",
    ) -> None:
        self.window_id = window_id
        self.tabs = tabs
        self.current_tab = current_tab or (tabs[0] if tabs else None)
        self.created_tabs: List[FakeTab] = []
        self.create_tab_calls: List[Dict[str, Any]] = []
        self.set_tabs_calls: List[List[str]] = []

    async def async_create_tab(self, **kwargs: Any) -> FakeTab:
        sess = FakeSession("new-shell-sess", {})
        tab = FakeTab("new-tab", None, None, [sess], sess)
        self.tabs.append(tab)
        self.created_tabs.append(tab)
        self.create_tab_calls.append(kwargs)

        async def close(force: bool = False) -> None:
            if tab in self.tabs:
                self.tabs.remove(tab)

        tab.async_close = AsyncMock(side_effect=close)
        return tab

    async def async_set_tabs(self, tabs: List[FakeTab]) -> None:
        self.tabs = list(tabs)
        self.set_tabs_calls.append([t.tab_id for t in self.tabs])


class FakeApp:
    def __init__(self, windows: List[FakeWindow]) -> None:
        self.terminal_windows = windows
        self.current_terminal_window = windows[0] if windows else None


def _split_tmux_commands(command: str) -> List[str]:
    """Split a tmux command line on top-level unquoted `;` separators."""
    segments: List[str] = []
    buf: List[str] = []
    quote: Optional[str] = None
    escaped = False
    for ch in command:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and quote != "'":
            buf.append(ch)
            escaped = True
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch == ";":
            part = "".join(buf).strip()
            if part:
                segments.append(part)
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments or [""]


class FakeTmuxConnection:
    def __init__(
        self,
        connection_id: str,
        *,
        attached_session: str,
        panes_output: str,
        sessions_output: Optional[str] = None,
        server_pid: str = "999",
        socket_path: str = "/tmp/tmux-501/default",
        client_name: str = "/dev/ttys001",
        server_id: Optional[str] = None,
    ) -> None:
        self.connection_id = connection_id
        self.attached_session = attached_session
        self.panes_output = panes_output
        self.sessions_output = sessions_output
        self.server_pid = server_pid
        self.socket_path = socket_path
        self.client_name = client_name
        self.server_id = server_id
        self.commands: List[str] = []
        self.visibility_calls: List[tuple[str, bool]] = []
        self.on_command = None
        self.on_visibility = None
        self._queued_replies: List[str] = []

    def _eval_single_command(self, command: str) -> str:
        if self.on_command is not None:
            ret = self.on_command(command)
            if isinstance(ret, str):
                return ret
        if command.startswith("set-option -gqo @iterm2_tmux_tree_server_id "):
            if not self.server_id:
                self.server_id = command.split()[-1]
            return ""
        if command == "show-options -gqv @iterm2_tmux_tree_server_id":
            return self.server_id or ""
        if command.startswith("display-message -p "):
            if "@iterm2_tmux_tree_server_id" in command and self.server_id:
                return SEP.join(
                    (
                        self.server_pid,
                        self.socket_path,
                        self.attached_session,
                        self.client_name,
                        self.server_id,
                    )
                )
            return SEP.join((self.server_pid, self.socket_path, self.attached_session, self.client_name))
        if command.startswith("list-panes -a"):
            return self.panes_output
        if command.startswith("list-sessions"):
            if self.sessions_output is not None:
                return self.sessions_output
            sids: List[str] = []
            for line in self.panes_output.splitlines():
                if line.strip():
                    sid = line.split(SEP, 1)[0].strip()
                    if sid and sid not in sids:
                        sids.append(sid)
            if not sids and self.attached_session:
                sids.append(self.attached_session)
            return "\n".join(sids)
        if command.startswith("list-windows -t $1"):
            return f"@3{SEP}1\n@4{SEP}0\n@5{SEP}0\n" if SEP in command else "@3\n@4\n@5\n"
        if command.startswith("list-windows -t $0"):
            return f"@1{SEP}1\n@2{SEP}0\n" if SEP in command else "@1\n@2\n"
        return ""

    async def async_send_command(self, command: str) -> str:
        """Model real tmux -CC reply framing: one reply block per `;`-separated command."""
        self.commands.append(command)
        for segment in _split_tmux_commands(command):
            self._queued_replies.append(self._eval_single_command(segment))
        return self._queued_replies.pop(0)

    async def async_set_tmux_window_visible(self, window_id: str, visible: bool) -> None:
        self.visibility_calls.append((window_id, visible))
        if self.on_visibility is not None:
            self.on_visibility(window_id, visible)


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
                    "$0", "main", "1", "", "", "@1", "1", "code", "1", "0", "0", "", "",
                    "%1", "1", "1", "101", "zsh", "/Users/dev/app", "app",
                )
            ),
            SEP.join(
                (
                    "$0", "main", "1", "", "", "@2", "2", "tests", "0", "0", "0", "", "",
                    "%2", "1", "1", "102", "pytest", "/Users/dev/app", "pytest",
                )
            ),
            SEP.join(
                (
                    "$1", "other", "0", "1!", "", "@3", "1", "agent", "1", "1", "0",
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
        # Sibling window @1 is auto-hidden once @2 is active.
        self.assertEqual(conn.visibility_calls, [("1", False)])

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
        self.assertEqual(conn.visibility_calls, [("2", False)])

        ren = await bridge.rename_target(
            connection_id="local", target_type="window", target_id="@2", new_name="my tests"
        )
        self.assertTrue(ren["ok"])
        self.assertIn('rename-window -t @2 "my tests"', conn.commands)

    async def test_reorder_sessions_writes_index_on_each_server(self) -> None:
        local = FakeTmuxConnection(
            "local",
            attached_session="$0",
            panes_output="",
            sessions_output="$0\n$1",
        )
        ssh = FakeTmuxConnection(
            "ssh-remote",
            attached_session="$0",
            panes_output="",
            sessions_output="$0",
        )
        bridge = TmuxTreeBridge(
            object(),
            iterm2_module=FakeIterm2Module(FakeApp([]), [local, ssh]),
        )

        res = await bridge.reorder_sessions([
            {"connection_id": "ssh-remote", "session_id": "$0"},
            {"connection_id": "local", "session_id": "$1"},
            {"connection_id": "local", "session_id": "0"},
        ])

        self.assertEqual(res, {"ok": True})
        self.assertEqual(
            ssh.commands,
            [
                "list-sessions -F '#{session_id}'",
                "set-option -t $0 @tmux_tree_order 0",
            ],
        )
        self.assertEqual(
            local.commands,
            [
                "list-sessions -F '#{session_id}'",
                "set-option -t $1 @tmux_tree_order 1",
                "set-option -t $0 @tmux_tree_order 2",
            ],
        )

    async def test_reorder_sessions_skips_killed_sessions_and_recovers_midflight_kill(
        self,
    ) -> None:
        # 1. Moving A ($0) to the bottom of [A, B, C, D] when C ($2) is already dead:
        #    C is skipped and [B, D, A] receive consistent positions [0, 1, 2].
        #    Each set-option is its own -CC request: tmux answers a `;`-chained line with
        #    one reply block per command, which iTerm2 would pair with later requests.
        conn = FakeTmuxConnection(
            "local",
            attached_session="$0",
            panes_output="",
            sessions_output="$0\n$1\n$3",
        )
        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([]), [conn])
        )
        order_req = [
            {"connection_id": "local", "session_id": "$1"},
            {"connection_id": "local", "session_id": "$2"},
            {"connection_id": "local", "session_id": "$3"},
            {"connection_id": "local", "session_id": "$0"},
        ]

        res = await bridge.reorder_sessions(order_req)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(
            conn.commands,
            [
                "list-sessions -F '#{session_id}'",
                "set-option -t $1 @tmux_tree_order 0",
                "set-option -t $3 @tmux_tree_order 1",
                "set-option -t $0 @tmux_tree_order 2",
            ],
        )

        # 2. Mid-flight race: $2 dies after list-sessions and before its set-option runs.
        #    The remaining writes still go out; the failure is accepted once a re-list
        #    confirms $2 is gone, without rewriting the sessions that already succeeded.
        conn.commands.clear()
        conn.sessions_output = "$0\n$1\n$2\n$3"

        def fail_on_dead_session(cmd: str) -> Optional[str]:
            if cmd.startswith("set-option") and "$2" in cmd:
                conn.sessions_output = "$0\n$1\n$3"
                raise RuntimeError("can't find session: $2")
            return None

        conn.on_command = fail_on_dead_session
        res_race = await bridge.reorder_sessions(order_req)
        self.assertEqual(res_race, {"ok": True})
        self.assertEqual(
            conn.commands,
            [
                "list-sessions -F '#{session_id}'",
                "set-option -t $1 @tmux_tree_order 0",
                "set-option -t $2 @tmux_tree_order 1",
                "set-option -t $3 @tmux_tree_order 2",
                "set-option -t $0 @tmux_tree_order 3",
                "list-sessions -F '#{session_id}'",
            ],
        )

        # 3. Real write error when no session disappeared still reports failure.
        conn.commands.clear()
        conn.sessions_output = "$0\n$1"

        def always_fail_write(cmd: str) -> Optional[str]:
            if cmd.startswith("set-option"):
                raise RuntimeError("transport closed")
            return None

        conn.on_command = always_fail_write
        res_fail = await bridge.reorder_sessions([
            {"connection_id": "local", "session_id": "$1"},
            {"connection_id": "local", "session_id": "$0"},
        ])
        self.assertFalse(res_fail["ok"])

    async def test_reorder_sessions_rejects_bad_input_without_writing(
        self,
    ) -> None:
        conn = FakeTmuxConnection(
            "local", attached_session="$0", panes_output=""
        )
        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([]), [conn])
        )
        valid = {"connection_id": "local", "session_id": "$0"}

        for sessions in (
            None,
            [],
            [valid, "$1"],
            [valid, {"connection_id": "local", "session_id": "bogus"}],
            [valid, {"connection_id": "gone", "session_id": "$1"}],
        ):
            with self.subTest(sessions=sessions):
                res = await bridge.reorder_sessions(sessions)
                self.assertFalse(res["ok"])
        self.assertEqual(conn.commands, [])

    async def test_reorder_sessions_uses_local_cli_without_connection(
        self,
    ) -> None:
        calls: List[List[str]] = []

        async def local_run(args: List[str]) -> str:
            calls.append(args)
            if args[:1] == ["list-sessions"]:
                return "$3\n$1\n"
            return ""

        bridge = TmuxTreeBridge(
            object(),
            iterm2_module=FakeIterm2Module(FakeApp([]), []),
            local_run_fn=local_run,
        )

        res = await bridge.reorder_sessions([
            {"connection_id": None, "session_id": "$3"},
            {"connection_id": None, "session_id": "$1"},
        ])

        self.assertEqual(res, {"ok": True})
        self.assertEqual(
            calls,
            [
                ["list-sessions", "-F", "#{session_id}"],
                [
                    "set-option", "-t", "$3", "@tmux_tree_order", "0",
                    ";",
                    "set-option", "-t", "$1", "@tmux_tree_order", "1",
                ],
            ],
        )

    async def test_combined_snapshot_interleaves_servers_by_stored_order(
        self,
    ) -> None:
        def panes(name: str, order: str) -> str:
            return SEP.join((
                "$0", name, "1", "", order, "@1", "1", "win", "1", "0", "0",
                "", "", "%1", "1", "1", "101", "zsh", "/tmp", name,
            ))

        local = FakeTmuxConnection(
            "local", attached_session="$0",
            panes_output=panes("local", "1"), server_pid="111",
        )
        ssh = FakeTmuxConnection(
            "ssh-remote", attached_session="$0",
            panes_output=panes("remote", "0"), server_pid="222",
        )
        bridge = TmuxTreeBridge(
            object(),
            iterm2_module=FakeIterm2Module(FakeApp([]), [local, ssh]),
        )

        snap = await bridge.collect_snapshot()

        self.assertEqual(
            [s.name for s in snap.sessions], ["remote", "local"]
        )

    async def test_hex_encoders_and_single_window_pinning_on_switch(self) -> None:
        aff = encode_iterm_affinities(["@94", "@213"], "pty-HOST-WIN")
        self.assertTrue(aff.startswith("a_"))
        self.assertEqual(bytes.fromhex(aff[2:]).decode("utf-8"), "94,213,pty-HOST-WIN;")

        hid = encode_iterm_hidden(["@94", "@207", "@209"])
        self.assertTrue(hid.startswith("i_"))
        self.assertEqual(bytes.fromhex(hid[2:]).decode("utf-8"), "94,207,209")

        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], s1)
        host_win = FakeWindow([t1], current_tab=t1, window_id="pty-HOST-WIN")
        app = FakeApp([host_win])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())

        s3 = FakeSession("iterm-3", {"tmuxWindowPane": 3, "bellCount": 0})
        t3 = FakeTab("tab-3", "local", "@3", [s3], s3)

        def _simulate_session_changed(cmd: str) -> None:
            if cmd.startswith("switch-client"):
                conn.attached_session = "$1"
                host_win.tabs[:] = [t3]
                host_win.current_tab = t3

        conn.on_command = _simulate_session_changed
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        res = await bridge.activate_target(
            connection_id="local", session_id="$1", window_id="@3", pane_id="%3"
        )
        self.assertTrue(res["ok"])
        expected_aff = encode_iterm_affinities(["@3", "@4", "@5"], "pty-HOST-WIN")
        expected_hid = encode_iterm_hidden(["@4", "@5"])
        self.assertIn(f"set-option -t $1 @affinities {expected_aff}", conn.commands)
        self.assertIn(f"set-option -t $1 @hidden {expected_hid}", conn.commands)
        self.assertIn("set-option -u -t $1 @origins", conn.commands)
        self.assertIn("set-option -u -t $1 @buried_indexes", conn.commands)

    async def test_consolidate_pulls_stray_popup_tab_into_host_window(self) -> None:
        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], s1)
        host_win = FakeWindow([t1], current_tab=t1, window_id="pty-HOST-WIN")

        s2 = FakeSession("iterm-2", {"tmuxWindowPane": 2, "bellCount": 0})
        t2 = FakeTab("tab-2", "local", "@2", [s2], s2)
        stray_win = FakeWindow([t2], current_tab=t2, window_id="pty-STRAY-POPUP")

        app = FakeApp([host_win, stray_win])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        moved = await bridge._consolidate_tabs_into_host_window(
            "pty-HOST-WIN", "local", target_window_id="@2"
        )
        self.assertEqual(moved, 1)
        self.assertEqual(host_win.set_tabs_calls, [["tab-1", "tab-2"]])

    async def test_wait_for_target_does_not_reopen_existing_tab_while_pane_var_pending(self) -> None:
        # Tab @3 already exists with 1 session, but tmuxWindowPane is still None initially.
        s3 = FakeSession("iterm-3", {"tmuxWindowPane": None, "bellCount": 0})
        t3 = FakeTab("tab-3", "local", "@3", [s3], s3)
        host_win = FakeWindow([t3], current_tab=t3, window_id="pty-HOST-WIN")
        app = FakeApp([host_win])
        conn = FakeTmuxConnection("local", attached_session="$1", panes_output=_sample_panes_output())
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        tab, sess = await bridge._wait_for_target(
            "local",
            "@3",
            "%3",
            timeout=0.8,
            interval=0.05,
            reveal_conn=conn,
            reveal_after=0.1,
        )
        self.assertIs(tab, t3)
        self.assertIs(sess, s3)
        # Must NOT have called set_window_visible(True) on an already-materialized tab.
        self.assertEqual(conn.visibility_calls, [])

    async def test_consolidate_does_not_steal_matching_window_id_from_other_connection(self) -> None:
        local_sess = FakeSession("iterm-local-7", {"tmuxWindowPane": 7, "bellCount": 0})
        local_tab = FakeTab("tab-local-7", "local", "@7", [local_sess], local_sess)
        host_win = FakeWindow([local_tab], current_tab=local_tab, window_id="pty-HOST-WIN")

        ssh_sess = FakeSession("iterm-ssh-7", {"tmuxWindowPane": 7, "bellCount": 0})
        ssh_tab = FakeTab("tab-ssh-7", "ssh-remote", "@7", [ssh_sess], ssh_sess)
        ssh_win = FakeWindow([ssh_tab], current_tab=ssh_tab, window_id="pty-SSH-WIN")

        app = FakeApp([host_win, ssh_win])
        local_panes = SEP.join(
            (
                "$0", "local-sess", "1", "", "", "@7", "1", "local-win", "1", "0", "0", "", "",
                "%7", "1", "1", "201", "zsh", "/Users/dev", "local",
            )
        )
        ssh_panes = SEP.join(
            (
                "$0", "ssh-sess", "1", "", "", "@7", "1", "ssh-win", "1", "0", "0", "", "",
                "%7", "1", "1", "301", "zsh", "/home/dev", "remote",
            )
        )
        local_conn = FakeTmuxConnection(
            "local",
            attached_session="$0",
            panes_output=local_panes,
            server_pid="111",
            socket_path="/tmp/tmux-local",
        )
        ssh_conn = FakeTmuxConnection(
            "ssh-remote",
            attached_session="$0",
            panes_output=ssh_panes,
            server_pid="222",
            socket_path="/tmp/tmux-ssh",
        )
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [local_conn, ssh_conn]))

        # Consolidating `@7` for `"local"` MUST NOT touch `"ssh-remote"`'s `@7` tab.
        moved = await bridge._consolidate_tabs_into_host_window(
            "pty-HOST-WIN", "local", target_window_id="@7"
        )
        self.assertEqual(moved, 0)
        self.assertEqual(host_win.set_tabs_calls, [])

        # Consolidating without a connection ID is also refused.
        moved_none = await bridge._consolidate_tabs_into_host_window(
            "pty-HOST-WIN", None, target_window_id="@7"
        )
        self.assertEqual(moved_none, 0)

        # Hide ssh_tab and confirm collect_snapshot does NOT falsely mark ssh-remote @7 visible
        # just because local @7 is visible.
        ssh_win.tabs = []
        snap = await bridge.collect_snapshot()
        by_conn = {s.connection_id: s for s in snap.sessions}
        self.assertTrue(by_conn["local"].windows[0].iterm_visible)
        self.assertFalse(by_conn["ssh-remote"].windows[0].iterm_visible)

    async def test_hidden_target_reloads_in_host_without_using_visibility_api(
        self,
    ) -> None:
        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], s1)
        host_win = FakeWindow([t1], current_tab=t1, window_id="pty-HOST-WIN")

        s9 = FakeSession("iterm-ssh-9", {"tmuxWindowPane": 9, "bellCount": 0})
        t9 = FakeTab("tab-ssh-9", "ssh-remote", "@9", [s9], s9)
        ssh_win = FakeWindow([t9], current_tab=t9, window_id="pty-SSH-WIN")

        s2 = FakeSession("iterm-2", {"tmuxWindowPane": 2, "bellCount": 0})
        t2 = FakeTab("tab-2", "local", "@2", [s2], s2)

        app = FakeApp([host_win, ssh_win])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())

        def _on_command(command: str) -> None:
            if command.startswith("switch-client"):
                self.assertTrue(command.endswith("-t $0:@2"))
                self.assertIn(
                    f"set-option -t $0 @affinities {encode_iterm_affinities(['@1', '@2'], host_win.window_id)}",
                    conn.commands,
                )
                self.assertIn(
                    f"set-option -t $0 @hidden {encode_iterm_hidden(['@1'])}", conn.commands
                )
                self.assertEqual(host_win.tabs, [t1, host_win.created_tabs[0]])
                host_win.tabs.remove(t1)
                host_win.tabs.append(t2)
                host_win.current_tab = t2

        conn.on_command = _on_command
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        res = await bridge.activate_target(
            connection_id="local", session_id="$0", window_id="@2", pane_id="%2"
        )
        self.assertTrue(res["ok"])
        self.assertEqual(conn.visibility_calls, [])
        self.assertFalse(any(c.startswith("set-option -u ") for c in conn.commands))
        self.assertFalse(host_win.create_tab_calls[0]["select"])
        host_win.created_tabs[0].async_close.assert_awaited_once_with(force=True)
        self.assertEqual(len(s2.activated_calls), 1)
        self.assertEqual([t.tab_id for t in host_win.tabs], ["tab-2"])
        self.assertEqual([t.tab_id for t in ssh_win.tabs], ["tab-ssh-9"])

        # Zero-tab safety guard: if target @99 fails to materialize, @2 must NOT be hidden.
        conn.visibility_calls.clear()
        hidden = await bridge._hide_other_visible_windows(conn, "local", keep_window_id="@99")
        self.assertEqual(hidden, 0)
        self.assertEqual(conn.visibility_calls, [])

    async def test_switch_uses_verified_local_client_when_control_commands_stall(self) -> None:
        old_pane = FakeSession("old", {"tmuxWindowPane": 1})
        old_tab = FakeTab("old", "local", "@1", [old_pane])
        new_pane = FakeSession("new", {"tmuxWindowPane": 3})
        new_tab = FakeTab("new", "local", "@3", [new_pane])
        host = FakeWindow([old_tab])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output="")
        conn.owning_session = FakeSession("gateway", {"tty": "/dev/ttys001"})
        cc_command = AsyncMock(side_effect=asyncio.TimeoutError)
        conn.async_send_command = cc_command
        local_calls = []

        async def run_local(args: List[str]) -> str:
            local_calls.append(args)
            if args[0] == "list-clients":
                return "\n".join((
                    SEP.join(("/dev/ttys001", "0", "/dev/ttys001", "$7", "", "999", "/tmp/local")),
                    SEP.join(("/dev/ttys001", "1", "/dev/ttys001", "$0", "", "999", "/tmp/local")),
                ))
            if args[0] == "list-windows":
                return "@3\n@4\n"
            if "switch-client" in args:
                host.tabs.remove(old_tab)
                host.tabs.append(new_tab)
                host.current_tab = new_tab
            return ""

        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([host]), [conn]),
            local_run_fn=run_local,
        )
        result = await bridge.activate_target(
            connection_id="local", session_id="$1", window_id="@3", pane_id="%3"
        )
        self.assertTrue(result["ok"])
        switch, = (args for args in local_calls if "switch-client" in args)
        self.assertIn("@affinities", switch)
        self.assertIn("@hidden", switch)
        self.assertEqual(switch[-5:], ["switch-client", "-c", "/dev/ttys001", "-t", "$1:@3"])
        self.assertIn(["select-window", "-t", "$1:@3"], local_calls)
        cc_command.assert_not_awaited()
        self.assertEqual(host.tabs, [new_tab])

    async def test_timed_out_activation_releases_queue_for_retry(self) -> None:
        pane = FakeSession("pane", {"tmuxWindowPane": 1})
        tab = FakeTab("tab", "remote", "@1", [pane])
        conn = FakeTmuxConnection("remote", attached_session="$0", panes_output="")
        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([FakeWindow([tab])]), [conn])
        )
        send = conn.async_send_command

        async def stall(command: str) -> str:
            await asyncio.Event().wait()
            return await send(command)

        conn.async_send_command = stall
        with patch("iterm2_tmux_tree.bridge.ACTIVATION_TIMEOUT_SECONDS", 0.04):
            result = await bridge.activate_target(connection_id="remote", window_id="@1")
        self.assertFalse(result["ok"])
        self.assertIn("did not respond in time", result["error"])
        self.assertFalse(pane.activated_calls)
        conn.async_send_command = send
        retry = await bridge.activate_target(connection_id="remote", window_id="@1")
        self.assertTrue(retry["ok"])

    async def test_local_creation_uses_live_session_and_never_sends_control_commands(self) -> None:
        old = FakeTab("old", "local", "@1", [FakeSession("old", {"tmuxWindowPane": 1})])
        new = FakeTab("new", "local", "@2", [FakeSession("new", {"tmuxWindowPane": 2})])
        host = FakeWindow([old])
        conn = FakeTmuxConnection("local", attached_session="$14", panes_output="")
        conn.owning_session = FakeSession("gateway", {"tty": "/dev/ttys001"})
        conn.async_send_command = AsyncMock(side_effect=asyncio.TimeoutError)
        calls = []

        async def run_local(args):
            calls.append(args)
            if args[0] == "list-clients":
                return SEP.join(("/dev/ttys001", "1", "/dev/ttys001", "$2", "", "9", "/tmp/tmux"))
            if args[0] == "new-window":
                if "-d" in args:
                    return "@3\n"
                host.tabs.append(new)
                return "@2\n"
            if args[0] == "list-sessions":
                return "$2\n$14\n"
            return ""

        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([host]), [conn]), local_run_fn=run_local
        )
        bridge._conn_meta_cache["local"] = ("old", "$14", "/dev/ttys001")
        result = await bridge.create_window_in_current_session(name="task #1")
        self.assertEqual(result, {"ok": True, "window_id": "@2"})
        self.assertEqual([args[0] for args in calls],
                         ["list-clients", "new-window", "select-window", "show-options"])
        self.assertEqual(calls[1], ["new-window", "-t", "$2:", "-P", "-F", "#{window_id}", "-n", "task ##1"])
        self.assertIn(["select-window", "-t", "$2:@2"], calls)
        self.assertEqual(len(new.current_session.activated_calls), 1)
        self.assertEqual(conn.visibility_calls, [("1", False)])

        calls.clear()
        res = await bridge.create_window(connection_id="local", session_id="$14")
        self.assertEqual(res, {"ok": True, "window_id": "@3"})
        self.assertEqual([args[0] for args in calls], ["list-clients", "new-window"])
        self.assertEqual(calls[-1][:4], ["new-window", "-d", "-t", "$14:"])
        await bridge.rename_target(connection_id="local", target_type="window", target_id="@3", new_name="task")
        self.assertEqual(calls[-1], ["rename-window", "-t", "@3", "task"])
        await bridge.reorder_sessions([{"connection_id": "local", "session_id": "$2"}])
        self.assertEqual(calls[-1], ["set-option", "-t", "$2", "@tmux_tree_order", "0"])
        conn.async_send_command.assert_not_awaited()

    async def test_window_creation_timeout_does_not_use_stale_identity_or_replay(self) -> None:
        conn = FakeTmuxConnection("remote", attached_session="$2", panes_output="")
        conn.owning_session = FakeSession("gateway", {"tty": "/dev/ttys002"})
        run_local = AsyncMock(return_value=SEP.join(("/dev/ttys001", "1", "local", "$0", "", "1", "/tmp/tmux")))
        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([]), [conn]), local_run_fn=run_local
        )
        bridge._conn_meta_cache["remote"] = ("old", "$14", "remote")
        original = conn.async_send_command
        sent = []

        async def stall(cmd):
            sent.append(cmd)
            if cmd.startswith(stalled_command):
                await asyncio.Event().wait()
            return await original(cmd)

        conn.async_send_command = stall
        # The individual query can time out before the overall operation.
        # No write may use the identity cached before a switch-client.
        stalled_command = "display-message"
        with patch("iterm2_tmux_tree.bridge.TMUX_QUERY_TIMEOUT_SECONDS", 0.04):
            res = await bridge.create_window_in_current_session()
        self.assertFalse(res["ok"])
        self.assertEqual([cmd.split()[0] for cmd in sent], ["display-message"])

        with patch("iterm2_tmux_tree.bridge.ACTIVATION_TIMEOUT_SECONDS", 0.08):
            for stalled_command in ("display-message", "new-window"):
                sent.clear()
                res = await bridge.create_window_in_current_session()
                self.assertFalse(res["ok"])
                self.assertIn("timed out", res["error"])
                self.assertEqual([cmd.split()[0] for cmd in sent],
                                 ["display-message"] if stalled_command == "display-message"
                                 else ["display-message", "new-window"])
                self.assertFalse(bridge._activate_lock.locked())
            sent.clear()
            async with bridge._activate_lock:
                result = await bridge.create_window_in_current_session()
            self.assertFalse(result["ok"])
            self.assertEqual(sent, [])
        self.assertTrue(all(call.args[0][0] == "list-clients" for call in run_local.await_args_list))

    async def test_slow_switch_reveals_missing_native_tab_once(self) -> None:
        old = FakeTab("old", "remote", "@1", [FakeSession("old", {"tmuxWindowPane": 1})])
        target = FakeTab("target", "remote", "@3", [FakeSession("new", {"tmuxWindowPane": 3})])
        host = FakeWindow([old])
        conn = FakeTmuxConnection("remote", attached_session="$0", panes_output="")

        def reveal(win_id, visible):
            if visible and win_id == "3":
                host.tabs.append(target)

        conn.on_visibility = reveal
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(FakeApp([host]), [conn]))
        result = await bridge.activate_target(connection_id="remote", session_id="$1", window_id="@3")
        self.assertTrue(result["ok"])
        self.assertEqual(conn.visibility_calls, [("3", True), ("1", False)])
        self.assertEqual(len(target.current_session.activated_calls), 1)

    async def test_create_repairs_missing_tab_that_iterm_does_not_consider_hidden(self) -> None:
        old = FakeTab("old", "local", "@170", [FakeSession("old", {"tmuxWindowPane": 170})])
        target = FakeTab("new", "local", "@227", [FakeSession("new", {"tmuxWindowPane": 230})])
        host = FakeWindow([old])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output="")
        conn.owning_session = FakeSession("gateway", {"tty": "/dev/ttys018"})
        client = SEP.join(("/dev/ttys018", "1", "/dev/ttys018", "$0", "", "9", "/tmp/tmux"))
        calls = []

        async def run_local(args):
            calls.append(args[0])
            if args[0] == "list-clients":
                return client
            if args[0] in ("new-window", "display-message"):
                return "@227\n"
            return ""

        def reveal(win_id, visible):
            if win_id == "227" and visible:
                if ("227", False) not in conn.visibility_calls:
                    raise RuntimeError("INVALID_WINDOW_ID")
                host.tabs.append(target)

        conn.on_visibility = reveal
        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([host]), [conn]), local_run_fn=run_local
        )
        result = await bridge.create_window_in_current_session()
        self.assertEqual(result, {"ok": True, "window_id": "@227"})
        self.assertEqual(calls.count("new-window"), 1)
        self.assertEqual(conn.visibility_calls, [
            ("227", True), ("227", False), ("227", True), ("170", False),
        ])
        self.assertEqual(len(target.current_session.activated_calls), 1)
        self.assertFalse(conn.commands)

    async def test_visibility_reset_requires_same_client_active_target_and_missing_tab(self) -> None:
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output="")
        conn.owning_session = FakeSession("gateway", {"tty": "/dev/ttys018"})
        host = FakeWindow([])
        client = SEP.join(("/dev/ttys018", "1", "/dev/ttys018", "$0", "", "9", "/tmp/tmux"))
        run_local = AsyncMock(return_value=client)
        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([host]), [conn]), local_run_fn=run_local
        )
        owner = (await bridge._find_local_clients([conn]))["local"]
        conn.async_set_tmux_window_visible = AsyncMock(side_effect=RuntimeError("INVALID_WINDOW_ID"))
        for state in ("server_changed", "target_changed", "tab_arrived"):
            with self.subTest(state=state):
                conn.async_set_tmux_window_visible.reset_mock()
                run_local.side_effect = [
                    client.replace("/tmp/tmux", "/tmp/other") if state == "server_changed" else client,
                    "@170" if state == "target_changed" else "@227",
                ]
                if state == "tab_arrived":
                    host.tabs.append(FakeTab("late", "local", "@227", [FakeSession("late", {})]))
                await bridge._reveal_missing_tab(conn, "@227", owner, "$0")
                conn.async_set_tmux_window_visible.assert_awaited_once_with("227", True)

    async def test_retry_after_unshown_creation_reuses_existing_window(self) -> None:
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output="")
        conn.owning_session = FakeSession("gateway", {"tty": "/dev/ttys018"})
        client = SEP.join(("/dev/ttys018", "1", "/dev/ttys018", "$0", "", "9", "/tmp/tmux"))
        run_local = AsyncMock(side_effect=[client, "@227", client, "@227"])
        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(FakeApp([FakeWindow([])]), [conn]),
            local_run_fn=run_local,
        )
        bridge._wait_for_target = AsyncMock(return_value=(None, None))
        bridge._switch_client_in_host = AsyncMock(return_value={"ok": True})
        first = await bridge.create_window_in_current_session()
        self.assertFalse(first["ok"])
        self.assertIn("@227", first["error"])
        self.assertFalse(conn.visibility_calls)
        retry = await bridge.create_window_in_current_session()
        self.assertEqual(retry, {"ok": True, "window_id": "@227"})
        self.assertEqual(bridge._switch_client_in_host.await_args.args[4], "@227")
        self.assertEqual([c.args[0][0] for c in run_local.await_args_list].count("new-window"), 1)

    async def test_create_window_in_current_session_targets_focused_connection_and_hides_previous(
        self,
    ) -> None:
        local_sess = FakeSession("iterm-local-1", {"tmuxWindowPane": 1, "bellCount": 0})
        local_tab = FakeTab("tab-local-1", "local", "@1", [local_sess], local_sess)
        local_win = FakeWindow([local_tab], current_tab=local_tab, window_id="pty-LOCAL-WIN")

        ssh_old_sess = FakeSession("iterm-ssh-9", {"tmuxWindowPane": 9, "bellCount": 0})
        ssh_old_tab = FakeTab("tab-ssh-9", "ssh-remote", "@9", [ssh_old_sess], ssh_old_sess)
        ssh_win = FakeWindow([ssh_old_tab], current_tab=ssh_old_tab, window_id="pty-SSH-WIN")

        ssh_new_sess = FakeSession("iterm-ssh-10", {"tmuxWindowPane": 10, "bellCount": 0})
        ssh_new_tab = FakeTab("tab-ssh-10", "ssh-remote", "@10", [ssh_new_sess], ssh_new_sess)

        # Focused window is ssh_win (on ssh-remote, attached to $1).
        app = FakeApp([ssh_win, local_win])
        local_conn = FakeTmuxConnection(
            "local", attached_session="$0", panes_output=_sample_panes_output()
        )
        ssh_conn = FakeTmuxConnection(
            "ssh-remote",
            attached_session="$1",
            panes_output=_sample_panes_output(),
            server_pid="222",
            socket_path="/tmp/tmux-ssh",
        )

        def _on_ssh_cmd(cmd: str) -> Optional[str]:
            if cmd.startswith("new-window "):
                ssh_win.tabs.append(ssh_new_tab)
                ssh_win.current_tab = ssh_new_tab
                return "@10\n"
            return None

        def _on_ssh_vis(win_id: str, visible: bool) -> None:
            if win_id == "9" and not visible and ssh_old_tab in ssh_win.tabs:
                ssh_win.tabs.remove(ssh_old_tab)

        ssh_conn.on_command = _on_ssh_cmd
        ssh_conn.on_visibility = _on_ssh_vis

        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [local_conn, ssh_conn]))
        res = await bridge.create_window_in_current_session()

        self.assertTrue(res["ok"])
        self.assertEqual(res["window_id"], "@10")
        self.assertIn("new-window -t $1: -P -F '#{window_id}'", ssh_conn.commands)
        self.assertEqual(local_conn.commands, [])
        self.assertEqual(len(ssh_new_sess.activated_calls), 1)
        self.assertEqual(ssh_conn.visibility_calls, [("9", False)])
        self.assertEqual([t.tab_id for t in ssh_win.tabs], ["tab-ssh-10"])
        self.assertEqual([t.tab_id for t in local_win.tabs], ["tab-local-1"])

    async def test_jump_next_attention_skips_focused_window_and_ignores_stale_notify_at(
        self,
    ) -> None:
        panes_output = "\n".join(
            [
                # Focused window @1: live approval prompt `[?] agy` with a stale old notify_at=100.0
                # (bell_flag=0, notify_groups="").
                SEP.join(
                    (
                        "$0", "main", "1", "", "", "@1", "1", "agy", "1", "0", "0", "", "100.0",
                        "%1", "1", "1", "101", "agy", "/Users/dev/app", "[?] agy",
                    )
                ),
                # Unfocused window @2: newer unread bell at 500.0.
                SEP.join(
                    (
                        "$0", "main", "1", "", "", "@2", "2", "codex-new", "0", "1", "0",
                        '["agent-notify-2"]', "500.0",
                        "%2", "1", "1", "102", "codex", "/Users/dev/app", "codex | Ready",
                    )
                ),
                # Unfocused window @3: older unread bell at 300.0 (should win).
                SEP.join(
                    (
                        "$0", "main", "1", "", "", "@3", "3", "codex-old", "0", "1", "0",
                        '["agent-notify-3"]', "300.0",
                        "%3", "1", "1", "103", "codex", "/Users/dev/app", "codex | Ready",
                    )
                ),
            ]
        )
        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        s2 = FakeSession("iterm-2", {"tmuxWindowPane": 2, "bellCount": 0})
        s3 = FakeSession("iterm-3", {"tmuxWindowPane": 3, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], s1)
        t2 = FakeTab("tab-2", "local", "@2", [s2], s2)
        t3 = FakeTab("tab-3", "local", "@3", [s3], s3)
        win = FakeWindow([t1, t2, t3], current_tab=t1)
        app = FakeApp([win])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=panes_output)
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        res = await bridge.jump_next_attention()
        self.assertTrue(res["ok"])
        self.assertEqual(len(s3.activated_calls), 1)
        self.assertEqual(len(s1.activated_calls), 0)
        self.assertEqual(len(s2.activated_calls), 0)
        self.assertIn("select-window -t @3", conn.commands)

        # When only the currently focused window needs attention, fallback still activates it.
        conn.panes_output = panes_output.splitlines()[0]
        win.tabs[:] = [t1]
        win.current_tab = t1
        res2 = await bridge.jump_next_attention()
        self.assertTrue(res2["ok"])
        self.assertEqual(len(s1.activated_calls), 1)

    async def test_collect_snapshot_auto_acks_focused_window_only_when_iterm_app_is_active(
        self,
    ) -> None:
        panes_output = SEP.join(
            (
                "$0", "agy", "1", "", "", "@1", "1", "agy", "1", "0", "0",
                '["agent-notify-213"]', "1796906255.226",
                "%1", "1", "1", "101", "agy", "/Users/dev", "⠋ agy · Task",
            )
        )
        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], current_session=None)
        t1.current_session = None
        win = FakeWindow([t1], current_tab=None)
        win.current_tab = None
        app = FakeApp([win])
        # Exercise single-window / single-tab / single-session focus fallbacks.
        app.current_terminal_window = None
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=panes_output)
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        # 1. iTerm2 in background (`app_active = False`): keep ATTN and do NOT auto-ack.
        app.app_active = False
        snap_bg = await bridge.collect_snapshot()
        self.assertEqual(snap_bg.total_attention_windows, 1)
        self.assertFalse(snap_bg.sessions[0].windows[0].panes[0].iterm_focused)
        self.assertFalse(any(c.startswith("run-shell") for c in conn.commands))

        # 2. User returns to iTerm2 (`app_active = True`): resolves focus, clears ATTN, sends seen.
        app.app_active = True
        snap_fg = await bridge.collect_snapshot()
        self.assertEqual(snap_fg.total_attention_windows, 0)
        w1 = snap_fg.sessions[0].windows[0]
        self.assertTrue(w1.panes[0].iterm_focused)
        self.assertEqual(w1.status, NodeStatus.WORKING.value)
        self.assertFalse(w1.notify_unread)
        seen_cmds = [c for c in conn.commands if c.startswith("run-shell") and "seen @1" in c]
        self.assertEqual(len(seen_cmds), 1)

        # 3. Immediate second poll within cooldown does not duplicate `run-shell ... seen @1`.
        await bridge.collect_snapshot()
        seen_cmds_after = [c for c in conn.commands if c.startswith("run-shell") and "seen @1" in c]
        self.assertEqual(len(seen_cmds_after), 1)

    async def test_activate_target_supersedes_queued_intermediate_clicks(self) -> None:
        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        s2 = FakeSession("iterm-2", {"tmuxWindowPane": 2, "bellCount": 0})
        s3 = FakeSession("iterm-3", {"tmuxWindowPane": 3, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], s1)
        t2 = FakeTab("tab-2", "local", "@2", [s2], s2)
        t3 = FakeTab("tab-3", "local", "@3", [s3], s3)
        win = FakeWindow([t1, t2, t3], current_tab=t1)
        app = FakeApp([win])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        first_started = asyncio.Event()
        release_first = asyncio.Event()
        orig_send = conn.async_send_command

        async def _gated_send(command: str) -> str:
            if command == "select-window -t @1":
                first_started.set()
                await release_first.wait()
            return await orig_send(command)

        conn.async_send_command = _gated_send  # type: ignore[method-assign]

        task1 = asyncio.create_task(
            bridge.activate_target(
                connection_id="local", session_id="$0", window_id="@1", pane_id="%1"
            )
        )
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        task2 = asyncio.create_task(
            bridge.activate_target(
                connection_id="local", session_id="$0", window_id="@2", pane_id="%2"
            )
        )
        await asyncio.sleep(0)
        task3 = asyncio.create_task(
            bridge.activate_target(
                connection_id="local", session_id="$0", window_id="@3", pane_id="%3"
            )
        )
        await asyncio.sleep(0)

        release_first.set()
        res1, res2, res3 = await asyncio.gather(task1, task2, task3)

        self.assertTrue(res1["ok"])
        self.assertEqual(res1["mode"], "direct")
        self.assertEqual(res2, {"ok": True, "mode": "superseded"})
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["mode"], "direct")
        self.assertNotIn("select-window -t @2", conn.commands)
        self.assertIn("select-window -t @3", conn.commands)
        self.assertEqual(len(s2.activated_calls), 0)
        self.assertEqual(len(s3.activated_calls), 1)

    async def test_collect_snapshot_preserves_last_snapshot_on_tmux_timeout(self) -> None:
        s1 = FakeSession("iterm-1", {"tmuxWindowPane": 1, "bellCount": 0})
        t1 = FakeTab("tab-1", "local", "@1", [s1], s1)
        app = FakeApp([FakeWindow([t1], current_tab=t1)])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        first = await bridge.collect_snapshot()
        self.assertEqual(first.source, "tmux-cc")
        self.assertEqual(first.total_sessions, 2)

        orig_send = conn.async_send_command

        async def _slow_list_panes(command: str) -> str:
            if command.startswith("list-panes -a"):
                await asyncio.sleep(0.5)
            return await orig_send(command)

        conn.async_send_command = _slow_list_panes  # type: ignore[method-assign]

        with (
            patch("iterm2_tmux_tree.bridge.TMUX_QUERY_TIMEOUT_SECONDS", 0.05),
            self.assertLogs("iterm2_tmux_tree.bridge", level="WARNING") as logs,
        ):
            started = time.monotonic()
            second = await bridge.collect_snapshot()
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.4)
        self.assertRegex(
            logs.output[0],
            r"tmux -CC command timed out \(conn=local, command=list-panes, elapsed_ms=\d+, timeout_ms=50\)",
        )
        self.assertIs(second, first)
        self.assertEqual(second.source, "tmux-cc")
        self.assertEqual(second.total_sessions, 2)

        # A connection that stays hung past the grace window surfaces the error
        # instead of freezing the sidebar on the old tree.
        first.timestamp -= TMUX_STALE_SNAPSHOT_GRACE_SECONDS + 1
        with patch("iterm2_tmux_tree.bridge.TMUX_QUERY_TIMEOUT_SECONDS", 0.05):
            third = await bridge.collect_snapshot()

        self.assertIsNot(third, first)
        self.assertEqual(third.total_sessions, 0)
        self.assertEqual(third.message, "local: TimeoutError")

        # Recovery replaces the error snapshot with live data again.
        conn.async_send_command = orig_send  # type: ignore[method-assign]
        fourth = await bridge.collect_snapshot()
        self.assertEqual(fourth.total_sessions, 2)
        self.assertEqual(fourth.message, "")

    async def test_logs_slow_iterm_rpc_while_snapshot_is_still_waiting(self) -> None:
        app = FakeApp([])
        iterm = FakeIterm2Module(app, [])
        release_app = asyncio.Event()
        warning_logged = asyncio.Event()

        async def get_app(_connection: Any) -> FakeApp:
            await release_app.wait()
            return app

        iterm.async_get_app = get_app
        bridge = TmuxTreeBridge(object(), iterm2_module=iterm, local_query_fn=AsyncMock(return_value=[]))

        with (
            patch("iterm2_tmux_tree.bridge.SLOW_ITERM_RPC_SECONDS", 0.01),
            patch("iterm2_tmux_tree.bridge.logger.warning", side_effect=lambda *_: warning_logged.set()) as log,
        ):
            refresh = asyncio.create_task(bridge.collect_snapshot())
            try:
                await asyncio.wait_for(warning_logged.wait(), timeout=1.0)
                self.assertFalse(refresh.done())
                self.assertEqual(log.call_args.args[1], "get_app")
            finally:
                release_app.set()
                await asyncio.wait_for(refresh, timeout=1.0)

    async def test_local_poll_and_auto_ack_work_while_local_control_commands_stall(self) -> None:
        local_a = FakeTmuxConnection("local-a", attached_session="$0", panes_output="")
        local_b = FakeTmuxConnection("local-b", attached_session="$1", panes_output="")
        remote_line = _sample_panes_output().splitlines()[0].replace("main", "remote")
        remote = FakeTmuxConnection(
            "ssh", attached_session="$0", panes_output=remote_line, socket_path="/tmp/local"
        )
        local_a.owning_session = FakeSession("gateway-a", {"tty": "/dev/ttys001"})
        local_b.owning_session = FakeSession("gateway-b", {"tty": "/dev/ttys002"})
        remote.owning_session = FakeSession("gateway-ssh", {"tty": "/dev/ttys003"})
        stalled_send = AsyncMock(side_effect=asyncio.TimeoutError)
        local_a.async_send_command = stalled_send
        local_b.async_send_command = stalled_send

        local_calls = []

        async def run_local(args: List[str]) -> str:
            local_calls.append(args)
            if args[0] == "list-clients":
                return "\n".join(
                    SEP.join((tty, control_mode, tty, session_id, "", "999", "/tmp/local"))
                    for tty, control_mode, session_id in (
                        ("/dev/ttys001", "1", "$0"), ("/dev/ttys002", "1", "$1"),
                        ("/dev/ttys003", "0", "$0"),
                    )
                )
            return _sample_panes_output() if args[0] == "list-panes" else ""

        pane = FakeSession("pane-3", {"tmuxWindowPane": 3})
        tab = FakeTab("tab-3", "local-b", "@3", [pane])
        app = FakeApp([FakeWindow([tab])])
        bridge = TmuxTreeBridge(
            object(), iterm2_module=FakeIterm2Module(app, [local_a, local_b, remote]),
            local_run_fn=run_local,
        )

        snapshot = await bridge.collect_snapshot()

        self.assertEqual(snapshot.message, "")
        self.assertEqual(snapshot.connection_ids, ["local-a", "local-b", "ssh"])
        self.assertCountEqual(
            [(session.name, session.connection_id) for session in snapshot.sessions],
            [("main", "local-a"), ("other", "local-b"), ("remote", "ssh")],
        )
        self.assertEqual(
            [args[0] for args in local_calls], ["list-clients", "list-panes", "select-window", "run-shell"]
        )
        self.assertEqual(local_calls[2], ["select-window", "-t", "$1:@3"])
        self.assertEqual(local_calls[3][:2], ["run-shell", "-b"])
        self.assertIn("seen @3", local_calls[3][2])
        self.assertTrue(any(command.startswith("list-panes") for command in remote.commands))
        stalled_send.assert_not_awaited()

    async def test_rejects_command_injection_in_ids_and_names(self) -> None:
        app = FakeApp([FakeWindow([])])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        with self.assertRaises(ValueError):
            quote_tmux_arg("ok\nrun-shell 'pwn'")
        with self.assertRaises(ValueError):
            quote_tmux_arg("ok\rrun-shell 'pwn'")
        with self.assertRaises(ValueError):
            quote_tmux_arg("bad\x00null")

        bad_calls = [
            bridge.rename_target(
                connection_id="local",
                target_type="window",
                target_id="@1 ; run-shell 'touch /tmp/pwn'",
                new_name="safe",
            ),
            bridge.rename_target(
                connection_id="local",
                target_type="window",
                target_id="@1",
                new_name="x\nrun-shell 'touch /tmp/pwn' #",
            ),
            bridge.activate_target(
                connection_id="local",
                session_id="$0 ; run-shell 'touch /tmp/pwn'",
                window_id="@1",
            ),
            bridge.activate_target(
                connection_id="local",
                session_id="$0",
                window_id="@1 ; run-shell 'touch /tmp/pwn'",
            ),
            bridge.activate_target(
                connection_id="local",
                session_id="$0",
                window_id="@1",
                pane_id="%1 ; run-shell 'touch /tmp/pwn'",
            ),
            bridge.create_window(
                connection_id="local",
                session_id="$0 ; run-shell 'touch /tmp/pwn'",
            ),
            bridge.create_window(
                connection_id="local",
                session_id="$0",
                name="bad\nrun-shell 'pwn'",
            ),
            bridge.toggle_window_visibility(
                connection_id="local",
                window_id="@1 ; run-shell 'pwn'",
                visible=False,
            ),
        ]
        for coro in bad_calls:
            res = await coro
            self.assertFalse(res["ok"])
        self.assertEqual(conn.commands, [])
        self.assertEqual(conn.visibility_calls, [])

    async def test_escapes_hash_in_window_and_session_names(self) -> None:
        app = FakeApp([FakeWindow([])])
        conn = FakeTmuxConnection("local", attached_session="$0", panes_output=_sample_panes_output())
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [conn]))

        ren = await bridge.rename_target(
            connection_id="local",
            target_type="window",
            target_id="@2",
            new_name="build #S C##",
        )
        self.assertTrue(ren["ok"])
        self.assertIn('rename-window -t @2 "build ##S C####"', conn.commands)

        created = await bridge.create_window_in_current_session(name="fix #1")
        self.assertTrue(created["ok"])
        new_win_cmds = [c for c in conn.commands if c.startswith("new-window")]
        self.assertEqual(len(new_win_cmds), 1)
        self.assertIn('-n "fix ##1"', new_win_cmds[0])
        self.assertNotIn("####", new_win_cmds[0])

        # Verify local CLI path escapes `#` as well.
        cli_calls: List[List[str]] = []

        async def _fake_local_run(args: List[str]) -> str:
            cli_calls.append(args)
            return "@9\n"

        local_bridge = TmuxTreeBridge(
            object(),
            iterm2_module=FakeIterm2Module(app, []),
            local_run_fn=_fake_local_run,
        )
        ren_local = await local_bridge.rename_target(
            connection_id=None,
            target_type="session",
            target_id="$0",
            new_name="proj #1",
        )
        self.assertTrue(ren_local["ok"])
        self.assertEqual(cli_calls[-1], ["rename-session", "-t", "$0", "proj ##1"])

    async def test_rejects_null_connection_id_when_cc_connections_exist(self) -> None:
        app = FakeApp([FakeWindow([])])
        remote_conn = FakeTmuxConnection(
            "ssh-remote", attached_session="$0", panes_output=_sample_panes_output()
        )
        cli_calls: List[List[str]] = []

        async def _fake_local_run(args: List[str]) -> str:
            cli_calls.append(args)
            return ""

        bridge = TmuxTreeBridge(
            object(),
            iterm2_module=FakeIterm2Module(app, [remote_conn]),
            local_run_fn=_fake_local_run,
        )

        for res in (
            await bridge.activate_target(connection_id=None, session_id="$0", window_id="@1"),
            await bridge.toggle_window_visibility(connection_id=None, window_id="@1", visible=False),
            await bridge.create_window(connection_id=None, session_id="$0", name="w"),
            await bridge.rename_target(
                connection_id=None, target_type="window", target_id="@1", new_name="x"
            ),
            await bridge.reorder_sessions([{"connection_id": None, "session_id": "$0"}]),
        ):
            self.assertFalse(res["ok"])
        self.assertEqual(remote_conn.commands, [])
        self.assertEqual(cli_calls, [])

    async def test_create_window_local_fallback_ignores_stale_cc_snapshot(self) -> None:
        app = FakeApp([FakeWindow([])])
        remote_conn = FakeTmuxConnection(
            "ssh-remote", attached_session="$9", panes_output=_sample_panes_output()
        )
        iterm = FakeIterm2Module(app, [remote_conn])
        cli_calls: List[List[str]] = []

        async def _fake_local_query() -> List[str]:
            return []

        async def _fake_local_run(args: List[str]) -> str:
            cli_calls.append(args)
            return "@1\n"

        bridge = TmuxTreeBridge(
            object(),
            iterm2_module=iterm,
            local_query_fn=_fake_local_query,
            local_run_fn=_fake_local_run,
        )
        await bridge.collect_snapshot()
        self.assertEqual(bridge.last_snapshot.source, "tmux-cc")

        # Remote -CC drops, leaving no local tmux sessions. Must not reuse remote `$0` on local CLI.
        iterm.conns = []
        res = await bridge.create_window_in_current_session()
        self.assertFalse(res["ok"])
        self.assertEqual(cli_calls, [])

    async def test_polls_multiple_servers_concurrently_and_reports_partial_failure(self) -> None:
        app = FakeApp([FakeWindow([])])
        local_line = SEP.join(
            (
                "$0", "local-sess", "1", "", "", "@1", "1", "zsh", "1", "0", "0", "", "",
                "%1", "1", "1", "101", "zsh", "~", "zsh",
            )
        )
        remote_line = SEP.join(
            (
                "$0", "remote-sess", "1", "", "", "@2", "1", "vim", "1", "0", "0", "", "",
                "%2", "1", "1", "202", "vim", "~", "vim",
            )
        )
        c_local = FakeTmuxConnection(
            "local", attached_session="$0", panes_output=local_line, server_pid="101", socket_path="/tmp/local"
        )
        c_remote = FakeTmuxConnection(
            "ssh", attached_session="$0", panes_output=remote_line, server_pid="202", socket_path="/tmp/ssh"
        )

        orig_local = c_local.async_send_command
        orig_remote = c_remote.async_send_command

        async def _delayed_local(cmd: str) -> str:
            await asyncio.sleep(0.15)
            return await orig_local(cmd)

        async def _delayed_remote(cmd: str) -> str:
            await asyncio.sleep(0.15)
            return await orig_remote(cmd)

        c_local.async_send_command = _delayed_local  # type: ignore[method-assign]
        c_remote.async_send_command = _delayed_remote  # type: ignore[method-assign]

        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, [c_local, c_remote]))
        started = time.monotonic()
        snap1 = await bridge.collect_snapshot()
        elapsed = time.monotonic() - started
        # 2 concurrent steps (identity + list-panes) = ~0.30s; sequential would be >= 0.60s.
        self.assertLess(elapsed, 0.50)
        self.assertEqual({s.name for s in snap1.sessions}, {"local-sess", "remote-sess"})
        self.assertEqual(snap1.message, "")

        # Now ssh times out on list-panes while local stays healthy.
        c_local.async_send_command = orig_local  # type: ignore[method-assign]

        async def _timeout_remote(cmd: str) -> str:
            if cmd.startswith("list-panes -a"):
                await asyncio.sleep(0.5)
            return await orig_remote(cmd)

        c_remote.async_send_command = _timeout_remote  # type: ignore[method-assign]

        with patch("iterm2_tmux_tree.bridge.TMUX_QUERY_TIMEOUT_SECONDS", 0.05):
            snap2 = await bridge.collect_snapshot()
        # During grace, remote-sess is kept AND the error is reported in message.
        self.assertEqual({s.name for s in snap2.sessions}, {"local-sess", "remote-sess"})
        self.assertIn("ssh: TimeoutError", snap2.message)

        # Past the grace window, failed server's cached sessions are dropped while error remains.
        for cached in bridge._server_snapshot_cache.values():
            cached.timestamp -= TMUX_STALE_SNAPSHOT_GRACE_SECONDS + 1
        snap2.timestamp -= TMUX_STALE_SNAPSHOT_GRACE_SECONDS + 1
        with patch("iterm2_tmux_tree.bridge.TMUX_QUERY_TIMEOUT_SECONDS", 0.05):
            snap3 = await bridge.collect_snapshot()
        self.assertEqual({s.name for s in snap3.sessions}, {"local-sess"})
        self.assertIn("ssh: TimeoutError", snap3.message)

    async def test_scan_iterm_state_fetches_session_variables_concurrently(self) -> None:
        class _SlowSession(FakeSession):
            async def async_get_variable(self, name: str) -> Any:
                await asyncio.sleep(0.08)
                return await super().async_get_variable(name)

        sessions = [
            _SlowSession(f"iterm-{i}", {"tmuxWindowPane": i, "bellCount": 0})
            for i in range(1, 7)
        ]
        tab = FakeTab("tab-1", "local", "@1", sessions, sessions[0])
        app = FakeApp([FakeWindow([tab], current_tab=tab)])
        bridge = TmuxTreeBridge(object(), iterm2_module=FakeIterm2Module(app, []))

        started = time.monotonic()
        state = await bridge._scan_iterm_state(app)
        elapsed = time.monotonic() - started
        # 6 sessions x 2 vars sequentially would take >= 0.96s; concurrently takes ~0.08s.
        self.assertLess(elapsed, 0.35)
        self.assertEqual(len(state.pane_sessions), 6)

    async def test_run_local_tmux_kills_child_process_on_timeout(self) -> None:
        class _HangingProc:
            def __init__(self) -> None:
                self.returncode: Optional[int] = None
                self.killed = False
                self.waited = False

            async def communicate(self) -> tuple[bytes, bytes]:
                await asyncio.sleep(10.0)
                return (b"", b"")

            def kill(self) -> None:
                self.killed = True
                self.returncode = -9

            async def wait(self) -> int:
                self.waited = True
                return -9

        fake_proc = _HangingProc()

        async def _fake_exec(*_args: Any, **_kwargs: Any) -> _HangingProc:
            return fake_proc

        with (
            patch("iterm2_tmux_tree.local_tmux.find_tmux_binary", return_value="/usr/bin/tmux"),
            patch("asyncio.create_subprocess_exec", side_effect=_fake_exec),
            self.assertLogs("iterm2_tmux_tree.local_tmux", level="WARNING") as logs,
        ):
            res = await run_local_tmux(["list-panes", "-F", "private pane title"], timeout=0.05)

        self.assertIsNone(res)
        self.assertTrue(fake_proc.killed)
        self.assertTrue(fake_proc.waited)
        self.assertRegex(
            logs.output[0],
            r"Local tmux command timed out \(command=list-panes, elapsed_ms=\d+, timeout_ms=50\)",
        )


if __name__ == "__main__":
    unittest.main()
