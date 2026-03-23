"""Tests for TelegramAdapter /switch behavior and project routing."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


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
    def fresh_adapter(self, mock_core):
        """Create adapter with mocked dependencies."""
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
            patch("ggchannels.telegram.adapter.infer_agent", lambda p: "kimi"),
            patch("ggchannels.telegram.adapter.validate_project", lambda p: None),
            patch("gg_core.list_sessions", return_value=["gg-manager", "gg-voice"]),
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

    def test_get_chat_seeds_dedup_with_existing_pane_content(self, fresh_adapter):
        """get_chat seeds dedup with existing pane so it's not re-sent."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = ["existing1", "existing2"]
        mocks["extract_since_last_input"].return_value = ["existing1", "existing2"]

        adapter.get_chat(123)

        assert mocks["dedup"].check_and_add.call_count == 2
        calls = mocks["dedup"].check_and_add.call_args_list
        assert calls[0][0] == ("gg-voice", "existing1")
        assert calls[1][0] == ("gg-voice", "existing2")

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

    def test_set_chat_project_switches_project(self, fresh_adapter):
        """set_chat_project switches chat to new project."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = []
        mocks["extract_since_last_input"].return_value = []

        adapter.get_chat(123)
        adapter.set_chat_project(123, "gg-manager")

        chat = adapter.chats[123]
        assert chat.project == "gg-manager"
        assert chat.last_capture_index == 0

    def test_set_chat_project_switches_agent(self, fresh_adapter):
        """set_chat_project updates agent to match new project."""
        adapter, mocks = fresh_adapter
        mocks["capture_tmux"].return_value = []
        mocks["extract_since_last_input"].return_value = []

        adapter.get_chat(123)
        adapter.set_chat_project(123, "gg-manager")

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
        adapter.set_chat_project(123, "gg-manager")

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
            patch(
                "ggchannels.telegram.adapter.send_to_tmux", return_value=True
            ) as send,
            patch("ggchannels.telegram.adapter.extract_since_last_input") as extract,
            patch("ggchannels.telegram.adapter.format_for_telegram") as fmt,
            patch("ggchannels.telegram.adapter.get_dedup", return_value=mock_dedup),
            patch("ggchannels.telegram.adapter.infer_agent", return_value="kimi"),
            patch("ggchannels.telegram.adapter.validate_project"),
            patch("gg_core.list_sessions", return_value=["gg-manager", "gg-voice"]),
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
        adapter.set_chat_project(123, "gg-manager")

        capture.return_value = ["new response"]
        extract.return_value = ["new response"]
        fmt.return_value = "new response"

        adapter.bot = MagicMock()
        adapter.bot.send_message = AsyncMock()

        await adapter._poll_chat(123)

        # Dedup MUST be called with gg-manager key, NOT gg-voice
        all_keys = [call[0][0] for call in mock_dedup.check_and_add.call_args_list]
        assert all(k == "gg-manager" for k in all_keys), (
            f"Expected all dedup keys to be 'gg-manager', got {all_keys}"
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
        adapter.set_chat_project(123, "gg-manager")

        # Agent responds in gg-manager
        capture.return_value = ["agent: working on task"]
        extract.return_value = ["agent: working on task"]
        fmt.return_value = "agent: working on task"
        mock_dedup.check_and_add.return_value = True  # First time seen

        adapter.bot = MagicMock()
        adapter.bot.send_message = AsyncMock()

        await adapter._poll_chat(123)

        # Dedup key must be gg-manager
        all_keys = [call[0][0] for call in mock_dedup.check_and_add.call_args_list]
        assert all(k == "gg-manager" for k in all_keys), (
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
            patch("ggchannels.telegram.adapter.infer_agent", return_value="kimi"),
            patch("ggchannels.telegram.adapter.validate_project"),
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
        adapter.set_chat_project(456, "gg-manager")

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
