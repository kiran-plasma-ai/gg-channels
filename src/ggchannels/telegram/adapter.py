"""Telegram bot adapter.

Connects Telegram chats to GitGantt sessions via libtmux.
"""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import os
import signal
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

# Note: SessionError, SessionExists, start_session, list_sessions
# are now re-exported from ggchannels.core for consistency
from telegram import Bot, BotCommand, Update
from telegram.error import Conflict, TimedOut
from telegram.ext import (
    Application,
    CallbackContext,
    CommandHandler,
    MessageHandler,
    filters,
)

from ggchannels.core import (
    ScanError,
    SessionError,
    SessionExists,
    capture_tmux,
    detect_created_files,
    detect_state,
    detect_state_from_lines,
    extract_since_last_input,
    format_for_telegram,
    get_dedup,
    get_latest_response,
    get_project_path,
    infer_agent,
    list_sessions,
    scan_file,
    send_to_tmux,
    start_session,
    validate_project,
)

logger = logging.getLogger(__name__)
_root = logging.getLogger()
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
_root.addHandler(_handler)
# Allow log level override via environment (e.g., WARNING to reduce noise)
_log_level = os.environ.get("GG_TELEGRAM_LOG_LEVEL", "INFO").upper()
_root.setLevel(getattr(logging, _log_level, logging.INFO))
# Suppress noisy third-party loggers
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("libtmux").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Health endpoint
# ---------------------------------------------------------------------------

HEALTH_PORT = int(os.environ.get("GG_TELEGRAM_HEALTH_PORT", "8080"))


async def _health_handler(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Minimal HTTP health endpoint."""
    try:
        request = await reader.read(256)
        path = request.decode(errors="replace").split(" ")[1] if request else "/"

        if path == "/health":
            body = json.dumps({"status": "ok", "service": "gg-telegram"})
            response = (
                f"HTTP/1.1 200 OK\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n"
                f"{body}"
            )
        else:
            body = json.dumps({"error": "not found"})
            response = (
                f"HTTP/1.1 404 Not Found\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n"
                f"{body}"
            )

        writer.write(response.encode())
        await writer.drain()
    except ConnectionResetError:
        pass  # Client disconnected, nothing to do
    except Exception as e:
        logger.debug(f"Health handler error: {e}")
    finally:
        with suppress(Exception):
            writer.close()
            await writer.wait_closed()


async def _start_health_server() -> asyncio.Server:
    """Start the TCP health server."""
    server = await asyncio.start_server(_health_handler, "0.0.0.0", HEALTH_PORT)
    logger.info(f"Health endpoint listening on :{HEALTH_PORT}/health")
    return server


# ---------------------------------------------------------------------------
# Lock helpers
# ---------------------------------------------------------------------------


def _acquire_lock(token: str) -> Path | None:
    """Acquire a lock file to prevent multiple bot instances.

    Returns the lock file path if acquired, None otherwise.
    """
    lock_dir = Path.home() / ".cache" / "gg-channels"
    lock_dir.mkdir(parents=True, exist_ok=True)
    token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
    lock_file = lock_dir / f"telegram-bot-{token_hash}.lock"

    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)

        def release_lock() -> None:
            with suppress(OSError):
                lock_file.unlink()

        atexit.register(release_lock)
        return lock_file
    except FileExistsError:
        try:
            with open(lock_file) as f:
                pid = int(f.read().strip())
            os.kill(pid, 0)
            return None
        except (ValueError, OSError, ProcessLookupError):
            with suppress(OSError):
                lock_file.unlink()
            return _acquire_lock(token)


def _check_single_instance(token: str) -> bool:
    """Check if this is the only instance running.

    Returns True if we can proceed, False if another instance is detected.
    """
    lock_file = _acquire_lock(token)
    if lock_file is None:
        logger.error("Another Telegram bot instance is already running!")
        logger.error("Stop the existing instance before starting a new one:")
        logger.error("  systemctl --user stop gg-telegram")
        logger.error("  pkill -f 'gg-telegram'")
        return False
    return True


# ---------------------------------------------------------------------------
# Chat state
# ---------------------------------------------------------------------------


# Max files to track per chat to prevent unbounded memory growth
_MAX_FILES_SENT = 100

# Max duration to show typing indicator (safety timeout to prevent stuck typing)
_MAX_TYPING_DURATION = 120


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
    # Rate limiting: minimum seconds between messages
    last_message: float = 0
    # Operational metrics
    messages_sent: int = field(default=0)
    errors_seen: int = field(default=0)
    # Track files already sent to avoid duplicates (bounded FIFO)
    files_sent: deque[str] = field(
        default_factory=lambda: deque(maxlen=_MAX_FILES_SENT)
    )
    # When typing indicator was first shown for current session (used for timeout)
    typing_start: float | None = None

    def mark_file_sent(self, file_key: str) -> None:
        """Mark a file as sent, with automatic eviction via bounded deque."""
        if file_key not in self.files_sent:
            self.files_sent.append(file_key)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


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
        self._poll_count = 0
        self._last_heartbeat = 0.0

        # Check for single instance
        if not _check_single_instance(token):
            raise RuntimeError("Another Telegram bot instance is already running")

    def get_chat(self, chat_id: int) -> ChatState:
        """Get or create state for a chat."""
        if chat_id not in self.chats:
            self.chats[chat_id] = ChatState(
                chat_id=chat_id,
                project=self.default_project,
                agent=infer_agent(self.default_project),
            )
            # Seed dedup with current response to avoid re-sending on connect.
            # Use get_latest_response for wire-aware dedup seeding (kimi-code)
            # so the dedup hashes match what the poll loop will produce.
            try:
                cleaned = get_latest_response(
                    self.default_project, agent=infer_agent(self.default_project)
                )
            except Exception:
                # Fallback to tmux extraction for non-kimi agents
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

    async def _ensure_session(self, project: str) -> tuple[bool, str | None]:
        """Ensure a tmux session is running, starting it if necessary.

        Creates the project directory (~/projectname) before starting so the
        agent has a dedicated workspace instead of running in the home dir.

        Args:
            project: Project/session name

        Returns:
            (started, error_message)
            started: True if the session was started, False if already running
            error_message: None on success, error string on failure
        """
        # Check if already running
        try:
            sessions = list_sessions()
            if project in sessions:
                return False, None
        except Exception as e:
            logger.debug(f"Failed to list sessions: {e}")
            # Fall through to start attempt

        # Create project directory so the agent works there, not in ~
        project_dir = (Path.home() / project).resolve()
        try:
            project_dir.relative_to(Path.home().resolve())
        except ValueError:
            logger.error(f"Invalid project path (traversal attempt): {project_dir}")
            return False, "Invalid project name"
        try:
            project_dir.mkdir(parents=True, exist_ok=True)
            logger.info(f"Project directory ready: {project_dir}")
        except OSError as e:
            logger.warning(f"Failed to create project directory {project_dir}: {e}")
            # Continue anyway - session start may still work

        # Start the session (runs systemd/tmux commands, must use executor)
        # yolo=True: auto-approve tool calls since there's no interactive terminal
        agent = infer_agent(project)
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, lambda: start_session(project, agent, yolo=True)
            )
            return True, None
        except SessionExists:
            return False, None
        except SessionError as e:
            return False, str(e)
        except Exception as e:
            return False, f"Failed to start session: {e}"

    async def start(self) -> None:
        """Start the bot."""
        self.bot = Bot(token=self.token)
        # Best-practice configuration:
        # - Timeouts: generous to survive gateway network conditions
        # - concurrent_updates: handle multiple messages concurrently
        self.app = (
            Application.builder()
            .token(self.token)
            .connect_timeout(20)
            .read_timeout(20)
            .write_timeout(20)
            .get_updates_connect_timeout(20)
            .get_updates_read_timeout(20)
            .pool_timeout(10)
            .concurrent_updates(True)
            .post_init(self._post_init)
            .build()
        )

        # Register handlers
        self.app.add_handler(CommandHandler("start", self._handle_start))
        self.app.add_handler(CommandHandler("help", self._handle_help))
        self.app.add_handler(CommandHandler("project", self._handle_project))
        self.app.add_handler(CommandHandler("switch", self._handle_switch))
        self.app.add_handler(CommandHandler("projects", self._handle_projects))
        self.app.add_handler(CommandHandler("status", self._handle_status))
        self.app.add_handler(CommandHandler("files", self._handle_files))
        # Legacy alias: /connect does the same as /switch
        self.app.add_handler(CommandHandler("connect", self._handle_connect))
        self.app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_message)
        )
        self.app.add_handler(
            MessageHandler(filters.Document.ALL, self._handle_document)
        )
        self.app.add_handler(MessageHandler(filters.PHOTO, self._handle_photo))

        # Global error handler for unhandled exceptions in handlers
        self.app.add_error_handler(self._handle_error)

        try:
            await self.app.initialize()
            # Manually call post_init since we don't use run_polling()
            if self.app.post_init:
                await self.app.post_init(self.app)
            await self.app.start()
            await self.app.updater.start_polling()  # type: ignore[union-attr]
        except Conflict as e:
            logger.error("=" * 60)
            logger.error("TELEGRAM BOT CONFLICT ERROR")
            logger.error("=" * 60)
            logger.error("Another bot instance with the same token is running!")
            logger.error("")
            logger.error("To fix this, stop all other bot instances:")
            logger.error("  1. systemctl --user stop gg-telegram")
            logger.error("  2. pkill -f 'gg-telegram'")
            logger.error("  3. Check for other services:")
            logger.error("     ps aux | grep telegram")
            logger.error("")
            logger.error("Then restart this service:")
            logger.error("  systemctl --user start gg-telegram")
            logger.error("=" * 60)
            raise RuntimeError(
                "Bot conflict: another instance is already running"
            ) from e

        # Start background polling
        self._polling = True
        self._poll_task = asyncio.create_task(self._poll_loop())

        logger.info("Telegram adapter started")

    @staticmethod
    async def _post_init(application: Application) -> None:
        """Register bot commands with Telegram (shows in the menu)."""
        commands = [
            BotCommand("start", "Start the bot"),
            BotCommand("project", "Show current project"),
            BotCommand("switch", "Switch or start a project"),
            BotCommand("projects", "List running projects"),
            BotCommand("files", "List or send files from project"),
            BotCommand("status", "Show bot status"),
            BotCommand("help", "Show available commands"),
        ]
        try:
            await application.bot.set_my_commands(commands)
            logger.info("Telegram bot commands registered")
        except Exception as e:
            logger.warning(f"Failed to set bot commands: {e}")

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

        logger.info("Telegram adapter stopped")

    async def _poll_loop(self) -> None:
        """Poll tmux for all chats and send responses."""
        while self._polling:
            try:
                await self._poll_all_chats()
            except Exception as e:
                logger.error(f"Poll error: {e}")

            self._poll_count += 1
            now = time.time()
            if now - self._last_heartbeat >= 300:
                self._last_heartbeat = now
                logger.info(
                    f"Heartbeat: {self._poll_count} polls, "
                    f"{len(self.chats)} chats, "
                    f"uptime {int(now - self._start_time)}s"
                )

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
                self.chats[chat_id].errors_seen += 1

    @staticmethod
    def _is_agent_actually_idle(lines: list[str]) -> bool:
        """Check if the agent is truly idle by looking at recent lines.

        gg-core's detect_state_from_lines scans the last 25 lines for spinners
        and tool calls, which can return WORKING for stale output. This function
        checks the last few lines for idle indicators that override that.

        Idle indicators:
        - <choice>STOP</choice> — agent explicitly stopped
        - Shell prompt at end — agent at prompt waiting for input
        - KIMI input box (│ >) — agent waiting for user input
        """
        if not lines:
            return False

        # Check last 5 non-empty lines (wider window to catch input box)
        recent = [line for line in lines[-5:] if line.strip()]
        if not recent:
            return False

        last_line = recent[-1]

        # Agent explicitly stopped
        if "<choice>STOP</choice>" in last_line:
            return True

        # Agent explicitly waiting for user input
        if "<choice>" in last_line and "WAIT" in last_line:
            return True

        # KIMI input box: the "│ >" or "│ ✨" pattern indicates idle prompt
        # This appears before the context line, so check all recent lines
        for line in recent:
            stripped = line.strip()
            if stripped == "│ >" or stripped.startswith("│ >"):
                return True
            if stripped.startswith("│ ✨"):
                return True

        # Shell prompt indicators at end of last line.
        # To avoid false positives (e.g. "price = $10", "> Note:"),
        # require either a short line or a shell-like prefix.
        prompt_markers = ("$", "#", ">", "%", "λ")
        stripped = last_line.rstrip()
        if stripped.endswith(prompt_markers):
            # Short prompt lines are almost certainly prompts
            if len(stripped) < 60:
                return True
            # Longer lines: require shell-like prefix to avoid markdown/data
            shell_prefixes = ("~", "/", ".", "root@", "user@", "[", "(", "λ")
            if any(stripped.startswith(p) for p in shell_prefixes):
                return True
        return False

    async def _poll_chat(self, chat_id: int) -> None:
        """Poll tmux for a single chat and send new responses.

        Flow:
        1. Capture tmux output (1000 lines to keep input header visible)
        2. Detect agent state (WORKING/IDLE)
        3. Show typing indicator when waiting or agent is working
        4. Detect errors after 30s idle with pending message
        5. Skip extraction when idle + no pending message (prevents typing leak)
        6. Extract, dedup, format, and send to Telegram
        """
        chat = self.chats.get(chat_id)
        if not chat:
            return
        if not self.bot:
            return

        full_lines = capture_tmux(chat.project, lines=1000)

        # Detect agent state for typing indicator and error handling
        # Use detect_state(project) which uses wire.jsonl for kimi-code sessions
        # for accurate state detection instead of stale tmux pane text
        try:
            agent_state = detect_state(chat.project)
        except Exception:
            # Fallback to tmux-based detection if wire read fails
            agent_state = detect_state_from_lines(full_lines)
        agent_working = agent_state.name == "WORKING"

        # Override: if the last line shows the agent is actually idle,
        # don't trust stale spinner/tool-call detection in the window above
        if agent_working and self._is_agent_actually_idle(full_lines):
            logger.debug(
                f"Chat {chat_id}: overriding WORKING -> IDLE (last line is idle)"
            )
            agent_working = False

        # Typing safety timeout: force-stop after _MAX_TYPING_DURATION seconds
        timed_out = (
            chat.typing_start and time.time() - chat.typing_start > _MAX_TYPING_DURATION
        )
        if timed_out:
            logger.debug(
                f"Chat {chat_id}: typing timeout ({_MAX_TYPING_DURATION}s), forcing stop"
            )
            chat.waiting_since = None
            chat.typing_start = None

        should_type = chat.waiting_since or agent_working
        if should_type and time.time() - chat.last_typing > 4:
            if chat.typing_start is None:
                chat.typing_start = time.time()
            # Suppress typing if we've been at it too long (prevents stuck indicator)
            if time.time() - chat.typing_start <= _MAX_TYPING_DURATION:
                try:
                    await self.bot.send_chat_action(chat_id, "typing")
                    chat.last_typing = time.time()
                except Exception:
                    pass  # Ignore typing errors
        elif not should_type:
            chat.typing_start = None

        # Error detection only when we sent the message and it's idle after 30s
        # Use wire-based state for consistency with agent_working flag
        if chat.waiting_since:
            elapsed = time.time() - chat.waiting_since
            if elapsed > 30 and not agent_working:
                # Diagnose the specific issue
                error_msg = self._diagnose_session_issue(chat.project, full_lines)
                logger.warning(f"Chat {chat_id}: {error_msg}")
                try:
                    await self.bot.send_message(chat_id, error_msg)
                except Exception as e:
                    logger.error(f"Failed to send warning to {chat_id}: {e}")
                chat.waiting_since = None  # Clear to prevent spam

        # Check for files created by the agent (do this before early returns)
        # Also check wire output for file mentions that tmux might not show yet
        await self._send_files_if_any(chat_id, chat, full_lines)
        try:
            wire_lines = get_latest_response(chat.project, agent=chat.agent)
            if wire_lines:
                await self._send_files_if_any(chat_id, chat, wire_lines)
        except Exception:
            pass

        # Use get_latest_response for wire.jsonl-aware extraction (kimi-code)
        # Falls back to tmux capture + cleaning for other agents or when wire
        # returns empty (e.g. wire format mismatch or user typed in tmux directly)
        try:
            cleaned = get_latest_response(chat.project, agent=chat.agent)
        except Exception:
            cleaned = []

        # Skip extraction when agent is idle and no pending message — prevents
        # user typing from leaking into Telegram when there's nothing to send.
        # Exception: if wire produced a response (e.g. user typed directly in tmux),
        # we still want to deliver it.
        if not cleaned and not agent_working and chat.waiting_since is None:
            return

        if not cleaned:
            # Wire file may exist but use an unsupported format, or this is a
            # non-kimi agent — fall back to tmux extraction.
            try:
                cleaned = extract_since_last_input(full_lines, agent=chat.agent)
            except Exception:
                cleaned = []
        dedup = get_dedup()
        new_cleaned = []
        for line in cleaned:
            if dedup.check_and_add(chat.project, line):
                new_cleaned.append(line)
        cleaned = new_cleaned

        # If agent is idle and there's nothing new to send, clear waiting state
        # so the typing indicator stops instead of being stuck for 30s
        if not agent_working and chat.waiting_since is not None and not cleaned:
            logger.debug(
                f"Chat {chat_id}: agent idle, no new output, clearing waiting state"
            )
            chat.waiting_since = None
            chat.typing_start = None
            return

        if not cleaned:
            return

        text = format_for_telegram(cleaned)

        if not text:
            # Same fix: if formatted output is empty and agent is idle, stop typing
            if not agent_working and chat.waiting_since is not None:
                logger.debug(
                    f"Chat {chat_id}: agent idle, formatted text empty, clearing waiting state"
                )
                chat.waiting_since = None
            return

        # Rate limiting: prevent spam and Telegram rate-limit blocks
        now = time.time()
        if now - chat.last_message < 2:
            logger.debug(f"Rate limited chat {chat_id}: skipping message")
            # Clear waiting state if agent is idle so typing doesn't get stuck
            if not agent_working and chat.waiting_since is not None:
                chat.waiting_since = None
                chat.typing_start = None
            return

        try:
            await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                disable_web_page_preview=True,
            )
            chat.last_message = now
            chat.messages_sent += 1
            logger.debug(f"Sent to chat {chat_id}: {text[:50]}")
            # Clear waiting state when we get a response
            chat.waiting_since = None
            chat.typing_start = None
        except Exception as e:
            logger.error(f"Failed to send to {chat_id}: {e}")
            chat.errors_seen += 1
            # Clear waiting state on send failure to prevent stuck typing indicator
            if not agent_working:
                chat.waiting_since = None
                chat.typing_start = None

    async def _send_files_if_any(
        self, chat_id: int, chat: ChatState, lines: list[str]
    ) -> None:
        """Detect and send files created by the agent."""
        project_path = get_project_path(chat.project)
        if project_path is None:
            logger.debug(f"No project path for {chat.project}, skipping file detection")
            return

        files = detect_created_files(lines, project_path)
        logger.debug(f"File detection for {chat.project}: found {len(files)} files")
        if not files:
            return

        for file_path in files:
            file_key = str(file_path)
            if file_key in chat.files_sent:
                continue  # Already sent this file

            # SECURITY: Scan file before sending to Telegram
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(None, scan_file, file_path)
            except ScanError as e:
                logger.warning(f"Blocked malicious file from agent: {file_path} - {e}")
                await self.bot.send_message(  # type: ignore[union-attr]
                    chat_id=chat_id,
                    text=f"🛡️ Blocked file from agent: {file_path.name}\n\nReason: {e}",
                )
                chat.mark_file_sent(file_key)  # Mark as handled so we don't retry
                continue

            # Check file size (Telegram limit is 50MB for bots)
            try:
                size = file_path.stat().st_size
            except OSError:
                logger.warning(f"File disappeared before sending: {file_path}")
                chat.mark_file_sent(file_key)
                continue
            if size > 50 * 1024 * 1024:
                logger.warning(f"File too large to send: {file_path} ({size} bytes)")
                await self.bot.send_message(  # type: ignore[union-attr]
                    chat_id=chat_id,
                    text=f"📎 Generated file (too large to send): {file_path.name} ({size / 1024 / 1024:.1f} MB)",
                )
                chat.mark_file_sent(file_key)
                continue

            try:
                logger.info(f"Sending file to chat {chat_id}: {file_path.name}")
                with open(file_path, "rb") as f:
                    await self.bot.send_document(  # type: ignore[union-attr]
                        chat_id=chat_id,
                        document=f,
                        caption=f"📎 {file_path.name}",
                    )
                chat.mark_file_sent(file_key)
                chat.last_message = time.time()
            except FileNotFoundError:
                logger.warning(f"File disappeared before sending: {file_path}")
                chat.mark_file_sent(file_key)
            except Exception as e:
                logger.error(f"Failed to send file {file_path} to {chat_id}: {e}")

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

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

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
            f"/switch `<name>` - Switch to or start a project\n"
            f"/projects - List running projects\n"
            f"/status - Show bot status\n"
            f"/help - Show this help\n\n"
            f"Send messages or upload files to interact with the AI agent.",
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

    async def _handle_help(self, update: Update, context: CallbackContext) -> None:
        """Handle /help command."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        project = self.get_chat(chat_id).project
        assert update.message is not None

        await update.message.reply_text(
            f"🤖 *GitGantt Bot Help*\n\n"
            f"Current project: `{project}`\n\n"
            f"*Commands:*\n"
            f"`/start` - Start the bot\n"
            f"`/project` - Show current project\n"
            f"`/switch <name>` - Switch to or start a project\n"
            f"`/projects` - List running projects\n"
            f"`/status` - Show bot status\n"
            f"`/help` - Show this help\n\n"
            f"*Tips:*\n"
            f"• Send messages to chat with the AI agent\n"
            f"• Upload files (docs, images) to share with the agent\n"
            f"• Use `/switch <project>` to work on different projects",
            parse_mode="Markdown",
        )

    async def _handle_switch(self, update: Update, context: CallbackContext) -> None:
        """Handle /switch command — starts project if not running."""
        await self._handle_connect_or_switch(update, context, command="switch")

    async def _handle_connect(self, update: Update, context: CallbackContext) -> None:
        """Handle /connect command — starts project if not running."""
        await self._handle_connect_or_switch(update, context, command="connect")

    async def _handle_connect_or_switch(
        self, update: Update, context: CallbackContext, *, command: str
    ) -> None:
        """Shared logic for /switch and /connect."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        args = context.args
        assert update.message is not None

        if not args:
            await update.message.reply_text(
                f"Usage: `/{command} <project_name>`\nExample: `/{command} myproject`",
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

        # Notify user that we're starting (session start can take ~5-10s)
        await context.bot.send_chat_action(chat_id=chat_id, action="typing")

        started, error = await self._ensure_session(project)
        if error:
            await update.message.reply_text(
                f"❌ Failed to start `{project}`:\n{error}",
                parse_mode="Markdown",
            )
            return

        self.set_chat_project(chat_id, project)

        if started:
            await update.message.reply_text(
                f"✅ Started and switched to project: `{project}`",
                parse_mode="Markdown",
            )
        else:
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
            projects = list_sessions()
        except Exception as e:
            logger.debug(f"Failed to list sessions: {e}")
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

    async def _handle_status(self, update: Update, context: CallbackContext) -> None:
        """Handle /status command."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        chat = self.get_chat(chat_id)
        assert update.message is not None

        uptime = int(time.time() - self._start_time)
        lines = [
            "🤖 *Bot Status*",
            "",
            f"Project: `{chat.project}`",
            f"Agent: `{chat.agent}`",
            f"Messages sent: {chat.messages_sent}",
            f"Errors: {chat.errors_seen}",
            f"Uptime: {uptime // 60}m {uptime % 60}s",
            f"Polls: {self._poll_count}",
        ]
        await update.message.reply_text(
            "\n".join(lines),
            parse_mode="Markdown",
        )

    async def _handle_files(self, update: Update, context: CallbackContext) -> None:
        """Handle /files command — list files or send a specific one."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        chat = self.get_chat(chat_id)
        assert update.message is not None

        project_path = get_project_path(chat.project)
        if project_path is None:
            await update.message.reply_text(
                f"❌ Cannot find project directory for `{chat.project}`."
            )
            return

        resolved_project = project_path.resolve()

        args = context.args or []
        if args:
            # Send specific file(s)
            for name in args:
                file_path = (project_path / name).resolve()
                try:
                    file_path.relative_to(resolved_project)
                except ValueError:
                    await update.message.reply_text(f"🚫 Invalid path: `{name}`")
                    continue
                if file_path.is_symlink():
                    await update.message.reply_text(
                        f"🚫 Symlinks not allowed: `{name}`"
                    )
                    continue
                if not file_path.exists() or not file_path.is_file():
                    await update.message.reply_text(f"❌ Not found: `{name}`")
                    continue
                # Size check (Telegram bot limit is 50 MB)
                try:
                    size = file_path.stat().st_size
                except OSError:
                    await update.message.reply_text(f"⚠️ Cannot read `{name}`")
                    continue
                if size > 50 * 1024 * 1024:
                    await update.message.reply_text(
                        f"📎 `{name}` is too large to send ({size / 1024 / 1024:.1f} MB). Max 50 MB."
                    )
                    continue
                # Security scan
                loop = asyncio.get_running_loop()
                try:
                    await loop.run_in_executor(None, scan_file, file_path)
                except ScanError as e:
                    await update.message.reply_text(f"🛡️ Blocked `{name}`: {e}")
                    chat.mark_file_sent(str(file_path))
                    continue
                # Send
                try:
                    logger.info(f"Sending file to chat {chat_id}: {file_path.name}")
                    with open(file_path, "rb") as f:
                        await update.message.reply_document(
                            document=f,
                            caption=f"📎 {file_path.name}",
                        )
                    chat.mark_file_sent(str(file_path))
                except Exception as e:
                    logger.error(f"Failed to send file {file_path} to {chat_id}: {e}")
                    await update.message.reply_text(f"⚠️ Failed to send `{name}`")
            return

        # No args — list files
        try:
            all_entries = list(project_path.iterdir())
        except OSError as e:
            await update.message.reply_text(f"❌ Cannot read directory: {e}")
            return

        files: list[Path] = []
        for p in all_entries:
            try:
                if p.is_file() and not p.is_symlink():
                    files.append(p)
            except OSError:
                continue

        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

        if not files:
            await update.message.reply_text(
                f"📂 No files in `{chat.project}`.\nUse `/files <filename>` to request a specific file."
            )
            return

        lines = [f"📂 Files in `{chat.project}`:"]
        for file_path in files[:20]:
            try:
                size = file_path.stat().st_size
                if size > 1024 * 1024:
                    size_str = f"{size / 1024 / 1024:.1f} MB"
                elif size > 1024:
                    size_str = f"{size / 1024:.1f} KB"
                else:
                    size_str = f"{size} B"
            except OSError:
                size_str = "?"
            lines.append(f"  • `{file_path.name}` ({size_str})")
        if len(files) > 20:
            lines.append(f"  ... and {len(files) - 20} more")
        lines.append("\nSend `/files <filename>` to download one.")

        await update.message.reply_text(
            "\n".join(lines),
            parse_mode="Markdown",
        )

    async def _handle_error(self, update: object, context: CallbackContext) -> None:
        """Log unhandled errors from Telegram handlers and notify user."""
        logger.error(
            f"Unhandled error in handler: {context.error}",
            exc_info=context.error,
        )
        # Notify the user that something went wrong
        if isinstance(update, Update) and update.effective_chat:
            with suppress(Exception):
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="⚠️ An unexpected error occurred. Please try again or check /status.",
                )

    @staticmethod
    def _sanitize_filename(name: str) -> str:
        """Sanitize a filename for safe filesystem storage.

        Strips path traversal, replaces special characters, and limits length.
        """
        # Strip any path components
        name = Path(name).name
        # Replace non-alphanumeric/safe chars with underscore
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)
        # Limit length while preserving extension
        if len(safe) > 128:
            stem = Path(safe).stem[:120]
            suffix = Path(safe).suffix
            safe = stem + suffix
        return safe or "upload"

    async def _handle_document(self, update: Update, context: CallbackContext) -> None:
        """Handle uploaded document."""
        if not update.message or not update.message.document:
            return

        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        chat = self.get_chat(chat_id)
        project = chat.project

        document = update.message.document
        file_name = self._sanitize_filename(document.file_name or "upload")
        file_size = document.file_size or 0

        # Telegram bot API limit is 20 MB
        max_size = 20 * 1024 * 1024
        if file_size > max_size:
            await update.message.reply_text(
                f"❌ File too large ({file_size / 1024 / 1024:.1f} MB). Max 20 MB."
            )
            return

        project_path = get_project_path(project)
        if project_path is None:
            await update.message.reply_text(
                f"❌ Cannot find session `{project}`. Start it first with `/switch {project}`."
            )
            return

        dest_path = project_path / file_name
        # Resolve collisions
        counter = 1
        stem = Path(file_name).stem
        suffix = Path(file_name).suffix
        while dest_path.exists():
            dest_path = project_path / f"{stem}_{counter}{suffix}"
            counter += 1

        try:
            file = await context.bot.get_file(document.file_id)
            await file.download_to_drive(dest_path)
        except Exception as e:
            logger.error(f"Failed to download file for chat {chat_id}: {e}")
            await update.message.reply_text(
                "❌ Failed to download file. Please try again."
            )
            return

        # Scan the file for security issues
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, scan_file, dest_path)
        except ScanError as e:
            logger.warning(f"File upload rejected for chat {chat_id}: {e}")
            # Remove the file since it failed scan
            with suppress(OSError):
                dest_path.unlink()
            await update.message.reply_text(
                f"🛡️ File rejected: {e}\n\nThe file failed security scanning. Please check the file and try again."
            )
            return

        # Build tmux message: caption first (if any), then upload notification
        caption = update.message.caption
        parts: list[str] = []
        if caption:
            parts.append(
                f"[Telegram:{chat_id}] {caption}" if self.include_prefix else caption
            )
        parts.append(f"📎 User uploaded file: {dest_path.name}")
        tmux_msg = "\n".join(parts)
        success = self._send_to_tmux(project, tmux_msg)

        if success:
            await update.message.reply_text(
                f"📎 Uploaded `{dest_path.name}` to project `{project}`."
            )
        else:
            await update.message.reply_text(
                f"⚠️ File saved but could not notify session `{project}`."
            )

    async def _handle_photo(self, update: Update, context: CallbackContext) -> None:
        """Handle uploaded photo."""
        if not update.message or not update.message.photo:
            return

        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        chat = self.get_chat(chat_id)
        project = chat.project

        # Use the highest-resolution photo
        photo = update.message.photo[-1]
        file_name = f"photo_{int(time.time())}_{photo.file_unique_id}.jpg"

        # Telegram bot API limit is 20 MB
        max_size = 20 * 1024 * 1024
        file_size = photo.file_size or 0
        if file_size > max_size:
            await update.message.reply_text(
                f"❌ Photo too large ({file_size / 1024 / 1024:.1f} MB). Max 20 MB."
            )
            return

        project_path = get_project_path(project)
        if project_path is None:
            await update.message.reply_text(
                f"❌ Cannot find session `{project}`. Start it first with `/switch {project}`."
            )
            return

        dest_path = project_path / file_name
        # Resolve collisions (unlikely with timestamp+unique_id, but belt-and-suspenders)
        counter = 1
        stem = Path(file_name).stem
        suffix = Path(file_name).suffix
        while dest_path.exists():
            dest_path = project_path / f"{stem}_{counter}{suffix}"
            counter += 1

        try:
            file = await context.bot.get_file(photo.file_id)
            await file.download_to_drive(dest_path)
        except Exception as e:
            logger.error(f"Failed to download photo for chat {chat_id}: {e}")
            await update.message.reply_text(
                "❌ Failed to download photo. Please try again."
            )
            return

        # Scan the file for security issues
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, scan_file, dest_path)
        except ScanError as e:
            logger.warning(f"Photo upload rejected for chat {chat_id}: {e}")
            with suppress(OSError):
                dest_path.unlink()
            await update.message.reply_text(
                f"🛡️ Photo rejected: {e}\n\n"
                f"The photo failed security scanning. "
                f"Please check the file and try again."
            )
            return

        # Build tmux message: caption first (if any), then upload notification
        caption = update.message.caption
        parts: list[str] = []
        if caption:
            parts.append(
                f"[Telegram:{chat_id}] {caption}" if self.include_prefix else caption
            )
        parts.append(f"📎 User uploaded a photo: {dest_path.name}")
        tmux_msg = "\n".join(parts)
        success = self._send_to_tmux(project, tmux_msg)

        if success:
            await update.message.reply_text(
                f"📎 Uploaded photo to project `{project}`."
            )
        else:
            await update.message.reply_text(
                f"⚠️ Photo saved but could not notify session `{project}`."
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

        logger.debug(f"Telegram message from {chat_id}: {text[:50]}")

        await context.bot.send_chat_action(chat_id=chat_id, action="typing")

        formatted = f"[Telegram:{chat_id}] {text}" if self.include_prefix else text
        success = self._send_to_tmux(project, formatted)

        if success:
            logger.debug(f"Sent to tmux: {text[:50]}")
            # Set waiting state for extended typing indicator
            chat.waiting_since = time.time()
            chat.last_typing = time.time()
            chat.typing_start = time.time()
        else:
            logger.warning(f"send_to_tmux failed for {chat_id}, attempting auto-start")
            # Try to start the session and retry
            started, error = await self._ensure_session(project)
            if started and not error:
                success = self._send_to_tmux(project, formatted)
                if success:
                    chat.waiting_since = time.time()
                    chat.last_typing = time.time()
                    chat.typing_start = time.time()
                    await update.message.reply_text(
                        f"✅ Started `{project}` and sent your message."
                    )
                    return

            # Still failed — inform user
            await update.message.reply_text(
                "⚠️ Failed to send to AI session. The session may have stopped.\n\n"
                f"Try: `/switch {project}` to start it, or `/projects` to check status."
            )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def run(token: str, default_project: str = "gg-manager") -> None:
    """Run the Telegram adapter with retry and health endpoint."""
    adapter = TelegramAdapter(token=token, default_project=default_project)

    # Start health endpoint
    health_server = await _start_health_server()

    # Retry startup on network errors (exponential backoff)
    max_retries = 10
    for attempt in range(1, max_retries + 1):
        try:
            await adapter.start()
            break
        except TimedOut as e:
            if attempt == max_retries:
                logger.error(f"Startup failed after {max_retries} retries: {e}")
                health_server.close()
                await health_server.wait_closed()
                raise
            delay = min(2**attempt, 60)
            logger.warning(
                f"Telegram connection timed out (attempt {attempt}/{max_retries}), "
                f"retrying in {delay}s..."
            )
            await asyncio.sleep(delay)

    # Graceful shutdown on SIGTERM
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _on_signal(signum: int) -> None:
        logger.info(f"Received signal {signum}, shutting down...")
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _on_signal, sig)

    try:
        await stop_event.wait()
    finally:
        await adapter.stop()
        health_server.close()
        await health_server.wait_closed()


def main() -> None:
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="GitGantt Telegram Adapter")
    parser.add_argument("--token", required=True, help="Telegram bot token")
    parser.add_argument("--project", default="gg-manager", help="Default project name")
    args = parser.parse_args()

    asyncio.run(run(args.token, args.project))


__all__ = ["TelegramAdapter", "run", "main"]
