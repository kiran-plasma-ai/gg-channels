"""Tmux utilities for gg-channels.

Provides thin error-handling wrappers around gg_core functions.
Deduplication is provided by gg_core.core.Deduplicator.
"""

from __future__ import annotations

import logging

import libtmux
from gg_core.core import Deduplicator, get_dedup
from gg_core.core import send_keys as _send_keys

logger = logging.getLogger(__name__)

__all__ = [
    "Deduplicator",
    "get_dedup",
    "capture_tmux",
    "send_to_tmux",
]


def _get_server() -> libtmux.Server:
    """Get tmux server instance."""
    return libtmux.Server()


def capture_tmux(project: str, lines: int = 100) -> list[str]:
    """Capture output from tmux session with error handling.

    Captures from window 0 (the agent window) to avoid picking up
    output from other windows/panes in the same session.

    Args:
        project: Session name
        lines: Number of lines to capture

    Returns:
        List of lines, or empty list on error
    """
    try:
        server = _get_server()
        session = server.sessions.get(session_name=project)
        if not session:
            logger.debug(f"Session {project} not found")
            return []

        # Get window 0 (agent window) - not the active window
        windows = list(session.windows)
        if not windows:
            logger.debug(f"No windows in session {project}")
            return []

        # Sort by window index to get window 0
        window = sorted(windows, key=lambda w: int(w.window_index))[0]

        # Get first pane in that window
        panes = list(window.panes)
        if not panes:
            logger.debug(f"No panes in window 0 of {project}")
            return []

        pane = panes[0]

        # Capture from this specific pane
        all_lines = pane.capture_pane(start="-", join_wrapped=True, escape_sequences=True)
        return all_lines[-lines:] if len(all_lines) > lines else all_lines

    except Exception as e:
        logger.debug(f"tmux capture error: {e}")
        return []


def send_to_tmux(project: str, message: str) -> bool:
    """Send message to tmux session with error handling.

    Sends to window 0 (the agent window) to ensure message
    reaches the agent even if user is on another window.

    Args:
        project: Session name
        message: Message to send

    Returns:
        True on success
    """
    try:
        server = _get_server()
        session = server.sessions.get(session_name=project)
        if not session:
            logger.error(f"Session {project} not found")
            return False

        # Get window 0 (agent window)
        windows = list(session.windows)
        if not windows:
            logger.error(f"No windows in session {project}")
            return False

        window = sorted(windows, key=lambda w: int(w.window_index))[0]

        # Send to first pane in that window
        panes = list(window.panes)
        if not panes:
            logger.error(f"No panes in window 0 of {project}")
            return False

        pane = panes[0]
        pane.send_keys(message)
        return True

    except Exception as e:
        logger.error(f"Failed to send to tmux: {e}")
        return False
