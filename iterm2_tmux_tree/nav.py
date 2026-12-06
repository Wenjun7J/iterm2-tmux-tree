"""Pure-Python `tmux choose-tree` (`Ctrl+b w` / `Ctrl+b s`) navigation state machine."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Dict, List, Optional, Set

from .models import PaneNode, SessionNode, TreeSnapshot, WindowNode

QUICK_JUMP_KEYS = ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9")


def session_row_key(session: SessionNode) -> str:
    return f"s:{session.connection_id or ''}:{session.session_id}"


def window_row_key(session: SessionNode, window: WindowNode) -> str:
    return f"w:{session.connection_id or ''}:{session.session_id}:{window.window_id}"


def pane_row_key(session: SessionNode, window: WindowNode, pane: PaneNode) -> str:
    return (
        f"p:{session.connection_id or ''}:{session.session_id}:"
        f"{window.window_id}:{pane.pane_id}"
    )


@dataclass
class NavItem:
    """Single visible, selectable row in the compact tree."""

    key: str
    kind: str  # "session" | "window" | "pane"
    parent_key: Optional[str]
    expandable: bool
    expanded: bool
    connection_id: Optional[str]
    session_id: str
    window_id: Optional[str]
    pane_id: Optional[str]
    shortcut: Optional[str] = None

    def to_target(self) -> Dict[str, Optional[str]]:
        return {
            "connection_id": self.connection_id,
            "session_id": self.session_id,
            "window_id": self.window_id,
            "pane_id": self.pane_id,
        }


@dataclass
class NavOutcome:
    """Result returned after handling a keyboard navigation keystroke."""

    kind: str  # "noop" | "render" | "activate" | "cancel" | "rename" | "next_attention"
    target: Optional[Dict[str, Optional[str]]] = None


def _matches_query(text: str, query: str) -> bool:
    if not query:
        return True
    return query in (text or "").lower()


class TreeNavController:
    """Drives compact `choose-tree` cursor movement, collapse/expand, filter, and `0-9` jump."""

    def __init__(self, *, prefix_enabled: bool = True) -> None:
        self.prefix_enabled: bool = prefix_enabled
        self.prefix_pending: bool = False
        self.active: bool = False
        self.mode: str = "windows"  # "windows" | "sessions" | "attention"
        self.cursor_key: Optional[str] = None
        self.collapsed_keys: Set[str] = set()
        self._forced_collapsed_keys: Set[str] = set()
        self.filter_active: bool = False
        self.filter_query: str = ""
        self.last_activity_at: float = 0.0
        self._flash_message: str = ""
        self._flash_until: float = 0.0

    def _touch(self) -> None:
        self.last_activity_at = time.monotonic()

    def _is_force_expand(self) -> bool:
        return bool(self.filter_query.strip()) or self.mode == "attention"

    def _active_collapsed_set(self) -> Set[str]:
        return self._forced_collapsed_keys if self._is_force_expand() else self.collapsed_keys

    def set_flash(self, message: str, duration: float = 2.5) -> None:
        self._flash_message = message
        self._flash_until = time.monotonic() + duration

    def clear_flash(self) -> None:
        self._flash_message = ""
        self._flash_until = 0.0

    def get_flash_message(self) -> str:
        if self._flash_message and time.monotonic() < self._flash_until:
            return self._flash_message
        self._flash_message = ""
        self._flash_until = 0.0
        return ""

    def enter_prefix(self) -> None:
        self.clear_flash()
        self.prefix_pending = True
        self._touch()

    def cancel_prefix(self) -> None:
        self.prefix_pending = False

    def close_nav(self) -> None:
        self.active = False
        self.prefix_pending = False
        self.filter_active = False
        self.filter_query = ""
        self.cursor_key = None
        self._forced_collapsed_keys.clear()

    def set_view_mode(self, snapshot: TreeSnapshot, mode: str) -> None:
        """Apply `sessions` (collapse all) or `windows` (expand all) collapse state."""
        self._forced_collapsed_keys.clear()
        self._touch()
        if mode == "sessions":
            self.mode = "sessions"
            self.collapsed_keys = {session_row_key(s) for s in snapshot.sessions}
        elif mode == "attention":
            self.mode = "attention"
            self.collapsed_keys = {
                k for k in self.collapsed_keys if not k.startswith("s:")
            }
        else:
            self.mode = "windows"
            self.collapsed_keys = {
                k for k in self.collapsed_keys if not k.startswith("s:")
            }

    def open_nav(self, snapshot: TreeSnapshot, mode: str = "windows") -> None:
        """Enter modal keyboard `choose-tree` navigation (`w`, `s`, or `A`)."""
        self.clear_flash()
        self.prefix_pending = False
        self.active = True
        self.filter_active = False
        self.filter_query = ""
        self._forced_collapsed_keys.clear()
        self.set_view_mode(snapshot, mode)

        items = self.build_visible_items(snapshot)
        if not items:
            self.cursor_key = None
            return

        preferred_key = self._find_initial_cursor(snapshot, items, mode)
        self.cursor_key = preferred_key or items[0].key

    def _find_initial_cursor(
        self,
        snapshot: TreeSnapshot,
        items: List[NavItem],
        mode: str,
    ) -> Optional[str]:
        visible_keys = {item.key for item in items}

        if mode == "attention":
            for item in items:
                if item.kind in {"window", "pane"}:
                    return item.key
            return items[0].key if items else None

        if mode == "sessions":
            for sess in snapshot.sessions:
                if sess.iterm_attached or sess.attached:
                    key = session_row_key(sess)
                    if key in visible_keys:
                        return key
            return items[0].key if items else None

        # In "windows" mode, highlight the currently focused pane/window if visible.
        for sess in snapshot.sessions:
            for win in sess.windows:
                for pane in win.panes:
                    if pane.iterm_focused:
                        p_key = pane_row_key(sess, win, pane)
                        if p_key in visible_keys:
                            return p_key
                        w_key = window_row_key(sess, win)
                        if w_key in visible_keys:
                            return w_key
        for sess in snapshot.sessions:
            if not (sess.iterm_attached or sess.attached):
                continue
            for win in sess.windows:
                if win.tmux_active:
                    w_key = window_row_key(sess, win)
                    if w_key in visible_keys:
                        return w_key
        return items[0].key if items else None

    def build_visible_items(self, snapshot: TreeSnapshot) -> List[NavItem]:
        """Flatten the compact tree into the exact ordered list of visible rows."""
        query = self.filter_query.strip().lower()
        collapsed_set = self._active_collapsed_set()
        items: List[NavItem] = []

        for sess in snapshot.sessions:
            if self.mode == "attention" and sess.attention_count <= 0:
                continue

            sess_match = _matches_query(sess.name, query) or _matches_query(sess.session_id, query)
            matching_windows: List[WindowNode] = []
            for win in sess.windows:
                if self.mode == "attention" and win.attention_count <= 0:
                    continue
                win_match = (
                    sess_match
                    or _matches_query(win.name, query)
                    or _matches_query(str(win.window_index), query)
                )
                pane_match = any(
                    _matches_query(p.command, query)
                    or _matches_query(p.display_title, query)
                    or _matches_query(p.title, query)
                    or _matches_query(p.path, query)
                    or _matches_query(p.pane_id, query)
                    for p in win.panes
                )
                if win_match or pane_match:
                    matching_windows.append(win)

            if not matching_windows and not (sess_match and self.mode != "attention"):
                continue

            s_key = session_row_key(sess)
            s_collapsed = s_key in collapsed_set
            active_win = next((w for w in sess.windows if w.tmux_active), None) or (
                sess.windows[0] if sess.windows else None
            )
            items.append(
                NavItem(
                    key=s_key,
                    kind="session",
                    parent_key=None,
                    expandable=len(matching_windows) > 0,
                    expanded=not s_collapsed,
                    connection_id=sess.connection_id,
                    session_id=sess.session_id,
                    window_id=active_win.window_id if active_win else None,
                    pane_id=None,
                )
            )

            if s_collapsed:
                continue

            for win in matching_windows:
                w_key = window_row_key(sess, win)
                multi_pane = len(win.panes) > 1
                w_collapsed = w_key in collapsed_set
                sole_pane_id = win.panes[0].pane_id if len(win.panes) == 1 else None
                items.append(
                    NavItem(
                        key=w_key,
                        kind="window",
                        parent_key=s_key,
                        expandable=multi_pane,
                        expanded=multi_pane and (not w_collapsed),
                        connection_id=sess.connection_id,
                        session_id=sess.session_id,
                        window_id=win.window_id,
                        pane_id=sole_pane_id,
                    )
                )

                # Compact rule: only show child pane rows for multi-pane windows.
                if multi_pane and not w_collapsed:
                    for pane in win.panes:
                        items.append(
                            NavItem(
                                key=pane_row_key(sess, win, pane),
                                kind="pane",
                                parent_key=w_key,
                                expandable=False,
                                expanded=False,
                                connection_id=sess.connection_id,
                                session_id=sess.session_id,
                                window_id=win.window_id,
                                pane_id=pane.pane_id,
                            )
                        )

        for idx, item in enumerate(items[: len(QUICK_JUMP_KEYS)]):
            item.shortcut = QUICK_JUMP_KEYS[idx]
        return items

    def _ensure_cursor(self, items: List[NavItem]) -> int:
        if not items:
            self.cursor_key = None
            return -1
        for idx, item in enumerate(items):
            if item.key == self.cursor_key:
                return idx
        self.cursor_key = items[0].key
        return 0

    def handle_nav_key(
        self,
        snapshot: TreeSnapshot,
        key: str,
        *,
        ctrl: bool = False,
    ) -> NavOutcome:
        """Process a keystroke while modal `choose-tree` navigation is active."""
        if not self.active:
            return NavOutcome("noop")

        self._touch()
        items = self.build_visible_items(snapshot)
        cur_idx = self._ensure_cursor(items)

        # Live filter sub-mode (`/`)
        if self.filter_active:
            if key == "Escape":
                self.filter_active = False
                self.filter_query = ""
                self._forced_collapsed_keys.clear()
                new_items = self.build_visible_items(snapshot)
                self._ensure_cursor(new_items)
                return NavOutcome("render")
            if key == "Enter":
                self.filter_active = False
                if len(items) == 1:
                    target = items[0].to_target()
                    self.close_nav()
                    return NavOutcome("activate", target)
                return NavOutcome("render")
            if key == "Backspace":
                self.filter_query = self.filter_query[:-1]
                self._forced_collapsed_keys.clear()
                new_items = self.build_visible_items(snapshot)
                self._ensure_cursor(new_items)
                return NavOutcome("render")
            if not ctrl and len(key) == 1 and key.isprintable():
                self.filter_query += key
                self._forced_collapsed_keys.clear()
                new_items = self.build_visible_items(snapshot)
                self._ensure_cursor(new_items)
                return NavOutcome("render")
            return NavOutcome("noop")

        # Exit / Cancel
        if key in {"Escape", "q"} or (ctrl and key.lower() in {"c", "g"}):
            self.close_nav()
            return NavOutcome("cancel")

        # Enter filter sub-mode
        if not ctrl and key == "/":
            self.filter_active = True
            return NavOutcome("render")

        # Quick switch between `choose-tree -Zs` (sessions) and `-Zw` (windows)
        if not ctrl and key == "s":
            self.set_view_mode(snapshot, "sessions")
            new_items = self.build_visible_items(snapshot)
            self._ensure_cursor(new_items)
            return NavOutcome("render")
        if not ctrl and key == "w":
            self.set_view_mode(snapshot, "windows")
            new_items = self.build_visible_items(snapshot)
            self._ensure_cursor(new_items)
            return NavOutcome("render")
        if not ctrl and key == "a":
            self.close_nav()
            return NavOutcome("next_attention")
        if not ctrl and key == "A":
            if any(s.attention_count > 0 for s in snapshot.sessions):
                self.set_view_mode(snapshot, "attention")
                new_items = self.build_visible_items(snapshot)
                self._ensure_cursor(new_items)
                return NavOutcome("render")
            self.close_nav()
            self.set_flash("No windows need attention")
            return NavOutcome("cancel")

        if not items or cur_idx < 0:
            return NavOutcome("noop")

        # Single-key quick jump `0`..`9`
        if not ctrl and key in QUICK_JUMP_KEYS:
            for item in items:
                if item.shortcut == key:
                    target = item.to_target()
                    self.close_nav()
                    return NavOutcome("activate", target)
            return NavOutcome("noop")

        # Activate highlighted item
        if key == "Enter":
            target = items[cur_idx].to_target()
            self.close_nav()
            return NavOutcome("activate", target)

        # Move cursor down / up
        if key in {"j", "ArrowDown"} or (ctrl and key.lower() == "n"):
            next_idx = (cur_idx + 1) % len(items)
            self.cursor_key = items[next_idx].key
            return NavOutcome("render")

        if key in {"k", "ArrowUp"} or (ctrl and key.lower() == "p"):
            prev_idx = (cur_idx - 1) % len(items)
            self.cursor_key = items[prev_idx].key
            return NavOutcome("render")

        current = items[cur_idx]

        # Rename highlighted session or window (`,` / `r` for highlighted row, `$` for its session)
        if not ctrl and key in {",", "r"}:
            if current.kind == "session":
                target = {
                    "connection_id": current.connection_id,
                    "target_type": "session",
                    "target_id": current.session_id,
                }
                self.close_nav()
                return NavOutcome("rename", target)
            if current.window_id:
                target = {
                    "connection_id": current.connection_id,
                    "target_type": "window",
                    "target_id": current.window_id,
                }
                self.close_nav()
                return NavOutcome("rename", target)
            return NavOutcome("noop")

        if not ctrl and key == "$":
            target = {
                "connection_id": current.connection_id,
                "target_type": "session",
                "target_id": current.session_id,
            }
            self.close_nav()
            return NavOutcome("rename", target)

        # Expand / step into child
        active_collapsed = self._active_collapsed_set()
        if key in {"l", "ArrowRight"}:
            if current.expandable and not current.expanded:
                active_collapsed.discard(current.key)
                return NavOutcome("render")
            if current.expandable and current.expanded and cur_idx + 1 < len(items):
                if items[cur_idx + 1].parent_key == current.key:
                    self.cursor_key = items[cur_idx + 1].key
                    return NavOutcome("render")
            return NavOutcome("noop")

        # Collapse / jump to parent
        if key in {"h", "ArrowLeft"}:
            if current.expandable and current.expanded:
                active_collapsed.add(current.key)
                return NavOutcome("render")
            if current.parent_key:
                self.cursor_key = current.parent_key
                return NavOutcome("render")
            return NavOutcome("noop")

        # Toggle expand/collapse on Space (matches `tmux choose-tree`)
        if key in {" ", "Space", "Tab"}:
            if current.expandable:
                if current.expanded:
                    active_collapsed.add(current.key)
                else:
                    active_collapsed.discard(current.key)
                return NavOutcome("render")
            return NavOutcome("noop")

        return NavOutcome("noop")

    def to_dict(self, snapshot: Optional[TreeSnapshot] = None) -> Dict[str, Any]:
        """Serialize navigation state (and active `0-9` shortcut map) for the WebView."""
        shortcuts: Dict[str, str] = {}
        if snapshot is not None:
            items = self.build_visible_items(snapshot)
            if self.active:
                self._ensure_cursor(items)
            for item in items:
                if item.shortcut is not None:
                    shortcuts[item.key] = item.shortcut

        return {
            "prefix_enabled": self.prefix_enabled,
            "prefix_pending": self.prefix_pending,
            "active": self.active,
            "mode": self.mode,
            "cursor_key": self.cursor_key,
            "collapsed_keys": sorted(self._active_collapsed_set()),
            "filter_active": self.filter_active,
            "filter_query": self.filter_query,
            "flash_message": self.get_flash_message(),
            "shortcuts": shortcuts,
        }
