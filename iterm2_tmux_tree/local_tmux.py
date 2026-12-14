"""Run tmux commands against the local socket."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from typing import List, Optional

from .parser import LIST_PANES_FORMAT

logger = logging.getLogger(__name__)

TMUX_FALLBACK_PATHS = (
    "/opt/homebrew/bin/tmux",
    "/usr/local/bin/tmux",
    "/usr/bin/tmux",
)


def find_tmux_binary() -> Optional[str]:
    """Locate the local `tmux` executable on macOS/Unix hosts."""
    found = shutil.which("tmux")
    if found:
        return found
    for candidate in TMUX_FALLBACK_PATHS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


async def run_local_tmux(args: List[str], timeout: float = 3.0) -> Optional[str]:
    """Execute a local `tmux` subcommand and return stdout, or None on error."""
    started = time.monotonic()
    command = args[0] if args else "(none)"
    tmux_bin = find_tmux_binary()
    if not tmux_bin:
        return None
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            tmux_bin,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning(
            "Local tmux command timed out (command=%s, elapsed_ms=%.0f, timeout_ms=%.0f)",
            command, (time.monotonic() - started) * 1000, timeout * 1000,
        )
        return None
    except OSError as exc:
        logger.warning("Local tmux command failed to start (command=%s, errno=%s)", command, exc.errno)
        return None
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
    if proc.returncode != 0:
        logger.debug("Local tmux command exited (command=%s, exit_code=%s)", command, proc.returncode)
        return None
    return stdout.decode("utf-8", errors="replace")


async def query_local_tmux_lines(timeout: float = 3.0) -> List[str]:
    """List all local tmux panes across all sessions using `LIST_PANES_FORMAT`."""
    output = await run_local_tmux(["list-panes", "-a", "-F", LIST_PANES_FORMAT], timeout=timeout)
    if not output:
        return []
    return [line for line in output.splitlines() if line.strip()]
