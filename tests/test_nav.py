"""Unit tests for the pure-Python `choose-tree` (`Ctrl+b w` / `Ctrl+b s`) nav controller."""

from __future__ import annotations

import unittest

from iterm2_tmux_tree.models import NodeStatus, PaneNode, SessionNode, TreeSnapshot, WindowNode
from iterm2_tmux_tree.nav import TreeNavController


def _make_sample_snapshot() -> TreeSnapshot:
    return TreeSnapshot(
        source="tmux-cc",
        total_sessions=2,
        working_sessions=1,
        attention_sessions=1,
        total_attention_windows=1,
        sessions=[
            SessionNode(
                session_id="$0",
                name="dev",
                attached=True,
                iterm_attached=True,
                connection_id="local",
                status=NodeStatus.WORKING.value,
                working_count=1,
                attention_count=0,
                windows=[
                    # Single-pane window -> rendered as 1 compact line (no child pane row).
                    WindowNode(
                        window_id="@1",
                        window_index=1,
                        session_id="$0",
                        name="editor",
                        tmux_active=True,
                        iterm_visible=True,
                        status=NodeStatus.IDLE.value,
                        panes=[
                            PaneNode(
                                pane_id="%1",
                                pane_index=1,
                                window_id="@1",
                                session_id="$0",
                                command="nvim",
                                path="/Users/dev/app",
                                title="app",
                                display_title="app",
                                tmux_active=True,
                                iterm_focused=True,
                            )
                        ],
                    ),
                    # Multi-pane window -> expandable with child pane rows.
                    WindowNode(
                        window_id="@2",
                        window_index=2,
                        session_id="$0",
                        name="build",
                        tmux_active=False,
                        iterm_visible=True,
                        status=NodeStatus.WORKING.value,
                        working_count=1,
                        panes=[
                            PaneNode(
                                pane_id="%2",
                                pane_index=1,
                                window_id="@2",
                                session_id="$0",
                                command="ninja",
                                path="/Users/dev/app",
                                title="ninja",
                                display_title="ninja",
                                status=NodeStatus.WORKING.value,
                            ),
                            PaneNode(
                                pane_id="%3",
                                pane_index=2,
                                window_id="@2",
                                session_id="$0",
                                command="zsh",
                                path="/Users/dev/app",
                                title="shell",
                                display_title="app",
                            ),
                        ],
                    ),
                ],
            ),
            SessionNode(
                session_id="$1",
                name="claude",
                attached=False,
                iterm_attached=False,
                connection_id="local",
                status=NodeStatus.ATTENTION.value,
                attention_count=1,
                windows=[
                    WindowNode(
                        window_id="@3",
                        window_index=1,
                        session_id="$1",
                        name="ssh",
                        tmux_active=True,
                        status=NodeStatus.ATTENTION.value,
                        attention_count=1,
                        panes=[
                            PaneNode(
                                pane_id="%4",
                                pane_index=1,
                                window_id="@3",
                                session_id="$1",
                                command="ssh",
                                path="/Users/dev",
                                title="Spill-to-disk task",
                                display_title="Spill-to-disk task",
                                status=NodeStatus.ATTENTION.value,
                            )
                        ],
                    )
                ],
            ),
        ],
    )


class TestNavController(unittest.TestCase):
    def test_windows_mode_inlines_single_pane_and_expands_multipane(self) -> None:
        snap = _make_sample_snapshot()
        nav = TreeNavController()
        nav.open_nav(snap, "windows")

        items = nav.build_visible_items(snap)
        # Expected rows: s:$0, w:@1 (single-pane inline), w:@2, p:%2, p:%3, s:$1, w:@3 (inline)
        keys = [it.key for it in items]
        self.assertEqual(
            keys,
            [
                "s:local:$0",
                "w:local:$0:@1",
                "w:local:$0:@2",
                "p:local:$0:@2:%2",
                "p:local:$0:@2:%3",
                "s:local:$1",
                "w:local:$1:@3",
            ],
        )
        # Initial cursor lands on focused window @1.
        self.assertEqual(nav.cursor_key, "w:local:$0:@1")
        # Quick-jump shortcuts assigned 0..6.
        self.assertEqual(items[0].shortcut, "0")
        self.assertEqual(items[6].shortcut, "6")

    def test_sessions_mode_collapses_all_and_quick_jumps_by_digit(self) -> None:
        snap = _make_sample_snapshot()
        nav = TreeNavController()
        nav.open_nav(snap, "sessions")

        items = nav.build_visible_items(snap)
        self.assertEqual([it.key for it in items], ["s:local:$0", "s:local:$1"])
        self.assertEqual(nav.cursor_key, "s:local:$0")

        # Pressing `1` immediately activates session $1 and exits nav mode.
        outcome = nav.handle_nav_key(snap, "1")
        self.assertEqual(outcome.kind, "activate")
        self.assertEqual(outcome.target["session_id"], "$1")
        self.assertFalse(nav.active)

    def test_vim_navigation_collapse_expand_and_filter(self) -> None:
        snap = _make_sample_snapshot()
        nav = TreeNavController()
        nav.open_nav(snap, "windows")

        # Move down from @1 -> @2 -> %2.
        self.assertEqual(nav.handle_nav_key(snap, "j").kind, "render")
        self.assertEqual(nav.cursor_key, "w:local:$0:@2")
        # Collapse multi-pane window @2 with `h`.
        self.assertEqual(nav.handle_nav_key(snap, "h").kind, "render")
        self.assertIn("w:local:$0:@2", nav.collapsed_keys)
        # Expand back with Space.
        self.assertEqual(nav.handle_nav_key(snap, " ").kind, "render")
        self.assertNotIn("w:local:$0:@2", nav.collapsed_keys)

        # Enter `/` live filter and type "spill" -> narrows to claude/@3.
        self.assertEqual(nav.handle_nav_key(snap, "/").kind, "render")
        for ch in "spill":
            nav.handle_nav_key(snap, ch)
        filtered = nav.build_visible_items(snap)
        self.assertEqual([it.key for it in filtered], ["s:local:$1", "w:local:$1:@3"])

        # Escape clears filter; another Escape cancels nav cleanly.
        self.assertEqual(nav.handle_nav_key(snap, "Escape").kind, "render")
        self.assertEqual(nav.filter_query, "")
        self.assertEqual(nav.handle_nav_key(snap, "Escape").kind, "cancel")
        self.assertFalse(nav.active)

    def test_attention_mode_filters_to_attention_sessions_only(self) -> None:
        snap = _make_sample_snapshot()
        nav = TreeNavController()
        nav.open_nav(snap, "attention")

        items = nav.build_visible_items(snap)
        self.assertEqual([it.key for it in items], ["s:local:$1", "w:local:$1:@3"])
        self.assertEqual(nav.cursor_key, "w:local:$1:@3")
        outcome = nav.handle_nav_key(snap, "Enter")
        self.assertEqual(outcome.kind, "activate")
        self.assertEqual(outcome.target["window_id"], "@3")
        self.assertEqual(outcome.target["pane_id"], "%4")

    def test_comma_and_dollar_trigger_rename_for_highlighted_row(self) -> None:
        snap = _make_sample_snapshot()
        nav = TreeNavController()

        # In sessions mode, `,` and `r` rename the highlighted session.
        nav.open_nav(snap, "sessions")
        self.assertEqual(nav.cursor_key, "s:local:$0")
        outcome = nav.handle_nav_key(snap, ",")
        self.assertEqual(outcome.kind, "rename")
        self.assertEqual(
            outcome.target,
            {"connection_id": "local", "target_type": "session", "target_id": "$0"},
        )
        self.assertFalse(nav.active)

        nav.open_nav(snap, "sessions")
        outcome = nav.handle_nav_key(snap, "r")
        self.assertEqual(outcome.kind, "rename")
        self.assertEqual(
            outcome.target,
            {"connection_id": "local", "target_type": "session", "target_id": "$0"},
        )
        self.assertFalse(nav.active)

        # In windows mode, `,` renames the highlighted window, while `$` renames its session.
        nav.open_nav(snap, "windows")
        self.assertEqual(nav.cursor_key, "w:local:$0:@1")
        outcome = nav.handle_nav_key(snap, ",")
        self.assertEqual(outcome.kind, "rename")
        self.assertEqual(
            outcome.target,
            {"connection_id": "local", "target_type": "window", "target_id": "@1"},
        )
        self.assertFalse(nav.active)

        nav.open_nav(snap, "windows")
        outcome = nav.handle_nav_key(snap, "$")
        self.assertEqual(outcome.kind, "rename")
        self.assertEqual(
            outcome.target,
            {"connection_id": "local", "target_type": "session", "target_id": "$0"},
        )
        self.assertFalse(nav.active)

        # Inside `/` live filter mode, `,` appends to the filter query instead of renaming.
        nav.open_nav(snap, "windows")
        self.assertEqual(nav.handle_nav_key(snap, "/").kind, "render")
        outcome = nav.handle_nav_key(snap, ",")
        self.assertEqual(outcome.kind, "render")
        self.assertEqual(nav.filter_query, ",")
        self.assertTrue(nav.active)

    def test_a_and_shift_a_inside_choose_tree(self) -> None:
        snap = _make_sample_snapshot()
        nav = TreeNavController()

        # Pressing `a` inside choose-tree closes nav and requests `next_attention`.
        nav.open_nav(snap, "windows")
        outcome = nav.handle_nav_key(snap, "a")
        self.assertEqual(outcome.kind, "next_attention")
        self.assertFalse(nav.active)

        # Pressing `A` with pending attention switches to attention view mode.
        nav.open_nav(snap, "windows")
        outcome = nav.handle_nav_key(snap, "A")
        self.assertEqual(outcome.kind, "render")
        self.assertEqual(nav.mode, "attention")
        self.assertTrue(nav.active)

        # Pressing `A` when no windows need attention closes nav and flashes a notice.
        quiet_snap = TreeSnapshot(
            source="tmux-cc",
            total_sessions=1,
            sessions=[snap.sessions[0]],
        )
        quiet_snap.sessions[0].attention_count = 0
        nav.open_nav(quiet_snap, "windows")
        outcome = nav.handle_nav_key(quiet_snap, "A")
        self.assertEqual(outcome.kind, "cancel")
        self.assertFalse(nav.active)
        self.assertEqual(nav.get_flash_message(), "No windows need attention")
        self.assertEqual(nav.to_dict(quiet_snap)["flash_message"], "No windows need attention")

    def test_h_and_space_fold_in_attention_and_filter_views_without_polluting_windows_mode(
        self,
    ) -> None:
        snap = _make_sample_snapshot()
        nav = TreeNavController()

        # 1. Attention mode starts expanded, but `h` reaches parent and collapses cleanly.
        nav.open_nav(snap, "attention")
        self.assertEqual(nav.cursor_key, "w:local:$1:@3")
        # Single-pane window @3 is not expandable -> `h` jumps to parent session $1.
        self.assertEqual(nav.handle_nav_key(snap, "h").kind, "render")
        self.assertEqual(nav.cursor_key, "s:local:$1")
        # Second `h` collapses session $1 visibly.
        self.assertEqual(nav.handle_nav_key(snap, "h").kind, "render")
        self.assertEqual([it.key for it in nav.build_visible_items(snap)], ["s:local:$1"])
        self.assertEqual(nav.to_dict(snap)["collapsed_keys"], ["s:local:$1"])
        # Space expands it back.
        self.assertEqual(nav.handle_nav_key(snap, " ").kind, "render")
        self.assertEqual(
            [it.key for it in nav.build_visible_items(snap)], ["s:local:$1", "w:local:$1:@3"]
        )
        # Re-collapse with Space, then switch to `w` (windows mode): `collapsed_keys` is unpolluted!
        self.assertEqual(nav.handle_nav_key(snap, " ").kind, "render")
        self.assertEqual(nav.handle_nav_key(snap, "w").kind, "render")
        self.assertEqual(nav.collapsed_keys, set())
        self.assertIn("w:local:$1:@3", [it.key for it in nav.build_visible_items(snap)])

        # 2. `/` filter view: lock filter with Enter, then fold with `h`/`Space` and reach parent.
        nav.open_nav(snap, "windows")
        nav.handle_nav_key(snap, "/")
        for ch in "dev":
            nav.handle_nav_key(snap, ch)
        # Lock filter (more than 1 matching row: s:$0, w:@1, w:@2, p:%2, p:%3).
        self.assertEqual(nav.handle_nav_key(snap, "Enter").kind, "render")
        self.assertFalse(nav.filter_active)
        nav.cursor_key = "w:local:$0:@2"
        # First `h` collapses multi-pane window @2 visibly.
        self.assertEqual(nav.handle_nav_key(snap, "h").kind, "render")
        visible_keys = [it.key for it in nav.build_visible_items(snap)]
        self.assertNotIn("p:local:$0:@2:%2", visible_keys)
        self.assertIn("w:local:$0:@2", nav.to_dict(snap)["collapsed_keys"])
        # Second `h` jumps from collapsed window @2 to parent session $0.
        self.assertEqual(nav.handle_nav_key(snap, "h").kind, "render")
        self.assertEqual(nav.cursor_key, "s:local:$0")
        # Clearing filter via `/` + `Escape` leaves `windows` mode `collapsed_keys` clean.
        nav.handle_nav_key(snap, "/")
        nav.handle_nav_key(snap, "Escape")
        self.assertEqual(nav.collapsed_keys, set())
        self.assertIn("p:local:$0:@2:%2", [it.key for it in nav.build_visible_items(snap)])


if __name__ == "__main__":
    unittest.main()
