"""Telegram bot adapter.

Connects Telegram chats to GitGantt sessions via libtmux.
"""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import html
import json
import logging
import os
import re
import signal
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar

# Note: SessionError, SessionExists, start_session, list_sessions
# are now re-exported from ggchannels.core for consistency
from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.error import (
    BadRequest,
    Conflict,
    NetworkError,
    TelegramError,
    TimedOut,
)
from telegram.ext import (
    Application,
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from ggchannels.core import (
    DEFAULT_AGENT,
    AgentState,
    ScanError,
    SessionError,
    SessionExists,
    capture_tmux,
    detect_created_files,
    detect_quota_error,
    detect_state,
    detect_state_from_lines,
    extract_since_last_input,
    format_for_telegram,
    get_dedup,
    get_project_path,
    list_sessions,
    recorded_agent,
    scan_file,
    send_key_tmux,
    send_to_tmux,
    start_session,
    strip_ansi,
    validate_project,
    window_agent_hint,
)

logger = logging.getLogger(__name__)

# Verbose debug logging toggle. Set GG_TELEGRAM_VERBOSE=1 to enable
# per-poll debug output (wire extraction, file detection, dedup).
_VERBOSE = os.environ.get("GG_TELEGRAM_VERBOSE", "").lower() in ("1", "true", "yes")


def _vdebug(msg: str, *args: object, **kwargs: object) -> None:
    """Verbose debug log — only emitted when GG_TELEGRAM_VERBOSE is set.

    Use for high-frequency per-poll diagnostics that would spam logs
    in normal operation but are useful when tracing a specific issue.
    """
    if _VERBOSE:
        logger.debug(msg, *args, **kwargs)  # type: ignore[arg-type]


def _configure_logging() -> None:
    """Configure logging for the adapter. Idempotent — safe to call multiple times."""
    root = logging.getLogger()
    # Only add handler if none exists (prevents accumulation on re-import)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        root.addHandler(handler)
    # Allow log level override via environment (e.g., WARNING to reduce noise)
    level = os.environ.get("GG_TELEGRAM_LOG_LEVEL", "INFO").upper()
    root.setLevel(getattr(logging, level, logging.INFO))
    # Suppress noisy third-party loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)
    logging.getLogger("libtmux").setLevel(logging.WARNING)


def _log_polling_error(error: TelegramError) -> None:
    """Log a getUpdates failure instead of PTB's per-retry traceback.

    The updater retries TelegramErrors forever with exponential backoff, so a
    burst of Telegram-side 502s (``NetworkError: Bad Gateway``) recovers on its
    own. PTB's default callback logs every attempt at ERROR with a full
    traceback, turning that recovery into pages of log noise. Transient
    network failures get one line; anything actionable (a ``BadRequest`` or a
    second poller causing ``Conflict``) keeps its traceback.

    ``TimedOut`` and ``RetryAfter`` never reach this callback: PTB's retry loop
    handles both before invoking ``on_err_cb``.
    """
    # BadRequest subclasses NetworkError, but it means our request was wrong,
    # not that the network failed, so it must stay visible as an error.
    if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        logger.warning("Telegram polling error (retrying): %s", error)
    else:
        logger.error("Telegram polling error (retrying): %s", error, exc_info=error)


# ---------------------------------------------------------------------------
# Wire tail reader — incremental wire.jsonl reader for kimi-code sessions
# ---------------------------------------------------------------------------


@dataclass
class WireQuestion:
    """A user question extracted from a transcript, ready to send to Telegram."""

    text: str
    reply_markup: InlineKeyboardMarkup | None
    question_uuid: str


def _build_question(questions: list[dict], question_uuid: str) -> WireQuestion | None:
    """Build a Telegram question with inline keyboard from agent questions.

    Shared by the kimi wire reader (``AskUserQuestion`` args) and the omp
    session reader (``ask`` tool arguments) — both use the same
    ``{header?, question, options[{label, description?}]}`` shape.

    Args:
        questions: Question objects as persisted by the agent.
        question_uuid: Stable identifier of the tool call (used for callbacks).

    Returns:
        A WireQuestion, or None when there is nothing to ask.
    """
    if not questions:
        return None

    parts: list[str] = []
    buttons: list[list[InlineKeyboardButton]] = []
    # Stable short ID for callback data: always use it so lookup does not
    # have to know whether the original UUID was truncated.
    short_id = hashlib.sha256(question_uuid.encode()).hexdigest()[:12]

    for qidx, q in enumerate(questions):
        header = str(q.get("header") or "").strip()
        question = str(q.get("question") or "").strip()
        if header:
            parts.append(header)
        if question:
            parts.append(f"🤔 {question}")

        row: list[InlineKeyboardButton] = []
        for idx, opt in enumerate(q.get("options", [])):
            label = str(opt.get("label") or "").strip()
            desc = str(opt.get("description") or "").strip()
            if not label:
                continue
            # Show description as the button text when available, otherwise label
            button_text = (desc if desc else label)[:64]
            # Callback data: q:<short_id>:<question_index>:<option_index>
            callback_data = f"q:{short_id}:{qidx}:{idx}"
            row.append(InlineKeyboardButton(button_text, callback_data=callback_data))
            # Display the option label/description in the message body too
            if desc:
                parts.append(f"• {label} — {desc}")
            else:
                parts.append(f"• {label}")
        if row:
            buttons.append(row)

    if not parts:
        return None

    reply_markup = InlineKeyboardMarkup(buttons) if buttons else None
    return WireQuestion(
        text="\n".join(parts),
        reply_markup=reply_markup,
        question_uuid=question_uuid,
    )


class WireTailReader:
    """Incremental reader for kimi-code wire.jsonl files.

    wire.jsonl is append-only, so we can track file position and only read
    new lines. This avoids re-reading the entire growing file every poll.

    The reader accumulates events in memory and extracts assistant text from
    the most recent turn. It returns only *new* text that hasn't been returned
    before, using a content hash for deduplication.
    """

    def __init__(self, wire_path: Path) -> None:
        self.wire_path = wire_path
        self._position = 0
        self._inode: int | None = None
        self._size = 0
        self._events: list[dict] = []
        self._last_returned_hash: str | None = None
        # Track returned event UUIDs so questions and content parts are only
        # sent once even if the same text appears in a later turn.
        self._returned_uuids: set[str] = set()
        # Track AskUserQuestion answers across prunes so we can tell whether the
        # latest question is still pending.
        self._answered_tool_call_ids: set[str] = set()
        # Tool call/result events are kept unpruned so we can detect pending
        # questions even after the user sends more messages.
        self._tool_events: list[dict] = []
        self._reset()

    def _reset(self) -> None:
        """Reset state when file is truncated or replaced.

        Keep dedup tracking (returned UUIDs/hashes and answered question IDs)
        across rewrites so a compacted or rotated wire file does not cause old
        messages/questions to be re-delivered to Telegram.
        """
        self._position = 0
        self._events = []
        try:
            stat = self.wire_path.stat()
            self._inode = stat.st_ino
            self._size = stat.st_size
        except OSError:
            self._inode = None
            self._size = 0

    def _file_changed(self) -> bool:
        """Check if the file has been replaced or truncated."""
        try:
            stat = self.wire_path.stat()
            return (
                (self._inode is not None and stat.st_ino != self._inode)  # replaced
                or stat.st_size < self._size  # truncated
            )
        except OSError:
            return True  # File disappeared

    def _read_new_events(self) -> list[dict]:
        """Read only new lines from the wire file since last read.

        A trailing line without a newline is only consumed once it parses as
        complete JSON. A torn line (writer mid-append) that we skipped past
        would otherwise be lost forever, since the completed bytes land
        before our offset — silent message loss with no error.
        """
        if self._file_changed():
            self._reset()

        new_events: list[dict] = []
        try:
            with open(self.wire_path, "rb") as f:
                f.seek(self._position)
                chunk = f.read()
            consumed = len(chunk)
            if chunk and not chunk.endswith(b"\n"):
                last_nl = chunk.rfind(b"\n")
                tail = chunk[last_nl + 1 :] if last_nl >= 0 else chunk
                try:
                    json.loads(tail.decode("utf-8", errors="replace").strip())
                except (json.JSONDecodeError, UnicodeDecodeError):
                    # Torn line: leave it for the next read.
                    consumed = last_nl + 1 if last_nl >= 0 else 0
            if consumed:
                text = chunk[:consumed].decode("utf-8", errors="replace")
                for line in text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        new_events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
                self._position += consumed
            try:
                stat = self.wire_path.stat()
                self._size = stat.st_size
                self._inode = stat.st_ino
            except OSError:
                pass
        except OSError:
            pass
        return new_events

    def _record_tool_results(self, events: list[dict]) -> None:
        """Record which AskUserQuestion tool calls have been answered."""
        for event in events:
            if event.get("type") != "context.append_loop_event":
                continue
            evt = event.get("event", {})
            evt_type = evt.get("type")
            if evt_type == "tool.result":
                # kimi-code emits distinct uuid and toolCallId for the same
                # call (e.g. uuid=…-…, toolCallId=call_00_…); a question's
                # uuid equals the result's parentUuid. Track both identifiers
                # so an answered question is never re-sent after a restart.
                for cid in (evt.get("toolCallId"), evt.get("parentUuid")):
                    if cid:
                        self._answered_tool_call_ids.add(cid)
                self._tool_events.append(event)
            elif evt_type == "tool.call" and evt.get("name") == "AskUserQuestion":
                self._tool_events.append(event)

    def _format_question(self, evt: dict) -> WireQuestion | None:
        """Format an AskUserQuestion tool call as a Telegram question with inline keyboard."""
        args = evt.get("args", {})
        question_uuid = str(evt.get("uuid") or evt.get("toolCallId") or "")
        return _build_question(args.get("questions", []), question_uuid)

    def _extract_text_from_events(
        self, events: list[dict]
    ) -> tuple[list[str], list[str]]:
        """Extract new assistant text from a list of events.

        Returns (finalized_text_parts, live_text_parts). Questions are handled
        separately via read_question() so they can be sent with inline keyboards.
        Uses event UUIDs to ensure each content part is only returned once.
        """
        finalized: list[str] = []
        live: list[str] = []

        for event in events:
            event_type = event.get("type")

            if event_type == "context.append_loop_event":
                evt = event.get("event", {})
                evt_type = evt.get("type")
                uuid = evt.get("uuid") or evt.get("toolCallId")

                # Questions are extracted separately so they can carry inline keyboards
                if evt_type == "tool.call" and evt.get("name") == "AskUserQuestion":
                    continue

                if evt_type == "content.part":
                    if uuid and uuid in self._returned_uuids:
                        continue
                    part = evt.get("part", {})
                    if part.get("type") != "text":
                        continue
                    text = part.get("text", "")
                    if not text.strip():
                        continue
                    live.append(text)
                    if uuid:
                        self._returned_uuids.add(uuid)

            # Finalized assistant messages (used by some wire formats/tests)
            elif event_type == "context.append_message":
                msg = event.get("message", {})
                if msg.get("role") == "assistant":
                    for item in msg.get("content", []):
                        if item.get("type") == "text":
                            text = item.get("text", "")
                            if text.strip():
                                finalized.append(text)

        return finalized, live

    @staticmethod
    def _is_real_user_message(event: dict) -> bool:
        """Return True for real user messages, skip system pseudo-messages.

        Handles both the legacy context.append_message format and the newer
        turn.prompt format used by recent kimi-code versions.

        System-injected messages (anything starting with ``<system``) are not
        real user input and must not reset the response window. This covers
        ``<system-reminder>`` hints and ``<system>Previous context has been
        compacted...</system>`` compaction output.
        """
        event_type = event.get("type")

        def _is_system_text(text: object) -> bool:
            return str(text).lstrip().startswith("<system")

        if event_type == "turn.prompt":
            input_items = event.get("input", [])
            if not input_items:
                return False
            first = input_items[0]
            if isinstance(first, dict) and first.get("type") == "text":
                return not _is_system_text(first.get("text", ""))
            return False

        if event_type != "context.append_message":
            return False
        msg = event.get("message", {})
        if msg.get("role") != "user":
            return False
        content = msg.get("content", [])
        if not content:
            return False
        first_item = content[0]
        if not isinstance(first_item, dict):
            return False
        return not _is_system_text(first_item.get("text", ""))

    def _find_last_real_user_idx(self) -> int:
        """Return index of the last real user message, or -1 if none."""
        last_user_idx = -1
        for i, event in enumerate(self._events):
            if self._is_real_user_message(event):
                last_user_idx = i
        return last_user_idx

    def _return_if_new(self, result: list[str]) -> list[str]:
        """Return result only if its content hash differs from last returned."""
        if not result:
            return []
        content_hash = hashlib.sha256("".join(result).encode()).hexdigest()[:16]
        if content_hash == self._last_returned_hash:
            return []
        self._last_returned_hash = content_hash
        return result

    def read(self) -> list[str]:
        """Read new assistant text and questions from the current turn.

        Returns only content that hasn't been returned in a previous call.
        Uses event UUIDs for questions/content parts and content hashing as a
        safety net to detect truly new responses.
        """
        new_events = self._read_new_events()
        if not new_events and not self._events:
            return []

        self._events.extend(new_events)
        self._record_tool_results(new_events)

        # Extract assistant text from the most recent turn.
        # Skip system-reminder pseudo-messages (they are injected by the agent
        # framework and are not real user input, so they should not reset the
        # current response window).
        last_user_idx = self._find_last_real_user_idx()

        # MEMORY FIX: Prune events before the last user message.
        # Events before the last user message are irrelevant for future
        # extraction — we only care about the current turn. This prevents
        # unbounded memory growth as the wire file grows over a long session.
        if last_user_idx > 0:
            self._events = self._events[last_user_idx:]
            last_user_idx = 0

        start_idx = last_user_idx if last_user_idx >= 0 else 0
        finalized, live = self._extract_text_from_events(self._events[start_idx:])

        # Prefer finalized messages over live chunks; questions are returned
        # alongside live chunks so the user sees prompts even when idle.
        result = finalized if finalized else live
        return self._return_if_new(result)

    def read_latest(self) -> list[str]:
        """Read the latest assistant text and questions regardless of turn.

        This is useful when switching to a project and the user wants to see
        the most recent meaningful response, even if it belongs to a previous
        turn. Event UUID tracking prevents sending the same content twice.
        """
        new_events = self._read_new_events()
        self._events.extend(new_events)
        self._record_tool_results(new_events)

        finalized, live = self._extract_text_from_events(self._events)
        result = finalized if finalized else live
        return self._return_if_new(result)

    def read_pending_question(self) -> WireQuestion | None:
        """Return the latest unanswered AskUserQuestion, if any.

        Scans the unpruned tool-event history so pending questions are still
        found after the user sends more messages. Marks the returned question
        as seen so the polling loop won't send it again. Returns None if there
        is no pending question or if it has already been returned/answered.
        """
        new_events = self._read_new_events()
        self._events.extend(new_events)
        self._record_tool_results(new_events)

        latest_question: dict | None = None
        latest_uuid: str | None = None

        for event in self._tool_events:
            evt = event.get("event", {})
            if evt.get("type") == "tool.call" and evt.get("name") == "AskUserQuestion":
                latest_question = evt
                latest_uuid = evt.get("uuid") or evt.get("toolCallId")

        if not latest_question or not latest_uuid:
            return None

        if latest_uuid in self._returned_uuids:
            return None
        if latest_uuid in self._answered_tool_call_ids:
            return None

        question = self._format_question(latest_question)
        if question:
            self._returned_uuids.add(latest_uuid)
        return question


# Per-project wire reader cache
_wire_readers: dict[str, WireTailReader] = {}


def _dedup_key(chat_id: int, project: str) -> str:
    """Delivery namespace for a chat.

    Several chats can watch one session (the docent bot has a group and a
    private chat). With a project-wide namespace the first chat to poll
    consumes the transcript text and the others receive nothing, so delivery
    state — and the reader that tracks it — is scoped per chat.
    """
    return f"{chat_id}:{project}"


def _get_wire_reader(wire_path: Path, scope: str = "") -> WireTailReader:
    """Get or create a WireTailReader for a given wire path.

    ``scope`` namespaces the reader's delivery state (see ``_dedup_key``).
    """
    key = f"{wire_path}|{scope}" if scope else str(wire_path)
    if key not in _wire_readers:
        _wire_readers[key] = WireTailReader(wire_path)
    return _wire_readers[key]


# ---------------------------------------------------------------------------
# Wire file reader base — incremental position tracking for append-only wires
# ---------------------------------------------------------------------------


class _WireFileReader:
    """Incremental reader over an append-only JSONL transcript.

    Tracks the file byte offset so each poll only reads new lines. Detects
    file replacement/truncation and resets position accordingly. Subclasses
    provide the interpretation of the events.

    Despite the name (and the inherited ``wire_path`` attribute), this is
    generic: ``OmpTailReader`` points it at an omp session JSONL.
    """

    def __init__(self, wire_path: Path) -> None:
        self.wire_path = wire_path
        self._position = 0
        self._inode: int | None = None
        self._size = 0
        # Readers are cached per wire path and may be polled from multiple
        # executor threads when several chats share one session. Serialize
        # position bookkeeping so concurrent polls cannot double-read or skip
        # events.
        self._lock = threading.RLock()
        self._reset()

    def _reset(self) -> None:
        """Reset state when file is truncated or replaced."""
        self._position = 0
        try:
            stat = self.wire_path.stat()
            self._inode = stat.st_ino
            self._size = stat.st_size
        except OSError:
            self._inode = None
            self._size = 0

    def _file_changed(self) -> bool:
        """Check if the file has been replaced or truncated."""
        try:
            stat = self.wire_path.stat()
            return (
                (self._inode is not None and stat.st_ino != self._inode)  # replaced
                or stat.st_size < self._size  # truncated
            )
        except OSError:
            return True  # File disappeared

    def _read_new_events(self) -> list[dict]:
        """Read only new lines from the wire file since last read.

        A trailing line without a newline is only consumed once it parses as
        complete JSON. A torn line (writer mid-append) that we skipped past
        would otherwise be lost forever, since the completed bytes land
        before our offset — silent message loss with no error.
        """
        with self._lock:
            if self._file_changed():
                self._reset()

            new_events: list[dict] = []
            try:
                with open(self.wire_path, "rb") as f:
                    f.seek(self._position)
                    chunk = f.read()
                consumed = len(chunk)
                if chunk and not chunk.endswith(b"\n"):
                    last_nl = chunk.rfind(b"\n")
                    tail = chunk[last_nl + 1 :] if last_nl >= 0 else chunk
                    try:
                        json.loads(tail.decode("utf-8", errors="replace").strip())
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        # Torn line: leave it for the next read.
                        consumed = last_nl + 1 if last_nl >= 0 else 0
                if consumed:
                    text = chunk[:consumed].decode("utf-8", errors="replace")
                    for line in text.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            new_events.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
                    self._position += consumed
                try:
                    stat = self.wire_path.stat()
                    self._size = stat.st_size
                    self._inode = stat.st_ino
                except OSError:
                    pass
            except OSError:
                pass
            return new_events


# ---------------------------------------------------------------------------
# Wire quota reader — structured quota-failure detection for kimi-code sessions
# ---------------------------------------------------------------------------

# Quota failure text is matched against kimi-code's structured turn.ended
# error (code + message). A quota failure is identified by its provider error
# code, HTTP 403, and quota keywords in the message — a model switch completes
# successfully and carries no error at all. This classifier intentionally
# mirrors gg-core's detect_quota_error phrasing, but operates on the
# structured error object rather than tmux text.
_WIRE_QUOTA_CODES = (
    "provider.auth_error",
    "provider.api_error",
    "provider.rate_limit_error",
)

# Provider-side timeout/processing-failure wording. These are *not* quota
# failures; they need their own Telegram feedback so the user knows the request
# stalled upstream rather than blaming the local session.
_WIRE_TIMEOUT_KEYWORDS = (
    "900-second",
    "unable to start processing",
    "timeout limit",
)


def _wire_error_is_quota(err: dict) -> bool:
    """Return True when a turn.ended error object is a quota/usage failure."""
    code = str(err.get("code") or "")
    if code not in _WIRE_QUOTA_CODES:
        # Generic 403 without a known quota code is not actionable — provider
        # auth failures (bad key, disabled account) are not quota.
        return False
    details = err.get("details") or {}
    if details.get("statusCode") not in (403, "403"):
        return False
    message = str(err.get("message") or "")
    is_quota = any(
        kw in message.lower()
        for kw in ("usage limit", "quota", "rate limit", "billing")
    )
    if not is_quota:
        # A provider 403 failure that is not a quota message (bad key, disabled
        # account, or a reworded quota error) — log at debug so a kimi-code
        # message-format change is visible without notifying the user.
        logger.debug(
            "wire provider 403 failed turn without quota wording: code=%s message=%r",
            code,
            message[:200],
        )
    return is_quota


def _wire_error_is_timeout(err: dict) -> bool:
    """Return True when a turn.ended error object is a provider timeout."""
    message = str(err.get("message") or "").lower()
    return any(kw in message for kw in _WIRE_TIMEOUT_KEYWORDS)


class WireQuotaReader(_WireFileReader):
    """Incremental reader that reports fresh provider-failed turns.

    kimi-code records each finished turn as a ``turn.ended`` event carrying a
    ``reason`` ("completed" | "failed") and, on failure, an ``error`` object.
    A model switch completes successfully and produces *no* failure event, so
    only genuine provider failures surface here — unlike scanning tmux history,
    which keeps stale quota text alive forever.
    """

    def read_new_failed_error(self, after_ms: float | None = None) -> dict | None:
        """Return the error object of the latest *new* failed turn, if any.

        Args:
            after_ms: Only consider turn.ended events newer than this epoch ms
                timestamp (when the user's pending message was sent). Stale
                failures from earlier turns are ignored.

        Returns:
            The provider error dict, or None.
        """
        with self._lock:
            latest_error: dict | None = None
            latest_time: int | float = 0
            for event in self._read_new_events():
                if event.get("type") != "turn.ended":
                    continue
                if event.get("reason") != "failed":
                    continue
                t = event.get("time") or 0
                if after_ms is not None and (
                    not isinstance(t, (int, float)) or t < after_ms
                ):
                    continue
                err = event.get("error") or {}
                if t >= latest_time:
                    latest_error = err
                    latest_time = t
            return latest_error

    def read_new_quota_failure(self, after_ms: float | None = None) -> str | None:
        """Return a quota error message if a *new* failed turn hit quota."""
        err = self.read_new_failed_error(after_ms)
        if err and _wire_error_is_quota(err):
            return str(err.get("message") or "").strip() or "Provider quota error"
        return None

    def read_new_timeout_failure(self, after_ms: float | None = None) -> str | None:
        """Return a timeout error message if a *new* failed turn timed out."""
        err = self.read_new_failed_error(after_ms)
        if err and _wire_error_is_timeout(err):
            return (
                str(err.get("message") or "").strip() or "Provider processing timeout"
            )
        return None


# Per-wire-path quota readers
_wire_quota_readers: dict[str, WireQuotaReader] = {}


def _get_wire_quota_reader(wire_path: Path, scope: str = "") -> WireQuotaReader:
    key = f"{wire_path}|{scope}" if scope else str(wire_path)
    if key not in _wire_quota_readers:
        _wire_quota_readers[key] = WireQuotaReader(wire_path)
    return _wire_quota_readers[key]


def _detect_provider_errors_for(
    project: str,
    since_ms: float | None,
    full_lines: list[str] | None,
    scope: str = "",
) -> tuple[str | None, str | None]:
    """Detect fresh provider errors for a project.

    For kimi sessions the wire is authoritative: a fresh failed turn with a
    provider quota or timeout error is reported. Falls back to the current-turn
    tmux text scan for non-wire (non-kimi) sessions (quota only).

    Returns:
        (quota_error, timeout_error) — one or both may be None.
    """
    try:
        transcript_path, kind = _structured_transcript(project)
    except Exception:
        transcript_path, kind = None, "none"
    if transcript_path is not None and transcript_path.exists():
        if kind == "omp-session":
            omp_message = _get_omp_error_reader(transcript_path, scope).read_new_error(
                after_ms=since_ms
            )
            if omp_message:
                if _omp_error_is_quota(omp_message):
                    return omp_message, None
                if _omp_error_is_timeout(omp_message):
                    return None, omp_message
                logger.debug("unhandled omp failed turn: message=%r", omp_message[:200])
            return None, None

        if kind == "jcode-session":
            # jcode's checkpoint statuses (Crashed/Error/RateLimited) carry no
            # turn timestamp, so they cannot be matched to the pending message;
            # fall back to the pane's quota scan for this agent.
            return detect_quota_error(_tail_since_last_input(full_lines or [])), None

        reader = _get_wire_quota_reader(transcript_path, scope)
        err = reader.read_new_failed_error(after_ms=since_ms)
        if err:
            message = str(err.get("message") or "").strip()
            if _wire_error_is_quota(err):
                return message or "Provider quota error", None
            if _wire_error_is_timeout(err):
                return None, message or "Provider processing timeout"
            logger.debug(
                "unhandled provider failed turn: code=%s message=%r",
                err.get("code"),
                message[:200],
            )
        return None, None
    # No structured transcript: fall back to tmux text (unstructured sessions).
    return detect_quota_error(_tail_since_last_input(full_lines or [])), None


class WireTailStateReader(_WireFileReader):
    """Incremental state detector for kimi-code wire.jsonl files.

    wire.jsonl is append-only, so we can track file position and only read
    new lines. This avoids re-reading the entire growing file every poll
    just to detect whether the agent is WORKING or IDLE.

    The reader maintains a sliding window of the last 100 events and tracks
    open steps (step.begin without matching step.end). If any step is open,
    the agent is considered WORKING.
    """

    # Number of recent events to keep for state detection
    _WINDOW_SIZE = 100

    def __init__(self, wire_path: Path) -> None:
        self._recent_events: deque[dict] = deque(maxlen=self._WINDOW_SIZE)
        super().__init__(wire_path)

    def _reset(self) -> None:
        """Reset state when file is truncated or replaced."""
        self._recent_events.clear()
        super()._reset()

    def is_working(self) -> bool:
        """Return True if the agent has any open step in recent events."""
        new_events = self._read_new_events()
        for event in new_events:
            self._recent_events.append(event)

        open_steps: set[str] = set()
        for event in self._recent_events:
            if event.get("type") != "context.append_loop_event":
                continue
            evt = event.get("event", {})
            evt_type = evt.get("type")
            uuid = evt.get("uuid")
            if not uuid:
                continue
            if evt_type == "step.begin":
                open_steps.add(uuid)
            elif evt_type == "step.end":
                open_steps.discard(uuid)

        return bool(open_steps)


# Per-project wire state reader cache
_wire_state_readers: dict[str, WireTailStateReader] = {}


def _get_wire_state_reader(wire_path: Path) -> WireTailStateReader:
    """Get or create a WireTailStateReader for a given wire path."""
    key = str(wire_path)
    if key not in _wire_state_readers:
        _wire_state_readers[key] = WireTailStateReader(wire_path)
    return _wire_state_readers[key]


def _detect_wire_state(project: str, agent: str | None = None) -> AgentState:
    """Detect agent state using incremental transcript tail reading.

    Handles both structured transcripts (kimi ``wire.jsonl``, omp session
    JSONL). Falls back to gg-core's ``detect_state`` only if no transcript is
    found. This avoids reading the entire growing transcript every poll.

    Args:
        project: Project name.
        agent: Agent type. When None it is resolved from the session (marker,
            then tmux window); callers that already know the agent should pass
            it to avoid a libtmux lookup on every poll.
    """
    transcript_path, kind = _structured_transcript(project, agent)

    if transcript_path is not None and transcript_path.exists():
        try:
            if kind == "omp-session":
                working = _get_omp_state_reader(transcript_path).is_working()
            elif kind == "kimi-wire":
                working = _get_wire_state_reader(transcript_path).is_working()
            else:
                # jcode's journal is batch-flushed (up to ~1 min after a turn),
                # so transcript state lags badly; the pane is real-time. Use
                # gg-core's pane-based detection below.
                return detect_state(project)
            return AgentState.WORKING if working else AgentState.IDLE
        except Exception:
            pass

    # Fallback to gg-core's state detection (reads full transcript or tmux)
    return detect_state(project)


# ---------------------------------------------------------------------------
# Wire path helpers
# ---------------------------------------------------------------------------


def _find_kimi_wire_path_uncached(project: str) -> Path | None:
    """Find the active kimi-code wire.jsonl for a project.

    kimi-code keys session dirs by the *working directory* the agent runs
    in. That usually matches ``~/<project>``, but a tmux session may run in
    a different tree (e.g. session ``darkside`` in
    ``~/websites/darksideofmymind-11ty``). Try the project-name lookup
    first; if it misses, resolve the live tmux pane cwd and retry with that
    so wire-based extraction (not leaky tmux fallback) is used.
    """
    from gg_core.core.wire import find_kimi_wire_path as _core_find

    wire: Path | None = _core_find(project)
    if wire is not None:
        return wire

    cwd = get_project_path(project)
    if cwd is None:
        return None
    return _core_find(project, working_dir=str(cwd))  # type: ignore[no-any-return]


# Time-based cache for wire path lookups: (project) -> (path, timestamp)
_wire_path_cache: dict[str, tuple[Path | None, float]] = {}
_WIRE_PATH_CACHE_TTL = 60.0


def _find_kimi_wire_path_cached(project: str) -> Path | None:
    """Cached version of _find_kimi_wire_path with 60s TTL."""
    now = time.time()
    if project in _wire_path_cache:
        path, cached_at = _wire_path_cache[project]
        if now - cached_at < _WIRE_PATH_CACHE_TTL:
            return path
    # Cache miss or expired — call the underlying function
    path = _find_kimi_wire_path_uncached(project)
    _wire_path_cache[project] = (path, now)
    return path


# Public name points to the cached version
_find_kimi_wire_path = _find_kimi_wire_path_cached


def _extract_kimi_wire_text(wire_path: Path, scope: str = "") -> list[str]:
    """Extract latest assistant text using incremental wire reader (current turn)."""
    reader = _get_wire_reader(wire_path, scope)
    return reader.read()


def _extract_kimi_wire_text_latest(wire_path: Path, scope: str = "") -> list[str]:
    """Extract the latest assistant text regardless of turn boundaries."""
    reader = _get_wire_reader(wire_path, scope)
    return reader.read_latest()


def _extract_kimi_wire_pending_question(
    wire_path: Path, scope: str = ""
) -> WireQuestion | None:
    """Return the latest unanswered AskUserQuestion from the wire, if any."""
    reader = _get_wire_reader(wire_path, scope)
    return reader.read_pending_question()


def _get_question_option_label(
    wire_path: Path, short_id: str, question_index: int, option_index: int
) -> str | None:
    """Look up the option label for a given callback payload.

    Uses a fresh reader so the production reader's position and dedup state
    are not mutated by a callback lookup.
    """
    # Fresh reader: loads the file without affecting the cached production reader.
    reader = WireTailReader(wire_path)
    reader.read()
    for event in reader._tool_events:
        evt = event.get("event", {})
        if evt.get("type") != "tool.call" or evt.get("name") != "AskUserQuestion":
            continue
        uuid = evt.get("uuid") or evt.get("toolCallId")
        if not uuid:
            continue
        if hashlib.sha256(uuid.encode()).hexdigest()[:12] != short_id:
            continue
        args = evt.get("args", {})
        questions = args.get("questions", [])
        if not (0 <= question_index < len(questions)):
            return None
        options = questions[question_index].get("options", [])
        if 0 <= option_index < len(options):
            return options[option_index].get("label", "")  # type: ignore[no-any-return]
    return None


# ---------------------------------------------------------------------------
# omp session reader — structured transcript for oh-my-pi sessions
#
# omp appends one JSON object per line to
# ~/.omp/agent/sessions/<encoded-cwd>/<timestamp>_<sessionId>.jsonl and writes
# an assistant turn once, at message end. Text, thinking and tool calls share
# the assistant message's content array, so returning only text blocks keeps
# Telegram output as quiet as the kimi wire path (no tool chatter, no thinking).
# ---------------------------------------------------------------------------

# A failed omp turn is an assistant message with stopReason "error" and an
# errorMessage (omp has no structured turn.ended error object like kimi).
_OMP_QUOTA_KEYWORDS = ("usage limit", "quota", "rate limit", "billing", "403")


def _omp_error_is_quota(message: str) -> bool:
    """Return True when a failed omp turn looks like a quota/usage failure."""
    lowered = message.lower()
    return any(keyword in lowered for keyword in _OMP_QUOTA_KEYWORDS)


def _omp_error_is_timeout(message: str) -> bool:
    """Return True when a failed omp turn looks like a provider timeout."""
    lowered = message.lower()
    return any(keyword in lowered for keyword in _WIRE_TIMEOUT_KEYWORDS)


class OmpTailReader(_WireFileReader):
    """Incremental reader for omp session JSONL transcripts.

    Returns assistant text only: thinking blocks and tool calls are skipped, so
    a turn that runs ten tools still produces at most a few short messages.
    Deduplication is by assistant message id, plus a content hash as a safety
    net, mirroring ``WireTailReader``.
    """

    #: Recent entries retained for state detection.
    _WINDOW_SIZE = 100

    def __init__(self, session_path: Path) -> None:
        self._entries: list[dict] = []
        # Ids already returned: assistant message ids and ask toolCall ids.
        self._returned_ids: set[str] = set()
        self._last_returned_hash: str | None = None
        # ask tool calls are kept unpruned so pending questions survive later
        # user messages (mirrors WireTailReader._tool_events).
        self._tool_calls: list[dict] = []
        self._answered_tool_call_ids: set[str] = set()
        super().__init__(session_path)

    def _reset(self) -> None:
        """Reset readings on truncation/replacement; keep dedup state."""
        self._entries = []
        self._tool_calls = []
        super()._reset()

    # -- state ---------------------------------------------------------------
    @staticmethod
    def _entry_state(entry: dict) -> AgentState | None:
        """State implied by one entry, or None when it is not decisive."""
        entry_type = entry.get("type")
        if entry_type == "message":
            message = entry.get("message", {})
            role = message.get("role")
            if role in ("user", "toolResult", "bashExecution", "pythonExecution"):
                return AgentState.WORKING
            if role == "assistant":
                if message.get("stopReason") == "toolUse":
                    return AgentState.WORKING
                return AgentState.IDLE
            return None
        if entry_type == "custom":
            custom_type = entry.get("customType")
            if custom_type == "tool_execution_start":
                return AgentState.WORKING
            if custom_type == "session_exit":
                return AgentState.IDLE
        return None

    def is_working(self) -> bool:
        """True while the newest decisive entry is an open turn."""
        self._entries.extend(self._read_new_events())
        if len(self._entries) > self._WINDOW_SIZE:
            del self._entries[: -self._WINDOW_SIZE]
        for entry in reversed(self._entries):
            state = self._entry_state(entry)
            if state is not None:
                return bool(state == AgentState.WORKING)
        return False

    # -- text ----------------------------------------------------------------
    @staticmethod
    def _assistant_text(message: dict) -> list[str]:
        """Non-empty text blocks of an assistant message (no thinking/tools)."""
        return [
            block.get("text", "")
            for block in message.get("content", [])
            if block.get("type") == "text" and block.get("text")
        ]

    @staticmethod
    def _is_real_user_message(entry: dict) -> bool:
        """True for real user turns; system-injected context does not reset."""
        if entry.get("type") != "message":
            return False
        message = entry.get("message", {})
        if message.get("role") != "user":
            return False
        content = message.get("content", [])
        if not content:
            return False
        first = content[0]
        if not isinstance(first, dict):
            return False
        return not str(first.get("text", "")).lstrip().startswith("<system")

    def _find_last_real_user_idx(self) -> int:
        """Return index of the last real user message, or -1 if none."""
        last = -1
        for index, entry in enumerate(self._entries):
            if self._is_real_user_message(entry):
                last = index
        return last

    def _collect_new_text(self, entries: list[dict]) -> list[str]:
        """Text blocks of assistant messages not returned before."""
        collected: list[str] = []
        for entry in entries:
            if entry.get("type") != "message":
                continue
            message = entry.get("message", {})
            if message.get("role") != "assistant":
                continue
            text = self._assistant_text(message)
            if not text:
                continue
            entry_id = str(entry.get("id") or "")
            if entry_id and entry_id in self._returned_ids:
                continue
            if entry_id:
                self._returned_ids.add(entry_id)
            collected.extend(text)
        return collected

    def _return_if_new(self, result: list[str]) -> list[str]:
        """Return result only if its content hash differs from last returned."""
        if not result:
            return []
        content_hash = hashlib.sha256("".join(result).encode()).hexdigest()[:16]
        if content_hash == self._last_returned_hash:
            return []
        self._last_returned_hash = content_hash
        return result

    def read(self) -> list[str]:
        """Read new assistant text from the current turn only."""
        new_entries = self._read_new_events()
        if not new_entries and not self._entries:
            return []
        self._entries.extend(new_entries)
        self._record_tool_calls(new_entries)

        last_user_idx = self._find_last_real_user_idx()
        # Prune finished turns so long sessions do not grow without bound.
        if last_user_idx > 0:
            self._entries = self._entries[last_user_idx:]
            last_user_idx = 0

        start = last_user_idx if last_user_idx >= 0 else 0
        return self._return_if_new(self._collect_new_text(self._entries[start:]))

    def read_latest(self) -> list[str]:
        """Read the latest assistant text regardless of turn boundaries."""
        new_entries = self._read_new_events()
        self._entries.extend(new_entries)
        self._record_tool_calls(new_entries)
        return self._return_if_new(self._collect_new_text(self._entries))

    # -- questions -----------------------------------------------------------
    def _record_tool_calls(self, entries: list[dict]) -> None:
        """Track ``ask`` tool calls and the tool results that answer them."""
        for entry in entries:
            if entry.get("type") != "message":
                continue
            message = entry.get("message", {})
            role = message.get("role")
            if role == "assistant":
                for block in message.get("content", []):
                    if block.get("type") == "toolCall" and block.get("name") == "ask":
                        self._tool_calls.append(block)
            elif role == "toolResult":
                tool_call_id = message.get("toolCallId")
                if tool_call_id:
                    self._answered_tool_call_ids.add(str(tool_call_id))

    def read_pending_question(self) -> WireQuestion | None:
        """Return the latest unanswered ``ask`` question, if any."""
        new_entries = self._read_new_events()
        self._entries.extend(new_entries)
        self._record_tool_calls(new_entries)

        latest: dict | None = None
        for call in self._tool_calls:
            latest = call

        if latest is None:
            return None
        call_id = str(latest.get("id") or "")
        if not call_id:
            return None
        if call_id in self._returned_ids or call_id in self._answered_tool_call_ids:
            return None

        arguments = latest.get("arguments")
        questions = (
            arguments.get("questions", []) if isinstance(arguments, dict) else []
        )
        question = _build_question(questions, call_id)
        if question:
            self._returned_ids.add(call_id)
        return question

    # -- provider errors -----------------------------------------------------
    def read_new_error(self, after_ms: float | None = None) -> str | None:
        """Return the errorMessage of the newest failed assistant turn.

        Args:
            after_ms: Only consider failures at or after this epoch-ms timestamp
                (when the pending user message was sent), so stale failures from
                earlier turns are ignored.

        Returns:
            The provider error message, or None.
        """
        latest: tuple[float, str] | None = None
        for entry in self._read_new_events():
            if entry.get("type") != "message":
                continue
            message = entry.get("message", {})
            if (
                message.get("role") != "assistant"
                or message.get("stopReason") != "error"
            ):
                continue
            error_message = str(message.get("errorMessage") or "").strip()
            if not error_message:
                continue
            timestamp = message.get("timestamp") or 0
            if after_ms is not None and (
                not isinstance(timestamp, (int, float)) or timestamp < after_ms
            ):
                continue
            if latest is None or timestamp >= latest[0]:
                latest = (timestamp, error_message)
        return latest[1] if latest else None


# Per-path readers (text, state and error reads each keep their own position)
_omp_readers: dict[str, OmpTailReader] = {}
_omp_state_readers: dict[str, OmpTailReader] = {}
_omp_error_readers: dict[str, OmpTailReader] = {}


def _get_omp_reader(session_path: Path, scope: str = "") -> OmpTailReader:
    """Get or create the text reader for an omp session path (see _dedup_key)."""
    key = f"{session_path}|{scope}" if scope else str(session_path)
    if key not in _omp_readers:
        _omp_readers[key] = OmpTailReader(session_path)
    return _omp_readers[key]


def _get_omp_state_reader(session_path: Path) -> OmpTailReader:
    """Get or create the state reader for an omp session path."""
    key = str(session_path)
    if key not in _omp_state_readers:
        _omp_state_readers[key] = OmpTailReader(session_path)
    return _omp_state_readers[key]


def _get_omp_error_reader(session_path: Path, scope: str = "") -> OmpTailReader:
    """Get or create the provider-error reader for an omp session path."""
    key = f"{session_path}|{scope}" if scope else str(session_path)
    if key not in _omp_error_readers:
        _omp_error_readers[key] = OmpTailReader(session_path)
    return _omp_error_readers[key]


# ---------------------------------------------------------------------------
# jcode sessions — checkpoint JSON + journal JSONL
# ---------------------------------------------------------------------------


def _jcode_messages(session_path: Path) -> list[dict]:
    """Merged checkpoint+journal messages for a jcode session.

    Thin wrapper over gg-core (which merges the snapshot with the journal's
    ``append_messages`` deltas and caches by file stat) so tests can substitute
    a conversation without touching the on-disk store.
    """
    from gg_core.core.jcode import read_jcode_messages

    return read_jcode_messages(session_path)  # type: ignore[no-any-return]


class JcodeTailReader:
    """Delivery reader for jcode checkpoint + journal sessions.

    jcode persists a checkpoint JSON (snapshot: ``messages``) and a journal
    JSONL of ``append_messages`` deltas. gg-core merges them, so this reader
    only adds what the bot needs: per-turn selection and message-id dedup
    across polls.

    Only assistant ``text`` blocks are forwarded. A message that still carries
    a ``tool_use`` block is narration toward a tool call, not the turn's answer
    (the same rule as gg-core's ``extract_jcode_text``), so it is skipped until
    the final text row lands.
    """

    def __init__(self, session_path: Path) -> None:
        self.session_path = session_path
        self._returned_keys: set[str] = set()

    @staticmethod
    def _is_real_user(message: dict) -> bool:
        """True for a real user prompt (not injected context or a tool result)."""
        if message.get("role") != "user":
            return False
        if message.get("display_role") in (
            "system",
            "background_task",
            "file_activity",
        ):
            return False
        blocks = message.get("content")
        if not isinstance(blocks, list):
            return False
        if any(
            isinstance(block, dict) and block.get("type") == "tool_result"
            for block in blocks
        ):
            return False
        return any(
            isinstance(block, dict) and block.get("type") == "text" for block in blocks
        )

    @staticmethod
    def _wants_tool(message: dict) -> bool:
        blocks = message.get("content")
        if not isinstance(blocks, list):
            return False
        return any(
            isinstance(block, dict) and block.get("type") == "tool_use"
            for block in blocks
        )

    @staticmethod
    def _assistant_text(message: dict) -> list[str]:
        blocks = message.get("content")
        if not isinstance(blocks, list):
            return []
        return [
            str(block.get("text"))
            for block in blocks
            if isinstance(block, dict)
            and block.get("type") == "text"
            and block.get("text")
        ]

    @staticmethod
    def _message_key(message: dict, text: list[str]) -> str:
        message_id = str(message.get("id") or "")
        if message_id:
            return f"id:{message_id}"
        return f"hash:{hashlib.sha256(''.join(text).encode()).hexdigest()[:16]}"

    def _collect_new_text(self, messages: list[dict]) -> list[str]:
        collected: list[str] = []
        for message in messages:
            if message.get("role") != "assistant" or self._wants_tool(message):
                continue
            text = self._assistant_text(message)
            if not text:
                continue
            key = self._message_key(message, text)
            if key in self._returned_keys:
                continue
            self._returned_keys.add(key)
            collected.extend(text)
        return collected

    def read(self) -> list[str]:
        """New assistant text from the current (last user) turn."""
        messages = _jcode_messages(self.session_path)
        last_user = -1
        for index, message in enumerate(messages):
            if self._is_real_user(message):
                last_user = index
        if last_user < 0:
            # A compacted/restored conversation can start with assistant rows;
            # deliver only the last answer instead of replaying history.
            return self.read_latest()
        return self._collect_new_text(messages[last_user:])

    def read_latest(self) -> list[str]:
        """Latest assistant answer regardless of turn boundaries."""
        for message in reversed(_jcode_messages(self.session_path)):
            if message.get("role") != "assistant" or self._wants_tool(message):
                continue
            text = self._assistant_text(message)
            if text:
                return text
        return []

    def is_working(self) -> bool:
        """Transcript-implied state. Lags the journal batch flush; diagnostics only."""
        try:
            from gg_core.core.jcode import detect_jcode_state

            state = detect_jcode_state(self.session_path)
            return getattr(state, "value", "") == "working"
        except Exception:
            return False


# Per-path readers (text reads keep their own dedup state per chat scope)
_jcode_readers: dict[str, JcodeTailReader] = {}


def _get_jcode_reader(session_path: Path, scope: str = "") -> JcodeTailReader:
    """Get or create the text reader for a jcode session (see _dedup_key)."""
    key = f"{session_path}|{scope}" if scope else str(session_path)
    if key not in _jcode_readers:
        _jcode_readers[key] = JcodeTailReader(session_path)
    return _jcode_readers[key]


def _make_state_reader(kind: str, path: Path) -> Any:
    """Fresh reader with an ``is_working`` method for diagnostics."""
    if kind == "omp-session":
        return OmpTailReader(path)
    if kind == "jcode-session":
        return JcodeTailReader(path)
    return WireTailStateReader(path)


def _make_text_reader(kind: str, path: Path) -> Any:
    """Fresh reader with ``read``/``read_latest`` methods for diagnostics."""
    if kind == "omp-session":
        return OmpTailReader(path)
    if kind == "jcode-session":
        return JcodeTailReader(path)
    return WireTailReader(path)


def _find_jcode_session_path_uncached(project: str) -> Path | None:
    """Find the active jcode session checkpoint for a project.

    Working-directory aware like the kimi/omp lookups: a tmux session may run
    in a different tree than ``~/<project>`` (a sandbox bind mount, or a
    gateway layout where the session name differs from the directory name).
    """
    from gg_core.core.jcode import find_jcode_session_path as _core_find

    path: Path | None = _core_find(project)
    if path is not None:
        return path

    cwd = get_project_path(project)
    if cwd is None:
        return None
    return _core_find(project, working_dir=str(cwd))  # type: ignore[no-any-return]


# Time-based cache for jcode session lookups: project -> (path, timestamp).
# Short TTL: jcode writes a new checkpoint per session (start/resume/clear), so
# a stale positive would keep the reader on a file that receives no new text.
_jcode_session_cache: dict[str, tuple[Path | None, float]] = {}
_JCODE_SESSION_CACHE_TTL = 5.0


def _find_jcode_session_path_cached(project: str) -> Path | None:
    """Cached version of _find_jcode_session_path_uncached."""
    now = time.time()
    if project in _jcode_session_cache:
        path, cached_at = _jcode_session_cache[project]
        if now - cached_at < _JCODE_SESSION_CACHE_TTL:
            return path
    path = _find_jcode_session_path_uncached(project)
    _jcode_session_cache[project] = (path, now)
    return path


# Public name points to the cached version
_find_jcode_session_path = _find_jcode_session_path_cached


def _find_omp_session_path_uncached(project: str) -> Path | None:
    """Find the active omp session JSONL for a project.

    Like the kimi lookup, this is working-directory aware: a tmux session may
    run in a different tree than ``~/<project>``.
    """
    from gg_core.core.omp import find_omp_session_path as _core_find

    path: Path | None = _core_find(project)
    if path is not None:
        return path

    cwd = get_project_path(project)
    if cwd is None:
        return None
    return _core_find(project, working_dir=str(cwd))  # type: ignore[no-any-return]


# Time-based cache for omp session lookups: project -> (path, timestamp)
_omp_session_cache: dict[str, tuple[Path | None, float]] = {}
_OMP_SESSION_CACHE_TTL = 60.0
# A *missing* transcript is cached briefly: omp writes its session file only at
# the first turn, so caching the miss for a full minute would keep a session on
# the noisy tmux fallback long after its transcript appeared.
_OMP_SESSION_MISS_TTL = 10.0


def _find_omp_session_path_cached(project: str) -> Path | None:
    """Cached version of _find_omp_session_path_uncached (short miss TTL)."""
    now = time.time()
    if project in _omp_session_cache:
        path, cached_at = _omp_session_cache[project]
        ttl = _OMP_SESSION_CACHE_TTL if path is not None else _OMP_SESSION_MISS_TTL
        if now - cached_at < ttl:
            return path
    path = _find_omp_session_path_uncached(project)
    _omp_session_cache[project] = (path, now)
    return path


# Public name points to the cached version
_find_omp_session_path = _find_omp_session_path_cached


def _extract_omp_text(session_path: Path, scope: str = "") -> list[str]:
    """Extract new assistant text from the current omp turn."""
    return _get_omp_reader(session_path, scope).read()


def _extract_omp_text_latest(session_path: Path, scope: str = "") -> list[str]:
    """Extract the latest omp assistant text regardless of turn boundaries."""
    return _get_omp_reader(session_path, scope).read_latest()


def _extract_omp_pending_question(
    session_path: Path, scope: str = ""
) -> WireQuestion | None:
    """Return the latest unanswered omp ``ask`` question, if any."""
    return _get_omp_reader(session_path, scope).read_pending_question()


def _get_omp_question_option_label(
    session_path: Path, short_id: str, question_index: int, option_index: int
) -> str | None:
    """Look up an omp ``ask`` option label for a callback payload.

    Uses a fresh reader so the production reader's position and dedup state
    are not mutated by a callback lookup.
    """
    reader = OmpTailReader(session_path)
    reader.read()
    for call in reader._tool_calls:
        call_id = str(call.get("id") or "")
        if not call_id:
            continue
        if hashlib.sha256(call_id.encode()).hexdigest()[:12] != short_id:
            continue
        arguments = call.get("arguments")
        questions = (
            arguments.get("questions", []) if isinstance(arguments, dict) else []
        )
        if not (0 <= question_index < len(questions)):
            return None
        options = questions[question_index].get("options", [])
        if 0 <= option_index < len(options):
            return options[option_index].get("label", "")  # type: ignore[no-any-return]
    return None


# ---------------------------------------------------------------------------
# Transcript dispatch — kimi wire.jsonl vs omp session JSONL
# ---------------------------------------------------------------------------


def _resolve_agent(project: str) -> tuple[str, str]:
    """Agent of a project and the evidence it came from.

    Order of evidence:
      1. the per-session marker gg-core writes for sessions it started;
      2. the tmux window name, when it identifies a known agent;
      3. the live transcript — a session started *directly by systemd* (the
         sandboxed ``gg-docent``/``gg-voice`` setups) has no marker and wraps
         the agent in a shell, so its window is uninformative; whichever
         transcript was written most recently is then the running agent;
      4. the configured default.

    Returns:
        ``(agent, source)`` with source ``"marker"``, ``"window"``,
        ``"transcript"`` or ``"default"``. Callers that must distinguish a
        determined answer from the last-resort default (for example to decide
        whether a caller-supplied hint is better) use the source.
    """
    try:
        recorded = recorded_agent(project)
    except Exception:
        recorded = None
    if recorded:
        return str(recorded), "marker"

    try:
        hint = window_agent_hint(project)
    except Exception:
        hint = None
    if hint:
        return str(hint), "window"

    # Idle sessions can go days without touching their transcript, so recency
    # (not a freshness cutoff) is what distinguishes the agents here.
    try:
        candidates: list[tuple[float, str]] = []
        for agent_name, transcript in (
            ("jcode", _find_jcode_session_path(project)),
            ("kimi", _find_kimi_wire_path(project)),
            ("omp", _find_omp_session_path(project)),
        ):
            if transcript is None:
                continue
            try:
                mtimes = [transcript.stat().st_mtime]
                if agent_name == "jcode":
                    # The checkpoint is a periodic snapshot; the journal is
                    # appended per message and is the real activity signal.
                    journal = transcript.with_suffix(".journal.jsonl")
                    with suppress(OSError):
                        mtimes.append(journal.stat().st_mtime)
                candidates.append((max(mtimes), agent_name))
            except OSError:
                continue
        if candidates:
            return max(candidates)[1], "transcript"
    except Exception:
        pass

    # gg_core is imported untyped, so DEFAULT_AGENT is Any at type-check time.
    return str(DEFAULT_AGENT), "default"


def _resolve_agent_for(project: str) -> str:
    """Agent of a project (see ``_resolve_agent`` for the evidence chain)."""
    return _resolve_agent(project)[0]


def _project_agent(project: str) -> str:
    """Agent of a running session (see ``_resolve_agent_for``)."""
    return _resolve_agent_for(project)


#: A transcript written by an agent other than the recorded one is only a
#: fallback while recent. Otherwise a fresh session whose own transcript has
#: not been written yet can replay a previous agent's last answer.
_TRANSCRIPT_FALLBACK_MAX_AGE = 3600.0


def _transcript_for_kind(project: str, kind: str) -> tuple[Path | None, str]:
    """Path and dispatch kind for one transcript format."""
    if kind == "jcode":
        return _find_jcode_session_path(project), "jcode-session"
    if kind == "omp":
        return _find_omp_session_path(project), "omp-session"
    return _find_kimi_wire_path(project), "kimi-wire"


def _fallback_transcript_is_fresh(path: Path) -> bool:
    """True when a non-matching transcript is recent enough to trust."""
    try:
        return (time.time() - path.stat().st_mtime) < _TRANSCRIPT_FALLBACK_MAX_AGE
    except OSError:
        # Missing file: keep it so the caller's exists() check can fall back
        # to the pane. Only a stale *existing* transcript is rejected.
        return True


def _structured_transcript(
    project: str, agent: str | None = None
) -> tuple[Path | None, str]:
    """Return ``(path, kind)`` for a project's structured agent transcript.

    ``kind`` is ``"jcode-session"``, ``"omp-session"``, ``"kimi-wire"`` or
    ``"none"``.

    Selection follows the *live* evidence for the session (marker, window name,
    newest transcript) and never the caller's ``agent`` hint, which can be
    stale: a project that moved from kimi to omp keeps its old ``wire.jsonl``,
    and preferring the hinted format made the bot read that stale transcript
    instead of the live one (a Telegram reply was swallowed that way). The hint
    is only used when the evidence is inconclusive (source ``"default"``).
    """
    resolved, source = _resolve_agent(project)
    preferred = resolved if source != "default" else (agent or resolved)
    order = {
        "jcode": ("jcode", "omp", "kimi"),
        "omp": ("omp", "jcode", "kimi"),
        "kimi": ("kimi", "jcode", "omp"),
    }.get(preferred, ("jcode", "omp", "kimi"))
    path, kind = _transcript_for_kind(project, order[0])
    if path is not None:
        return path, kind
    for fallback in order[1:]:
        path, kind = _transcript_for_kind(project, fallback)
        if path is not None and _fallback_transcript_is_fresh(path):
            return path, kind
    return None, "none"


def _extract_transcript_text(
    transcript_path: Path, kind: str, scope: str = ""
) -> list[str]:
    """New assistant text for the current turn, from either transcript kind."""
    if kind == "omp-session":
        return _extract_omp_text(transcript_path, scope)
    if kind == "jcode-session":
        return _get_jcode_reader(transcript_path, scope).read()
    return _extract_kimi_wire_text(transcript_path, scope)


def _extract_transcript_text_latest(
    transcript_path: Path, kind: str, scope: str = ""
) -> list[str]:
    """Latest assistant text regardless of turn, from either transcript kind."""
    if kind == "omp-session":
        return _extract_omp_text_latest(transcript_path, scope)
    if kind == "jcode-session":
        return _get_jcode_reader(transcript_path, scope).read_latest()
    return _extract_kimi_wire_text_latest(transcript_path, scope)


def _extract_transcript_pending_question(
    transcript_path: Path, kind: str, scope: str = ""
) -> WireQuestion | None:
    """Pending question from either transcript kind."""
    if kind == "omp-session":
        return _extract_omp_pending_question(transcript_path, scope)
    if kind == "jcode-session":
        # jcode's TUI approvals are not machine-readable (same policy as dsh).
        return None
    return _extract_kimi_wire_pending_question(transcript_path, scope)


def _get_transcript_question_option_label(
    transcript_path: Path,
    kind: str,
    short_id: str,
    question_index: int,
    option_index: int,
) -> str | None:
    """Option label lookup for either transcript kind."""
    if kind == "omp-session":
        return _get_omp_question_option_label(
            transcript_path, short_id, question_index, option_index
        )
    if kind == "jcode-session":
        return None
    return _get_question_option_label(
        transcript_path, short_id, question_index, option_index
    )


def _forget_transcript_paths(project: str) -> None:
    """Drop cached transcript *path* lookups for a project.

    Called when a message is sent to the session: a fresh omp session creates
    its transcript only when its first turn starts, so a cached "no transcript"
    must not outlive the send that creates it (otherwise the poll loop keeps
    using the noisy tmux fallback for up to the path-cache TTL).
    """
    _wire_path_cache.pop(project, None)
    _omp_session_cache.pop(project, None)


def _drop_transcript_caches(project: str, transcript_path: Path) -> None:
    """Drop cached readers and path lookups for a project (after /clear)."""
    key = str(transcript_path)
    prefix = f"{key}|"
    for cache in (
        _wire_readers,
        _wire_state_readers,
        _wire_quota_readers,
        _omp_readers,
        _omp_state_readers,
        _omp_error_readers,
        _jcode_readers,
    ):
        for cache_key in [k for k in cache if k == key or k.startswith(prefix)]:
            cache.pop(cache_key, None)
    _wire_path_cache.pop(project, None)
    _omp_session_cache.pop(project, None)
    _jcode_session_cache.pop(project, None)


# ---------------------------------------------------------------------------
# Model switching
#
# Both agents resolve the same provider/model specs — kimi keys its models by
# "<spec>" in ~/.kimi-code/config.toml, omp stores provider/id pairs — so one
# catalog serves either agent. Only the command differs:
#
#   omp   /model <spec>    session.setModel; appends `model_change` to the
#                          session JSONL, no picker
#   kimi  /model <name>    opens a searchable picker (the argument becomes the
#                          search query); Enter selects the highlighted match
#                          and writes the new default to config.toml, which the
#                          wire records as `config.update`
#
# Both paths are confirmed from the agent's own transcript, so a rejected or
# mis-ranked selection is reported to the user instead of a false "✅".
# ---------------------------------------------------------------------------

_MODEL_SWITCH_TIMEOUT = 8.0
#: Time for an agent to render its picker before we read it.
_MODEL_PICKER_SETTLE = 1.5
#: Transcript scan budget for model lookups (transcripts can reach tens of MB):
#: walk backwards in chunks, up to this many — ~2 MB of recent history.
_MODEL_SCAN_CHUNK = 256 * 1024
_MODEL_SCAN_MAX_CHUNKS = 8


@dataclass(frozen=True)
class ModelChoice:
    """A switchable model that both kimi and omp can resolve."""

    key: str
    label: str
    icon: str
    spec: str


#: Defaults mirror the two model families in use (deepseek + kimi-code), using
#: the display names both agents show. Override with GG_TELEGRAM_MODELS.
_DEFAULT_MODEL_CHOICES: tuple[ModelChoice, ...] = (
    ModelChoice(
        "deepseek-v4-flash",
        "DeepSeek V4 Flash",
        "⚡",
        "deepseek/deepseek-v4-flash",
    ),
    ModelChoice(
        "deepseek-v4-pro",
        "DeepSeek V4 Pro",
        "🟢",
        "deepseek/deepseek-v4-pro",
    ),
    ModelChoice(
        "deepseek-v4.1-flash",
        "DeepSeek V4.1 Flash",
        "🔷",
        "deepseek/deepseek-flash",
    ),
    ModelChoice("kimi-k3", "K3", "🔵", "kimi-code/k3"),
    ModelChoice("kimi-k3-256k", "K3-256k", "🟦", "kimi-code/k3-256k"),
    ModelChoice(
        "kimi-k2.7-highspeed",
        "K2.7 Code Highspeed",
        "🟨",
        "kimi-code/kimi-for-coding-highspeed",
    ),
    ModelChoice(
        "kimi-k2.8-preview",
        "K2.8 Preview",
        "🟪",
        "kimi-code/kimi-for-coding",
    ),
)


@lru_cache(maxsize=1)
def _model_choices() -> tuple[ModelChoice, ...]:
    """Catalog of switchable models.

    ``GG_TELEGRAM_MODELS`` overrides the defaults with a comma-separated list of
    ``spec|label[|icon]`` entries, e.g.
    ``deepseek/deepseek-v4-flash|DeepSeek V4 Flash|⚡``.
    """
    raw = os.environ.get("GG_TELEGRAM_MODELS", "").strip()
    if not raw:
        return _DEFAULT_MODEL_CHOICES

    choices: list[ModelChoice] = []
    for item in raw.split(","):
        parts = [part.strip() for part in item.split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            logger.warning("Ignoring malformed GG_TELEGRAM_MODELS entry: %r", item)
            continue
        spec, label = parts[0], parts[1]
        icon = parts[2] if len(parts) > 2 and parts[2] else "🤖"
        choices.append(ModelChoice(spec.replace("/", "-"), label, icon, spec))
    return tuple(choices) or _DEFAULT_MODEL_CHOICES


def _model_specs_match(current: str | None, wanted: str) -> bool:
    """True when two model specs refer to the same model."""
    if not current:
        return False
    current_norm = current.strip().lower()
    wanted_norm = wanted.strip().lower()
    if current_norm == wanted_norm:
        return True
    # Tolerate an id without its provider ("deepseek-v4-flash" vs
    # "deepseek/deepseek-v4-flash").
    return current_norm.rsplit("/", 1)[-1] == wanted_norm.rsplit("/", 1)[-1]


def _find_model_choice(key_or_spec: str) -> ModelChoice | None:
    """Look up a catalog entry by key or spec.

    The first /model keyboards embedded the full spec in the callback data, so
    specs (and unknown specs) are still accepted to keep those buttons working.
    """
    choices = _model_choices()
    for choice in choices:
        if key_or_spec in (choice.key, choice.spec):
            return choice
    for choice in choices:
        if _model_specs_match(choice.spec, key_or_spec):
            return choice
    if "/" in key_or_spec:
        return ModelChoice(
            key_or_spec.replace("/", "-"),
            key_or_spec.rsplit("/", 1)[-1],
            "🤖",
            key_or_spec,
        )
    return None


def _read_last_json_event(
    path: Path, needle: str, types: tuple[str, ...]
) -> dict | None:
    """Return the newest transcript event of one of ``types`` containing ``needle``.

    Transcripts grow into the tens of MB, so the file is scanned *backwards* in
    bounded chunks. Returning the newest match within that window matters: a
    fixed head/tail split would report a stale model (e.g. kimi's startup
    ``profile.bind``) as the current one once a switch scrolled out of the tail
    window. When nothing matches inside the budget, None is returned — callers
    then treat the model as unknown instead of acting on a stale value.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            # Tail of a line that a chunk boundary cut in half: it is re-joined
            # with the line's head when the next (earlier) chunk is read, so a
            # line straddling a boundary is never silently skipped.
            fragment: str | None = None
            for _ in range(_MODEL_SCAN_MAX_CHUNKS):
                if position <= 0:
                    break
                size = min(_MODEL_SCAN_CHUNK, position)
                position -= size
                handle.seek(position)
                lines = handle.read(size).splitlines()
                if position > 0 and lines:
                    head_fragment, lines = lines[0], lines[1:]
                else:
                    head_fragment = None
                if fragment is not None and lines:
                    lines[-1] += fragment
                fragment = head_fragment
                for line in reversed(lines):
                    if needle not in line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict) and event.get("type") in types:
                        return event
    except (OSError, ValueError):
        return None
    return None


def _kimi_current_model_alias(wire_path: Path | None) -> str | None:
    """Model alias kimi last bound at startup or switched to (wire.jsonl)."""
    if wire_path is None or not wire_path.exists():
        return None
    event = _read_last_json_event(
        wire_path, '"modelAlias"', ("profile.bind", "config.update")
    )
    alias = event.get("modelAlias") if event else None
    return alias if isinstance(alias, str) and alias else None


def _omp_current_model(session_path: Path | None) -> str | None:
    """Model omp last switched to (session JSONL ``model_change``)."""
    if session_path is None or not session_path.exists():
        return None
    event = _read_last_json_event(session_path, '"model_change"', ("model_change",))
    model = event.get("model") if event else None
    return model if isinstance(model, str) and model else None


def _jcode_current_model(session_path: Path | None) -> str | None:
    """Model jcode last ran with (journal ``meta.model``)."""
    if session_path is None or not session_path.exists():
        return None
    from gg_core.core.jcode import latest_jcode_model

    try:
        return latest_jcode_model(session_path)  # type: ignore[no-any-return]
    except Exception:
        return None


def _current_model(project: str, agent: str) -> str | None:
    """Model a session is on: transcript spec, else the name its UI shows.

    The UI fallback covers a fresh omp session, which has no transcript until
    its first turn (the value is then a display name, not a spec).
    """
    try:
        path, kind = _structured_transcript(project, agent)
    except Exception:
        path, kind = None, "none"

    current: str | None = None
    if path is not None:
        if kind == "omp-session":
            current = _omp_current_model(path)
        elif kind == "kimi-wire":
            current = _kimi_current_model_alias(path)
        elif kind == "jcode-session":
            current = _jcode_current_model(path)
    if current is None and agent == "omp":
        return _agent_ui_model(project)
    return current


def _normalize_model_text(text: str) -> str:
    """Lowercase and collapse separators for comparing model names.

    ``"DeepSeek-V4.1 Flash"`` and ``"deepseek v4 1 flash"`` compare equal.
    """
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _model_names(choice: ModelChoice) -> set[str]:
    """Normalized names a UI may display for a catalog entry.

    Includes the full spec (omp's confirmation prints ``kimi-code/k3``), the
    bare id and the display label. Matching stays exact, so ``k3`` is never
    confirmed by a UI showing ``k3-256k``.
    """
    return {
        _normalize_model_text(choice.label),
        _normalize_model_text(choice.spec),
        _normalize_model_text(choice.spec.rsplit("/", 1)[-1]),
    }


def _agent_ui_model(project: str) -> str | None:
    """Model name the session's own UI currently shows, if visible.

    Signals, most specific first:
      * omp switch confirmation — ``Session-only model: kimi-code/k3.`` (a spec)
      * kimi switch confirmation — ``Switched to DeepSeek V4 Flash with thinking on.``
      * omp composer — ``π > ◒ DeepSeek V4 Flash > …``

    Needed because a *fresh* omp session has no transcript file until its first
    turn, so the transcript cannot confirm the switch.
    """
    lines: list[str] = capture_tmux(project, 80) or []
    for raw in reversed(lines):
        line: str = strip_ansi(raw)
        if "Session-only model:" in line:
            return line.split("Session-only model:", 1)[1].split(".", 1)[0].strip()
        if "Switched to" in line and "thinking" in line:
            tail = line.split("Switched to", 1)[1]
            return tail.split(" with ", 1)[0].strip()
        if "π >" in line and line.count(">") >= 2:
            return line.split(">")[1].replace("◒", "").strip()
    return None


def _ui_confirms_model(project: str, choice: ModelChoice) -> bool:
    """True when the session's UI displays exactly this model.

    Compares names exactly (after normalization) rather than by substring, so
    ``K3`` is never confirmed by a UI showing ``K3-256k``.
    """
    shown = _agent_ui_model(project)
    if not shown:
        return False
    return _normalize_model_text(shown) in _model_names(choice)


def _kimi_config_path() -> Path:
    """Path to kimi's config (honours ``KIMI_CODE_HOME``)."""
    home = os.environ.get("KIMI_CODE_HOME")
    base = Path(home) if home else Path.home() / ".kimi-code"
    return base / "config.toml"


def _kimi_model_metadata() -> dict[str, dict]:
    """kimi's model table (``spec -> entry``) from its config.toml.

    Empty when the file is missing/unreadable or ``tomllib`` is unavailable
    (Python 3.10 without the ``tomli`` backport) — the picker row guard is then
    skipped and the switch relies on the transcript confirmation alone.
    """
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python 3.10
        logger.debug("tomllib unavailable; kimi display names disabled")
        return {}
    try:
        with open(_kimi_config_path(), "rb") as handle:
            data = tomllib.load(handle)
    except Exception as e:  # missing file, unreadable, invalid TOML
        logger.debug("Could not read kimi model config: %s", e)
        return {}
    models = data.get("models")
    return models if isinstance(models, dict) else {}


def _kimi_display_name(spec: str) -> str | None:
    """Display name kimi's picker uses for a spec, if it is configured."""
    entry = _kimi_model_metadata().get(spec)
    if isinstance(entry, dict):
        name = entry.get("display_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _kimi_picker_highlight(project: str) -> str | None:
    """Highlighted row of kimi's model picker.

    Returns ``None`` when the picker is not open and an empty string when it is
    open with no match highlighted.
    """
    # Annotated: ggchannels.core re-exports through an untyped package boundary.
    lines: list[str] = capture_tmux(project, 400) or []
    clean: list[str] = [strip_ansi(line) for line in lines]
    if not any("Select a model" in line for line in clean):
        return None
    for line in clean:
        marker = line.find("❯")
        if marker >= 0:
            return line[marker + 1 :].strip()
    return ""


def _omp_switch_failure_detail(project: str) -> str:
    """Best-effort reason omp declined a model switch (from the pane)."""
    lines: list[str] = capture_tmux(project, 60) or []
    for raw in reversed(lines):
        line: str = strip_ansi(raw)
        if "Unknown model" in line or "Failed to set model" in line:
            return line.strip()[:160]
    return "omp did not confirm the switch"


def _switch_model_omp(
    project: str, choice: ModelChoice, *, timeout: float = _MODEL_SWITCH_TIMEOUT
) -> tuple[bool, str]:
    """Switch an omp session's model; True once the change is confirmed.

    omp requires no transcript: a fresh session has no session file until its
    first turn, so the composer's model segment is accepted as confirmation too.
    """
    session_path, _ = _structured_transcript(project, "omp")

    if session_path is not None and _model_specs_match(
        _omp_current_model(session_path), choice.spec
    ):
        return True, "already on this model"
    if session_path is None and _ui_confirms_model(project, choice):
        return True, "already on this model"

    # omp's `/model <args>` opens the picker and *discards* the argument; the
    # non-interactive switch is `/switch <selector>` (setModelTemporary).
    if not send_to_tmux(project, f"/switch {choice.spec}"):
        return False, "the session did not accept the command"

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.4)
        if session_path is not None and _model_specs_match(
            _omp_current_model(session_path), choice.spec
        ):
            return True, ""
        # Fresh sessions have no transcript: the pane prints
        # "Session-only model: <spec>." which confirms it exactly.
        if _ui_confirms_model(project, choice):
            return True, ""
    return False, _omp_switch_failure_detail(project)


def _kimi_switch_failure_detail(project: str) -> str | None:
    """kimi's own error line for a rejected model alias, or None if not shown."""
    lines: list[str] = capture_tmux(project, 60) or []
    for raw in reversed(lines):
        line: str = strip_ansi(raw)
        if "Unknown model alias" in line or "Unknown model" in line:
            return line.strip()[:160]
    return None


def _switch_model_kimi(
    project: str, choice: ModelChoice, *, timeout: float = _MODEL_SWITCH_TIMEOUT
) -> tuple[bool, str]:
    """Switch a kimi session's model through its picker.

    kimi has no non-interactive model switch. ``/model <query>`` is resolved as
    a model **alias** (``provider/model``, as configured in
    ``~/.kimi-code/config.toml``): a valid alias opens the picker pre-filtered
    to it and Enter selects it — persisting it as the default for new sessions
    — while an unknown alias prints ``Error: Unknown model alias: …`` and opens
    nothing. The highlighted row is checked against kimi's own display name for
    the spec *before* selecting, so an ambiguous search can never silently pick
    a different model.
    """
    wire_path = _find_kimi_wire_path(project)
    display = _kimi_display_name(choice.spec)

    if not send_to_tmux(project, f"/model {choice.spec}"):
        return False, "the session did not accept the command"

    time.sleep(_MODEL_PICKER_SETTLE)
    highlighted = _kimi_picker_highlight(project)

    if highlighted is None:
        if _model_specs_match(_kimi_current_model_alias(wire_path), choice.spec):
            # No picker, but kimi already applied the alias: nothing left to do.
            return True, ""
        error = _kimi_switch_failure_detail(project)
        if error:
            # kimi rejected the alias outright — no picker was opened, so there
            # is nothing to wait for (and nothing to Escape).
            return False, error
    elif not highlighted:
        send_key_tmux(project, "Escape")
        return False, f"no kimi model matched “{choice.spec}”"
    elif display and display.lower() not in highlighted.lower():
        send_key_tmux(project, "Escape")
        return False, f"kimi highlighted “{highlighted}” instead of “{display}”"
    else:
        send_key_tmux(project, "Enter")

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.4)
        if _model_specs_match(_kimi_current_model_alias(wire_path), choice.spec):
            return True, ""
        if _ui_confirms_model(project, choice):
            return True, ""

    # Never leave a picker open: the next send would land in its search box.
    send_key_tmux(project, "Escape")
    error = _kimi_switch_failure_detail(project)
    if error:
        return False, error  # kimi's own rejection message
    current = _kimi_current_model_alias(wire_path)
    return False, f"kimi is still on “{current or 'an unknown model'}”"


def _perform_model_switch(
    project: str, agent: str, choice: ModelChoice
) -> tuple[bool, str]:
    """Switch a session's model using the agent's own command; (ok, detail)."""
    if agent == "omp":
        return _switch_model_omp(project, choice)
    if agent == "kimi":
        return _switch_model_kimi(project, choice)
    return (
        False,
        f"model switching is implemented for kimi and omp (this session runs {agent})",
    )


# tmux prompt/status lines that should never be sent as a "response"
_PROMPT_LINE_PATTERNS = [
    re.compile(r"^[│╭╰]\s*[>\$#]\s*[│╰╯]\s*$"),  # │ > │  or  ╰─ > ╯
    re.compile(r"yolo\s+K[0-9]"),  # yolo  K2.7 Code thinking
    re.compile(r"context:\s*\d+\.\d+%"),  # context: 58.1%
    re.compile(r"ctrl-[a-z]:"),  # ctrl-o: expand tool output
]


def _filter_prompt_lines(lines: list[str]) -> list[str]:
    """Remove raw tmux prompt/status lines that are not agent output."""
    filtered: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if any(pattern.search(stripped) for pattern in _PROMPT_LINE_PATTERNS):
            continue
        filtered.append(line)
    return filtered


def _tail_since_last_input(lines: list[str]) -> list[str]:
    """Return lines after the last kimi user-input marker (✨).

    Quota errors buried in old tmux history (above the last ✨) are stale and
    must not trigger notifications. A real quota failure appears in the
    current turn — after the user's last input marker.
    """
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].lstrip().startswith("✨"):
            return lines[i + 1 :]
    return lines


# Telegram's hard limit is 4096 characters; leave room for the newline that
# joins chunks and for emoji/grapheme expansion.
_TELEGRAM_TEXT_LIMIT = 3900
# A runaway answer should not become hundreds of messages; keep it bounded.
_TELEGRAM_TEXT_MAX = 100_000
_TELEGRAM_CHUNK_DELAY = 0.3
#: Graceful shutdown budget before the hard exit below. Leaves room inside
#: systemd's TimeoutStopSec and avoids a SIGKILL delay on every restart.
_SHUTDOWN_TIMEOUT = 10.0


def _split_telegram_text(text: str, limit: int = _TELEGRAM_TEXT_LIMIT) -> list[str]:
    """Split formatted text into Telegram-sized chunks at line boundaries.

    Lines longer than ``limit`` are hard-split. Chunks are otherwise whole
    lines, so Markdown-ish output stays readable.
    """
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------------------
# Health endpoint
# ---------------------------------------------------------------------------

HEALTH_PORT = int(os.environ.get("GG_TELEGRAM_HEALTH_PORT", "8080"))


async def _health_handler(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Minimal HTTP health endpoint."""
    try:
        # Read full HTTP request headers (up to 4KB to prevent DoS)
        request = b""
        while b"\r\n\r\n" not in request and len(request) < 4096:
            chunk = await reader.read(1024)
            if not chunk:
                break
            request += chunk
        if not request:
            return

        # Validate HTTP method
        method = request.split(b" ")[0].decode(errors="replace").upper()
        if method not in ("GET", "HEAD"):
            body = json.dumps({"error": "method not allowed"})
            response = (
                f"HTTP/1.1 405 Method Not Allowed\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n"
                f"{body}"
            )
            writer.write(response.encode())
            await writer.drain()
            return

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
    """Start the TCP health server, loopback-only unless configured otherwise."""
    host = os.environ.get("GG_TELEGRAM_HEALTH_HOST", "127.0.0.1")
    server = await asyncio.start_server(_health_handler, host, HEALTH_PORT)
    logger.info(f"Health endpoint listening on {host}:{HEALTH_PORT}/health")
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

# How often to recapture a dead session to detect recovery automatically.
# A dead session is unlikely to come back within seconds, so check rarely
# to keep logs quiet and reduce tmux/libtmux load.
_DEAD_SESSION_RECHECK_SECONDS = 300
# Number of consecutive failed captures before declaring the session dead.
# Prevents transient tmux errors (race conditions, momentary unavailability)
# from triggering a scary "session is not running" warning.
_DEAD_SESSION_CONFIRM_COUNT = 3

# Delivery retries for queued outgoing items. The transcript reader marks
# text as consumed at extraction time, so dropping an item after a failed
# send would lose the response forever — retry transient Telegram errors
# and only give up (with an error log) after this many consecutive failures.
_MAX_SEND_RETRIES = 5

# Blocking tmux/libtmux calls run in a dedicated, deliberately small pool
# with a hard timeout. A wedged tmux server would otherwise exhaust
# asyncio's default executor and freeze the whole adapter (observed on the
# gateway: hung captures, stop-sigterm timeouts, SIGKILL on every service
# stop). Hung calls lose their slot instead of starving other chats, and
# TmuxCallTimeout converts a hang into a plain failure the callers already
# handle. Restart=always reaps threads stuck forever.
_TMUX_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="gg-tmux")
_TMUX_CALL_TIMEOUT = 20.0


class TmuxCallTimeout(Exception):
    """A blocking tmux call did not finish within its timeout."""


_T = TypeVar("_T")


async def _tmux_call(
    func: Callable[..., _T], *args: Any, timeout: float = _TMUX_CALL_TIMEOUT
) -> _T:
    """Run a blocking tmux/libtmux call off-loop with a hard timeout.

    Raises TmuxCallTimeout if the call does not finish in time, so a wedged
    tmux server degrades into the same failure paths callers already use for
    missing sessions instead of blocking forever.
    """
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_TMUX_EXECUTOR, func, *args), timeout
        )
    except asyncio.TimeoutError as e:
        name = getattr(func, "__name__", repr(func))
        logger.warning(f"tmux call {name} timed out after {timeout:.0f}s")
        raise TmuxCallTimeout(name) from e


# Minimum continuous idle time before diagnosing a slow/unresponsive agent.
# This prevents false alarms when the agent briefly reports IDLE between steps
# or when the user is simply reading a long response.
_DIAGNOSE_IDLE_TIMEOUT_SECONDS = 180

# Where to persist chat-to-project mappings across restarts
_STATE_DIR = Path.home() / ".cache" / "gg-channels"


def _state_file_for_token(token: str) -> Path:
    """Return the token-scoped state file path."""
    token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
    return _STATE_DIR / f"telegram-chats-{token_hash}.json"


def _sent_log_file_for_token(token: str) -> Path:
    """Return the token-scoped sent-messages log path."""
    token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
    return _STATE_DIR / f"sent-messages-{token_hash}.jsonl"


@dataclass
class ChatState:
    """State for a single Telegram chat."""

    chat_id: int
    project: str = "gg-manager"
    agent: str = DEFAULT_AGENT
    last_capture_index: int = 0
    # Waiting state for extended typing indicator
    waiting_since: float | None = None
    # When the agent first went idle while we were waiting for a response.
    # Used to avoid false diagnoses from brief IDLE states between steps.
    waiting_idle_since: float | None = None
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
    # Set to True when typing indicator hits the max duration; prevents it from
    # restarting immediately while agent_working remains stuck True.
    typing_timeout_hit: bool = field(default=False)
    # True when the monitored tmux session is not running. Polls are skipped and
    # typing is suppressed until the user /switch-es to a running project.
    session_dead: bool = field(default=False)
    # Number of consecutive poll cycles with a failed capture (None result).
    # Session is only declared dead after _DEAD_SESSION_CONFIRM_COUNT failures.
    dead_poll_count: int = 0
    # Last time we attempted recapture while session_dead (transient).
    last_dead_check: float | None = field(default=None)
    # Outgoing message queue: holds wire-extracted items until rate limit allows
    # sending. Prevents dropping text/questions when they arrive during a rate-
    # limited window.
    outgoing_text: list[str] | None = field(default=None)
    outgoing_question: WireQuestion | None = field(default=None)
    # Consecutive failed Telegram sends for the queued item. Not persisted:
    # a fresh process starts clean. Capped by _MAX_SEND_RETRIES so a
    # permanent failure eventually drops the item instead of spinning.
    outgoing_retries: int = field(default=0)
    # True after we notify the user about a provider quota error. Reset when the
    # error disappears so we can notify again if it recurs later.
    quota_notified: bool = field(default=False)
    # Transient: holds a quota error whose Telegram notification has not been
    # sent yet (send failed). Retried on the next quota check; cleared once the
    # message goes out or when a new user message arrives.
    pending_quota_error: str | None = field(default=None)
    # True after we notify the user about a provider timeout error. Reset on
    # new user input so later timeouts can be reported again.
    timeout_notified: bool = field(default=False)
    # Transient: holds a timeout error whose Telegram notification has not been
    # sent yet, retried on the next check.
    pending_timeout_error: str | None = field(default=None)
    # Transient: throttle provider-error checks while waiting for a response.
    _QUOTA_CHECK_INTERVAL = 10.0
    last_quota_check: float | None = field(default=None)

    def reset_request_state(self) -> None:
        """Drop per-request state (typing, queued messages, error flags).

        Called when a chat switches project: this state belongs to the previous
        session, and keeping it would leave a stale typing indicator, run the
        idle-diagnosis against the new project, re-send the previous project's
        queued response, or suppress an error notice for the new one.
        """
        self.waiting_since = None
        self.waiting_idle_since = None
        self.typing_start = None
        self.typing_timeout_hit = False
        self.outgoing_text = None
        self.outgoing_question = None
        self.quota_notified = False
        self.timeout_notified = False
        self.pending_quota_error = None
        self.pending_timeout_error = None
        self.last_quota_check = None

    def mark_file_sent(self, file_key: str) -> None:
        """Mark a file as sent, with automatic eviction via bounded deque."""
        if file_key not in self.files_sent:
            self.files_sent.append(file_key)

    def to_dict(self) -> dict:
        """Serialize persistent fields."""
        return {
            "chat_id": self.chat_id,
            "project": self.project,
            "agent": self.agent,
            "messages_sent": self.messages_sent,
            "errors_seen": self.errors_seen,
            "session_dead": self.session_dead,
            "quota_notified": self.quota_notified,
            "timeout_notified": self.timeout_notified,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ChatState:
        """Deserialize from dict. Transient fields are reset."""
        return cls(
            chat_id=int(data["chat_id"]),
            project=data.get("project", "gg-manager"),
            agent=data.get("agent", DEFAULT_AGENT),
            messages_sent=int(data.get("messages_sent", 0)),
            errors_seen=int(data.get("errors_seen", 0)),
            session_dead=bool(data.get("session_dead", False)),
            quota_notified=bool(data.get("quota_notified", False)),
            timeout_notified=bool(data.get("timeout_notified", False)),
        )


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

        # Token-scoped state and log files so multiple bots on the same host
        # do not clobber each other's chat mappings and sent-message logs.
        self._state_file = _state_file_for_token(token)
        self._sent_log_file = _sent_log_file_for_token(token)

        self.bot: Bot | None = None
        self.app: Application | None = None

        # Per-chat state; user sends messages to register their chat_id
        self.chats: dict[int, ChatState] = {}

        # Chat IDs restored from disk that need dedup seeding on first poll.
        # This prevents old wire/tmux content from being sent as "new" after
        # a restart (the in-memory dedup and wire reader caches are empty).
        self._chats_needing_dedup_seed: set[int] = set()
        # Chats restored from disk carry the agent they had when the state was
        # saved; refreshed once their session is reachable (see _poll_chat).
        self._chats_needing_agent_refresh: set[int] = set()

        # Load persisted chat-project mappings from previous runs
        self._load_chats()

        # Per-chat locks to serialize concurrent handlers for the same chat
        self._chat_locks: dict[int, asyncio.Lock] = {}

        # Polling control
        self._polling = False
        self._poll_task: asyncio.Task[None] | None = None
        self._start_time = time.time()
        self._poll_count = 0
        self._last_heartbeat = 0.0

        # Configure logging (idempotent)
        _configure_logging()

        # Check for single instance
        if not _check_single_instance(token):
            raise RuntimeError("Another Telegram bot instance is already running")

    def _last_sent_ts(self, project: str, chat_id: int | None = None) -> float | None:
        """Timestamp of the newest message delivered for a project, if any.

        Reads the tail of the token-scoped sent log, which is the record of what
        actually went out (the transcript records what the agent produced).
        Pass ``chat_id`` to ask about one chat only: delivery is per chat, so a
        send to one chat says nothing about what another chat has seen.
        """
        try:
            with open(self._sent_log_file, encoding="utf-8") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 64 * 1024))
                if size > 64 * 1024:
                    f.readline()  # drop the partial first line
                records = f.read().splitlines()
        except OSError:
            return None

        newest: float | None = None
        for line in records:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("project") != project:
                continue
            if chat_id is not None and record.get("chat_id") != chat_id:
                continue
            ts = record.get("ts")
            if isinstance(ts, (int, float)) and (newest is None or ts > newest):
                newest = ts
        return newest

    def _log_sent_message(self, chat_id: int, project: str, text: str) -> None:
        """Append a sent-message record to the token-scoped debug log."""
        try:
            _STATE_DIR.mkdir(parents=True, exist_ok=True)
            record = {
                "ts": time.time(),
                "chat_id": chat_id,
                "project": project,
                "text": text,
            }
            with open(self._sent_log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.debug(f"Failed to log sent message: {e}")

    def _load_chats(self) -> None:
        """Load persisted chat state from disk."""
        try:
            if not self._state_file.exists():
                return
            with open(self._state_file, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                return
            for item in data:
                try:
                    chat = ChatState.from_dict(item)
                    self.chats[chat.chat_id] = chat
                    self._chats_needing_dedup_seed.add(chat.chat_id)
                    self._chats_needing_agent_refresh.add(chat.chat_id)
                except Exception as e:
                    logger.warning(f"Failed to load chat state item: {e}")
            if self.chats:
                logger.info(
                    f"Restored {len(self.chats)} chat(s) from state file: {self._state_file}"
                )
        except Exception as e:
            logger.warning(f"Failed to load chat state: {e}")

    def _save_chats(self) -> None:
        """Persist chat state to disk."""
        try:
            _STATE_DIR.mkdir(parents=True, exist_ok=True)
            data = [chat.to_dict() for chat in self.chats.values()]
            with open(self._state_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.warning(f"Failed to save chat state: {e}")

    def get_chat(self, chat_id: int) -> ChatState:
        """Get or create state for a chat."""
        if chat_id not in self.chats:
            self.chats[chat_id] = ChatState(
                chat_id=chat_id,
                project=self.default_project,
                agent=_resolve_agent_for(self.default_project),
            )
        return self.chats[chat_id]

    async def _seed_dedup(self, chat: ChatState) -> None:
        """Seed dedup for a chat's project to prevent flood on connect/switch.

        Scoped per chat (see ``_dedup_key``), because another chat watching the
        same session must still receive the reply.

        Nothing is seeded when this chat has no delivery history, or when the
        transcript was written *after* its last delivered message: either way an
        answer is waiting that only this chat can still receive, and seeding
        would swallow it for good.  The watermark is per chat - a send to
        another chat says nothing about what this one has seen.
        """
        scope = _dedup_key(chat.chat_id, chat.project)
        dedup = get_dedup()
        transcript_path, kind = _structured_transcript(chat.project)

        if transcript_path is not None and transcript_path.exists():
            try:
                last_sent = self._last_sent_ts(chat.project, chat.chat_id)
                if last_sent is None:
                    logger.info(
                        f"Chat {chat.chat_id}: not seeding dedup for "
                        f"{chat.project} (nothing delivered to this chat yet)"
                    )
                    return
                if transcript_path.stat().st_mtime > last_sent:
                    logger.info(
                        f"Chat {chat.chat_id}: not seeding dedup for "
                        f"{chat.project} (transcript is newer than the last "
                        f"sent message)"
                    )
                    return
                cleaned = _extract_transcript_text_latest(transcript_path, kind, scope)
                for line in cleaned:
                    dedup.check_and_add(scope, line)
                return
            except Exception:
                pass

        # Fallback to tmux extraction
        loop = asyncio.get_running_loop()
        try:
            current_lines = await loop.run_in_executor(
                None, capture_tmux, chat.project, 500
            )
            cleaned = await loop.run_in_executor(
                None, extract_since_last_input, current_lines, chat.agent
            )
        except Exception:
            cleaned = []
        for line in cleaned:
            dedup.check_and_add(scope, line)

    async def set_chat_project(self, chat_id: int, project: str) -> None:
        """Set project for a chat and infer agent.

        Note: We do NOT seed dedup here. When a user switches to a project,
        they typically want to see the current/latest meaningful response from
        that session. Seeding would suppress that response. The wire reader's
        content-hash dedup prevents the same response from being sent repeatedly.
        """
        chat = self.get_chat(chat_id)
        old_project = chat.project
        if old_project == project:
            return
        chat.project = project
        chat.agent = _resolve_agent_for(project)
        chat.last_capture_index = 0
        chat.reset_request_state()
        self._save_chats()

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
            sessions = await _tmux_call(list_sessions)
            if project in sessions:
                return False, None
        except TmuxCallTimeout:
            logger.debug("list_sessions timed out; assuming session not running")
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
        agent = _resolve_agent_for(project)
        try:
            await _tmux_call(
                lambda: start_session(project, agent, yolo=True), timeout=60.0
            )
            return True, None
        except TmuxCallTimeout:
            return False, "timed out starting session (tmux server unreachable)"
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
        self.app.add_handler(CommandHandler("diagnose", self._handle_diagnose))
        self.app.add_handler(CommandHandler("files", self._handle_files))
        # Legacy alias: /connect does the same as /switch
        self.app.add_handler(CommandHandler("connect", self._handle_connect))
        self.app.add_handler(CommandHandler("clear", self._handle_clear))
        self.app.add_handler(CommandHandler("model", self._handle_model))
        self.app.add_handler(CallbackQueryHandler(self._handle_callback_query))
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
            # Ensure no stale webhook is active and drop old updates that may
            # have accumulated while the adapter was down.
            await self.bot.delete_webhook(drop_pending_updates=True)
            assert self.app.updater is not None  # start() initializes the updater
            await self.app.updater.start_polling(
                drop_pending_updates=True, error_callback=_log_polling_error
            )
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

        # Restore agent sessions that a service/host restart killed. Without
        # this, every gg@ session stops on restart and the bot stays silent
        # until each user sends another message.
        self._restore_task = asyncio.create_task(self._restore_sessions())

        logger.info("Telegram adapter started")

    @staticmethod
    async def _post_init(application: Application) -> None:
        """Register bot commands with Telegram (shows in the menu)."""
        commands = [
            BotCommand("start", "Start the bot"),
            BotCommand("project", "Show current project"),
            BotCommand("switch", "Switch or start a project (kimi/omp)"),
            BotCommand("projects", "List running projects and agents"),
            BotCommand("diagnose", "Show what the bot sees"),
            BotCommand("files", "List or send files from project"),
            BotCommand("clear", "Clear the agent session context"),
            BotCommand("model", "Switch AI model (kimi/omp)"),
            BotCommand("status", "Show bot status"),
            BotCommand("help", "Show available commands"),
        ]
        for attempt in range(1, 4):
            try:
                await application.bot.set_my_commands(
                    commands, scope=BotCommandScopeDefault()
                )
                logger.info("Telegram bot commands registered")
                return
            except TimedOut:
                if attempt == 3:
                    logger.warning("Timed out setting bot commands after 3 attempts")
                else:
                    await asyncio.sleep(1)
            except Exception as e:
                logger.warning(f"Failed to set bot commands: {e}")
                return

    async def _restore_sessions(self) -> None:
        """Start tmux sessions for known chats that are not running.

        A user-manager or host restart stops every gg@ session while the
        persisted chat state still points at them. Restoring here makes a
        restart transparent instead of silently dropping conversations.
        Chats that never had a conversation (messages_sent == 0, e.g.
        placeholder entries) are skipped.
        """
        for chat_id, chat in list(self.chats.items()):
            if chat.messages_sent <= 0:
                continue
            try:
                started, error = await self._ensure_session(chat.project)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(
                    f"Chat {chat_id}: session restore failed for {chat.project}: {e}"
                )
                continue
            if started and not error:
                logger.info(
                    f"Chat {chat_id}: restored session {chat.project} "
                    f"after adapter start"
                )
                chat.session_dead = False
                chat.dead_poll_count = 0
                chat.last_dead_check = None
        self._save_chats()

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
            if now - self._last_heartbeat >= 60:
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
            except asyncio.CancelledError:
                raise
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

        # Serialize per-chat access to prevent races between poll and handlers
        lock = self._chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            loop = asyncio.get_running_loop()

            # If this chat was restored from disk, seed dedup with current content
            # so old wire/tmux output isn't sent as "new" on first poll after restart.
            if chat_id in self._chats_needing_dedup_seed:
                self._chats_needing_dedup_seed.discard(chat_id)
                try:
                    await self._seed_dedup(chat)
                    _vdebug(f"Chat {chat_id}: seeded dedup after restore")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Chat {chat_id}: failed to seed dedup after restore: {e}"
                    )

            # Skip expensive tmux calls while we already know the session is dead.
            # Recheck only periodically so the bot can auto-recover if the session
            # comes back without requiring a manual /switch.
            now = time.time()
            if chat.session_dead:
                if (
                    chat.last_dead_check
                    and now - chat.last_dead_check < _DEAD_SESSION_RECHECK_SECONDS
                ):
                    _vdebug(
                        f"Chat {chat_id}: session {chat.project} still dead, skipping poll"
                    )
                    return
                chat.last_dead_check = now

            # Run synchronous tmux/libtmux calls off-loop with a hard timeout
            # so a wedged tmux server cannot freeze the adapter. None means
            # the session is gone (or unreachable).
            try:
                full_lines = await _tmux_call(capture_tmux, chat.project, 1000)
            except TmuxCallTimeout:
                full_lines = None

            # Provider-error detection (quota / timeout). Only check while we
            # are waiting for a response; throttle to once every
            # _QUOTA_CHECK_INTERVAL seconds. For kimi sessions the wire is
            # authoritative: a genuine failure appears as a fresh turn.ended
            # with reason="failed". A model switch completes successfully and
            # produces no such event, so false positives from stale history are
            # avoided. Only scan tmux text as a fallback for non-wire sessions.
            #
            # notified flags are set only after the Telegram message is sent; a
            # failed send leaves the error in pending_* for retry on the next
            # check (the wire reader consumes the event on first read, so
            # re-detection alone would lose the alert).
            if chat.waiting_since is not None and (
                chat.last_quota_check is None
                or now - chat.last_quota_check >= ChatState._QUOTA_CHECK_INTERVAL
            ):
                chat.last_quota_check = now
                quota_error: str | None = chat.pending_quota_error
                timeout_error: str | None = chat.pending_timeout_error
                if quota_error is None and timeout_error is None:
                    since_ms = chat.waiting_since * 1000.0
                    quota_error, timeout_error = await asyncio.to_thread(
                        _detect_provider_errors_for,
                        chat.project,
                        since_ms,
                        full_lines,
                        _dedup_key(chat_id, chat.project),
                    )

                if quota_error and not chat.quota_notified:
                    logger.warning(
                        f"Chat {chat_id}: quota error detected in {chat.project}: {quota_error[:120]}"
                    )
                    await self._notify_provider_error(
                        chat_id,
                        chat,
                        "Quota limit",
                        quota_error,
                        "quota_notified",
                        "pending_quota_error",
                    )

                if timeout_error and not chat.timeout_notified:
                    logger.warning(
                        f"Chat {chat_id}: timeout error detected in {chat.project}: {timeout_error[:120]}"
                    )
                    await self._notify_provider_error(
                        chat_id,
                        chat,
                        "Provider timeout",
                        timeout_error,
                        "timeout_notified",
                        "pending_timeout_error",
                    )

            # Dead-session handling: if the tmux session is gone, stop polling this
            # chat and tell the user to /switch. This prevents stuck typing
            # indicators and useless capture attempts when the agent crashes or
            # the session is stopped. If the user was waiting for an answer when
            # the session died, restart it instead of going idle — otherwise the
            # user's question is lost until they happen to write again.
            if full_lines is None:
                chat.dead_poll_count += 1
                if (
                    not chat.session_dead
                    and chat.dead_poll_count >= _DEAD_SESSION_CONFIRM_COUNT
                ):
                    was_waiting = chat.waiting_since is not None
                    logger.warning(
                        f"Chat {chat_id}: tmux session {chat.project} not running "
                        f"({chat.dead_poll_count} consecutive failures), going idle"
                    )
                    chat.session_dead = True
                    chat.waiting_since = None
                    chat.waiting_idle_since = None
                    chat.typing_start = None
                    chat.typing_timeout_hit = False

                    if was_waiting:
                        try:
                            started, error = await self._ensure_session(chat.project)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            started, error = False, str(e)
                        if started and not error:
                            logger.info(
                                f"Chat {chat_id}: restarted {chat.project} after "
                                f"it died mid-answer"
                            )
                            chat.session_dead = False
                            chat.dead_poll_count = 0
                            chat.last_dead_check = None
                            try:
                                await self.bot.send_message(
                                    chat_id=chat_id,
                                    text=(
                                        f"♻️ The {chat.project} session died while "
                                        f"answering and was restarted.\n\n"
                                        f"Your last message may have been lost — "
                                        f"resend it if no answer comes."
                                    ),
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception as e:
                                logger.error(
                                    f"Failed to notify chat {chat_id} about "
                                    f"session restart: {e}"
                                )
                            return

                    try:
                        await self.bot.send_message(
                            chat_id=chat_id,
                            text=(
                                f"⚠️ The {chat.project} session is not running.\n\n"
                                f"Use /switch <project> to connect to a live session."
                            ),
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        logger.error(
                            f"Failed to notify chat {chat_id} about dead session: {e}"
                        )
                elif chat.session_dead:
                    _vdebug(
                        f"Chat {chat_id}: session {chat.project} still dead, "
                        f"failures={chat.dead_poll_count}"
                    )
                return

            if chat.session_dead:
                logger.info(
                    f"Chat {chat_id}: session {chat.project} is back, resuming polling"
                )
                chat.session_dead = False
                chat.dead_poll_count = 0
                chat.last_dead_check = None
            else:
                chat.dead_poll_count = 0  # reset counter on healthy capture

            # A restored chat may hold an agent that no longer matches its
            # session (e.g. the default agent changed, or the session was
            # restarted with another agent). Refresh it from live evidence now
            # that the session is reachable, so /status, /model and the pane
            # cleaner agree with what is actually running.
            if chat_id in self._chats_needing_agent_refresh:
                self._chats_needing_agent_refresh.discard(chat_id)
                try:
                    resolved = await loop.run_in_executor(
                        None, _resolve_agent_for, chat.project
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    resolved = None
                if resolved and resolved != chat.agent:
                    logger.info(
                        f"Chat {chat_id}: agent refreshed "
                        f"{chat.agent} -> {resolved} for {chat.project}"
                    )
                    chat.agent = resolved
                    self._save_chats()

            # Detect agent state for typing indicator and error handling.
            # Use our incremental transcript tail reader (kimi wire.jsonl or omp
            # session JSONL) for state detection. This avoids gg-core's
            # detect_state() which reads the entire growing transcript every poll
            # (the 73MB websites wire file was being fully read each time).
            # We always run this because a session may be idle at the prompt but
            # still have a pending question in the transcript that needs sending.
            agent_working = False
            state_source = "idle"
            try:
                agent_state = await loop.run_in_executor(
                    None, _detect_wire_state, chat.project, chat.agent
                )
                agent_working = agent_state == AgentState.WORKING
                state_source = "wire"
            except asyncio.CancelledError:
                raise
            except Exception:
                # Fallback to tmux-based detection if wire read fails
                agent_working = (
                    detect_state_from_lines(full_lines) == AgentState.WORKING
                )
                state_source = "tmux"

            _vdebug(
                f"Chat {chat_id}: state={('WORKING' if agent_working else 'IDLE')} "
                f"source={state_source}"
            )

            # Override: if the last line shows the agent is actually idle,
            # don't trust stale spinner/tool-call detection in the window above
            if agent_working and self._is_agent_actually_idle(full_lines):
                logger.debug(
                    f"Chat {chat_id}: overriding WORKING -> IDLE (last line is idle)"
                )
                agent_working = False

            # Typing safety timeout: force-stop after _MAX_TYPING_DURATION seconds
            timed_out = (
                chat.typing_start and now - chat.typing_start > _MAX_TYPING_DURATION
            )
            if timed_out:
                if not chat.typing_timeout_hit:
                    logger.debug(
                        f"Chat {chat_id}: typing timeout ({_MAX_TYPING_DURATION}s), forcing stop"
                    )
                chat.waiting_since = None
                chat.waiting_idle_since = None
                chat.typing_start = None
                chat.typing_timeout_hit = True

            should_type = chat.waiting_since or agent_working
            if should_type and now - chat.last_typing > 4:
                if chat.typing_start is None:
                    chat.typing_start = now
                # Suppress typing if we've been at it too long (prevents stuck indicator)
                if (
                    not chat.typing_timeout_hit
                    and now - chat.typing_start <= _MAX_TYPING_DURATION
                ):
                    try:
                        await self.bot.send_chat_action(chat_id, "typing")
                        chat.last_typing = now
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass  # Ignore typing errors
            elif not should_type:
                chat.typing_start = None
                chat.typing_timeout_hit = False

            # Track how long the agent has been continuously idle while we wait.
            # This prevents false diagnoses from brief IDLE states between steps.
            if chat.waiting_since:
                if agent_working:
                    if chat.waiting_idle_since is not None:
                        _vdebug(
                            f"Chat {chat_id}: agent resumed working, clearing idle timer"
                        )
                        chat.waiting_idle_since = None
                elif chat.waiting_idle_since is None:
                    chat.waiting_idle_since = now

            # Extract response once and reuse for both file detection and sending.
            # Always try the incremental transcript reader first: it is the
            # authoritative source for kimi (wire.jsonl) and omp (session JSONL)
            # sessions, and also catches pending questions while the agent is
            # idle. Only fall back to brittle tmux extraction when the session
            # has no structured transcript at all.
            cleaned: list[str] = []
            extraction_source = "none"
            transcript_path: Path | None = None
            transcript_kind = "none"
            delivery_scope = _dedup_key(chat_id, chat.project)
            pending_question: WireQuestion | None = None
            try:
                transcript_path, transcript_kind = await loop.run_in_executor(
                    None, _structured_transcript, chat.project, chat.agent
                )
                if transcript_path is not None and transcript_path.exists():
                    cleaned = await loop.run_in_executor(
                        None,
                        _extract_transcript_text,
                        transcript_path,
                        transcript_kind,
                        delivery_scope,
                    )
                    if cleaned:
                        extraction_source = f"{transcript_kind}-tail"
                        _vdebug(
                            f"Chat {chat_id}: extracted {len(cleaned)} lines from "
                            f"{transcript_kind} (tail)"
                        )
                    pending_question = await loop.run_in_executor(
                        None,
                        _extract_transcript_pending_question,
                        transcript_path,
                        transcript_kind,
                        delivery_scope,
                    )
                    if pending_question:
                        _vdebug(
                            f"Chat {chat_id}: pending question {pending_question.question_uuid[:8]}"
                        )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                _vdebug(f"Chat {chat_id}: transcript tail read failed: {e}")

            # Fallback to tmux extraction only when:
            # - we have a pending message from the user,
            # - no structured transcript exists for this session,
            # - and the extracted tmux text looks meaningful (not just a prompt line).
            if (
                not cleaned
                and chat.waiting_since is not None
                and (transcript_path is None or not transcript_path.exists())
            ):
                try:
                    cleaned = await loop.run_in_executor(
                        None, extract_since_last_input, full_lines, chat.agent
                    )
                    cleaned = _filter_prompt_lines(cleaned)
                    if cleaned:
                        extraction_source = "tmux"
                except asyncio.CancelledError:
                    raise
                except Exception:
                    cleaned = []

            # Diagnose slow/unresponsive agents only after we've had a chance to
            # extract a response from wire/tmux. Require a continuous idle period
            # to avoid false alarms from brief IDLE states between steps.
            if (
                chat.waiting_since
                and chat.waiting_idle_since
                and now - chat.waiting_idle_since > _DIAGNOSE_IDLE_TIMEOUT_SECONDS
            ):
                has_response = bool(cleaned) or pending_question is not None
                if has_response:
                    # Agent already produced output/questions; no need to warn.
                    _vdebug(f"Chat {chat_id}: response arrived, cancelling diagnosis")
                else:
                    error_msg = self._diagnose_session_issue(
                        chat.project, full_lines, transcript_path, has_response
                    )
                    logger.info(f"Chat {chat_id}: {error_msg}")
                    try:
                        await self.bot.send_message(chat_id, error_msg)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        logger.error(f"Failed to send warning to {chat_id}: {e}")
                chat.waiting_since = None
                chat.waiting_idle_since = None

            _vdebug(
                f"Chat {chat_id}: extraction_source={extraction_source} "
                f"lines={len(cleaned)} question={pending_question is not None}"
            )
            dedup = get_dedup()
            new_cleaned = []
            for line in cleaned:
                if dedup.check_and_add(delivery_scope, line):
                    new_cleaned.append(line)
            cleaned = new_cleaned

            # Queue newly extracted items. Replacing any older queued item with
            # the latest ensures we do not send stale wire snapshots.
            if cleaned:
                chat.outgoing_text = cleaned
                chat.typing_timeout_hit = False
            if pending_question:
                chat.outgoing_question = pending_question
                chat.typing_timeout_hit = False

            # Check for files created by the agent. Use full tmux output for
            # detection since file paths may be in raw output not captured by
            # wire extraction. Only check when we have content or are waiting.
            if (
                cleaned
                or pending_question
                or chat.outgoing_text
                or chat.outgoing_question
                or chat.waiting_since is not None
            ):
                await self._send_files_if_any(chat_id, chat, full_lines)

            # Rate limiting: prevent spam and Telegram rate-limit blocks.
            # Flush at most one queued item per poll cycle.
            now = time.time()
            can_send = now - chat.last_message >= 2

            if can_send:
                if chat.outgoing_text:
                    # Do not let the formatter truncate at 4000 chars: split
                    # into Telegram-sized messages below instead.
                    text = format_for_telegram(
                        chat.outgoing_text, max_chars=_TELEGRAM_TEXT_MAX
                    )
                    if text:
                        chunks = _split_telegram_text(text)
                        sent = 0
                        try:
                            for index, chunk in enumerate(chunks):
                                await self.bot.send_message(
                                    chat_id=chat_id,
                                    text=chunk,
                                    disable_web_page_preview=True,
                                )
                                self._log_sent_message(chat_id, chat.project, chunk)
                                sent += 1
                                chat.messages_sent += 1
                                _vdebug(
                                    f"Sent to chat {chat_id} "
                                    f"({index + 1}/{len(chunks)}): {chunk[:50]}"
                                )
                                if index + 1 < len(chunks):
                                    await asyncio.sleep(_TELEGRAM_CHUNK_DELAY)
                            chat.last_message = time.time()
                            logger.debug(
                                f"Sent {len(chunks)} chunk(s) to chat {chat_id}: "
                                f"{text[:100]}"
                            )
                            # Clear waiting state when we get a response
                            chat.waiting_since = None
                            chat.waiting_idle_since = None
                            chat.typing_start = None
                            chat.outgoing_retries = 0
                            chat.outgoing_text = None
                            # messages_sent gates session restore on the next
                            # start, so losing it hides a live conversation.
                            self._save_chats()
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            logger.error(f"Failed to send to {chat_id}: {e}")
                            chat.errors_seen += 1
                            # Keep the unsent chunks queued: the transcript
                            # reader has already consumed them, so dropping
                            # here would lose the rest of the response. Cap
                            # retries so a permanent failure eventually gives up.
                            remaining = chunks[sent:]
                            if remaining:
                                chat.outgoing_text = remaining
                            chat.outgoing_retries += 1
                            if chat.outgoing_retries >= _MAX_SEND_RETRIES:
                                logger.error(
                                    f"Chat {chat_id}: dropping outgoing text "
                                    f"after {chat.outgoing_retries} failed sends"
                                )
                                chat.outgoing_text = None
                                chat.outgoing_retries = 0
                                if not agent_working:
                                    chat.waiting_since = None
                                    chat.waiting_idle_since = None
                                    chat.typing_start = None
                    else:
                        # Item handled (empty after formatting): drop it.
                        chat.outgoing_text = None
                        if (
                            not agent_working
                            and chat.waiting_since is not None
                            and chat.waiting_idle_since is None
                        ):
                            logger.debug(
                                f"Chat {chat_id}: agent idle, formatted text empty, clearing waiting state"
                            )
                            chat.waiting_since = None
                            chat.waiting_idle_since = None

                elif chat.outgoing_question:
                    try:
                        await self.bot.send_message(
                            chat_id=chat_id,
                            text=chat.outgoing_question.text,
                            reply_markup=chat.outgoing_question.reply_markup,
                            disable_web_page_preview=True,
                        )
                        self._log_sent_message(
                            chat_id, chat.project, chat.outgoing_question.text
                        )
                        chat.last_message = now
                        chat.messages_sent += 1
                        _vdebug(
                            f"Sent question to chat {chat_id}: {chat.outgoing_question.text[:50]}"
                        )
                        logger.debug(
                            f"Sent question to chat {chat_id}: {chat.outgoing_question.text[:100]}"
                        )
                        # Clear waiting state when we send a question. The bot is now
                        # waiting for the user to tap an option, not for the agent to
                        # respond, so the idle-diagnosis timer must not fire.
                        chat.waiting_since = None
                        chat.waiting_idle_since = None
                        chat.typing_start = None
                        chat.outgoing_retries = 0
                        chat.outgoing_question = None
                        self._save_chats()
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        logger.error(f"Failed to send question to {chat_id}: {e}")
                        chat.errors_seen += 1
                        # Keep the question queued and retry: like outgoing
                        # text, the reader has already consumed it.
                        chat.outgoing_retries += 1
                        if chat.outgoing_retries >= _MAX_SEND_RETRIES:
                            logger.error(
                                f"Chat {chat_id}: dropping outgoing question "
                                f"after {chat.outgoing_retries} failed sends"
                            )
                            chat.outgoing_question = None
                            chat.outgoing_retries = 0

            # If agent is idle and there's nothing left to send, clear waiting state
            # so the typing indicator stops instead of being stuck for 30s.
            # Only do this if we haven't already started the diagnosis timer,
            # in which case we'd rather notify the user than silently drop it.
            if (
                not agent_working
                and chat.waiting_since is not None
                and chat.waiting_idle_since is None
                and not chat.outgoing_text
                and not chat.outgoing_question
            ):
                logger.debug(
                    f"Chat {chat_id}: agent idle, no new output, clearing waiting state"
                )
                chat.waiting_since = None
                chat.waiting_idle_since = None
                chat.typing_start = None

            return

    async def _send_files_if_any(
        self, chat_id: int, chat: ChatState, lines: list[str]
    ) -> None:
        """Detect and send files created by the agent."""
        loop = asyncio.get_running_loop()
        project_path = await loop.run_in_executor(None, get_project_path, chat.project)
        if project_path is None:
            _vdebug(f"No project path for {chat.project}, skipping file detection")
            return

        files = await loop.run_in_executor(
            None, detect_created_files, lines, project_path
        )
        _vdebug(f"File detection for {chat.project}: found {len(files)} files")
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
                data = await loop.run_in_executor(None, file_path.read_bytes)
                # Pass the real filename so Telegram infers a proper content
                # type (e.g. text/markdown) instead of application/octet-stream.
                await self.bot.send_document(  # type: ignore[union-attr]
                    chat_id=chat_id,
                    document=data,
                    filename=file_path.name,
                    caption=f"📎 {file_path.name}",
                )
                chat.mark_file_sent(file_key)
                chat.last_message = time.time()
            except FileNotFoundError:
                logger.warning(f"File disappeared before sending: {file_path}")
                chat.mark_file_sent(file_key)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Failed to send file {file_path} to {chat_id}: {e}")

    def _diagnose_session_issue(
        self,
        project: str,
        lines: list[str],
        transcript_path: Path | None,
        has_response: bool,
    ) -> str:
        """Diagnose why the session has been idle for a long time.

        This is only called after the agent has been continuously idle while we
        were waiting for a response, so avoid alarmist language. The message
        reaching the agent is handled by send_to_tmux success/failure in the
        handlers; here we just explain the observed idle state.
        """
        # Session has no output at all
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

        # If we already extracted a response or question from the transcript or
        # tmux, the agent is not actually stuck; we should not have been called,
        # but be defensive and return a benign message.
        if has_response:
            return (
                "⏳ The agent is still working on your request.\n\n"
                "A response should arrive shortly."
            )

        # For transcript-backed sessions, prefer transcript evidence over the
        # tmux input marker (omp has no ✨ marker at all).
        message_likely_delivered = bool(
            transcript_path and transcript_path.exists()
        ) or any("✨" in line for line in lines[-50:])

        if message_likely_delivered:
            return (
                "⏳ The agent received your message but is taking longer than expected.\n\n"
                "It may still be working, or it may be stuck. Check:\n"
                f"tmux attach -t {project}"
            )

        return (
            "⏳ Still waiting for the agent to respond.\n\n"
            "If nothing happens, check the session:\n"
            f"tmux attach -t {project}"
        )

    async def _notify_provider_error(
        self,
        chat_id: int,
        chat: ChatState,
        title: str,
        message: str,
        notified_attr: str,
        pending_attr: str,
    ) -> None:
        """Send a provider-error notice and update the corresponding flags."""
        assert self.bot is not None
        setattr(chat, pending_attr, message)
        try:
            await self.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"⚠️ <b>{title}</b> for <code>{chat.project}</code>\n\n"
                    f"The agent reported:\n<pre>{html.escape(message[:400])}</pre>"
                ),
                parse_mode="HTML",
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Failed to notify chat {chat_id} about {title}: {e}")
        else:
            setattr(chat, notified_attr, True)
            setattr(chat, pending_attr, None)

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    async def _handle_start(self, update: Update, context: CallbackContext) -> None:
        """Handle /start command."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        chat = self.get_chat(chat_id)
        await self._seed_dedup(chat)
        self._save_chats()

        project = chat.project
        assert update.message is not None

        await update.message.reply_text(
            f"Connected to GitGantt!\n"
            f"Current project: `{project}`\n\n"
            f"Commands:\n"
            f"/project - Show current project\n"
            f"/switch `<name>` - Switch to or start a project\n"
            f"/projects - List running projects\n"
            f"/status - Show bot status\n"
            f"/clear - Clear the agent session context\n"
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
            f"`/switch <name>` - Switch to or start a project (alias: `/connect`)\n"
            f"`/projects` - List running projects and their agents\n"
            f"`/model` - Choose the model for the current session\n"
            f"`/status` - Show bot status\n"
            f"`/diagnose` - Inspect the current session\n"
            f"`/files` - List files created by the agent\n"
            f"`/clear` - Clear the agent session context\n"
            f"`/help` - Show this help\n\n"
            f"*Tips:*\n"
            f"• Send messages to chat with the AI agent\n"
            f"• Upload files (docs, images) to share with the agent\n"
            f"• Use `/switch <project>` to work on different projects\n"
            f"• `/model` works for kimi and omp sessions and confirms the switch",
            parse_mode="Markdown",
        )

    async def _handle_switch(self, update: Update, context: CallbackContext) -> None:
        """Handle /switch command — starts project if not running."""
        await self._handle_connect_or_switch(update, context, command="switch")

    async def _handle_connect(self, update: Update, context: CallbackContext) -> None:
        """Handle /connect command — starts project if not running."""
        await self._handle_connect_or_switch(update, context, command="connect")

    async def _handle_clear(self, update: Update, context: CallbackContext) -> None:
        """Handle /clear command — clear the agent session context.

        Sends `/clear` to the project session and resets local caches
        (wire reader, dedup) so the next response is treated as fresh.
        """
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        chat = self.get_chat(chat_id)
        project = chat.project

        lock = self._chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            assert update.message is not None
            try:
                validate_project(project)
            except Exception as e:
                await update.message.reply_text(
                    f"❌ Invalid project name `{project}`: {e}",
                    parse_mode="Markdown",
                )
                return

            if chat.session_dead:
                await update.message.reply_text(
                    f"⚠️ The `{project}` session is not running.\n"
                    f"Start it first with `/switch {project}`.",
                    parse_mode="Markdown",
                )
                return

            try:
                success = await _tmux_call(send_to_tmux, project, "/clear")
            except TmuxCallTimeout:
                success = False
            if not success:
                await update.message.reply_text(
                    f"❌ Failed to send /clear to `{project}`.",
                    parse_mode="Markdown",
                )
                return

            # Reset local caches so we don't re-send pre-clear output.
            get_dedup().reset(_dedup_key(chat_id, project))
            transcript_path, _ = _structured_transcript(project, chat.agent)
            if transcript_path is not None:
                _drop_transcript_caches(project, transcript_path)

            # Drop any queued messages that belong to the pre-clear context.
            chat.outgoing_text = None
            chat.outgoing_question = None

            await update.message.reply_text(
                f"🧹 Cleared `{project}` session context.",
                parse_mode="Markdown",
            )

    async def _handle_connect_or_switch(
        self, update: Update, context: CallbackContext, *, command: str
    ) -> None:
        """Shared logic for /switch and /connect."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        args = context.args
        assert update.message is not None

        # Serialize per-chat access to prevent races between handlers and poll
        lock = self._chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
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

            await self.set_chat_project(chat_id, project)
            chat = self.get_chat(chat_id)
            chat.session_dead = False
            chat.dead_poll_count = 0
            chat.last_dead_check = None

            if started:
                await update.message.reply_text(
                    f"✅ Started and switched to `{project}` ({chat.agent}).",
                    parse_mode="Markdown",
                )
            else:
                await update.message.reply_text(
                    f"Switched to `{project}` ({chat.agent}).",
                    parse_mode="Markdown",
                )

            # If the agent has a pending question, send it so the user can answer.
            # Otherwise, if the agent is working, let them know output is coming.
            # We deliberately do NOT send the latest idle text response here,
            # because wire-based "latest text" can be stale compared to the live
            # tmux state (e.g. the agent may have done more tool work after
            # producing that text).
            try:
                loop = asyncio.get_running_loop()
                agent_state = await loop.run_in_executor(
                    None, _detect_wire_state, project, chat.agent
                )

                pending_question: WireQuestion | None = None
                try:
                    transcript_path, kind = await loop.run_in_executor(
                        None, _structured_transcript, project, chat.agent
                    )
                    if transcript_path is not None and transcript_path.exists():
                        pending_question = await loop.run_in_executor(
                            None,
                            _extract_transcript_pending_question,
                            transcript_path,
                            kind,
                            _dedup_key(chat_id, project),
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass

                if pending_question:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"📋 The agent is waiting for input in {project}:\n\n{pending_question.text}",
                        reply_markup=pending_question.reply_markup,
                    )
                    chat.last_message = time.time()
                    chat.outgoing_question = None
                elif agent_state == AgentState.WORKING:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"🔄 Agent is currently working in `{project}`. I'll send the output when it's ready.",
                        parse_mode="Markdown",
                    )
                    chat.last_message = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(
                    f"Failed to send pending question/working notice for {project}: {e}"
                )

    async def _handle_callback_query(
        self, update: Update, context: CallbackContext
    ) -> None:
        """Handle inline keyboard button presses for AskUserQuestion options."""
        if not update.callback_query or not update.effective_chat:
            return
        query = update.callback_query
        data = query.data or ""
        chat_id = update.effective_chat.id
        chat = self.get_chat(chat_id)

        if not data.startswith("q:"):
            # Check model switch callbacks before rejecting
            if data.startswith("model:"):
                await self._handle_model_callback(update, context, data)
                return
            await query.answer("Unknown action")
            return

        parts = data.split(":")
        if len(parts) != 4:
            await query.answer("Invalid option")
            return
        _, short_id, qidx_str, idx_str = parts
        try:
            question_index = int(qidx_str)
            option_index = int(idx_str)
        except ValueError:
            await query.answer("Invalid option")
            return

        loop = asyncio.get_running_loop()
        try:
            transcript_path, kind = await loop.run_in_executor(
                None, _structured_transcript, chat.project, chat.agent
            )
            if transcript_path is None or not transcript_path.exists():
                await query.answer("Transcript not found")
                return
            option_label = await loop.run_in_executor(
                None,
                _get_transcript_question_option_label,
                transcript_path,
                kind,
                short_id,
                question_index,
                option_index,
            )
            if not option_label:
                await query.answer("Option not found")
                return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Failed to look up question option: {e}")
            await query.answer("Failed to process option")
            return

        # Forward the selected option to the tmux session
        prefix = ""
        if self.include_prefix:
            prefix = f"[Telegram:{chat_id}] "
        full_message = f"{prefix}{option_label}"

        try:
            ok = await _tmux_call(send_to_tmux, chat.project, full_message)
            if not ok:
                await query.answer("Failed to send to agent")
                return
        except TmuxCallTimeout:
            await query.answer("Failed to send to agent (timeout)")
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Failed to send option to tmux: {e}")
            await query.answer("Failed to send to agent")
            return

        await query.answer(f"Sent: {option_label}")

        # Update chat state so the poll loop shows a typing indicator while waiting
        chat.waiting_since = time.time()
        chat.waiting_idle_since = None
        chat.typing_start = None
        chat.quota_notified = False
        chat.pending_quota_error = None
        chat.timeout_notified = False
        chat.pending_timeout_error = None
        chat.last_quota_check = None

    async def _handle_projects(self, update: Update, context: CallbackContext) -> None:
        """Handle /projects command."""
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        current = self.get_chat(chat_id).project
        assert update.message is not None

        loop = asyncio.get_running_loop()
        try:
            projects = await _tmux_call(list_sessions)
        except TmuxCallTimeout:
            logger.debug("list_sessions timed out")
            projects = []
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
            marker = "▶" if proj == current else " "
            agent = await loop.run_in_executor(None, _project_agent, proj)
            lines.append(f"{marker} `{proj}` ({agent})")

        lines.append(f"\nCurrent: `{current}`")
        lines.append("Use `/switch <project>` to change.")

        await update.message.reply_text(
            "\n".join(lines),
            parse_mode="Markdown",
        )

    async def _handle_model(self, update: Update, context: CallbackContext) -> None:
        """Handle /model command — show model selection buttons."""
        assert update.effective_chat is not None
        assert update.message is not None
        chat = self.get_chat(update.effective_chat.id)

        loop = asyncio.get_running_loop()
        current = await loop.run_in_executor(
            None, _current_model, chat.project, chat.agent
        )

        keyboard = [
            [
                InlineKeyboardButton(
                    f"{choice.icon} {choice.label}", callback_data=f"model:{choice.key}"
                )
            ]
            for choice in _model_choices()
        ]

        header = f"🤖 Choose a model for `{chat.project}` ({chat.agent}):"
        if current:
            header += f"\nNow: `{current}`"
        if chat.agent not in ("kimi", "omp"):
            header += "\n\n⚠️ Switching is implemented for kimi and omp sessions only."

        await update.message.reply_text(
            header,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown",
        )

    async def _handle_model_callback(
        self, update: Update, context: CallbackContext, data: str
    ) -> bool:
        """Handle model selection callback. Returns True if handled."""
        if not data.startswith("model:"):
            return False

        assert update.callback_query is not None
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        chat = self.get_chat(chat_id)
        choice = _find_model_choice(data.removeprefix("model:"))
        if choice is None:
            await update.callback_query.answer("Unknown model", show_alert=True)
            return True

        await update.callback_query.answer(f"Switching to {choice.label}…")

        loop = asyncio.get_running_loop()
        agent = chat.agent
        ok, detail = await loop.run_in_executor(
            None, _perform_model_switch, chat.project, agent, choice
        )

        if not ok:
            # Plain text: the detail can contain arbitrary agent output.
            await update.callback_query.edit_message_text(
                f"⚠️ Could not switch {chat.project} to {choice.label} "
                f"({choice.spec}).\n{detail}"
            )
            return True

        current = await loop.run_in_executor(None, _current_model, chat.project, agent)
        # kimi persists the choice (config.toml default), omp switches the
        # running session only.
        scope = "new sessions use it too" if agent == "kimi" else "this session only"
        extra = f" ({detail})" if detail and detail != "already on this model" else ""
        await update.callback_query.edit_message_text(
            f"✅ `{chat.project}` → **{choice.label}** "
            f"(`{current or choice.spec}`, {scope}){extra}",
            parse_mode="Markdown",
        )
        return True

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

    async def _handle_diagnose(self, update: Update, context: CallbackContext) -> None:
        """Handle /diagnose command — show what the bot sees vs. what it would send.

        Uses fresh read-only wire readers and never mutates the production
        dedup cache, so diagnostics cannot suppress real messages.
        """
        assert update.effective_chat is not None
        chat_id = update.effective_chat.id
        chat = self.get_chat(chat_id)
        assert update.message is not None

        await context.bot.send_chat_action(chat_id=chat_id, action="typing")

        loop = asyncio.get_running_loop()
        project = chat.project
        lines: list[str] = [
            "🔍 *Bot Diagnostics*",
            "",
            f"Chat ID: `{chat_id}`",
            f"Project: `{project}`",
            f"Agent: `{chat.agent}`",
        ]

        # Transcript path and state — use a fresh reader so we don't advance the
        # production reader's position or _last_returned_hash.
        transcript_path, kind = _structured_transcript(project, chat.agent)
        lines.append(f"Transcript: `{kind}`")
        if transcript_path:
            try:
                size = transcript_path.stat().st_size
                lines.append(f"Transcript size: `{size:,} bytes`")
                # Fresh state reader for diagnostics
                state_reader = _make_state_reader(kind, transcript_path)
                is_working = await loop.run_in_executor(None, state_reader.is_working)
                lines.append(
                    f"Transcript state: `{'WORKING' if is_working else 'IDLE'}`"
                )
            except Exception as e:
                lines.append(f"Transcript state error: `{e}`")
        else:
            lines.append("Transcript found: `no`")

        # Transcript extraction — fresh reader, read-only
        transcript_extracted: list[str] = []
        if transcript_path:
            try:
                fresh_reader = _make_text_reader(kind, transcript_path)
                transcript_extracted = await loop.run_in_executor(
                    None, fresh_reader.read_latest
                )
                lines.append(
                    f"Transcript extracted lines: `{len(transcript_extracted)}`"
                )
                if transcript_extracted:
                    preview = "\n".join(transcript_extracted)[:400]
                    lines.append(f"Transcript preview:\n```\n{preview}\n```")
            except Exception as e:
                lines.append(f"Transcript extraction error: `{e}`")

        # Tmux extraction
        tmux_extracted: list[str] = []
        try:
            full_lines = await _tmux_call(capture_tmux, project, 1000)
            tmux_extracted = await loop.run_in_executor(
                None, extract_since_last_input, full_lines, chat.agent
            )
            lines.append(f"Tmux extracted lines: `{len(tmux_extracted)}`")
            if tmux_extracted:
                preview = "\n".join(tmux_extracted)[:400]
                lines.append(f"Tmux preview:\n```\n{preview}\n```")
        except Exception as e:
            lines.append(f"Tmux extraction error: `{e}`")

        # Dedup state — read-only, do not register anything
        dedup = get_dedup()
        project_hashes = dedup._seen.get(_dedup_key(chat_id, project), deque())
        lines.append(f"Dedup entries for this chat: `{len(project_hashes)}`")

        # Would-send analysis — read-only membership test
        candidates = transcript_extracted if transcript_extracted else tmux_extracted
        seen_hashes = set(project_hashes)
        new_candidates: list[str] = []
        for line in candidates:
            if dedup._hash(line) not in seen_hashes:
                new_candidates.append(line)
        lines.append(f"Would send now: `{len(new_candidates)}` new lines")
        if new_candidates:
            preview = "\n".join(new_candidates)[:400]
            lines.append(f"Would-send preview:\n```\n{preview}\n```")
        else:
            lines.append("No new content to send (already deduped or empty).")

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

        loop = asyncio.get_running_loop()
        project_path = await loop.run_in_executor(None, get_project_path, chat.project)
        if project_path is None:
            await update.message.reply_text(
                f"❌ Cannot find project directory for `{chat.project}`."
            )
            return

        resolved_project = project_path.resolve()

        # Constrain project path to home directory
        home = Path.home().resolve()
        try:
            resolved_project.relative_to(home)
        except ValueError:
            await update.message.reply_text(
                "🚫 Project directory is outside home directory."
            )
            return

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
                try:
                    await loop.run_in_executor(None, scan_file, file_path)
                except ScanError as e:
                    await update.message.reply_text(f"🛡️ Blocked `{name}`: {e}")
                    chat.mark_file_sent(str(file_path))
                    continue
                # Send
                try:
                    logger.info(f"Sending file to chat {chat_id}: {file_path.name}")
                    data = await loop.run_in_executor(None, file_path.read_bytes)
                    await update.message.reply_document(
                        document=data,
                        caption=f"📎 {file_path.name}",
                    )
                    chat.mark_file_sent(str(file_path))
                except Exception as e:
                    logger.error(f"Failed to send file {file_path} to {chat_id}: {e}")
                    await update.message.reply_text(f"⚠️ Failed to send `{name}`")
            return

        # No args — list files (filter hidden and sensitive)
        def _list_files(path: Path) -> list[Path]:
            _sensitive_names = frozenset({".git", ".ssh", ".gnupg", ".env", ".agents"})
            files: list[Path] = []
            try:
                all_entries = list(path.iterdir())
            except OSError:
                return files
            for p in all_entries:
                try:
                    if p.is_file() and not p.is_symlink():
                        if p.name.startswith(".") or p.name in _sensitive_names:
                            continue
                        files.append(p)
                except OSError:
                    continue
            files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return files

        files = await loop.run_in_executor(None, _list_files, project_path)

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
            # Escape backticks in filenames to avoid breaking Markdown
            safe_name = file_path.name.replace("`", "'")
            lines.append(f"  • `{safe_name}` ({size_str})")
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

        loop = asyncio.get_running_loop()
        project_path = await loop.run_in_executor(None, get_project_path, project)
        if project_path is None:
            await update.message.reply_text(
                f"❌ Cannot find session `{project}`. Start it first with `/switch {project}`."
            )
            return

        # Constrain upload path to home directory
        home = Path.home().resolve()
        try:
            project_path.resolve().relative_to(home)
        except ValueError:
            await update.message.reply_text(
                "🚫 Project directory is outside home directory."
            )
            return

        # Atomic file creation using tempfile to avoid TOCTOU race
        fd, tmp_path = tempfile.mkstemp(
            dir=project_path,
            prefix=Path(file_name).stem + "_",
            suffix=Path(file_name).suffix,
        )
        os.close(fd)
        dest_path = Path(tmp_path)

        try:
            file = await context.bot.get_file(document.file_id)
            await file.download_to_drive(dest_path)
        except Exception as e:
            logger.error(f"Failed to download file for chat {chat_id}: {e}")
            with suppress(OSError):
                dest_path.unlink()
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

        # Rename tempfile to final sanitized name
        final_path = project_path / file_name
        counter = 1
        stem = Path(file_name).stem
        suffix = Path(file_name).suffix
        while final_path.exists():
            final_path = project_path / f"{stem}_{counter}{suffix}"
            counter += 1
        try:
            dest_path.rename(final_path)
            dest_path = final_path
        except OSError:
            # Keep tempfile name if rename fails
            pass

        # Build tmux message: caption first (if any), then upload notification
        caption = update.message.caption
        parts: list[str] = []
        if caption:
            parts.append(
                f"[Telegram:{chat_id}] {caption}" if self.include_prefix else caption
            )
        parts.append(f"📎 User uploaded file: {dest_path.name}")
        tmux_msg = "\n".join(parts)
        try:
            success = await _tmux_call(send_to_tmux, project, tmux_msg)
        except TmuxCallTimeout:
            success = False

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

        loop = asyncio.get_running_loop()
        project_path = await loop.run_in_executor(None, get_project_path, project)
        if project_path is None:
            await update.message.reply_text(
                f"❌ Cannot find session `{project}`. Start it first with `/switch {project}`."
            )
            return

        # Constrain upload path to home directory
        home = Path.home().resolve()
        try:
            project_path.resolve().relative_to(home)
        except ValueError:
            await update.message.reply_text(
                "🚫 Project directory is outside home directory."
            )
            return

        # Atomic file creation using tempfile
        fd, tmp_path = tempfile.mkstemp(
            dir=project_path,
            prefix=Path(file_name).stem + "_",
            suffix=Path(file_name).suffix,
        )
        os.close(fd)
        dest_path = Path(tmp_path)

        try:
            file = await context.bot.get_file(photo.file_id)
            await file.download_to_drive(dest_path)
        except Exception as e:
            logger.error(f"Failed to download photo for chat {chat_id}: {e}")
            with suppress(OSError):
                dest_path.unlink()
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

        # Rename tempfile to final sanitized name
        final_path = project_path / file_name
        counter = 1
        stem = Path(file_name).stem
        suffix = Path(file_name).suffix
        while final_path.exists():
            final_path = project_path / f"{stem}_{counter}{suffix}"
            counter += 1
        try:
            dest_path.rename(final_path)
            dest_path = final_path
        except OSError:
            pass

        # Build tmux message: caption first (if any), then upload notification
        caption = update.message.caption
        parts: list[str] = []
        if caption:
            parts.append(
                f"[Telegram:{chat_id}] {caption}" if self.include_prefix else caption
            )
        parts.append(f"📎 User uploaded a photo: {dest_path.name}")
        tmux_msg = "\n".join(parts)
        try:
            success = await _tmux_call(send_to_tmux, project, tmux_msg)
        except TmuxCallTimeout:
            success = False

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

        # Serialize per-chat access to prevent races with poll loop
        lock = self._chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            _vdebug(f"Telegram message from {chat_id}: {text[:50]}")

            await context.bot.send_chat_action(chat_id=chat_id, action="typing")

            formatted = f"[Telegram:{chat_id}] {text}" if self.include_prefix else text
            try:
                success = await _tmux_call(send_to_tmux, project, formatted)
            except TmuxCallTimeout:
                success = False

            if success:
                _vdebug(f"Sent to tmux: {text[:50]}")
                # A fresh omp session writes its transcript only when the first
                # turn starts: drop the cached lookup so the next poll picks up
                # the transcript instead of the noisy tmux fallback.
                _forget_transcript_paths(project)
                # Set waiting state for extended typing indicator
                chat.waiting_since = time.time()
                chat.waiting_idle_since = None
                chat.last_typing = time.time()
                chat.typing_start = time.time()
                chat.quota_notified = False
                chat.pending_quota_error = None
                chat.timeout_notified = False
                chat.pending_timeout_error = None
                chat.last_quota_check = None
                chat.typing_timeout_hit = False
                self._save_chats()
            else:
                logger.warning(
                    f"send_to_tmux failed for {chat_id}, attempting auto-start"
                )
                # Try to start the session and retry
                started, error = await self._ensure_session(project)
                if started and not error:
                    try:
                        success = await _tmux_call(send_to_tmux, project, formatted)
                    except TmuxCallTimeout:
                        success = False
                    if success:
                        chat.waiting_since = time.time()
                        chat.waiting_idle_since = None
                        chat.last_typing = time.time()
                        chat.typing_start = time.time()
                        chat.quota_notified = False
                        chat.pending_quota_error = None
                        chat.timeout_notified = False
                        chat.pending_timeout_error = None
                        chat.last_quota_check = None
                        chat.typing_timeout_hit = False
                        self._save_chats()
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

    # Retry startup on transient Telegram errors (exponential backoff).
    # Conflict can occur when a previous instance is still releasing its
    # getUpdates connection during a restart.
    max_retries = 10
    for attempt in range(1, max_retries + 1):
        try:
            await adapter.start()
            break
        except (TimedOut, Conflict) as e:
            if attempt == max_retries:
                logger.error(f"Startup failed after {max_retries} retries: {e}")
                health_server.close()
                await health_server.wait_closed()
                raise
            delay = min(2**attempt, 60)
            logger.warning(
                f"Telegram {type(e).__name__} on startup "
                f"(attempt {attempt}/{max_retries}), retrying in {delay}s..."
            )
            await asyncio.sleep(delay)

    # Graceful shutdown on SIGTERM
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _on_signal(signum: int) -> None:
        logger.info(f"Received signal {signum}, shutting down...")
        stop_event.set()

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _on_signal, sig)
    except NotImplementedError:
        logger.warning("Signal handlers not supported on this platform")

    try:
        await stop_event.wait()
    finally:
        try:
            await asyncio.wait_for(adapter.stop(), timeout=_SHUTDOWN_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning(
                "Adapter stop timed out after %.0fs; exiting hard", _SHUTDOWN_TIMEOUT
            )
        except Exception as e:
            logger.warning(f"Adapter stop failed: {e}")
        health_server.close()
        await health_server.wait_closed()
        # A wedged executor thread (e.g. a hung libtmux call) can keep the
        # interpreter alive past systemd's stop timeout, turning every
        # restart into a SIGKILL delay. Everything is stopped by now, so
        # flush and exit hard.
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)


def main() -> None:
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="GitGantt Telegram Adapter")
    parser.add_argument("--token", required=True, help="Telegram bot token")
    parser.add_argument("--project", default="gg-manager", help="Default project name")
    args = parser.parse_args()

    asyncio.run(run(args.token, args.project))


__all__ = ["TelegramAdapter", "run", "main"]
