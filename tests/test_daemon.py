"""Unit tests for daemon preference synchronization and SDK compatibility."""

from __future__ import annotations

import enum
import unittest
from typing import Any, List, Tuple

from iterm2_tmux_tree.daemon import _ensure_iterm2_tmux_preferences


class _LegacyPreferenceKey(enum.Enum):
    OPEN_TMUX_WINDOWS_IN = "OpenTmuxWindowsIn"
    AUTO_HIDE_TMUX_CLIENT_SESSION = "AutoHideTmuxClientSession"
    TMUX_DASHBOARD_LIMIT = "TmuxDashboardLimit"


class _LegacyIterm2Module:
    """Mimics older iTerm2 Python SDKs (e.g. 3.5.0) that require `str` preference keys."""

    PreferenceKey = _LegacyPreferenceKey

    def __init__(self) -> None:
        self.calls: List[Tuple[str, Any]] = []

    async def async_set_preference(self, _connection: Any, key: Any, value: Any) -> None:
        if not isinstance(key, str):
            raise TypeError(f"Expected str preference key, got {type(key).__name__}")
        self.calls.append((key, value))


class TestDaemonPreferences(unittest.IsolatedAsyncioTestCase):
    async def test_ensure_preferences_passes_string_keys_for_legacy_sdk(self) -> None:
        fake_iterm2 = _LegacyIterm2Module()
        await _ensure_iterm2_tmux_preferences(object(), iterm2_module=fake_iterm2)

        self.assertEqual(
            fake_iterm2.calls,
            [
                ("OpenTmuxWindowsIn", 2),
                ("AutoHideTmuxClientSession", True),
                ("TmuxDashboardLimit", 100),
                ("OpenTmuxDashboardIfHiddenWindows", False),
            ],
        )


if __name__ == "__main__":
    unittest.main()
