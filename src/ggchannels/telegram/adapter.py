"""Telegram bot adapter.

Connects Telegram chats to GitGantt sessions via libtmux.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass

from gg_core import list_sessions as gg_list_sessions
from telegram import Bot, Update
from telegram.ext import (
    Application,
    CallbackContext,
    CommandHandler,
    MessageHandler,
    filters,
)

from ggchannels.core import (
    capture_tmux,
    extract_since_last_input,
    format_for_telegram,
    get_dedup,
    infer_agent,
    is_idle_from_lines,
    send_to_tmux,
    validate_project,
)

logger = logging.getLogger(__name__)
_root = logging.getLogger()
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
_root.addHandler(_handler)
_root.setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)


@dataclass
class ChatState:
    """State for a single Telegram chat."""

    chat_id: int
    project: str = "gg-manager"
    agent: str = "kimi"
    last_capture_index: int = 0
    # Waiting state for extended typing indicator
    waiting_since: float | None = None
    last_typing: float = 0


class TelegramAdapter:
    """Telegram bot adapter.

    Flow:
    1. User sends message → send to tmux via libtmux
    2. Poll tmux for agent response
    3. Extract and format response
    4. Send back to Telegram
    """

    def __init__(
        self,
        token: str,
        default_project: str = "gg-manager",
        poll_interval: float = 3.0,
        cold_start_delay: float = 15.0,
        include_prefix: bool = False,
    ):
        self.token = token
        self.default_project = default_project
        self.poll_interval = poll_interval
        self.cold_start_delay = cold_start_delay
        self.include_prefix = include_prefix

        self.bot: Bot | None = None
        self.app: Application | None = None

        # Per-chat state; user sends messages to register their chat_id
        self.chats: dict[int, ChatState] = {}

        # Polling control
        self._polling = False
        self._poll_task: asyncio.Task[None] | None = None
        self._start_time = time.time()

    def get_chat(self, chat_id: int) -> ChatState:
        """Get or create state for a chat."""
        if chat_id not in self.chats:
            self.chats[chat_id] = ChatState(
                chat_id=chat_id,
                project=self.default_project,
                agent=infer_agent(self.default_project),
            )
            current_lines = capture_tmux(self.default_project, lines=500)
            cleaned = extract_since_last_input(
                current_lines, agent=infer_agent(self.default_project)
            )
            for line in cleaned:
                get_dedup().check_and_add(self.default_project, line)
        return self.chats[chat_id]

    def set_chat_project(self, chat_id: int, project: str) -> None:
        """Set project for a chat and infer agent."""
        chat = self.get_chat(chat_id)
        chat.project = project
        chat.agent = infer_agent(project)
        chat.last_capture_index = 0

    async def start(self) -> None:
        """Start the bot."""
        self.bot = Bot(token=self.token)
        self.app = Application.builder().token(self.token).build()

        # Register handlers
        self.app.add_handler(CommandHandler("start", self._handle_start))
        self.app.add_handler(CommandHandler("project", self._handle_project))
        self.app.add_handler(CommandHandler("switch", self._handle_switch))
        self.app.add_handler(CommandHandler("projects", self._handle_projects))
        self.app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_message)
        )

        await self.app.initialize()
        await self.app.start()
        await self.app.updater.start_polling()  # type: ignore[union-attr]

        # Start background polling
        self._polling = True
        self._poll_task = asyncio.create_task(self._poll_loop())

        logger.info("Telegram adapter started")

    async def stop(self) -> None:
        """Stop the bot."""
        self._polling = False
        if self._poll_task:
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task

        if self.app:
            await self.app.updater.stop()  # type: ignore[union-attr]
            await self.app.stop()
            await self.app.shutdown()

        logger.debug("Telegram adapter stopped")

    async def _poll_loop(self) -> None:
        """Poll tmux for all chats and send responses."""
        while self._polling:
            try:
                await self._poll_all_chats()
            except Exception as e:
                logger.error(f"Poll error: {e}")

            await asyncio.sleep(self.poll_interval)

    async def _poll_all_chats(self) -> None:
        """Poll tmux for all active chats."""
        if time.time() - self._start_time < self.cold_start_delay:
            return

        if not self.chats:
            return

        for chat_id in list(self.chats):
            try:
                await self._poll_chat(chat_id)
            except Exception as e:
                logger.error(f"Poll error for chat {chat_id}: {e}")

    async def _poll_chat(self, chat_id: int) -> None:
        """Poll tmux for a single chat and send new responses."""
        chat = self.chats.get(chat_id)
        if not chat:
            return

        full_lines = capture_tmux(chat.project, lines=200)

        # Handle extended typing indicator and error detection
        if chat.waiting_since:
            elapsed = time.time() - chat.waiting_since

            # Refresh typing indicator every 4 seconds
            if time.time() - chat.last_typing > 4:
                try:
                    await self.bot.send_chat_action(chat_id, "typing")
                    chat.last_typing = time.time()
                except Exception:
                    pass  # Ignore typing errors

            # Check if something is wrong (idle when we expect working)
            if elapsed > 30 and is_idle_from_lines(full_lines):
                # Diagnose the specific issue
                error_msg = self._diagnose_session_issue(chat.project, full_lines)
                logger.warning(f"Chat {chat_id}: {error_msg}")
                try:
                    await self.bot.send_message(chat_id, error_msg)
                except Exception as e:
                    logger.error(f"Failed to send warning to {chat_id}: {e}")
                chat.waiting_since = None  # Clear to prevent spam

        cleaned = extract_since_last_input(full_lines, agent=chat.agent)
        dedup = get_dedup()
        new_cleaned = []
        for line in cleaned:
            if dedup.check_and_add(chat.project, line):
                new_cleaned.append(line)
        cleaned = new_cleaned

        if not cleaned:
            return

        text = format_for_telegram(cleaned)

        if not text:
            return

        try:
            await self.bot.send_message(  # type: ignore[union-attr]
                chat_id=chat_id,
                text=text,
                disable_web_page_preview=True,
            )
            logger.debug(f"Sent to chat {chat_id}: {text[:50]}")
            # Clear waiting state when we get a response
            chat.waiting_since = None
        except Exception as e:
            logger.error(f"Failed to send to {chat_id}: {e}")

    def _send_to_tmux(self, project: str, message: str) -> bool:
        """Send message to tmux session."""
        return send_to_tmux(project, message)  # type: ignore[no-any-return]

    def _diagnose_session_issue(self, project: str, lines: list[str]) -> str:
        """Diagnose why session is not responding and return specific message."""
        # Check if session has any output at all
        if not lines or all(not line.strip() for line in lines):
            return (
                "⚠️ Session appears empty - the tmux session may have crashed or stopped.\n\n"
                "Try: /projects to check status\n"
                "Or: systemctl --user restart gg@" + project
            )

        # Check for common error patterns in output
        recent_output = "\n".join(lines[-20:]).lower()

        if "error" in recent_output or "traceback" in recent_output:
            return (
                "⚠️ The AI agent encountered an error.\n\n"
                "Check the tmux session for details:\n"
                f"tmux attach -t {project}"
            )

        if "killed" in recent_output or "terminated" in recent_output:
            return (
                "⚠️ The AI agent process was killed.\n\n"
                "Try restarting the session:\n"
                f"systemctl --user restart gg@{project}"
            )

        # Check if we see the input marker (✨) - message did arrive
        has_input_marker = any("✨" in line for line in lines[-50:])

        if has_input_marker:
            # Message arrived but agent not working
            return (
                "⚠️ Message was delivered but the AI agent is not responding.\n\n"
                "The agent may be:\n"
                "• Still loading/warming up (wait longer)\n"
                "• Stuck at a prompt (check with: tmux attach -t {project})\n"
                "• Disconnected from the API"
            )
        else:
            # No input marker seen - message didn't arrive
            return (
                "⚠️ Message may not have reached the AI agent.\n\n"
                "Try sending your message again, or check:\n"
                f"tmux attach -t {project}"
            )

    async def _handle_start(self, update: Update, context: CallbackContext) -> None:
        """Handle /start command."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        self.get_chat(chat_id)

        project = self.get_chat(chat_id).project
        assert update.message is not None

        await update.message.reply_text(
            f"Connected to GitGantt!\n"
            f"Current project: `{project}`\n\n"
            f"Commands:\n"
            f"/project - Show current project\n"
            f"/switch <name> - Switch to project\n"
            f"/projects - List available projects\n\n"
            f"Send messages to interact with the AI agent.",
            parse_mode="Markdown",
        )

    async def _handle_project(self, update: Update, context: CallbackContext) -> None:
        """Handle /project command."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        project = self.get_chat(chat_id).project
        assert update.message is not None

        await update.message.reply_text(
            f"Current project: `{project}`\nUse `/switch <project>` to change.",
            parse_mode="Markdown",
        )

    async def _handle_switch(self, update: Update, context: CallbackContext) -> None:
        """Handle /switch command."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        args = context.args
        assert update.message is not None

        if not args:
            await update.message.reply_text(
                "Usage: `/switch <project_name>`\nExample: `/switch myproject`",
                parse_mode="Markdown",
            )
            return

        project = args[0]

        try:
            validate_project(project)
        except Exception:
            await update.message.reply_text(
                f"Invalid project name: `{project}`",
                parse_mode="Markdown",
            )
            return

        self.set_chat_project(chat_id, project)

        await update.message.reply_text(
            f"Switched to project: `{project}`",
            parse_mode="Markdown",
        )

    async def _handle_projects(self, update: Update, context: CallbackContext) -> None:
        """Handle /projects command."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        current = self.get_chat(chat_id).project
        assert update.message is not None

        try:
            projects = gg_list_sessions()
        except Exception:
            projects = []

        if not projects:
            await update.message.reply_text(
                "No active GitGantt projects.\nStart one with: `gg start <project>`"
            )
            return

        lines = ["Active GitGantt Projects:"]
        for proj in projects:
            marker = ">" if proj == current else " "
            lines.append(f"{marker} `{proj}`")

        lines.append(f"\nCurrent: `{current}`")
        lines.append("Use `/switch <project>` to change.")

        await update.message.reply_text(
            "\n".join(lines),
            parse_mode="Markdown",
        )

    async def _handle_message(self, update: Update, context: CallbackContext) -> None:
        """Handle incoming message."""
        if not update.message or not update.message.text:
            return

        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        text = update.message.text
        chat = self.get_chat(chat_id)
        project = chat.project

        logger.info(f"Telegram message from {chat_id}: {text[:50]}")

        await context.bot.send_chat_action(chat_id=chat_id, action="typing")

        formatted = f"[Telegram:{chat_id}] {text}" if self.include_prefix else text
        success = self._send_to_tmux(project, formatted)

        if success:
            logger.debug(f"Sent to tmux: {text[:50]}")
            # Set waiting state for extended typing indicator
            chat.waiting_since = time.time()
            chat.last_typing = time.time()
        else:
            logger.warning(f"send_to_tmux failed for {chat_id}")
            await update.message.reply_text(
                "⚠️ Failed to send to AI session. The session may have stopped.\n\n"
                "Try: /projects to check status"
            )


async def run(token: str, default_project: str = "gg-manager") -> None:
    """Run the Telegram adapter."""
    adapter = TelegramAdapter(token=token, default_project=default_project)

    try:
        await adapter.start()
        while True:
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        await adapter.stop()


def main() -> None:
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="GitGantt Telegram Adapter")
    parser.add_argument("--token", required=True, help="Telegram bot token")
    parser.add_argument("--project", default="gg-manager", help="Default project name")
    args = parser.parse_args()

    asyncio.run(run(args.token, args.project))


__all__ = ["TelegramAdapter", "run", "main"]
