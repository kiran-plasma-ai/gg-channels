"""Tmux utilities for gg-channels.

Provides thin error-handling wrappers around gg_core functions.
Deduplication is provided by gg_core.core.Deduplicator.
"""

from __future__ import annotations

import logging

from gg_core.core import Deduplicator, get_dedup
from gg_core.core import capture_pane as _capture_pane
from gg_core.core import send_keys as _send_keys

logger = logging.getLogger(__name__)

__all__ = [
    "Deduplicator",
    "get_dedup",
    "capture_tmux",
    "send_to_tmux",
]


def capture_tmux(project: str, lines: int = 100) -> list[str]:
    """Capture output from tmux session with error handling.

    Args:
        project: Session name
        lines: Number of lines to capture

    Returns:
        List of lines, or empty list on error
    """
    try:
        return _capture_pane(project, lines)  # type: ignore[no-any-return]
    except Exception as e:
        logger.debug(f"tmux capture error: {e}")
        return []


def send_to_tmux(project: str, message: str) -> bool:
    """Send message to tmux session with error handling.

    Args:
        project: Session name
        message: Message to send

    Returns:
        True on success
    """
    try:
        _send_keys(project, message)
        return True
    except Exception as e:
        logger.error(f"Failed to send to tmux: {e}")
        return False
