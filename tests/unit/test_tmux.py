"""Tests for ggchannels.core.tmux wrappers."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

from libtmux.exc import ObjectDoesNotExist

from ggchannels.core.tmux import capture_tmux, send_to_tmux


def test_capture_tmux_returns_none_when_session_missing():
    """A missing session returns None without an exception."""
    with patch(
        "ggchannels.core.tmux._get_agent_pane",
        return_value=None,
    ):
        assert capture_tmux("missing-project", 100) is None


def test_capture_tmux_is_silent_for_object_does_not_exist(caplog):
    """ObjectDoesNotExist is expected and should not produce log noise."""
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

    assert caplog.records == []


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


def test_send_to_tmux_sends_literal_text_then_cr():
    """Messages are typed literally and submitted with carriage return after delay."""
    pane = MagicMock()

    with (
        patch("ggchannels.core.tmux._get_agent_pane", return_value=pane),
        patch("ggchannels.core.tmux.time.sleep"),
    ):
        assert send_to_tmux("project", "hello world") is True

    assert pane.send_keys.call_count == 2
    pane.send_keys.assert_any_call("hello world", literal=True, enter=False)
    pane.send_keys.assert_any_call("\r", literal=True, enter=False)


def test_send_to_tmux_strips_trailing_newlines():
    """Trailing newlines are stripped before sending."""
    pane = MagicMock()

    with (
        patch("ggchannels.core.tmux._get_agent_pane", return_value=pane),
        patch("ggchannels.core.tmux.time.sleep"),
    ):
        assert send_to_tmux("project", "hello\n\r") is True

    pane.send_keys.assert_any_call("hello", literal=True, enter=False)
    pane.send_keys.assert_any_call("\r", literal=True, enter=False)


def test_send_to_tmux_returns_false_when_session_missing():
    """A missing session returns False so the caller can report it."""
    with patch(
        "ggchannels.core.tmux._get_agent_pane",
        return_value=None,
    ):
        assert send_to_tmux("missing-project", "hello") is False
