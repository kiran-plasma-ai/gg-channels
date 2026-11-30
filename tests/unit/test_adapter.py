"""Tests for TelegramAdapter /switch behavior and project routing."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import suppress
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import BadRequest, Conflict, NetworkError

import ggchannels.telegram.adapter as adapter_module
from ggchannels.core import AgentState
from ggchannels.telegram.adapter import (
    _DEAD_SESSION_CONFIRM_COUNT,
    TmuxCallTimeout,
    _tmux_call,
)

# adapter_fixture lives in conftest.py (shared with test_model_switch.py)


class TestSwitchBehavior:
    """Test /switch command and per-project routing."""

    @pytest.fixture
    def mock_core(self):
        """Mock all core imports used by adapter."""
        dedup = MagicMock()
        dedup.check_and_add = MagicMock(return_value=True)
        dedup.get_new_lines = MagicMock(return_value=[])
        return {
            "dedup": dedup,
            "capture_tmux": MagicMock(return_value=[]),
            "send_to_tmux": MagicMock(return_value=True),
            "extract_since_last_input": MagicMock(return_value=[]),
            "format_for_telegram": MagicMock(return_value=""),
        }

    @pytest.fixture
    def fresh_adapter(self, mock_core, tmp_path):
        """Create adapter with mocked dependencies and isolated state file."""
        state_file = tmp_path / "telegram-chats.json"
        with (
            patch(
                "ggchannels.telegram.adapter.capture_tmux", mock_core["capture_tmux"]
            ),
            patch(
                "ggchannels.telegram.adapter.send_to_tmux", mock_core["send_to_tmux"]
            ),
            patch(
                "ggchannels.telegram.adapter.extract_since_last_input",
                mock_core["extract_since_last_input"],
            ),
            patch(
                "ggchannels.telegram.adapter.format_for_telegram",
                mock_core["format_for_telegram"],
            ),
            patch("ggchannels.telegram.adapter.get_dedup", lambda: mock_core["dedup"]),
            patch("ggchannels.telegram.adapter.recorded_agent", lambda p: None),
            patch("ggchannels.telegram.adapter.window_agent_hint", lambda p: "kimi"),
            patch("ggchannels.telegram.adapter.validate_project", lambda p: None),
            patch(
                "ggchannels.telegram.adapter._check_single_instance", return_value=True
            ),
            patch("gg_core.list_sessions", return_value=["gg-manager", "gg-voice"]),
            patch("ggchannels.telegram.adapter.start_session", return_value=None),
            patch(
                "ggchannels.telegram.adapter.detect_state",
                return_value=MagicMock(name="IDLE"),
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
            from ggchannels.telegram.adapter import TelegramAdapter

            adapter = TelegramAdapter(
                token="test-token",
                default_project="gg-voice",
                cold_start_delay=0.0,
                poll_interval=999,
            )
            yield adapter, mock_core

    def test_default_project_is_gg_voice(self, fresh_adapter):
        """Adapter starts with configured default project."""
        adapter, _ = fresh_adapter
        assert adapter.default_project == "gg-voice"

    def test_get_chat_creates_state_with_default_project(self, fresh_adapter):
        """get_chat creates ChatState with adapter's default project."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = ["line1", "line2"]
        mocks["extract_since_last_input"].return_value = ["line1", "line2"]

        chat = adapter.get_chat(123)

        assert chat.chat_id == 123
        assert chat.project == "gg-voice"
        assert chat.agent == "kimi"
        assert 123 in adapter.chats

    def test_get_chat_creates_state_without_blocking_io(self, fresh_adapter):
        """get_chat creates state without doing blocking I/O."""
        adapter, mocks = fresh_adapter
        chat = adapter.get_chat(123)

        assert chat.chat_id == 123
        assert chat.project == "gg-voice"
        # Dedup seeding is now async via _seed_dedup, not in get_chat
        mocks["dedup"].check_and_add.assert_not_called()

    @pytest.mark.anyio
    async def test_seed_dedup_seeds_with_wire_response(
        self, fresh_adapter, tmp_path, record_delivery
    ):
        """_seed_dedup seeds dedup with wire response."""
        adapter, mocks = fresh_adapter
        fake_wire = tmp_path / "fake-wire.jsonl"
        fake_wire.write_text("{}")
        record_delivery(adapter, 123, "gg-voice", fake_wire.stat().st_mtime)
        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=fake_wire,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text_latest",
                return_value=["existing1", "existing2"],
            ),
        ):
            chat = adapter.get_chat(123)
            await adapter._seed_dedup(chat)

        assert mocks["dedup"].check_and_add.call_count == 2
        calls = mocks["dedup"].check_and_add.call_args_list
        assert calls[0][0] == ("123:gg-voice", "existing1")
        assert calls[1][0] == ("123:gg-voice", "existing2")

    def test_get_chat_same_chat_returns_existing(self, fresh_adapter):
        """get_chat with same chat_id returns existing state."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = []
        mocks["extract_since_last_input"].return_value = []

        chat1 = adapter.get_chat(123)
        mocks["capture_tmux"].return_value = ["new"]
        mocks["extract_since_last_input"].return_value = ["new"]

        chat2 = adapter.get_chat(123)

        assert chat1 is chat2

    @pytest.mark.anyio
    async def test_set_chat_project_switches_project(self, fresh_adapter):
        """set_chat_project switches chat to new project."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = []
        mocks["extract_since_last_input"].return_value = []

        adapter.get_chat(123)
        await adapter.set_chat_project(123, "gg-manager")

        chat = adapter.chats[123]
        assert chat.project == "gg-manager"
        assert chat.last_capture_index == 0

    @pytest.mark.anyio
    async def test_set_chat_project_switches_agent(self, fresh_adapter):
        """set_chat_project updates agent to match new project."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = []
        mocks["extract_since_last_input"].return_value = []

        adapter.get_chat(123)
        await adapter.set_chat_project(123, "gg-manager")

        assert adapter.chats[123].agent == "kimi"

    @pytest.mark.asyncio
    async def test_handle_switch_valid_project(self, fresh_adapter):
        """_handle_switch replies success and switches project."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = []
        mocks["extract_since_last_input"].return_value = []

        adapter.get_chat(123)

        update = MagicMock()
        update.effective_chat = MagicMock(id=123)
        update.message = MagicMock()
        update.message.reply_text = AsyncMock()

        context = MagicMock()
        context.args = ["gg-manager"]
        context.bot = MagicMock()
        context.bot.send_chat_action = AsyncMock()

        await adapter._handle_switch(update, context)

        update.message.reply_text.assert_called_once()
        call_text = update.message.reply_text.call_args[0][0]
        assert "gg-manager" in call_text
        assert adapter.chats[123].project == "gg-manager"

    @pytest.mark.asyncio
    async def test_handle_switch_no_args_replies_usage(self, fresh_adapter):
        """_handle_switch without args replies usage message."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = []
        mocks["extract_since_last_input"].return_value = []

        adapter.get_chat(123)

        update = MagicMock()
        update.effective_chat = MagicMock(id=123)
        update.message = MagicMock()
        update.message.reply_text = AsyncMock()

        context = MagicMock()
        context.args = []

        await adapter._handle_switch(update, context)

        update.message.reply_text.assert_called_once()
        assert "Usage" in update.message.reply_text.call_args[0][0]
        # Project unchanged
        assert adapter.chats[123].project == "gg-voice"

    @pytest.mark.asyncio
    async def test_handle_switch_invalid_project_replies_error(self, fresh_adapter):
        """_handle_switch with invalid project replies error."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = []
        mocks["extract_since_last_input"].return_value = []

        adapter.get_chat(123)

        update = MagicMock()
        update.effective_chat = MagicMock(id=123)
        update.message = MagicMock()
        update.message.reply_text = AsyncMock()

        context = MagicMock()
        context.args = ["invalid-name"]

        with patch(
            "ggchannels.telegram.adapter.validate_project",
            side_effect=Exception("Invalid"),
        ):
            await adapter._handle_switch(update, context)

        update.message.reply_text.assert_called_once()
        assert "Invalid" in update.message.reply_text.call_args[0][0]
        # Project unchanged
        assert adapter.chats[123].project == "gg-voice"

    @pytest.mark.asyncio
    async def test_handle_message_sends_to_current_project(self, fresh_adapter):
        """_handle_message sends to chat's current project, not default."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = []
        mocks["extract_since_last_input"].return_value = []

        adapter.get_chat(123)
        await adapter.set_chat_project(123, "gg-manager")

        update = MagicMock()
        update.effective_chat = MagicMock(id=123)
        update.message = MagicMock(text="hello")
        update.message.reply_text = AsyncMock()

        context = MagicMock()
        context.bot = MagicMock()
        context.bot.send_chat_action = AsyncMock()

        await adapter._handle_message(update, context)

        mocks["send_to_tmux"].assert_called_once()
        call_args = mocks["send_to_tmux"].call_args[0]
        assert call_args[0] == "gg-manager"
        assert "hello" in call_args[1]


class TestDedupPerProject:
    """Test that dedup keys are scoped per project."""

    @pytest.fixture
    def mock_dedup(self):
        dedup = MagicMock()
        dedup.check_and_add = MagicMock(return_value=True)
        return dedup

    @pytest.fixture
    def adapter_with_dedup(self, mock_dedup):
        with (
            patch("ggchannels.telegram.adapter.capture_tmux") as capture,
            patch("ggchannels.telegram.adapter.send_to_tmux", return_value=True),
            patch("ggchannels.telegram.adapter.extract_since_last_input") as extract,
            patch("ggchannels.telegram.adapter.format_for_telegram") as fmt,
            patch("ggchannels.telegram.adapter.get_dedup", return_value=mock_dedup),
            patch("ggchannels.telegram.adapter.recorded_agent", lambda p: None),
            patch("ggchannels.telegram.adapter.window_agent_hint", return_value="kimi"),
            patch("ggchannels.telegram.adapter.validate_project"),
            patch(
                "ggchannels.telegram.adapter._check_single_instance", return_value=True
            ),
            patch("gg_core.list_sessions", return_value=["gg-manager", "gg-voice"]),
            patch("ggchannels.telegram.adapter.start_session", return_value=None),
            patch(
                "ggchannels.telegram.adapter.detect_state",
                return_value=MagicMock(name="IDLE"),
            ),
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
        ):
            from ggchannels.telegram.adapter import TelegramAdapter

            capture.return_value = []
            extract.return_value = []
            fmt.return_value = ""

            adapter = TelegramAdapter(
                token="test-token",
                default_project="gg-voice",
                cold_start_delay=0.0,
                poll_interval=999,
            )
            yield adapter, mock_dedup, capture, extract, fmt

    def test_dedup_keys_match_project_name(self, adapter_with_dedup):
        """Dedup uses project name as session key."""
        adapter, mock_dedup, _, _, _ = adapter_with_dedup

        adapter.get_chat(123)
        calls = mock_dedup.check_and_add.call_args_list

        for call in calls:
            session_key = call[0][0]
            assert session_key == "gg-voice"

    @pytest.mark.asyncio
    async def test_poll_chat_uses_chat_project_dedup_key(self, adapter_with_dedup):
        """_poll_chat calls dedup with chat.project, not default project."""
        adapter, mock_dedup, capture, extract, fmt = adapter_with_dedup

        adapter.get_chat(123)  # project = gg-voice
        mock_dedup.check_and_add.reset_mock()

        # Switch to gg-manager
        await adapter.set_chat_project(123, "gg-manager")

        capture.return_value = ["new response"]
        extract.return_value = ["new response"]
        fmt.return_value = "new response"
        mock_dedup.check_and_add.return_value = True

        adapter.bot = MagicMock()
        adapter.bot.send_message = AsyncMock()

        # tmux fallback is used when waiting_since is set and no wire file exists
        adapter.chats[123].waiting_since = time.time()

        await adapter._poll_chat(123)

        # Dedup must be scoped to this chat and its current project
        all_keys = [call[0][0] for call in mock_dedup.check_and_add.call_args_list]
        assert all(k == "123:gg-manager" for k in all_keys), (
            f"Expected all dedup keys to be '123:gg-manager', got {all_keys}"
        )

    @pytest.mark.asyncio
    async def test_switch_then_poll_does_not_miss_response(self, adapter_with_dedup):
        """After switch, polling captures content from new project.

        Bug: if dedup was seeded with gg-voice content, and the dedup singleton
        was shared incorrectly, gg-manager content might be filtered out.
        This test verifies the dedup key switch works correctly.
        """
        adapter, mock_dedup, capture, extract, fmt = adapter_with_dedup

        # Simulate starting with gg-voice (seeds dedup)
        adapter.get_chat(123)  # dedup seeded for gg-voice
        mock_dedup.check_and_add.reset_mock()

        # User switches to gg-manager
        await adapter.set_chat_project(123, "gg-manager")

        # Agent responds in gg-manager
        capture.return_value = ["agent: working on task"]
        extract.return_value = ["agent: working on task"]
        fmt.return_value = "agent: working on task"
        mock_dedup.check_and_add.return_value = True  # First time seen

        adapter.bot = MagicMock()
        adapter.bot.send_message = AsyncMock()

        # Simulate that we sent a message and are waiting for a response
        adapter.chats[123].waiting_since = time.time()

        await adapter._poll_chat(123)

        # Dedup key must follow the chat into the new project
        all_keys = [call[0][0] for call in mock_dedup.check_and_add.call_args_list]
        assert all(k == "123:gg-manager" for k in all_keys), (
            f"Dedup key wrong after switch: {all_keys}"
        )

        # Bot must have sent the response
        adapter.bot.send_message.assert_called_once()
        assert "working on task" in adapter.bot.send_message.call_args[1]["text"]


class TestSendToTmux:
    """Test message sending to tmux sessions."""

    @pytest.fixture
    def adapter_with_mocks(self):
        with (
            patch("ggchannels.telegram.adapter.capture_tmux", return_value=[]),
            patch("ggchannels.telegram.adapter.send_to_tmux") as send,
            patch(
                "ggchannels.telegram.adapter.extract_since_last_input", return_value=[]
            ),
            patch("ggchannels.telegram.adapter.format_for_telegram", return_value=""),
            patch(
                "ggchannels.telegram.adapter.get_dedup",
                return_value=MagicMock(check_and_add=MagicMock(return_value=True)),
            ),
            patch("ggchannels.telegram.adapter.recorded_agent", lambda p: None),
            patch("ggchannels.telegram.adapter.window_agent_hint", return_value="kimi"),
            patch("ggchannels.telegram.adapter.validate_project"),
            patch(
                "ggchannels.telegram.adapter._check_single_instance", return_value=True
            ),
            patch("gg_core.list_sessions", return_value=["gg-manager", "gg-voice"]),
        ):
            from ggchannels.telegram.adapter import TelegramAdapter

            adapter = TelegramAdapter(token="test-token", cold_start_delay=0.0)
            yield adapter, send

    @pytest.mark.asyncio
    async def test_send_to_tmux_called_with_project(self, adapter_with_mocks):
        """_send_to_tmux is called with chat's current project."""
        adapter, mock_send = adapter_with_mocks
        mock_send.return_value = True

        adapter.get_chat(456)
        await adapter.set_chat_project(456, "gg-manager")  # async now

        update = MagicMock()
        update.effective_chat = MagicMock(id=456)
        update.message = MagicMock(text="do something")
        update.message.reply_text = AsyncMock()
        context = MagicMock()
        context.bot = MagicMock()
        context.bot.send_chat_action = AsyncMock()

        await adapter._handle_message(update, context)

        mock_send.assert_called_once_with("gg-manager", "do something")

    @pytest.mark.asyncio
    async def test_send_to_tmux_failure_replies_error(self, adapter_with_mocks):
        """Failed send_to_tmux replies with error message."""
        adapter, mock_send = adapter_with_mocks
        mock_send.return_value = False

        adapter.get_chat(456)

        update = MagicMock()
        update.effective_chat = MagicMock(id=456)
        update.message = MagicMock(text="hello")
        update.message.reply_text = AsyncMock()
        context = MagicMock()
        context.bot = MagicMock()
        context.bot.send_chat_action = AsyncMock()

        await adapter._handle_message(update, context)

        update.message.reply_text.assert_called_once()
        assert "Failed" in update.message.reply_text.call_args[0][0]


class TestClearCommand:
    """Test /clear command behavior."""

    @pytest.mark.asyncio
    async def test_handle_clear_sends_clear_and_resets_caches(self, adapter_fixture):
        """_handle_clear sends /clear, resets dedup and wire readers."""
        from ggchannels.telegram import adapter as adapter_module

        adapter, tmp_path = adapter_fixture
        adapter.get_chat(789)

        with (
            patch(
                "ggchannels.telegram.adapter.send_to_tmux", return_value=True
            ) as mock_send,
            patch("ggchannels.telegram.adapter.get_dedup") as mock_get_dedup,
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=tmp_path / "wire.jsonl",
            ),
        ):
            dedup = MagicMock()
            mock_get_dedup.return_value = dedup
            wire_key = str(tmp_path / "wire.jsonl")
            adapter_module._wire_readers[wire_key] = MagicMock()
            adapter_module._wire_state_readers[wire_key] = MagicMock()

            update = MagicMock()
            update.effective_chat = MagicMock(id=789)
            update.message = MagicMock()
            update.message.reply_text = AsyncMock()
            context = MagicMock()

            try:
                await adapter._handle_clear(update, context)

                mock_send.assert_called_once_with("gg-voice", "/clear")
                dedup.reset.assert_called_once_with("789:gg-voice")
                assert wire_key not in adapter_module._wire_readers
                assert wire_key not in adapter_module._wire_state_readers
                update.message.reply_text.assert_called_once()
                assert "Cleared" in update.message.reply_text.call_args[0][0]
            finally:
                adapter_module._wire_readers.pop(wire_key, None)
                adapter_module._wire_state_readers.pop(wire_key, None)

    @pytest.mark.asyncio
    async def test_handle_clear_dead_session_replies_error(self, adapter_fixture):
        """_handle_clear replies error when session is dead."""
        adapter, _ = adapter_fixture
        chat = adapter.get_chat(790)
        chat.session_dead = True

        update = MagicMock()
        update.effective_chat = MagicMock(id=790)
        update.message = MagicMock()
        update.message.reply_text = AsyncMock()
        context = MagicMock()

        await adapter._handle_clear(update, context)

        update.message.reply_text.assert_called_once()
        assert "not running" in update.message.reply_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_handle_clear_failure_replies_error(self, adapter_fixture):
        """_handle_clear replies error when send_to_tmux fails."""
        adapter, _ = adapter_fixture
        adapter.get_chat(791)

        with patch(
            "ggchannels.telegram.adapter.send_to_tmux", return_value=False
        ) as mock_send:
            update = MagicMock()
            update.effective_chat = MagicMock(id=791)
            update.message = MagicMock()
            update.message.reply_text = AsyncMock()
            context = MagicMock()

            await adapter._handle_clear(update, context)

            mock_send.assert_called_once_with("gg-voice", "/clear")
            update.message.reply_text.assert_called_once()
            assert "Failed" in update.message.reply_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_handle_clear_invalid_project_replies_error(self, adapter_fixture):
        """_handle_clear replies error for an invalid project name."""
        from gg_core._errors import ValidationError

        adapter, _ = adapter_fixture
        chat = adapter.get_chat(792)
        chat.project = "bad;name"

        def real_validate(name):
            if ";" in name:
                raise ValidationError("invalid character")

        with (
            patch("ggchannels.telegram.adapter.send_to_tmux") as mock_send,
            patch(
                "ggchannels.telegram.adapter.validate_project",
                side_effect=real_validate,
            ),
        ):
            update = MagicMock()
            update.effective_chat = MagicMock(id=792)
            update.message = MagicMock()
            update.message.reply_text = AsyncMock()
            context = MagicMock()

            await adapter._handle_clear(update, context)

            mock_send.assert_not_called()
            update.message.reply_text.assert_called_once()
            assert "Invalid project name" in update.message.reply_text.call_args[0][0]


class TestFileUpload:
    """Test document and photo upload handlers."""

    @pytest.fixture
    def adapter_with_upload(self):
        with (
            patch("ggchannels.telegram.adapter.capture_tmux", return_value=[]),
            patch(
                "ggchannels.telegram.adapter.send_to_tmux", return_value=True
            ) as send,
            patch(
                "ggchannels.telegram.adapter.extract_since_last_input", return_value=[]
            ),
            patch("ggchannels.telegram.adapter.format_for_telegram", return_value=""),
            patch(
                "ggchannels.telegram.adapter.get_dedup",
                return_value=MagicMock(check_and_add=MagicMock(return_value=True)),
            ),
            patch("ggchannels.telegram.adapter.recorded_agent", lambda p: None),
            patch("ggchannels.telegram.adapter.window_agent_hint", return_value="kimi"),
            patch("ggchannels.telegram.adapter.validate_project"),
            patch(
                "ggchannels.telegram.adapter._check_single_instance", return_value=True
            ),
            patch("ggchannels.telegram.adapter.scan_file"),  # Mock security scan
            patch(
                "ggchannels.telegram.adapter.list_sessions",
                return_value=["gg-manager", "gg-voice"],
            ),
        ):
            from ggchannels.telegram.adapter import TelegramAdapter

            adapter = TelegramAdapter(token="test-token", cold_start_delay=0.0)
            yield adapter, send

    def test_sanitize_filename_strips_path_traversal(self, adapter_with_upload):
        """_sanitize_filename removes directory components."""
        adapter, _ = adapter_with_upload
        assert adapter._sanitize_filename("../../etc/passwd") == "passwd"

    def test_sanitize_filename_replaces_special_chars(self, adapter_with_upload):
        """_sanitize_filename replaces unsafe characters with underscores."""
        adapter, _ = adapter_with_upload
        assert adapter._sanitize_filename("file:name?.txt") == "file_name_.txt"

    def test_sanitize_filename_limits_length(self, adapter_with_upload):
        """_sanitize_filename truncates very long names while preserving extension."""
        adapter, _ = adapter_with_upload
        long_name = "a" * 200 + ".py"
        result = adapter._sanitize_filename(long_name)
        assert len(result) <= 128
        assert result.endswith(".py")

    def test_sanitize_filename_empty_returns_default(self, adapter_with_upload):
        """_sanitize_filename returns 'upload' for empty input."""
        adapter, _ = adapter_with_upload
        assert adapter._sanitize_filename("") == "upload"

    @pytest.mark.asyncio
    async def test_handle_document_no_session_replies_error(self, adapter_with_upload):
        """_handle_document replies error when project session not found."""
        adapter, _ = adapter_with_upload
        adapter.get_chat(123)

        with patch("ggchannels.telegram.adapter.get_project_path", return_value=None):
            update = MagicMock()
            update.effective_chat = MagicMock(id=123)
            update.message = MagicMock()
            update.message.document = MagicMock(
                file_id="file1", file_name="test.txt", file_size=100
            )
            update.message.reply_text = AsyncMock()

            await adapter._handle_document(update, MagicMock())

            update.message.reply_text.assert_called_once()
            assert "Cannot find session" in update.message.reply_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_handle_document_oversized_replies_error(self, adapter_with_upload):
        """_handle_document rejects files larger than 20 MB."""
        adapter, _ = adapter_with_upload
        adapter.get_chat(123)

        update = MagicMock()
        update.effective_chat = MagicMock(id=123)
        update.message = MagicMock()
        update.message.document = MagicMock(
            file_id="file1", file_name="big.bin", file_size=25 * 1024 * 1024
        )
        update.message.reply_text = AsyncMock()

        await adapter._handle_document(update, MagicMock())

        update.message.reply_text.assert_called_once()
        assert "too large" in update.message.reply_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_handle_document_success_sends_to_tmux(
        self, adapter_with_upload, tmp_path
    ):
        """_handle_document downloads file and notifies tmux session."""
        adapter, mock_send = adapter_with_upload
        adapter.get_chat(123)

        with (
            patch("ggchannels.core.get_project_path", return_value=tmp_path),
            patch("ggchannels.core.send_to_tmux", mock_send),
        ):
            mock_file = AsyncMock()
            mock_file.download_to_drive = AsyncMock()

            update = MagicMock()
            update.effective_chat = MagicMock(id=123)
            update.message = MagicMock()
            update.message.document = MagicMock(
                file_id="file1", file_name="code.py", file_size=100
            )
            update.message.caption = None
            update.message.reply_text = AsyncMock()

            context = MagicMock()
            context.bot = MagicMock()
            context.bot.get_file = AsyncMock(return_value=mock_file)

            await adapter._handle_document(update, context)

            context.bot.get_file.assert_called_once_with("file1")
            mock_file.download_to_drive.assert_called_once()
            mock_send.assert_called_once()
            assert "uploaded file" in mock_send.call_args[0][1]
            update.message.reply_text.assert_called_once()

    @pytest.mark.asyncio
    async def test_handle_photo_success_sends_to_tmux(
        self, adapter_with_upload, tmp_path
    ):
        """_handle_photo downloads photo and notifies tmux session."""
        adapter, mock_send = adapter_with_upload
        adapter.get_chat(123)

        with (
            patch("ggchannels.core.get_project_path", return_value=tmp_path),
            patch("ggchannels.core.send_to_tmux", mock_send),
        ):
            mock_file = AsyncMock()
            mock_file.download_to_drive = AsyncMock()

            update = MagicMock()
            update.effective_chat = MagicMock(id=123)
            update.message = MagicMock()
            photo = MagicMock(file_id="photo1", file_unique_id="uniq1", file_size=100)
            update.message.photo = [photo]
            update.message.caption = None
            update.message.reply_text = AsyncMock()

            context = MagicMock()
            context.bot = MagicMock()
            context.bot.get_file = AsyncMock(return_value=mock_file)

            await adapter._handle_photo(update, context)

            context.bot.get_file.assert_called_once_with("photo1")
            mock_file.download_to_drive.assert_called_once()
            mock_send.assert_called_once()
            assert "photo" in mock_send.call_args[0][1].lower()
            update.message.reply_text.assert_called_once()

    @pytest.mark.asyncio
    async def test_handle_document_with_caption_sends_caption_to_tmux(
        self, adapter_with_upload, tmp_path
    ):
        """_handle_document forwards caption text to tmux alongside file."""
        adapter, mock_send = adapter_with_upload
        adapter.get_chat(123)

        with (
            patch("ggchannels.core.get_project_path", return_value=tmp_path),
            patch("ggchannels.core.send_to_tmux", mock_send),
        ):
            mock_file = AsyncMock()
            mock_file.download_to_drive = AsyncMock()

            update = MagicMock()
            update.effective_chat = MagicMock(id=123)
            update.message = MagicMock()
            update.message.document = MagicMock(
                file_id="file1", file_name="code.py", file_size=100
            )
            update.message.caption = "fix this bug"
            update.message.reply_text = AsyncMock()

            context = MagicMock()
            context.bot = MagicMock()
            context.bot.get_file = AsyncMock(return_value=mock_file)

            await adapter._handle_document(update, context)

            # Caption and upload notification combined in one message
            mock_send.assert_called_once()
            sent_msg = mock_send.call_args[0][1]
            assert "fix this bug" in sent_msg
            assert "uploaded file" in sent_msg

    @pytest.mark.asyncio
    async def test_handle_photo_with_caption_sends_caption_to_tmux(
        self, adapter_with_upload, tmp_path
    ):
        """_handle_photo forwards caption text to tmux alongside photo."""
        adapter, mock_send = adapter_with_upload
        adapter.get_chat(123)

        with (
            patch("ggchannels.core.get_project_path", return_value=tmp_path),
            patch("ggchannels.core.send_to_tmux", mock_send),
        ):
            mock_file = AsyncMock()
            mock_file.download_to_drive = AsyncMock()

            update = MagicMock()
            update.effective_chat = MagicMock(id=123)
            update.message = MagicMock()
            photo = MagicMock(file_id="photo1", file_unique_id="uniq1", file_size=100)
            update.message.photo = [photo]
            update.message.caption = "see the error here"
            update.message.reply_text = AsyncMock()

            context = MagicMock()
            context.bot = MagicMock()
            context.bot.get_file = AsyncMock(return_value=mock_file)

            await adapter._handle_photo(update, context)

            # Caption and upload notification combined in one message
            mock_send.assert_called_once()
            sent_msg = mock_send.call_args[0][1]
            assert "see the error here" in sent_msg
            assert "photo" in sent_msg.lower()


class TestSendGeneratedFiles:
    """Agent-created files sent to the chat must carry a real filename so
    Telegram reports text/markdown etc. instead of application/octet-stream."""

    @pytest.mark.asyncio
    async def test_send_document_uses_real_filename(self, adapter_fixture, tmp_path):
        """send_document is called with filename set (mimetype guessable)."""
        adapter, _ = adapter_fixture
        chat = adapter.get_chat(123)
        src = tmp_path / "report.md"
        src.write_text("# Report\n\ncontent\n", encoding="utf-8")

        with (
            patch(
                "ggchannels.telegram.adapter.get_project_path",
                return_value=tmp_path,
            ),
            patch(
                "ggchannels.telegram.adapter.detect_created_files",
                return_value=[src],
            ),
            patch("ggchannels.telegram.adapter.scan_file"),
            patch.object(adapter.bot, "send_document", new=AsyncMock()) as mock_send,
        ):
            await adapter._send_files_if_any(123, chat, ["# Report"])

        mock_send.assert_called_once()
        kwargs = mock_send.call_args.kwargs
        assert kwargs.get("filename") == "report.md"
        assert b"# Report" in kwargs["document"]
        assert chat.files_sent and "report.md" in str(list(chat.files_sent))

    @pytest.mark.asyncio
    async def test_duplicate_files_not_resent(self, adapter_fixture, tmp_path):
        """A file already sent is skipped on subsequent polls."""
        adapter, _ = adapter_fixture
        chat = adapter.get_chat(123)
        src = tmp_path / "note.txt"
        src.write_text("hi", encoding="utf-8")
        chat.mark_file_sent(str(src))

        with (
            patch(
                "ggchannels.telegram.adapter.get_project_path",
                return_value=tmp_path,
            ),
            patch(
                "ggchannels.telegram.adapter.detect_created_files",
                return_value=[src],
            ),
            patch("ggchannels.telegram.adapter.scan_file"),
            patch.object(adapter.bot, "send_document", new=AsyncMock()) as mock_send,
        ):
            await adapter._send_files_if_any(123, chat, ["hi"])

        mock_send.assert_not_called()


class TestJcodePollDelivery:
    """The polling loop must deliver a jcode transcript reply."""

    @staticmethod
    def _messages(text: str) -> list[dict]:
        return [
            {"id": "u1", "role": "user", "content": [{"type": "text", "text": "hi"}]},
            {
                "id": "a1",
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
            },
        ]

    @pytest.mark.asyncio
    async def test_poll_sends_jcode_reply(self, adapter_fixture, monkeypatch):
        adapter, tmp_path = adapter_fixture
        session = tmp_path / "session.json"
        session.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(
            adapter_module,
            "_structured_transcript",
            lambda project, agent=None: (session, "jcode-session"),
        )
        monkeypatch.setattr(
            adapter_module, "_jcode_messages", lambda path: self._messages("All done.")
        )
        monkeypatch.setattr(
            adapter_module,
            "_detect_wire_state",
            lambda project, agent=None: AgentState.IDLE,
        )
        adapter_module._jcode_readers.clear()

        chat = adapter.get_chat(123)
        chat.project = "proj"
        chat.agent = "jcode"
        chat.last_message = 0

        await adapter._poll_chat(123)

        adapter.bot.send_message.assert_awaited_once()
        assert "All done." in adapter.bot.send_message.await_args.kwargs["text"]
        assert chat.outgoing_text is None

    @pytest.mark.asyncio
    async def test_long_reply_is_split_into_messages(
        self, adapter_fixture, monkeypatch
    ):
        adapter, tmp_path = adapter_fixture
        session = tmp_path / "session.json"
        session.write_text("{}", encoding="utf-8")
        long_text = "\n".join(f"line {i:04d} " + "x" * 100 for i in range(120))
        monkeypatch.setattr(
            adapter_module,
            "_structured_transcript",
            lambda project, agent=None: (session, "jcode-session"),
        )
        monkeypatch.setattr(
            adapter_module,
            "_jcode_messages",
            lambda path: self._messages(long_text),
        )
        monkeypatch.setattr(
            adapter_module,
            "_detect_wire_state",
            lambda project, agent=None: AgentState.IDLE,
        )
        adapter_module._jcode_readers.clear()

        chat = adapter.get_chat(123)
        chat.project = "proj"
        chat.agent = "jcode"
        chat.last_message = 0

        await adapter._poll_chat(123)

        calls = adapter.bot.send_message.await_args_list
        assert len(calls) >= 3
        assert all(len(call.kwargs["text"]) <= 3900 for call in calls)
        assert "line 0119" in calls[-1].kwargs["text"]

    @pytest.mark.asyncio
    async def test_delivery_persists_message_count(self, adapter_fixture, monkeypatch):
        adapter, tmp_path = adapter_fixture
        session = tmp_path / "session.json"
        session.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(
            adapter_module,
            "_structured_transcript",
            lambda project, agent=None: (session, "jcode-session"),
        )
        monkeypatch.setattr(
            adapter_module, "_jcode_messages", lambda path: self._messages("Done.")
        )
        monkeypatch.setattr(
            adapter_module,
            "_detect_wire_state",
            lambda project, agent=None: AgentState.IDLE,
        )
        adapter_module._jcode_readers.clear()

        chat = adapter.get_chat(123)
        chat.project = "proj"
        chat.agent = "jcode"
        chat.last_message = 0

        await adapter._poll_chat(123)

        assert chat.messages_sent == 1
        saved = json.loads(adapter._state_file.read_text(encoding="utf-8"))
        assert saved[0]["messages_sent"] == 1


class TestPollChatQueue:
    """Test that _poll_chat queues wire text/questions across rate-limited polls."""

    @pytest.mark.asyncio
    async def test_queues_text_and_question_when_rate_limited(self, adapter_fixture):
        """New text and a pending question are queued when rate limit is active."""
        adapter, tmp_path = adapter_fixture
        fake_wire = tmp_path / "fake-wire.jsonl"
        fake_wire.write_text("{}")

        question = MagicMock()
        question.text = "What next?"
        question.question_uuid = "q-1"
        question.reply_markup = None

        chat = adapter.get_chat(123)
        chat.last_message = time.time()  # active rate limit

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=fake_wire,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                return_value=["agent response"],
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_pending_question",
                return_value=question,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)

        assert chat.outgoing_text == ["agent response"]
        assert chat.outgoing_question is question
        adapter.bot.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_flushes_queued_items_when_rate_limit_cleared(self, adapter_fixture):
        """Queued text is sent on the next poll after the rate limit clears."""
        adapter, tmp_path = adapter_fixture
        fake_wire = tmp_path / "fake-wire.jsonl"
        fake_wire.write_text("{}")

        question = MagicMock()
        question.text = "What next?"
        question.question_uuid = "q-1"
        question.reply_markup = None

        chat = adapter.get_chat(123)
        chat.last_message = time.time()

        text_calls = 0
        question_calls = 0

        def extract_text(_wire_path, _scope=""):
            nonlocal text_calls
            text_calls += 1
            return ["agent response"] if text_calls == 1 else []

        def extract_question(_wire_path, _scope=""):
            nonlocal question_calls
            question_calls += 1
            return question if question_calls == 1 else None

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=fake_wire,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                side_effect=extract_text,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_pending_question",
                side_effect=extract_question,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)
            chat.last_message = 0
            await adapter._poll_chat(123)

        calls = adapter.bot.send_message.call_args_list
        assert len(calls) == 1
        assert calls[0].kwargs["text"] == "agent response"
        assert chat.outgoing_text is None
        assert chat.outgoing_question is question

    @pytest.mark.asyncio
    async def test_flushes_question_after_text(self, adapter_fixture):
        """After text is flushed, the queued question is sent on the following poll."""
        adapter, tmp_path = adapter_fixture
        fake_wire = tmp_path / "fake-wire.jsonl"
        fake_wire.write_text("{}")

        question = MagicMock()
        question.text = "What next?"
        question.question_uuid = "q-1"
        question.reply_markup = None

        chat = adapter.get_chat(123)
        chat.last_message = time.time()

        text_calls = 0
        question_calls = 0

        def extract_text(_wire_path, _scope=""):
            nonlocal text_calls
            text_calls += 1
            return ["agent response"] if text_calls == 1 else []

        def extract_question(_wire_path, _scope=""):
            nonlocal question_calls
            question_calls += 1
            return question if question_calls == 1 else None

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=fake_wire,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                side_effect=extract_text,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_pending_question",
                side_effect=extract_question,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)
            chat.last_message = 0
            await adapter._poll_chat(123)
            chat.last_message = 0
            await adapter._poll_chat(123)

        calls = adapter.bot.send_message.call_args_list
        assert len(calls) == 2
        assert calls[0].kwargs["text"] == "agent response"
        assert calls[1].kwargs["text"] == "What next?"
        assert chat.outgoing_text is None
        assert chat.outgoing_question is None


class TestQuotaNotification:
    """Quota-error detection: notify once while waiting, reset on new input."""

    QUOTA_TEXT = "Error: [provider.auth_error] 403 You've reached your weekly (7-day) usage limit."

    @pytest.fixture
    def quota_chat(self, adapter_fixture):
        """Adapter + chat waiting on an agent response."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.waiting_since = time.time()
        return adapter, chat

    @pytest.mark.asyncio
    async def test_notifies_once_when_quota_detected(self, quota_chat):
        """A quota error in captured output is reported to the user once."""
        adapter, chat = quota_chat

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[self.QUOTA_TEXT],
            ),
        ):
            await adapter._poll_chat(123)

        assert chat.quota_notified is True
        assert adapter.bot.send_message.call_count >= 1
        quota_calls = [
            c
            for c in adapter.bot.send_message.call_args_list
            if "Quota limit" in c.kwargs["text"]
        ]
        assert quota_calls, "expected a quota-limit message"
        assert "weekly" in quota_calls[0].kwargs["text"]

    @pytest.mark.asyncio
    async def test_does_not_duplicate_quota_message(self, quota_chat):
        """Once notified, the same quota error is not re-sent on later polls."""
        adapter, chat = quota_chat

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[self.QUOTA_TEXT],
            ),
        ):
            await adapter._poll_chat(123)
            chat.last_quota_check = 0  # force recheck on next poll
            await adapter._poll_chat(123)

        quota_calls = [
            c
            for c in adapter.bot.send_message.call_args_list
            if "Quota limit" in c.kwargs["text"]
        ]
        assert len(quota_calls) == 1

    @pytest.mark.asyncio
    async def test_quota_not_flagged_when_agent_idle_and_no_wait(self, adapter_fixture):
        """Stale quota text without a pending message must not notify."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        # chat.waiting_since is None (no pending message)
        adapter.bot.send_message.reset_mock()

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[self.QUOTA_TEXT],
            ),
        ):
            await adapter._poll_chat(123)

        assert chat.quota_notified is False
        assert adapter.bot.send_message.call_count == 0

    @pytest.mark.asyncio
    async def test_wire_failed_turn_notifies(self, quota_chat, tmp_path):
        """A fresh wire turn.ended with a quota failure notifies the user."""
        adapter, chat = quota_chat
        wire = tmp_path / "wire.jsonl"
        after = int(time.time() * 1000)
        wire.write_text(
            json.dumps(
                {
                    "type": "turn.ended",
                    "reason": "failed",
                    "time": after + 5000,
                    "error": {
                        "code": "provider.auth_error",
                        "message": "403 You've reached your weekly (7-day) usage limit. "
                        "Your quota will reset when the current 7-day window ends.",
                        "details": {"statusCode": 403},
                    },
                }
            )
            + "\n"
        )

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=wire,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                return_value=[],
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[],
            ),
        ):
            await adapter._poll_chat(123)

        assert chat.quota_notified is True
        quota_calls = [
            c
            for c in adapter.bot.send_message.call_args_list
            if "Quota limit" in c.kwargs["text"]
        ]
        assert quota_calls, "expected a quota-limit message"
        assert "weekly" in quota_calls[0].kwargs["text"]

    @pytest.mark.asyncio
    async def test_wire_completed_turn_no_notification(self, quota_chat, tmp_path):
        """A completed wire turn (model switch) must not notify quota."""
        adapter, chat = quota_chat
        wire = tmp_path / "wire.jsonl"
        after = int(time.time() * 1000)
        wire.write_text(
            json.dumps(
                {"type": "turn.ended", "reason": "completed", "time": after + 5000}
            )
            + "\n"
        )

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=wire,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                return_value=[],
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[],
            ),
        ):
            await adapter._poll_chat(123)

        assert chat.quota_notified is False
        assert adapter.bot.send_message.call_count == 0

    @pytest.mark.asyncio
    async def test_wire_stale_failure_no_notification(self, quota_chat, tmp_path):
        """An old wire failure before the pending message must not notify."""
        adapter, chat = quota_chat
        wire = tmp_path / "wire.jsonl"
        before = int(chat.waiting_since * 1000) - 60000  # older than the message
        wire.write_text(
            json.dumps(
                {
                    "type": "turn.ended",
                    "reason": "failed",
                    "time": before,
                    "error": {
                        "code": "provider.auth_error",
                        "message": "403 You've reached your weekly usage limit.",
                        "details": {"statusCode": 403},
                    },
                }
            )
            + "\n"
        )

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=wire,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                return_value=[],
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[],
            ),
        ):
            await adapter._poll_chat(123)

        assert chat.quota_notified is False
        assert adapter.bot.send_message.call_count == 0

    @pytest.mark.asyncio
    async def test_wire_failure_retried_after_send_error(self, quota_chat, tmp_path):
        """A failed Telegram send keeps the alert pending for retry."""
        adapter, chat = quota_chat
        wire = tmp_path / "wire.jsonl"
        after = int(time.time() * 1000)
        wire.write_text(
            json.dumps(
                {
                    "type": "turn.ended",
                    "reason": "failed",
                    "time": after + 5000,
                    "error": {
                        "code": "provider.auth_error",
                        "message": "403 You've reached your weekly usage limit.",
                        "details": {"statusCode": 403},
                    },
                }
            )
            + "\n"
        )

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=wire,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                return_value=[],
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[],
            ),
        ):
            # First poll: send fails.
            adapter.bot.send_message.side_effect = TimeoutError("boom")
            await adapter._poll_chat(123)
            assert chat.quota_notified is False  # not marked sent
            assert chat.pending_quota_error is not None  # kept for retry

            # Second poll: send succeeds, pending cleared, no re-detection
            # needed because the error was already consumed.
            adapter.bot.send_message.side_effect = None
            chat.last_quota_check = 0  # force recheck
            await adapter._poll_chat(123)

        assert chat.quota_notified is True
        assert chat.pending_quota_error is None
        quota_calls = [
            c
            for c in adapter.bot.send_message.call_args_list
            if "Quota limit" in c.kwargs["text"]
        ]
        # Attempt 1 raised (recorded but failed); attempt 2 succeeded.
        assert len(quota_calls) == 2

    @pytest.mark.asyncio
    async def test_wire_failure_notifies_again_after_new_message(
        self, quota_chat, tmp_path
    ):
        """After the user sends a new message, a fresh failure notifies again."""
        adapter, chat = quota_chat
        wire = tmp_path / "wire.jsonl"
        after = int(time.time() * 1000)
        wire.write_text(
            json.dumps(
                {
                    "type": "turn.ended",
                    "reason": "failed",
                    "time": after + 5000,
                    "error": {
                        "code": "provider.auth_error",
                        "message": "403 You've reached your weekly usage limit.",
                        "details": {"statusCode": 403},
                    },
                }
            )
            + "\n"
        )

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=wire,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                return_value=[],
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[],
            ),
        ):
            await adapter._poll_chat(123)  # first failure notifies
            assert chat.quota_notified is True

            # New user message resets the flag and advances the wait window.
            chat.quota_notified = False
            chat.last_quota_check = None
            chat.waiting_since = time.time()

            # A second, newer failure lands in the wire.
            newer = int(time.time() * 1000)
            with open(wire, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "type": "turn.ended",
                            "reason": "failed",
                            "time": newer + 5000,
                            "error": {
                                "code": "provider.auth_error",
                                "message": "403 usage limit reached again.",
                                "details": {"statusCode": 403},
                            },
                        }
                    )
                    + "\n"
                )

            chat.last_quota_check = 0
            await adapter._poll_chat(123)

        assert chat.quota_notified is True
        quota_calls = [
            c
            for c in adapter.bot.send_message.call_args_list
            if "Quota limit" in c.kwargs["text"]
        ]
        assert len(quota_calls) == 2
        assert "again" in quota_calls[1].kwargs["text"]

    @pytest.mark.asyncio
    async def test_new_user_message_resets_quota_flag(self, adapter_fixture):
        """After the user sends a new message the quota flag resets."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.quota_notified = True  # simulate an earlier notification

        update = MagicMock()
        update.effective_chat = MagicMock(id=123)
        update.message = MagicMock(text="hello again")
        update.message.reply_text = AsyncMock()

        context = MagicMock()
        context.bot = MagicMock()
        context.bot.send_chat_action = AsyncMock()

        with patch("ggchannels.telegram.adapter.send_to_tmux", return_value=True):
            await adapter._handle_message(update, context)

        assert chat.quota_notified is False
        assert chat.last_quota_check is None

    @pytest.mark.asyncio
    async def test_wire_timeout_notifies(self, quota_chat, tmp_path):
        """A fresh wire turn.ended with a provider timeout notifies the user."""
        adapter, chat = quota_chat
        wire = tmp_path / "wire.jsonl"
        after = int(time.time() * 1000)
        wire.write_text(
            json.dumps(
                {
                    "type": "turn.ended",
                    "reason": "failed",
                    "time": after + 5000,
                    "error": {
                        "code": "provider.api_error",
                        "message": "Error: [provider.api_error] Error: We were unable to "
                        "start processing your request within the 900-second timeout limit. "
                        "Please try again later.",
                    },
                }
            )
            + "\n"
        )

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=wire,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                return_value=[],
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[],
            ),
        ):
            await adapter._poll_chat(123)

        assert chat.timeout_notified is True
        timeout_calls = [
            c
            for c in adapter.bot.send_message.call_args_list
            if "Provider timeout" in c.kwargs["text"]
        ]
        assert timeout_calls, "expected a provider-timeout message"
        assert "900-second" in timeout_calls[0].kwargs["text"]

    @pytest.mark.asyncio
    async def test_wire_timeout_not_flagged_when_idle_and_no_wait(
        self, adapter_fixture
    ):
        """Stale timeout text without a pending message must not notify."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        adapter.bot.send_message.reset_mock()

        wire = tmp_path / "wire.jsonl"
        wire.write_text(
            json.dumps(
                {
                    "type": "turn.ended",
                    "reason": "failed",
                    "time": int(time.time() * 1000),
                    "error": {
                        "code": "provider.api_error",
                        "message": "unable to start processing within the 900-second timeout limit",
                    },
                }
            )
            + "\n"
        )

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=wire,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                return_value=[],
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=[],
            ),
        ):
            await adapter._poll_chat(123)

        assert chat.timeout_notified is False
        assert adapter.bot.send_message.call_count == 0

    @pytest.mark.asyncio
    async def test_new_user_message_resets_timeout_flag(self, adapter_fixture):
        """After the user sends a new message the timeout flag resets."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.timeout_notified = True  # simulate an earlier notification

        update = MagicMock()
        update.effective_chat = MagicMock(id=123)
        update.message = MagicMock(text="hello again")
        update.message.reply_text = AsyncMock()

        context = MagicMock()
        context.bot = MagicMock()
        context.bot.send_chat_action = AsyncMock()

        with patch("ggchannels.telegram.adapter.send_to_tmux", return_value=True):
            await adapter._handle_message(update, context)

        assert chat.timeout_notified is False
        assert chat.pending_timeout_error is None


class TestDeadSessionHandling:
    """Test detection and recovery when a monitored tmux session dies."""

    @pytest.mark.asyncio
    async def test_detects_dead_session_and_notifies_once(self, adapter_fixture):
        """Session is declared dead only after _DEAD_SESSION_CONFIRM_COUNT consecutive failures."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=None,
            ),
        ):
            # Need 3 consecutive failures to trigger dead detection
            for _ in range(_DEAD_SESSION_CONFIRM_COUNT - 1):
                await adapter._poll_chat(123)
            assert chat.session_dead is False  # not yet

            await adapter._poll_chat(123)

        assert chat.session_dead is True
        adapter.bot.send_message.assert_called_once()
        assert "not running" in adapter.bot.send_message.call_args[1]["text"]

    @pytest.mark.asyncio
    async def test_does_not_notify_again_while_still_dead(self, adapter_fixture):
        """After the initial notification, dead polls are silent and skip capture."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.session_dead = True
        chat.last_dead_check = time.time()

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=None,
            ) as mock_capture,
        ):
            await adapter._poll_chat(123)

        assert chat.session_dead is True
        mock_capture.assert_not_called()
        adapter.bot.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_resumes_when_session_comes_back(self, adapter_fixture):
        """A dead chat resumes polling when capture starts returning lines."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.session_dead = True
        chat.last_dead_check = time.time() - 1000  # force recheck

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=["new output"],
            ),
            patch(
                "ggchannels.telegram.adapter.detect_state_from_lines",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)

        assert chat.session_dead is False
        assert chat.last_dead_check is None

    @pytest.mark.asyncio
    async def test_dead_session_rechecked_periodically(self, adapter_fixture):
        """Dead sessions are recaptured only every DEAD_SESSION_RECHECK_SECONDS."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.session_dead = True
        chat.last_dead_check = time.time() - 1000

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=None,
            ) as mock_capture,
        ):
            await adapter._poll_chat(123)

        assert chat.session_dead is True
        mock_capture.assert_called_once()
        assert chat.last_dead_check is not None

    @pytest.mark.asyncio
    async def test_switch_resets_session_dead(self, adapter_fixture):
        """/switch clears the session_dead flag."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.session_dead = True

        update = MagicMock()
        update.effective_chat.id = 123
        update.message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = ["websites"]
        context.bot.send_chat_action = AsyncMock()

        with (
            patch.object(
                adapter,
                "_ensure_session",
                return_value=(True, None),
            ),
            patch(
                "ggchannels.telegram.adapter.validate_project",
                return_value=None,
            ),
        ):
            await adapter._handle_switch(update, context)

        assert chat.session_dead is False

    @pytest.mark.asyncio
    async def test_dead_session_restarts_when_user_waiting(self, adapter_fixture):
        """A session that dies mid-answer is restarted, not just reported."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.waiting_since = time.time() - 60
        chat.last_quota_check = time.time()  # keep quota check out of this test

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=None,
            ),
            patch.object(adapter, "_ensure_session", return_value=(True, None)),
        ):
            for _ in range(_DEAD_SESSION_CONFIRM_COUNT):
                await adapter._poll_chat(123)

        assert chat.session_dead is False
        text = adapter.bot.send_message.call_args[1]["text"]
        assert "restarted" in text

    @pytest.mark.asyncio
    async def test_dead_session_waiting_restart_failure_goes_idle(
        self, adapter_fixture
    ):
        """If the restart attempt fails, the chat still goes idle and notifies."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.waiting_since = time.time() - 60
        chat.last_quota_check = time.time()

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=None,
            ),
            patch.object(adapter, "_ensure_session", return_value=(False, "boom")),
        ):
            for _ in range(_DEAD_SESSION_CONFIRM_COUNT):
                await adapter._poll_chat(123)

        assert chat.session_dead is True
        text = adapter.bot.send_message.call_args[1]["text"]
        assert "not running" in text

    @pytest.mark.asyncio
    async def test_restore_sessions_starts_known_chats(self, adapter_fixture):
        """Startup restore starts sessions for chats with prior conversation."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.messages_sent = 10

        with patch.object(adapter, "_ensure_session", return_value=(True, None)) as m:
            await adapter._restore_sessions()

        m.assert_called_once_with(chat.project)
        assert chat.session_dead is False

    @pytest.mark.asyncio
    async def test_restore_sessions_skips_inactive_chats(self, adapter_fixture):
        """Chats without conversation history are not auto-started."""
        adapter, tmp_path = adapter_fixture
        adapter.get_chat(123)  # messages_sent == 0 by default

        with patch.object(adapter, "_ensure_session", return_value=(True, None)) as m:
            await adapter._restore_sessions()

        m.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_treats_capture_timeout_as_dead_session(self, adapter_fixture):
        """A wedged tmux server (capture timeout) counts toward dead detection."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter._tmux_call",
                side_effect=TmuxCallTimeout("capture_tmux"),
            ),
        ):
            for _ in range(_DEAD_SESSION_CONFIRM_COUNT):
                await adapter._poll_chat(123)

        assert chat.session_dead is True

    @pytest.mark.asyncio
    async def test_tmux_call_raises_on_timeout(self):
        """_tmux_call raises TmuxCallTimeout instead of blocking forever."""
        import time as _time

        def hang() -> None:
            _time.sleep(5)

        with pytest.raises(TmuxCallTimeout):
            await _tmux_call(hang, timeout=0.1)

    @pytest.mark.asyncio
    async def test_failed_send_keeps_outgoing_text_for_retry(self, adapter_fixture):
        """A failed Telegram send must not drop the already-consumed response."""
        from ggchannels.telegram.adapter import _MAX_SEND_RETRIES

        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.outgoing_text = ["hello"]
        chat.last_message = 0
        chat.waiting_since = None
        adapter.bot.send_message = AsyncMock(side_effect=RuntimeError("network"))

        await adapter._poll_chat(123)

        assert chat.outgoing_text == ["hello"]
        assert chat.outgoing_retries == 1

        # Exhaust retries: the item is dropped and the counter resets.
        chat.outgoing_retries = _MAX_SEND_RETRIES - 1
        await adapter._poll_chat(123)

        assert chat.outgoing_text is None
        assert chat.outgoing_retries == 0


class TestDiagnosisRefinement:
    """Test that idle-session diagnosis is conservative and not alarmist."""

    @pytest.mark.asyncio
    async def test_no_diagnosis_before_continuous_idle_timeout(self, adapter_fixture):
        """No warning is sent if the agent has not been idle long enough."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.waiting_since = time.time() - 90
        chat.waiting_idle_since = time.time() - 10  # not yet 60s

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=["line"],
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)

        adapter.bot.send_message.assert_not_called()
        assert chat.waiting_since is not None

    @pytest.mark.asyncio
    async def test_no_diagnosis_if_agent_resumes_working(self, adapter_fixture):
        """Idle timer resets when agent resumes working."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.waiting_since = time.time() - 90
        chat.waiting_idle_since = time.time() - 90  # idle for a long time

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=["line"],
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.WORKING,
            ),
        ):
            await adapter._poll_chat(123)

        adapter.bot.send_message.assert_not_called()
        assert chat.waiting_idle_since is None

    @pytest.mark.asyncio
    async def test_diagnosis_uses_softer_message(self, adapter_fixture):
        """After continuous idle timeout, a non-alarmist message is sent."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.waiting_since = time.time() - 300
        chat.waiting_idle_since = time.time() - 200

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=["✨ hello", "agent output"],
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)

        adapter.bot.send_message.assert_called_once()
        args, kwargs = adapter.bot.send_message.call_args
        text = kwargs.get("text") or args[1]
        assert "may not have reached" not in text.lower()
        assert "taking longer than expected" in text.lower()
        assert chat.waiting_since is None

    @pytest.mark.asyncio
    async def test_diagnosis_not_sent_when_response_arrives(self, adapter_fixture):
        """A pending response clears waiting state before diagnosis."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.waiting_since = time.time() - 300
        chat.waiting_idle_since = time.time() - 200

        wire_path = tmp_path / "wire.jsonl"
        wire_path.write_text(
            '{"type": "context.append_message", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done"}]}}\n'
        )

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=wire_path,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=["line"],
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)

        # Response should be sent, diagnosis should not.
        assert adapter.bot.send_message.call_count == 1
        args, kwargs = adapter.bot.send_message.call_args
        text = kwargs.get("text") or args[1]
        assert "taking longer" not in text.lower()
        assert chat.waiting_since is None

    @pytest.mark.asyncio
    async def test_question_clears_waiting_state(self, adapter_fixture):
        """Sending a question clears waiting state so diagnosis doesn't fire."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.waiting_since = time.time() - 300
        chat.waiting_idle_since = time.time() - 200

        wire_path = tmp_path / "wire.jsonl"
        # Wire contains an AskUserQuestion tool call event
        wire_path.write_text(
            '{"type": "context.append_loop_event", "event": {"type": "tool.call", "name": "AskUserQuestion", "uuid": "q1-uuid", "args": {"questions": [{"message": "Pick one", "options": [{"label": "A", "value": "a"}]}]}}}\n'
        )

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=wire_path,
            ),
            patch(
                "ggchannels.telegram.adapter.capture_tmux",
                return_value=["line"],
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.WORKING,
            ),
        ):
            await adapter._poll_chat(123)

        # Question should be sent, diagnosis should not, and waiting state cleared.
        assert adapter.bot.send_message.call_count == 1
        assert chat.waiting_since is None
        assert chat.waiting_idle_since is None


class TestOmpTranscriptPolling:
    """omp sessions are served from the session JSONL, never the tmux fallback."""

    @staticmethod
    def _prepared_chat(adapter, agent: str = "omp"):
        chat = adapter.get_chat(123)
        chat.agent = agent
        chat.waiting_since = time.time()
        chat.last_message = 0  # rate limit clear
        chat.last_quota_check = time.time()  # skip provider-error probing
        return chat

    @pytest.mark.asyncio
    async def test_sends_text_from_omp_transcript(self, adapter_fixture):
        """Assistant text from the omp session is what reaches Telegram."""
        adapter, tmp_path = adapter_fixture
        fake_session = tmp_path / "omp-session.jsonl"
        fake_session.write_text("{}")
        chat = self._prepared_chat(adapter)

        with (
            patch(
                "ggchannels.telegram.adapter._find_omp_session_path",
                return_value=fake_session,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_omp_text",
                return_value=["omp answer"],
            ),
            patch(
                "ggchannels.telegram.adapter._extract_omp_pending_question",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)

        adapter.bot.send_message.assert_awaited_once()
        assert "omp answer" in adapter.bot.send_message.call_args.kwargs["text"]
        assert chat.waiting_since is None

    @pytest.mark.asyncio
    async def test_tmux_fallback_is_not_used_for_omp(self, adapter_fixture):
        """The tmux fallback would leak the user's echo and omp TUI chrome."""
        adapter, tmp_path = adapter_fixture
        fake_session = tmp_path / "omp-session.jsonl"
        fake_session.write_text("{}")
        self._prepared_chat(adapter)

        with (
            patch(
                "ggchannels.telegram.adapter._find_omp_session_path",
                return_value=fake_session,
            ),
            patch("ggchannels.telegram.adapter._extract_omp_text", return_value=[]),
            patch(
                "ggchannels.telegram.adapter._extract_omp_pending_question",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.WORKING,
            ),
            patch(
                "ggchannels.telegram.adapter.extract_since_last_input"
            ) as tmux_extract,
        ):
            await adapter._poll_chat(123)

        tmux_extract.assert_not_called()
        adapter.bot.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_omp_question_is_sent_with_buttons(self, adapter_fixture):
        """A pending omp ask question reaches Telegram with its keyboard."""
        adapter, tmp_path = adapter_fixture
        fake_session = tmp_path / "omp-session.jsonl"
        fake_session.write_text("{}")
        self._prepared_chat(adapter)

        question = MagicMock()
        question.text = "Ship it?"
        question.question_uuid = "call_ask_1"
        question.reply_markup = "MARKUP"

        with (
            patch(
                "ggchannels.telegram.adapter._find_omp_session_path",
                return_value=fake_session,
            ),
            patch("ggchannels.telegram.adapter._extract_omp_text", return_value=[]),
            patch(
                "ggchannels.telegram.adapter._extract_omp_pending_question",
                return_value=question,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)

        adapter.bot.send_message.assert_awaited_once()
        assert adapter.bot.send_message.call_args.kwargs["text"] == "Ship it?"
        assert adapter.bot.send_message.call_args.kwargs["reply_markup"] == "MARKUP"

    @pytest.mark.asyncio
    async def test_kimi_wire_path_still_used(self, adapter_fixture):
        """Regression: kimi chats keep using wire.jsonl extraction."""
        adapter, tmp_path = adapter_fixture
        fake_wire = tmp_path / "fake-wire.jsonl"
        fake_wire.write_text("{}")
        chat = self._prepared_chat(adapter, agent="kimi")

        with (
            patch(
                "ggchannels.telegram.adapter._find_kimi_wire_path",
                return_value=fake_wire,
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_text",
                return_value=["kimi answer"],
            ),
            patch(
                "ggchannels.telegram.adapter._extract_kimi_wire_pending_question",
                return_value=None,
            ),
            patch(
                "ggchannels.telegram.adapter._detect_wire_state",
                return_value=AgentState.IDLE,
            ),
        ):
            await adapter._poll_chat(123)

        adapter.bot.send_message.assert_awaited_once()
        assert "kimi answer" in adapter.bot.send_message.call_args.kwargs["text"]
        assert chat.waiting_since is None


class TestRestoredChatAgentRefresh:
    """A chat restored from disk must not keep a stale agent."""

    @pytest.mark.asyncio
    async def test_agent_refreshed_on_first_poll(self, adapter_fixture, monkeypatch):
        adapter, _ = adapter_fixture
        chat = adapter.get_chat(123)
        chat.agent = "kimi"  # as stored on disk before the session changed
        adapter._chats_needing_agent_refresh.add(123)
        monkeypatch.setattr(
            "ggchannels.telegram.adapter._resolve_agent_for", lambda p: "omp"
        )

        await adapter._poll_chat(123)

        assert chat.agent == "omp"
        assert 123 not in adapter._chats_needing_agent_refresh

    @pytest.mark.asyncio
    async def test_unchanged_agent_is_left_alone(self, adapter_fixture, monkeypatch):
        adapter, _ = adapter_fixture
        chat = adapter.get_chat(123)
        chat.agent = "kimi"
        adapter._chats_needing_agent_refresh.add(123)
        monkeypatch.setattr(
            "ggchannels.telegram.adapter._resolve_agent_for", lambda p: "kimi"
        )

        await adapter._poll_chat(123)

        assert chat.agent == "kimi"


class TestPerChatDelivery:
    """Several chats watching one session must each get the reply.

    Regression: with a project-wide dedup namespace and shared transcript
    readers, the first chat to poll consumed the answer and the others
    received nothing (reported live: a command sent from the docent bot's
    private chat was answered only in its group chat).
    """

    @pytest.mark.asyncio
    async def test_both_chats_receive_the_same_reply(
        self, adapter_fixture, monkeypatch
    ):
        adapter, tmp_path = adapter_fixture
        session = tmp_path / "session.jsonl"
        session.write_text(
            json.dumps(
                {
                    "type": "message",
                    "id": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "shared answer"}],
                        "stopReason": "stop",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "ggchannels.telegram.adapter._find_omp_session_path", lambda p: session
        )
        monkeypatch.setattr(
            "ggchannels.telegram.adapter.recorded_agent", lambda p: "omp"
        )

        group = adapter.get_chat(-5255521550)
        private = adapter.get_chat(7191525458)
        for chat in (group, private):
            chat.project = "gg-docent"
            chat.agent = "omp"
            chat.last_message = 0
            chat.last_quota_check = time.time()

        await adapter._poll_chat(-5255521550)
        await adapter._poll_chat(7191525458)

        sent = [
            call.kwargs["text"] for call in adapter.bot.send_message.await_args_list
        ]
        assert sent.count("shared answer") == 2, sent

    def test_dedup_namespaces_are_per_chat(self) -> None:
        import ggchannels.telegram.adapter as adapter_module

        assert adapter_module._dedup_key(1, "proj") != adapter_module._dedup_key(
            2, "proj"
        )


class TestSeedSkipsUndeliveredAnswer:
    """A restart must not seed away an answer that was never sent."""

    @pytest.mark.asyncio
    async def test_transcript_newer_than_last_sent_is_not_seeded(
        self, adapter_fixture, monkeypatch
    ):
        adapter, tmp_path = adapter_fixture
        session = tmp_path / "session.jsonl"
        session.write_text(
            json.dumps(
                {
                    "type": "message",
                    "id": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "undelivered answer"}],
                        "stopReason": "stop",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        adapter._sent_log_file.write_text(
            json.dumps(
                {
                    "ts": session.stat().st_mtime - 60,
                    "chat_id": 1,
                    "project": "p",
                    "text": "older",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "ggchannels.telegram.adapter._find_omp_session_path", lambda p: session
        )

        chat = adapter.get_chat(1)
        chat.project = "p"
        chat.agent = "omp"

        seeded: list[str] = []
        dedup = adapter_module.get_dedup()
        dedup.check_and_add.side_effect = lambda key, line: seeded.append(line) or True

        await adapter._seed_dedup(chat)

        assert seeded == []  # nothing suppressed, so the answer can still go out

    @pytest.mark.asyncio
    async def test_nothing_new_is_seeded(self, adapter_fixture, monkeypatch):
        adapter, tmp_path = adapter_fixture
        session = tmp_path / "session.jsonl"
        session.write_text(
            json.dumps(
                {
                    "type": "message",
                    "id": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "delivered answer"}],
                        "stopReason": "stop",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        adapter._sent_log_file.write_text(
            json.dumps(
                {
                    "ts": session.stat().st_mtime + 60,
                    "chat_id": 1,
                    "project": "p",
                    "text": "x",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "ggchannels.telegram.adapter._find_omp_session_path", lambda p: session
        )

        chat = adapter.get_chat(1)
        chat.project = "p"
        chat.agent = "omp"

        seeded: list[str] = []
        dedup = adapter_module.get_dedup()
        dedup.check_and_add.side_effect = lambda key, line: seeded.append(line) or True

        await adapter._seed_dedup(chat)

        assert seeded == ["delivered answer"]


class TestSeedWatermarkIsPerChat:
    """Another chat's delivery must not suppress this chat's answer.

    Regression (observed live): the group chat delivered a reply, and a second
    later the private chat's restore-seed read that same delivery as "nothing
    undelivered" and absorbed the reply into its own namespace, so the private
    chat never saw it (messages_sent stayed 0).
    """

    @pytest.mark.asyncio
    async def test_send_to_another_chat_does_not_skip_the_seed(
        self, adapter_fixture, monkeypatch
    ):
        adapter, tmp_path = adapter_fixture
        session = tmp_path / "session.jsonl"
        session.write_text(
            json.dumps(
                {
                    "type": "message",
                    "id": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "answer for both"}],
                        "stopReason": "stop",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        adapter._sent_log_file.write_text(
            json.dumps(
                {
                    "ts": session.stat().st_mtime + 1,
                    "chat_id": 999,  # a different chat got it
                    "project": "p",
                    "text": "answer for both",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "ggchannels.telegram.adapter._find_omp_session_path", lambda p: session
        )

        chat = adapter.get_chat(1)
        chat.project = "p"
        chat.agent = "omp"

        seeded: list[str] = []
        dedup = adapter_module.get_dedup()
        dedup.check_and_add.side_effect = lambda key, line: seeded.append(line) or True

        await adapter._seed_dedup(chat)

        assert seeded == [], "another chat's delivery swallowed this chat's answer"


class TestHealthServerBind:
    """The health endpoint exposes bot state, so it must stay on loopback by default."""

    @pytest.mark.asyncio
    async def test_binds_loopback_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GG_TELEGRAM_HEALTH_HOST", raising=False)
        monkeypatch.setattr(adapter_module, "HEALTH_PORT", 0)
        server = await adapter_module._start_health_server()
        try:
            assert server.sockets[0].getsockname()[0] == "127.0.0.1"
        finally:
            server.close()
            await server.wait_closed()

    @pytest.mark.asyncio
    async def test_host_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        all_interfaces = "0.0.0.0"  # nosec B104 — asserts pass-through without binding
        monkeypatch.setenv("GG_TELEGRAM_HEALTH_HOST", all_interfaces)
        seen: dict[str, object] = {}
        sentinel = object()

        async def fake_start_server(handler: object, host: str, port: int) -> object:
            seen.update(host=host, port=port)
            return sentinel

        monkeypatch.setattr(adapter_module.asyncio, "start_server", fake_start_server)
        assert await adapter_module._start_health_server() is sentinel
        assert seen["host"] == all_interfaces


class TestPollingErrorCallback:
    """Transient getUpdates failures must not print per-retry tracebacks.

    Regression (observed live): a Telegram-side 502 burst made PTB's default
    updater callback log ``NetworkError: Bad Gateway`` with a full traceback
    on every retry, although the retry loop recovered on its own.
    """

    def test_network_error_logs_one_warning_without_traceback(self, caplog):
        with caplog.at_level(logging.WARNING, logger="ggchannels.telegram.adapter"):
            adapter_module._log_polling_error(NetworkError("Bad Gateway"))

        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.levelno == logging.WARNING
        assert "Bad Gateway" in record.getMessage()
        assert record.exc_info is None

    @pytest.mark.parametrize(
        "error",
        [
            Conflict("terminated by other getUpdates request"),
            # BadRequest subclasses NetworkError but is not transient.
            BadRequest("Bad Request: invalid offset"),
        ],
    )
    def test_actionable_error_keeps_traceback(self, caplog, error):
        with caplog.at_level(logging.ERROR, logger="ggchannels.telegram.adapter"):
            adapter_module._log_polling_error(error)

        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None

    @pytest.mark.asyncio
    async def test_start_installs_the_callback(self, adapter_fixture):
        adapter, _ = adapter_fixture
        updater = MagicMock()
        updater.start_polling = AsyncMock()
        app = MagicMock()
        app.initialize = AsyncMock()
        app.start = AsyncMock()
        app.updater = updater
        app.post_init = None
        builder = MagicMock()
        for name in (
            "token",
            "connect_timeout",
            "read_timeout",
            "write_timeout",
            "get_updates_connect_timeout",
            "get_updates_read_timeout",
            "pool_timeout",
            "concurrent_updates",
            "post_init",
        ):
            getattr(builder, name).return_value = builder
        builder.build.return_value = app
        bot = MagicMock()
        bot.delete_webhook = AsyncMock()

        with (
            patch(
                "ggchannels.telegram.adapter.Application.builder",
                return_value=builder,
            ),
            patch("ggchannels.telegram.adapter.Bot", return_value=bot),
            patch.object(adapter_module.TelegramAdapter, "_poll_loop", new=AsyncMock()),
            patch.object(
                adapter_module.TelegramAdapter, "_restore_sessions", new=AsyncMock()
            ),
        ):
            await adapter.start()

        updater.start_polling.assert_awaited_once_with(
            drop_pending_updates=True,
            error_callback=adapter_module._log_polling_error,
        )

        adapter._polling = False
        for task in (adapter._poll_task, adapter._restore_task):
            assert task is not None
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
