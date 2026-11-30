"""Shared unit-test fixtures.

Two concerns live here:

* Tests must not depend on the developer's real ``~/.omp`` or ``~/.jcode``
  session stores: the transcript dispatcher probes those paths, so an actual
  ``~/<project>`` session would silently change what a test exercises.
  ``_no_real_sessions`` patches both lookups to ``None`` by default; tests that
  cover omp or jcode patch them explicitly (overriding this fixture).
* ``adapter_fixture`` builds a ``TelegramAdapter`` with mocked core
  dependencies and an isolated chat-state file, shared by the adapter and
  model-switch test modules.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ggchannels.telegram.adapter as adapter_module
from ggchannels.core import AgentState


@pytest.fixture(autouse=True)
def _no_real_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep transcript lookups out of the developer's real agent stores."""
    monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda _project: None)
    monkeypatch.setattr(
        adapter_module, "_find_jcode_session_path", lambda _project: None
    )


@pytest.fixture
def adapter_fixture(tmp_path):
    """Create adapter with mocked core dependencies and isolated state file."""
    state_file = tmp_path / "telegram-chats.json"
    with (
        patch("ggchannels.telegram.adapter.capture_tmux", return_value=[]),
        patch("ggchannels.telegram.adapter.send_to_tmux", return_value=True),
        patch("ggchannels.telegram.adapter.send_key_tmux", return_value=True),
        patch(
            "ggchannels.telegram.adapter.extract_since_last_input",
            return_value=[],
        ),
        patch(
            "ggchannels.telegram.adapter.format_for_telegram",
            side_effect=lambda lines, max_chars=4000: "\n".join(lines),
        ),
        patch("ggchannels.telegram.adapter.get_dedup") as mock_get_dedup,
        patch("ggchannels.telegram.adapter.recorded_agent", lambda p: None),
        patch("ggchannels.telegram.adapter.window_agent_hint", lambda p: "kimi"),
        patch("ggchannels.telegram.adapter.validate_project", lambda p: None),
        patch("ggchannels.telegram.adapter._check_single_instance", return_value=True),
        patch("ggchannels.telegram.adapter.start_session", return_value=None),
        patch(
            "ggchannels.telegram.adapter.detect_state",
            return_value=AgentState.IDLE,
        ),
        patch(
            "ggchannels.telegram.adapter._state_file_for_token",
            lambda token: state_file,
        ),
        patch(
            "ggchannels.telegram.adapter._sent_log_file_for_token",
            lambda token: tmp_path / "sent-messages.jsonl",
        ),
    ):
        dedup = MagicMock()
        dedup.check_and_add.return_value = True
        mock_get_dedup.return_value = dedup

        from ggchannels.telegram.adapter import TelegramAdapter

        adapter = TelegramAdapter(
            token="test-token",
            default_project="gg-voice",
            cold_start_delay=0.0,
            poll_interval=999,
        )
        adapter.bot = MagicMock()
        adapter.bot.send_message = AsyncMock()
        yield adapter, tmp_path


@pytest.fixture
def record_delivery():
    """Record a delivered message so a chat counts as having history."""

    def _record(adapter, chat_id: int, project: str, ts: float) -> None:
        adapter._sent_log_file.write_text(
            json.dumps({"ts": ts, "chat_id": chat_id, "project": project, "text": "previous"})
            + "\n",
            encoding="utf-8",
        )

    return _record
