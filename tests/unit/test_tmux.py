"""Tests for ggchannels.core.tmux wrappers."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

from libtmux.exc import ObjectDoesNotExist

from ggchannels.core.tmux import capture_tmux


def test_capture_tmux_returns_none_when_session_missing():
    """A missing session returns None without an exception."""
    with patch(
        "ggchannels.core.tmux._get_agent_pane",
        return_value=None,
    ):
        assert capture_tmux("missing-project", 100) is None


def test_capture_tmux_logs_debug_for_object_does_not_exist(caplog):
    """ObjectDoesNotExist is an expected condition and should be logged at DEBUG."""
    pane = MagicMock()
    pane.capture_pane.side_effect = ObjectDoesNotExist("pane gone")

    with (
        patch(
            "ggchannels.core.tmux._get_agent_pane",
            return_value=pane,
        ),
        caplog.at_level(logging.DEBUG, logger="ggchannels.core.tmux"),
    ):
        assert capture_tmux("project", 100) is None

    assert any(
        "session/pane disappeared" in record.message for record in caplog.records
    )
    assert not any(record.levelno == logging.WARNING for record in caplog.records)


def test_capture_tmux_logs_warning_for_unexpected_errors(caplog):
    """Unexpected errors are still surfaced at WARNING."""
    pane = MagicMock()
    pane.capture_pane.side_effect = RuntimeError("disk full")

    with (
        patch(
            "ggchannels.core.tmux._get_agent_pane",
            return_value=pane,
        ),
        caplog.at_level(logging.WARNING, logger="ggchannels.core.tmux"),
    ):
        assert capture_tmux("project", 100) is None

    assert any("tmux capture error" in record.message for record in caplog.records)
