"""Data models representing a tmux session/window/pane hierarchy."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class NodeStatus(str, Enum):
    """Operational state rolled up across panes, windows, and sessions."""

    ATTENTION = "attention"
    WORKING = "working"
    IDLE = "idle"


@dataclass
class PaneNode:
    """Single tmux pane optionally mapped to a native iTerm2 session."""

    pane_id: str
    pane_index: int
    window_id: str
    session_id: str
    command: str
    path: str
    title: str
    display_title: str
    tmux_active: bool = False
    iterm_focused: bool = False
    iterm_session_id: Optional[str] = None
    status: str = NodeStatus.IDLE.value
    status_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class WindowNode:
    """Single tmux window optionally mapped to a native iTerm2 tab."""

    window_id: str
    window_index: int
    session_id: str
    name: str
    tmux_active: bool = False
    iterm_tab_id: Optional[str] = None
    iterm_visible: bool = False
    bell_flag: bool = False
    activity_flag: bool = False
    notify_at: float = 0.0
    notify_unread: bool = False
    status: str = NodeStatus.IDLE.value
    working_count: int = 0
    attention_count: int = 0
    panes: List[PaneNode] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SessionNode:
    """Top-level tmux session containing its windows and rolled-up statuses."""

    session_id: str
    name: str
    attached: bool = False
    iterm_attached: bool = False
    connection_id: Optional[str] = None
    alerts: str = ""
    sort_order: Optional[int] = None
    status: str = NodeStatus.IDLE.value
    working_count: int = 0
    attention_count: int = 0
    windows: List[WindowNode] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TreeSnapshot:
    """Complete serializable state pushed to the Toolbelt WebView."""

    source: str
    connection_ids: List[str] = field(default_factory=list)
    total_sessions: int = 0
    working_sessions: int = 0
    attention_sessions: int = 0
    total_attention_windows: int = 0
    sessions: List[SessionNode] = field(default_factory=list)
    timestamp: float = 0.0
    message: str = ""
    version: str = ""
    nav: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
