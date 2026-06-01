"""Output formatters for different channels."""

from __future__ import annotations

import re

from ggchannels.core import TOOL_INDICATORS

# Status patterns to filter out (not user-facing output)
STATUS_PATTERNS = [
    re.compile(r"context:\s*\d+\.\d+%"),  # context: 12.3% (12345/123456)
    re.compile(r"ctrl-[a-z]:"),  # ctrl-j: newline | /feedback: send feedback
]

# Credential patterns to redact
CREDENTIAL_PATTERNS = [
    (re.compile(r"(api[_-]?key\s*[:=]\s*)[\w\-]{10,}"), r"\1***REDACTED***"),
    (re.compile(r"(password\s*[:=]\s*)\S+"), r"\1***REDACTED***"),
    (re.compile(r"(token\s*[:=]\s*)[\w\-]{10,}"), r"\1***REDACTED***"),
    (re.compile(r"(secret\s*[:=]\s*)\S+"), r"\1***REDACTED***"),
    (re.compile(r"(sk-[a-zA-Z0-9-]{10,})"), r"***REDACTED***"),
    (re.compile(r"(pk-[a-zA-Z0-9-]{10,})"), r"***REDACTED***"),
    (re.compile(r"(Bearer\s+)[\w\-]{10,}"), r"\1***REDACTED***"),
    (re.compile(r"(-----BEGIN (RSA |OPENSSH |EC )?PRIVATE KEY-----)"), r"***REDACTED***"),
]


def _redact_credentials(line: str) -> str:
    """Redact credentials from a line.

    Replaces API keys, passwords, tokens, and secrets with ***REDACTED***.
    """
    for pattern, replacement in CREDENTIAL_PATTERNS:
        line = pattern.sub(replacement, line)
    return line


def _should_filter_line(line: str) -> bool:
    """Check if a line should be filtered out.

    Filters tool indicators and status lines that aren't user-facing output.
    """
    # Check tool indicators
    if any(ind in line for ind in TOOL_INDICATORS):
        return True

    # Check status patterns (search anywhere in line)
    return any(pattern.search(line) for pattern in STATUS_PATTERNS)


def format_for_telegram(
    lines: list[str],
    max_chars: int = 4000,
) -> str:
    """Format agent output for Telegram.

    Filters out tool call indicators and status lines, joins with newlines.

    Args:
        lines: List of text lines
        max_chars: Maximum characters (Telegram limit is 4096)

    Returns:
        Formatted text string
    """
    if not lines:
        return ""

    filtered = [
        _redact_credentials(line.strip())
        for line in lines
        if line.strip() and not _should_filter_line(line)
    ]
    text = "\n".join(filtered)

    if len(text) > max_chars:
        text = text[: max_chars - 3] + "..."

    return text


def format_for_voice(
    lines: list[str],
    max_chars: int = 300,
) -> str:
    """Format agent output for voice.

    Filters out tool calls (TTS shouldn't read "Used Shell" etc.) and status lines.
    Joins with periods and truncates aggressively.

    Args:
        lines: List of text lines
        max_chars: Maximum characters for voice synthesis

    Returns:
        Formatted text string
    """
    if not lines:
        return ""

    filtered = [
        _redact_credentials(line.strip())
        for line in lines
        if line.strip() and not _should_filter_line(line)
    ]
    text = ". ".join(filtered)

    text = text.replace("..", ".").replace(". .", ".")

    if len(text) > max_chars:
        text = text[: max_chars - 3] + "..."

    return text


def format_status(state: str, message: str | None = None) -> str:
    """Format status message for display.

    Args:
        state: State name (working, idle, question)
        message: Optional additional message

    Returns:
        Formatted status string
    """
    emoji = {
        "working": "⏳",
        "idle": "✅",
        "question": "❓",
        "unknown": "❓",
    }

    result = f"{emoji.get(state, '')} {state.capitalize()}"
    if message:
        result += f": {message}"

    return result


__all__ = [
    "format_for_telegram",
    "format_for_voice",
    "format_status",
]
