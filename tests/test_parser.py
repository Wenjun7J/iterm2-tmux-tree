"""Unit tests for tmux output parsing, ID normalization, and status rollups."""

from __future__ import annotations

import os
import unittest

from iterm2_tmux_tree.models import NodeStatus
from iterm2_tmux_tree.parser import (
    SEP,
    build_tree_snapshot,
    classify_pane_status,
    clean_display_title,
    normalize_pane_id,
    normalize_session_id,
    normalize_window_id,
)


def _make_pane_line(
    *,
    session_id: str = "$0",
    session_name: str = "dev",
    session_attached: str = "1",
    session_alerts: str = "",
    session_order: str = "",
    window_id: str = "@1",
    window_index: str = "1",
    window_name: str = "editor",
    window_active: str = "1",
    window_bell: str = "0",
    window_activity: str = "0",
    notify_groups: str = "",
    notify_at: str = "",
    pane_id: str = "%1",
    pane_index: str = "1",
    pane_active: str = "1",
    pane_pid: str = "1001",
    command: str = "zsh",
    path: str = "/Users/dev/project",
    title: str = "project",
) -> str:
    return SEP.join(
        (
            session_id,
            session_name,
            session_attached,
            session_alerts,
            session_order,
            window_id,
            window_index,
            window_name,
            window_active,
            window_bell,
            window_activity,
            notify_groups,
            notify_at,
            pane_id,
            pane_index,
            pane_active,
            pane_pid,
            command,
            path,
            title,
        )
    )


class TestParser(unittest.TestCase):
    def test_id_normalizers(self) -> None:
        self.assertEqual(normalize_window_id("1"), "@1")
        self.assertEqual(normalize_window_id("@12"), "@12")
        self.assertIsNone(normalize_window_id("-1"))
        self.assertIsNone(normalize_window_id(None))

        self.assertEqual(normalize_pane_id(3), "%3")
        self.assertEqual(normalize_pane_id("%42"), "%42")
        self.assertIsNone(normalize_pane_id(-1))

        self.assertEqual(normalize_session_id("0"), "$0")
        self.assertEqual(normalize_session_id("$5"), "$5")
        self.assertIsNone(normalize_session_id(""))

    def test_classify_pane_working_and_idle(self) -> None:
        # Non-blank braille spinner in agent title -> WORKING.
        status, reason, working, attn = classify_pane_status(
            command="node",
            pane_title="⠋ Running tests",
            window_attention=False,
            pane_unread=False,
        )
        self.assertEqual(status, NodeStatus.WORKING.value)
        self.assertTrue(working)
        self.assertFalse(attn)
        self.assertIn("spinner", reason)

        # Blank braille U+2800 in idle Claude Code title -> IDLE.
        status, _reason, working, attn = classify_pane_status(
            command="claude",
            pane_title="\u2800 Claude Code",
            window_attention=False,
            pane_unread=False,
        )
        self.assertEqual(status, NodeStatus.IDLE.value)
        self.assertFalse(working)
        self.assertFalse(attn)

        # Idle shell / ssh / vim -> IDLE.
        for idle_cmd in ("zsh", "ssh", "nvim"):
            status, _reason, working, attn = classify_pane_status(
                command=idle_cmd,
                pane_title="server",
                window_attention=False,
                pane_unread=False,
            )
            self.assertEqual(status, NodeStatus.IDLE.value)
            self.assertFalse(working)
            self.assertFalse(attn)

        # Foreground compiler/build command -> WORKING.
        status, reason, working, attn = classify_pane_status(
            command="ninja",
            pane_title="building",
            window_attention=False,
            pane_unread=False,
        )
        self.assertEqual(status, NodeStatus.WORKING.value)
        self.assertTrue(working)
        self.assertIn("ninja", reason)

    def test_session_rollup_for_working_and_attention(self) -> None:
        lines = [
            # Session $0 ("dev"): Window @1 has a working pane + an idle pane.
            _make_pane_line(
                session_id="$0",
                session_name="dev",
                window_id="@1",
                window_index="1",
                window_name="build",
                pane_id="%1",
                pane_index="1",
                command="ninja",
                title="ninja -j80",
            ),
            _make_pane_line(
                session_id="$0",
                session_name="dev",
                window_id="@1",
                window_index="1",
                window_name="build",
                pane_id="%2",
                pane_index="2",
                command="zsh",
                title="shell",
            ),
            # Session $0 ("dev"): Window @2 has a bell flag + unread agent_notify_groups.
            _make_pane_line(
                session_id="$0",
                session_name="dev",
                window_id="@2",
                window_index="2",
                window_name="agent",
                window_bell="1",
                notify_groups='["agent-notify-1234-@2-thread1"]',
                notify_at="1700000100.5",
                pane_id="%3",
                pane_index="1",
                command="codex",
                title="Codex ready",
            ),
            # Session $1 ("ops"): Detached, idle.
            _make_pane_line(
                session_id="$1",
                session_name="ops",
                session_attached="0",
                window_id="@3",
                window_index="1",
                window_name="logs",
                pane_id="%4",
                pane_index="1",
                command="zsh",
                title="logs",
            ),
        ]

        snap = build_tree_snapshot(
            lines,
            source="tmux-cc",
            connection_id="user@localhost",
            attached_session_map={"$0": "user@localhost"},
            visible_tabs={("user@localhost", "@1"): "tab-1"},
            pane_to_iterm={("user@localhost", "%1"): ("iterm-sess-1", True)},
            now=1700000200.0,
        )

        self.assertEqual(snap.total_sessions, 2)
        self.assertEqual(snap.working_sessions, 1)
        self.assertEqual(snap.attention_sessions, 1)
        self.assertEqual(snap.total_attention_windows, 1)

        dev_sess = snap.sessions[0]
        self.assertEqual(dev_sess.name, "dev")
        self.assertTrue(dev_sess.iterm_attached)
        self.assertEqual(dev_sess.working_count, 1)
        self.assertEqual(dev_sess.attention_count, 1)
        self.assertEqual(dev_sess.status, NodeStatus.ATTENTION.value)

        win1, win2 = dev_sess.windows
        self.assertTrue(win1.iterm_visible)
        self.assertEqual(win1.status, NodeStatus.WORKING.value)
        self.assertTrue(win1.panes[0].iterm_focused)
        self.assertFalse(win2.iterm_visible)
        self.assertEqual(win2.status, NodeStatus.ATTENTION.value)
        self.assertEqual(win2.panes[0].status, NodeStatus.ATTENTION.value)

        ops_sess = snap.sessions[1]
        self.assertEqual(ops_sess.name, "ops")
        self.assertFalse(ops_sess.iterm_attached)
        self.assertEqual(ops_sess.status, NodeStatus.IDLE.value)

    def test_sessions_without_stored_order_keep_creation_order(self) -> None:
        lines = [
            _make_pane_line(
                session_id="$10", session_name="alpha", session_attached="1",
                window_id="@10", pane_id="%10", command="pytest",
            ),
            _make_pane_line(
                session_id="$2", session_name="zeta", session_attached="0",
                window_id="@2", pane_id="%2", window_bell="1",
            ),
        ]
        snap = build_tree_snapshot(
            lines, source="tmux-cc", connection_id="local",
            attached_session_map={"$10": "local"}, now=1.0,
        )
        # Attachment, work, attention and name no longer move a session.
        self.assertEqual(
            [s.session_id for s in snap.sessions], ["$2", "$10"]
        )

    def test_stored_session_order_comes_first(self) -> None:
        lines = [
            _make_pane_line(
                session_id=f"${index}", window_id=f"@{index}",
                pane_id=f"%{index}", session_order=order,
            )
            for index, order in enumerate(("2", "0", "", "x"))
        ]
        snap = build_tree_snapshot(lines, source="local-cli", now=1.0)
        self.assertEqual(
            [(s.session_id, s.sort_order) for s in snap.sessions],
            [("$1", 0), ("$0", 2), ("$2", None), ("$3", None)],
        )

    def test_pane_title_with_delimiter_does_not_break_parsing(self) -> None:
        line = _make_pane_line(
            title=f"prefix {SEP} suffix",
            command="python3",
        )
        snap = build_tree_snapshot([line], source="local-cli", now=1.0)
        self.assertEqual(len(snap.sessions), 1)
        pane = snap.sessions[0].windows[0].panes[0]
        self.assertEqual(pane.title, f"prefix {SEP} suffix")
        self.assertEqual(pane.status, NodeStatus.WORKING.value)

    def test_home_directory_fallback_shortens_to_tilde(self) -> None:
        home = os.path.expanduser("~")
        self.assertEqual(clean_display_title("agy", home, "agy"), "~")
        self.assertEqual(
            clean_display_title("Spill-to-disk task", home, "ssh"),
            "Spill-to-disk task",
        )

    def test_focused_window_clears_bell_and_notify_groups_attention_while_keeping_approval_prompt(
        self,
    ) -> None:
        # Focused working pane with residual bell_flag and @agent_notify_groups -> WORKING, 0 ATTN.
        working_line = _make_pane_line(
            window_id="@1",
            window_bell="1",
            notify_groups='["agent-notify-1"]',
            pane_id="%1",
            command="agy",
            title="⠋ agy",
        )
        snap = build_tree_snapshot(
            [working_line],
            source="tmux-cc",
            connection_id="local",
            attached_session_map={"$0": "local"},
            visible_tabs={("local", "@1"): "tab-1"},
            pane_to_iterm={("local", "%1"): ("iterm-1", True)},
            now=1.0,
        )
        win = snap.sessions[0].windows[0]
        self.assertEqual(win.status, NodeStatus.WORKING.value)
        self.assertEqual(win.attention_count, 0)
        self.assertEqual(win.panes[0].status, NodeStatus.WORKING.value)
        self.assertTrue(win.bell_flag)
        self.assertTrue(win.notify_unread)

        # Focused pane with an active approval prompt (`[?] agy`) still shows ATTN.
        approval_line = _make_pane_line(
            window_id="@1",
            window_bell="0",
            notify_groups="",
            pane_id="%1",
            command="agy",
            title="[?] agy",
        )
        snap2 = build_tree_snapshot(
            [approval_line],
            source="tmux-cc",
            connection_id="local",
            attached_session_map={"$0": "local"},
            visible_tabs={("local", "@1"): "tab-1"},
            pane_to_iterm={("local", "%1"): ("iterm-1", True)},
            now=1.0,
        )
        win2 = snap2.sessions[0].windows[0]
        self.assertEqual(win2.status, NodeStatus.ATTENTION.value)
        self.assertEqual(win2.attention_count, 1)

    def test_multi_pane_window_merges_notify_unread_without_temporary_pane_attributes(self) -> None:
        lines = [
            _make_pane_line(window_id="@1", pane_id="%1", pane_index="1", notify_groups=""),
            _make_pane_line(
                window_id="@1",
                pane_id="%2",
                pane_index="2",
                notify_groups='["agent-notify-1"]',
            ),
        ]
        snap = build_tree_snapshot(lines, source="local-cli", now=1.0)
        win = snap.sessions[0].windows[0]
        self.assertTrue(win.notify_unread)
        self.assertEqual(win.status, NodeStatus.ATTENTION.value)
        self.assertEqual(win.attention_count, 1)
        for pane in win.panes:
            self.assertEqual([attr for attr in vars(pane) if attr.startswith("_")], [])


if __name__ == "__main__":
    unittest.main()
