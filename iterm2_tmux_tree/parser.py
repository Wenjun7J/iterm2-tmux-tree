"""Parse tmux `list-panes -a` output and derive working/attention statuses."""

from __future__ import annotations

import getpass
import json
import os
import re
import time
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .models import NodeStatus, PaneNode, SessionNode, TreeSnapshot, WindowNode

# Printable ASCII sentinel identical in subprocess argv and tmux -CC control mode.
SEP = "<:SEP:>"

# Session user option holding the sidebar position chosen by dragging.
SESSION_ORDER_OPTION = "@tmux_tree_order"

LIST_PANES_FIELDS: Tuple[str, ...] = (
    "#{session_id}",
    "#{session_name}",
    "#{session_attached}",
    "#{session_alerts}",
    "#{" + SESSION_ORDER_OPTION + "}",
    "#{window_id}",
    "#{window_index}",
    "#{window_name}",
    "#{window_active}",
    "#{window_bell_flag}",
    "#{window_activity_flag}",
    "#{@agent_notify_groups}",
    "#{@agent_notify_at}",
    "#{pane_id}",
    "#{pane_index}",
    "#{pane_active}",
    "#{pane_pid}",
    "#{pane_current_command}",
    "#{pane_current_path}",
    "#{pane_title}",  # Keep last so pane_title may safely contain any delimiter.
)

LIST_PANES_FORMAT = SEP.join(LIST_PANES_FIELDS)
LIST_CLIENTS_FORMAT = SEP.join(
    (
        "#{client_name}",
        "#{session_id}",
        "#{client_flags}",
    )
)

# Non-blank Braille spinner (U+2801..U+28FF, excluding U+2800 used by idle prompts)
# and common CLI/agent spinner glyphs.
SPINNER_RE = re.compile(r"^[\u2801-\u28ff◐◑◓◒⏳🔄]")
LEADING_BRAILLE_RE = re.compile(r"^[\u2800-\u28ff◐◑◓◒⏳🔄✳•·]+\s*")

# Native Codex title items: spinner, app-name, status, thread, project.
# The explicit state also works when animations are disabled or over SSH.
CODEX_STATE_RE = re.compile(
    r"^(?:●\s+)?(?:[\u2801-\u28ff|/\\-]\s+)?codex\s*\|\s*"
    r"(Starting|Ready|Working|Waiting|Thinking)(?:\s*\||$)",
    re.IGNORECASE,
)
CODEX_ACTION_REQUIRED_RE = re.compile(
    r"^(?:●\s+)?\[\s*[!.]\s*\]\s+Action Required\b", re.IGNORECASE,
)

ATTENTION_TITLE_RE = re.compile(
    r"(?:^\[\?\]|\b(?:waiting\s+for\s+(?:input|approval|permission)"
    r"|needs\s+(?:input|approval|attention)|permission\s+required)\b)",
    re.IGNORECASE,
)

# Shells, remote login wrappers, editors, and pagers that normally sit open waiting.
IDLE_COMMANDS: Set[str] = {
    "zsh",
    "-zsh",
    "bash",
    "-bash",
    "fish",
    "-fish",
    "sh",
    "-sh",
    "dash",
    "ksh",
    "tcsh",
    "csh",
    "login",
    "tmux",
    "ssh",
    "mosh",
    "mosh-client",
    "vim",
    "nvim",
    "vi",
    "nano",
    "less",
    "more",
    "man",
    "top",
    "htop",
    "btop",
    "tail",
    "watch",
}

# Interactive agent TUIs remain alive at prompt when idle; mark working via title spinner.
AGENT_COMMANDS: Set[str] = {
    "codex",
    "claude",
    "agy",
    "copilot",
    "opencode",
    "node",
}

GENERIC_TITLES: Set[str] = {
    "zsh",
    "bash",
    "fish",
    "sh",
    "tmux",
    "[tmux]",
    "codex",
    "claude",
    "agy",
    "copilot",
    "node",
}


def normalize_window_id(value: object) -> Optional[str]:
    """Normalize tmux/iTerm2 window IDs (`1`, `'1'`, `'@1'`) to `'@1'`."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "-1":
        return None
    if text.startswith("@"):
        return text if len(text) > 1 and text[1:].isdigit() else None
    if text.isdigit():
        return f"@{text}"
    return None


def normalize_pane_id(value: object) -> Optional[str]:
    """Normalize tmux/iTerm2 pane IDs (`3`, `'3'`, `'%3'`) to `'%3'`."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "-1":
        return None
    if text.startswith("%"):
        return text if len(text) > 1 and text[1:].isdigit() else None
    if text.isdigit():
        return f"%{text}"
    return None


def normalize_session_id(value: object) -> Optional[str]:
    """Normalize tmux session IDs (`0`, `'0'`, `'$0'`) to `'$0'`."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "-1":
        return None
    if text.startswith("$"):
        return text if len(text) > 1 and text[1:].isdigit() else None
    if text.isdigit():
        return f"${text}"
    return None


def parse_int(value: str, default: int = 0) -> int:
    try:
        return int(value.strip())
    except (ValueError, AttributeError):
        return default


def parse_sort_order(value: str) -> Optional[int]:
    """Parse `@tmux_tree_order`; None when unset or not a non-negative int."""
    text = value.strip()
    return int(text) if text.isdecimal() else None


def session_sort_key(session: SessionNode) -> Tuple[bool, int, int, str]:
    """Return the key that keeps sessions at fixed, user-chosen positions.

    Sessions placed by dragging come first, in their stored order. The rest
    follow in tmux creation order (numeric session ID), so a new session is
    appended at the end. Activation and status never move a session.
    """
    return (
        session.sort_order is None,
        session.sort_order or 0,
        parse_int(session.session_id.lstrip("$")),
        session.session_id,
    )


def parse_float(value: str, default: float = 0.0) -> float:
    try:
        return float(value.strip())
    except (ValueError, AttributeError):
        return default


def has_unread_notify_groups(raw: str) -> bool:
    """Return True when `@agent_notify_groups` holds one or more unread entries."""
    text = raw.strip()
    if not text:
        return False
    try:
        parsed = json.loads(text)
    except ValueError:
        return text not in {"[]", "{}", "0", "false", "False"}
    if isinstance(parsed, list):
        return len(parsed) > 0
    return bool(parsed)


def clean_display_title(title: str, path: str, command: str) -> str:
    """Produce a concise, readable pane title suited for a narrow Toolbelt tree."""
    cleaned = " ".join(title.split())
    cleaned = LEADING_BRAILLE_RE.sub("", cleaned).strip()
    try:
        user_suffix = f" | {getpass.getuser()}"
        if cleaned.endswith(user_suffix):
            cleaned = cleaned[: -len(user_suffix)].strip()
    except Exception:
        pass
    if cleaned and cleaned.lower() not in GENERIC_TITLES:
        # Ignore bare local hostnames like `MacBook-Pro.local` when a folder name is clearer.
        if not (cleaned.endswith(".local") and " " not in cleaned):
            return cleaned[:80]
    if path:
        norm_path = path.rstrip("/")
        home_dir = os.path.expanduser("~").rstrip("/")
        if norm_path and norm_path == home_dir:
            return "~"
        base = os.path.basename(norm_path) or path
        if base:
            return base[:60]
    return command or ""


def classify_pane_status(
    command: str,
    pane_title: str,
    window_attention: bool,
    pane_unread: bool,
) -> Tuple[str, str, bool, bool]:
    """Return `(status, reason, is_working, needs_attention)` for a single pane."""
    cmd_lower = os.path.basename(command.strip()).lower() if command else ""
    stripped_title = pane_title.lstrip()

    has_spinner = bool(SPINNER_RE.match(stripped_title))
    codex_state = CODEX_STATE_RE.match(stripped_title)
    codex_blocked = bool(CODEX_ACTION_REQUIRED_RE.match(stripped_title))
    # Do not interpret a managed Codex thread's name as another status signal.
    title_attention = codex_blocked or (
        codex_state is None and bool(ATTENTION_TITLE_RE.search(stripped_title))
    )

    is_working = False
    work_reason = ""
    if codex_blocked:
        pass
    elif codex_state is not None:
        # Native "Waiting" means waiting for a background terminal, not input.
        is_working = codex_state.group(1).lower() != "ready"
        if is_working:
            work_reason = "Codex " + codex_state.group(1).lower()
    elif has_spinner:
        is_working = True
        work_reason = "active spinner"
    elif cmd_lower and cmd_lower not in IDLE_COMMANDS and cmd_lower not in AGENT_COMMANDS:
        is_working = True
        work_reason = f"running {cmd_lower}"

    needs_attention = pane_unread or title_attention or window_attention
    attn_reason = ""
    if pane_unread:
        attn_reason = "unread bell"
    elif title_attention:
        attn_reason = "waiting for input"
    elif window_attention:
        attn_reason = "window alert"

    if needs_attention:
        return NodeStatus.ATTENTION.value, attn_reason, is_working, True
    if is_working:
        return NodeStatus.WORKING.value, work_reason, True, False
    return NodeStatus.IDLE.value, "", False, False


def parse_client_lines(lines: Sequence[str]) -> List[Tuple[str, str, Set[str]]]:
    """Parse `list-clients` lines into `(client_name, session_id, flag_set)` tuples."""
    clients: List[Tuple[str, str, Set[str]]] = []
    for line in lines:
        if not line.strip():
            continue
        parts = line.split(SEP, 2)
        if len(parts) < 3:
            continue
        client_name = parts[0].strip()
        session_id = normalize_session_id(parts[1]) or parts[1].strip()
        flags = {f.strip() for f in parts[2].split(",") if f.strip()}
        if client_name and session_id:
            clients.append((client_name, session_id, flags))
    return clients


def build_tree_snapshot(
    lines: Iterable[str],
    *,
    source: str,
    connection_id: Optional[str] = None,
    attached_session_map: Optional[Dict[str, str]] = None,
    visible_tabs: Optional[Dict[Tuple[Optional[str], str], str]] = None,
    pane_to_iterm: Optional[Dict[Tuple[Optional[str], str], Tuple[str, bool]]] = None,
    unread_panes: Optional[Set[Tuple[Optional[str], str]]] = None,
    message: str = "",
    now: Optional[float] = None,
) -> TreeSnapshot:
    """Build a structured `TreeSnapshot` from raw `list-panes -a` output lines.

    Args:
        lines: Output lines from `tmux list-panes -a -F LIST_PANES_FORMAT`.
        source: Origin label (`"tmux-cc"`, `"local-cli"`, or `"none"`).
        connection_id: Active iTerm2 `TmuxConnection.connection_id`, if any.
        attached_session_map: Map of `session_id -> connection_id` for sessions attached via `-CC`.
        visible_tabs: Map of `(connection_id, window_id) -> iterm_tab_id`.
        pane_to_iterm: Map of `(connection_id, pane_id) -> (iterm_session_id, is_focused)`.
        unread_panes: Set of `(connection_id, pane_id)` with unacknowledged iTerm2 bell deltas.
        message: Optional status message for the UI.
        now: Optional epoch timestamp override (for deterministic tests).
    """
    attached_map = attached_session_map or {}
    tabs_map = visible_tabs or {}
    panes_map = pane_to_iterm or {}
    unread_set = unread_panes or set()

    sessions_by_id: Dict[str, SessionNode] = {}
    windows_by_key: Dict[Tuple[str, str], WindowNode] = {}
    window_notify_unread: Dict[Tuple[str, str], bool] = {}

    expected_splits = len(LIST_PANES_FIELDS) - 1

    for raw_line in lines:
        if not raw_line or SEP not in raw_line:
            continue
        parts = raw_line.split(SEP, expected_splits)
        if len(parts) != len(LIST_PANES_FIELDS):
            continue

        (
            raw_session_id,
            session_name,
            raw_session_attached,
            session_alerts,
            raw_session_order,
            raw_window_id,
            raw_window_index,
            window_name,
            raw_window_active,
            raw_window_bell,
            raw_window_activity,
            raw_notify_groups,
            raw_notify_at,
            raw_pane_id,
            raw_pane_index,
            raw_pane_active,
            _raw_pane_pid,
            pane_command,
            pane_path,
            pane_title,
        ) = parts

        session_id = normalize_session_id(raw_session_id) or raw_session_id.strip()
        window_id = normalize_window_id(raw_window_id) or raw_window_id.strip()
        pane_id = normalize_pane_id(raw_pane_id) or raw_pane_id.strip()
        if not session_id or not window_id or not pane_id:
            continue

        sess_conn_id = attached_map.get(session_id) or connection_id
        is_iterm_attached = session_id in attached_map

        session_node = sessions_by_id.get(session_id)
        if session_node is None:
            session_node = SessionNode(
                session_id=session_id,
                name=session_name or session_id,
                attached=parse_int(raw_session_attached) > 0,
                iterm_attached=is_iterm_attached,
                connection_id=sess_conn_id,
                alerts=session_alerts.strip(),
                sort_order=parse_sort_order(raw_session_order),
            )
            sessions_by_id[session_id] = session_node

        win_key = (session_id, window_id)
        window_node = windows_by_key.get(win_key)
        bell_flag = raw_window_bell.strip() == "1"
        notify_unread = has_unread_notify_groups(raw_notify_groups)
        if window_node is None:
            tab_id = tabs_map.get((sess_conn_id, window_id)) or tabs_map.get((None, window_id))
            window_node = WindowNode(
                window_id=window_id,
                window_index=parse_int(raw_window_index),
                session_id=session_id,
                name=window_name or window_id,
                tmux_active=raw_window_active.strip() == "1",
                iterm_tab_id=tab_id,
                iterm_visible=tab_id is not None,
                bell_flag=bell_flag,
                activity_flag=raw_window_activity.strip() == "1",
                notify_at=parse_float(raw_notify_at),
                notify_unread=notify_unread,
            )
            windows_by_key[win_key] = window_node
            window_notify_unread[win_key] = notify_unread
            session_node.windows.append(window_node)
        else:
            window_node.bell_flag = window_node.bell_flag or bell_flag
            window_node.notify_unread = window_node.notify_unread or notify_unread
            window_notify_unread[win_key] = window_notify_unread[win_key] or notify_unread

        iterm_info = panes_map.get((sess_conn_id, pane_id)) or panes_map.get((None, pane_id))
        iterm_session_id = iterm_info[0] if iterm_info else None
        iterm_focused = iterm_info[1] if iterm_info else False

        pane_unread = (
            (sess_conn_id, pane_id) in unread_set or (None, pane_id) in unread_set
        )
        # Only propagate window-level bell/unread to non-focused panes unless no pane is focused.
        window_has_alert = window_node.bell_flag or window_notify_unread[win_key]

        status, reason, is_working, _needs_attn = classify_pane_status(
            command=pane_command,
            pane_title=pane_title,
            window_attention=False,
            pane_unread=pane_unread,
        )

        # Preserve individual pane working vs attention signals; window alert rolls up below.
        pane_node = PaneNode(
            pane_id=pane_id,
            pane_index=parse_int(raw_pane_index),
            window_id=window_id,
            session_id=session_id,
            command=pane_command.strip(),
            path=pane_path.strip(),
            title=pane_title.strip(),
            display_title=clean_display_title(pane_title, pane_path.strip(), pane_command.strip()),
            tmux_active=raw_pane_active.strip() == "1",
            iterm_focused=iterm_focused,
            iterm_session_id=iterm_session_id,
            status=status,
            status_reason=reason,
        )
        # Track working separately via temporary attributes on pane status/reason before window rollup.
        pane_node._is_working = is_working  # type: ignore[attr-defined]
        pane_node._window_alert = window_has_alert  # type: ignore[attr-defined]
        window_node.panes.append(pane_node)

    # Sort windows/panes and roll up working & attention counts to Window and Session levels.
    ordered_sessions = list(sessions_by_id.values())
    working_sessions = 0
    attention_sessions = 0
    total_attention_windows = 0

    for session_node in ordered_sessions:
        session_node.windows.sort(key=lambda w: (w.window_index, w.window_id))
        sess_working = 0
        sess_attention = 0

        for window_node in session_node.windows:
            window_node.panes.sort(key=lambda p: (p.pane_index, p.pane_id))
            win_key = (session_node.session_id, window_node.window_id)
            win_working = 0
            pane_attention_count = 0

            for pane in window_node.panes:
                is_working = bool(getattr(pane, "_is_working", False))
                delattr(pane, "_is_working")
                if hasattr(pane, "_window_alert"):
                    delattr(pane, "_window_alert")
                if is_working:
                    win_working += 1
                if pane.status == NodeStatus.ATTENTION.value:
                    pane_attention_count += 1

            window_is_focused = any(p.iterm_focused for p in window_node.panes)
            win_bell_or_notify = (not window_is_focused) and (
                window_node.bell_flag or window_notify_unread.get(win_key, False)
            )
            # If an unfocused window has a tmux bell or agent-notify unread flag, mark it as needing attention
            # even when individual panes did not emit a separate iTerm2 bellCount delta.
            if win_bell_or_notify:
                win_attention = max(1, pane_attention_count)
                if pane_attention_count == 0 and len(window_node.panes) == 1:
                    sole_pane = window_node.panes[0]
                    sole_pane.status = NodeStatus.ATTENTION.value
                    sole_pane.status_reason = "unread bell"
            else:
                win_attention = pane_attention_count

            window_node.working_count = win_working
            window_node.attention_count = win_attention
            if win_attention > 0:
                window_node.status = NodeStatus.ATTENTION.value
                total_attention_windows += 1
            elif win_working > 0:
                window_node.status = NodeStatus.WORKING.value
            else:
                window_node.status = NodeStatus.IDLE.value

            sess_working += win_working
            if win_attention > 0:
                sess_attention += 1

        session_node.working_count = sess_working
        session_node.attention_count = sess_attention
        if sess_attention > 0:
            session_node.status = NodeStatus.ATTENTION.value
            attention_sessions += 1
        elif sess_working > 0:
            session_node.status = NodeStatus.WORKING.value
        else:
            session_node.status = NodeStatus.IDLE.value

        if sess_working > 0:
            working_sessions += 1

    ordered_sessions.sort(key=session_sort_key)

    conn_ids = sorted({cid for cid in attached_map.values() if cid})
    if not conn_ids and connection_id:
        conn_ids = [connection_id]

    return TreeSnapshot(
        source=source,
        connection_ids=conn_ids,
        total_sessions=len(ordered_sessions),
        working_sessions=working_sessions,
        attention_sessions=attention_sessions,
        total_attention_windows=total_attention_windows,
        sessions=ordered_sessions,
        timestamp=time.time() if now is None else now,
        message=message,
    )
