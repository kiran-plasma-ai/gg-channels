"""Tmux utilities for gg-channels.

Provides thin error-handling wrappers around gg_core functions.
Deduplication is provided by gg_core.core.Deduplicator.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import libtmux
from gg_core import ANSI_ESCAPE
from gg_core.core import Deduplicator, get_dedup
from libtmux.exc import ObjectDoesNotExist

logger = logging.getLogger(__name__)

__all__ = [
    "Deduplicator",
    "get_dedup",
    "capture_tmux",
    "send_to_tmux",
    "send_key_tmux",
    "strip_ansi",
    "get_project_path",
    "tmux_session_exists",
]


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from captured pane text.

    Panes are captured with escape sequences preserved (so gg-core's cleaner can
    classify styled lines), which means raw pattern matching on a captured line
    fails — the escape codes sit *between* the characters being matched.
    """
    # str(): gg_core's façade is untyped, so ANSI_ESCAPE resolves to Any.
    return str(ANSI_ESCAPE.sub("", text))


def _get_server() -> libtmux.Server:
    """Get a fresh tmux server instance.

    A new Server is created on each call so that stale connections
    (from tmux server restarts or session changes) never poison the bot.
    libtmux.Server() is lightweight — it opens a Unix socket, not TCP —
    so the overhead is negligible even at 3-second poll intervals.
    """
    return libtmux.Server()


def _get_agent_pane(project: str) -> libtmux.Pane | None:
    """Resolve window 0, pane 0 for a tmux session.

    All channel operations target the first pane of the first window
    (the agent window) to ensure consistency regardless of which
    window is currently active.

    Args:
        project: Tmux session name

    Returns:
        The agent pane, or None if session/window/pane not found
    """
    server = _get_server()
    session = server.sessions.get(session_name=project)
    if not session:
        return None

    windows = list(session.windows)
    if not windows:
        return None

    window = sorted(
        windows,
        key=lambda w: (
            int(w.window_index) if w.window_index and w.window_index.isdigit() else 0
        ),
    )[0]
    panes = list(window.panes)
    if not panes:
        return None

    return panes[0]


def tmux_session_exists(project: str) -> bool:
    """Check whether a tmux session with the given name exists."""
    try:
        server = _get_server()
        return server.sessions.get(session_name=project) is not None
    except Exception as e:
        logger.warning(
            f"tmux session check failed for {project}: {type(e).__name__}: {e}"
        )
        return False


def capture_tmux(project: str, lines: int = 100) -> list[str] | None:
    """Capture output from tmux session with error handling.

    Captures from window 0 (the agent window) to avoid picking up
    output from other windows/panes in the same session.

    Args:
        project: Session name
        lines: Number of lines to capture

    Returns:
        List of lines, or None if the session/pane does not exist.
        Returns an empty list if the session exists but has no output.
    """
    try:
        pane = _get_agent_pane(project)
        if not pane:
            logger.debug(f"Session/pane not found for {project}")
            return None

        all_lines = pane.capture_pane(
            start="-", join_wrapped=True, escape_sequences=True
        )
        return all_lines[-lines:] if len(all_lines) > lines else all_lines

    except ObjectDoesNotExist:
        # Missing session/pane is expected when the monitored session is stopped.
        # The poll loop logs state transitions, so keep this wrapper quiet.
        return None
    except Exception as e:
        logger.warning(f"tmux capture error for {project}: {type(e).__name__}: {e}")
        return None


def send_to_tmux(project: str, message: str) -> bool:
    """Send message to tmux session with error handling.

    Sends to window 0 (the agent window) to ensure message
    reaches the agent even if user is on another window.

    Text and submit carriage return are sent in a single literal
    ``send-keys`` call for atomic ordering without timing gaps.

    Args:
        project: Tmux session name
        message: Message to send

    Returns:
        True on success
    """
    try:
        pane = _get_agent_pane(project)
        if not pane:
            logger.error(f"Session/pane not found for {project}")
            return False

        text = message.rstrip("\r\n")
        if not text:
            # Empty message: just send a bare Enter
            pane.send_keys("\r", literal=True, enter=False)
            return True

        # Send text as literal characters, pause, then send a raw carriage
        # return. The pause ensures prompt_toolkit processes the CR as a
        # separate key event (submit) rather than as part of the pasted text.
        pane.send_keys(text, literal=True, enter=False)
        time.sleep(0.5)
        pane.send_keys("\r", literal=True, enter=False)
        return True

    except Exception as e:
        logger.error(f"Failed to send to tmux: {e}")
        return False


def send_key_tmux(project: str, key: str) -> bool:
    """Send a named tmux key (``Enter``, ``Escape``, ``Up``, …) to the agent.

    Unlike ``send_to_tmux`` the key name is not sent literally: tmux resolves
    it, which is what interactive pickers need (e.g. kimi's ``/model`` list).

    Args:
        project: Tmux session name
        key: tmux key name

    Returns:
        True on success
    """
    try:
        pane = _get_agent_pane(project)
        if not pane:
            logger.error(f"Session/pane not found for {project}")
            return False
        pane.send_keys(key, literal=False, enter=False)
        return True
    except Exception as e:
        logger.error(f"Failed to send key {key!r} to tmux: {e}")
        return False


def get_project_path(project: str) -> Path | None:
    """Get the current working directory of a tmux session's agent pane.

    Looks up window 0, pane 0 of the session and returns its
    pane_current_path. This is where uploaded files should be saved.

    Args:
        project: Tmux session name

    Returns:
        Path to the session's CWD, or None if session/pane not found
    """
    try:
        pane = _get_agent_pane(project)
        if not pane:
            logger.debug(f"Session/pane not found for {project}")
            return None

        raw = pane.pane_current_path
        if not raw or not str(raw).strip():
            logger.debug(f"Empty pane_current_path for {project}")
            return None
        path = Path(raw)
        if path.exists() and path.is_dir():
            return path
        logger.debug(f"Pane path does not exist or is not a dir: {path}")
        return None

    except Exception as e:
        logger.debug(f"Failed to get project path for {project}: {e}")
        return None
