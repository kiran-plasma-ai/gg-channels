"""Tmux utilities for gg-channels.

Provides Deduplicator and shared tmux wrappers.
Tmux capture/send functions come from gg_core.core.
"""

from __future__ import annotations

import hashlib
import logging
from collections import deque

from gg_core.core import capture_pane as _capture_pane
from gg_core.core import send_keys as _send_keys

logger = logging.getLogger(__name__)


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


class Deduplicator:
    """Track seen content to avoid duplicates.

    Maintains a sliding window of hashes for a session.
    """

    def __init__(self, max_size: int = 128):
        self._max_size = max_size
        self._seen: dict[str, deque[str]] = {}

    def _hash(self, content: str) -> str:
        """Generate deterministic hash for content."""
        return hashlib.md5(content.encode()).hexdigest()[:32]

    def check_and_add(self, session: str, content: str) -> bool:
        """Check if content is new and add to seen set.

        This method has a side effect - it adds the content to the
        tracking deque if it's new.

        Args:
            session: Session identifier
            content: Content to check

        Returns:
            True if content has not been seen before
        """
        if session not in self._seen:
            self._seen[session] = deque(maxlen=self._max_size)

        h = self._hash(content)
        if h in self._seen[session]:
            return False

        self._seen[session].append(h)
        return True

    def get_new_lines(self, session: str, lines: list[str]) -> list[str]:
        """Filter to only new lines.

        Args:
            session: Session identifier
            lines: Lines to filter

        Returns:
            Only new lines
        """
        new_lines = []
        for line in lines:
            if self.check_and_add(session, line):
                new_lines.append(line)
        return new_lines

    def reset(self, session: str) -> None:
        """Reset tracking for a session."""
        if session in self._seen:
            self._seen[session].clear()


# Global deduplicator instance
_dedup = Deduplicator()


def get_dedup() -> Deduplicator:
    """Get the global deduplicator."""
    return _dedup


__all__ = [
    "Deduplicator",
    "get_dedup",
    "capture_tmux",
    "send_to_tmux",
]
