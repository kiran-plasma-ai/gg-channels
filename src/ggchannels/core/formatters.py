"""Output formatters for different channels."""

from __future__ import annotations

import re
from collections.abc import Callable

from ggchannels.core import TOOL_INDICATORS

# Status patterns to filter out (not user-facing output)
STATUS_PATTERNS = [
    re.compile(r"context:\s*\d+\.\d+%"),  # context: 12.3% (12345/123456)
    re.compile(r"ctrl-[a-z]:"),  # ctrl-j: newline | /feedback: send feedback
]

# Placeholder values that should NOT be redacted
_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "none",
        "null",
        "not_set",
        "notset",
        "empty",
        "your_key_here",
        "changeme",
        "default",
        "example",
        "test",
        "dummy",
        "placeholder",
    }
)


def _replace_unless_placeholder(match: re.Match[str]) -> str:
    """Replace with REDACTED unless the value is a known placeholder."""
    prefix = match.group(1)
    value = match.group(2)
    if value.lower() in _PLACEHOLDERS:
        return match.group(0)  # Return original, no redaction
    return f"{prefix}***REDACTED***"


Replacer = str | Callable[[re.Match[str]], str]

# Credential patterns to redact
CREDENTIAL_PATTERNS: list[tuple[re.Pattern[str], Replacer]] = [
    # API keys / tokens (case-insensitive keyword match, skip placeholders)
    (
        re.compile(r"(api[_-]?key\s*[:=]\s*)(?!\s*$)(\S{10,})", re.IGNORECASE),
        _replace_unless_placeholder,
    ),
    (
        re.compile(r"(password\s*[:=]\s*)(?!\s*$)(\S+)", re.IGNORECASE),
        _replace_unless_placeholder,
    ),
    (
        re.compile(r"(token\s*[:=]\s*)(?!\s*$)(\S{10,})", re.IGNORECASE),
        _replace_unless_placeholder,
    ),
    (
        re.compile(r"(secret\s*[:=]\s*)(?!\s*$)(\S+)", re.IGNORECASE),
        _replace_unless_placeholder,
    ),
    # OpenAI / Anthropic style keys with word boundary
    (re.compile(r"\b(sk-[a-zA-Z0-9_-]{20,})\b"), r"***REDACTED***"),
    (re.compile(r"\b(pk-[a-zA-Z0-9_-]{20,})\b"), r"***REDACTED***"),
    # AWS keys
    (re.compile(r"\b(AKIA[0-9A-Z]{16})\b"), r"***REDACTED***"),
    (re.compile(r"\b(ASIA[0-9A-Z]{16})\b"), r"***REDACTED***"),
    # AWS secret access keys (base64, 40 chars, preceded by context)
    (
        re.compile(
            r"(aws[_-]?secret[_-]?access[_-]?key\s*[:=]\s*)([0-9a-zA-Z/+]{40})",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Google API keys
    (re.compile(r"\b(AIza[0-9A-Za-z_-]{35})\b"), r"***REDACTED***"),
    # Stripe keys
    (re.compile(r"\b((sk|pk)_(live|test)_[0-9a-zA-Z]{24,})\b"), r"***REDACTED***"),
    # Database connection strings
    (
        re.compile(
            r"((?:postgres(?:ql)?|mysql|mongodb|redis)://[^\s\"]+)", re.IGNORECASE
        ),
        r"***REDACTED***",
    ),
    # GitHub tokens (classic + fine-grained)
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9_]{36,})\b"), r"***REDACTED***"),
    (re.compile(r"\b(github_pat_[A-Za-z0-9_]{36,})\b"), r"***REDACTED***"),
    # Slack tokens
    (re.compile(r"\b(xox[baprs]-[0-9a-zA-Z-]+)\b"), r"***REDACTED***"),
    # JWT tokens
    (
        re.compile(r"\b(eyJ[0-9a-zA-Z_-]*\.[0-9a-zA-Z_-]*\.[0-9a-zA-Z_-]*)\b"),
        r"***REDACTED***",
    ),
    # Bearer / Basic auth
    (
        re.compile(r"(Bearer\s+)(?!\s*$)([\w\-]{10,})", re.IGNORECASE),
        r"\1***REDACTED***",
    ),
    (
        re.compile(r"(Basic\s+)([A-Za-z0-9+/=]{10,})", re.IGNORECASE),
        r"\1***REDACTED***",
    ),
    # Private keys (headers only, since we process line-by-line)
    (re.compile(r"(-----BEGIN [A-Z ]+ PRIVATE KEY-----)"), r"***REDACTED***"),
    (re.compile(r"(-----END [A-Z ]+ PRIVATE KEY-----)"), r"***REDACTED***"),
    (re.compile(r"(-----BEGIN [A-Z ]+ CERTIFICATE-----)"), r"***REDACTED***"),
    (re.compile(r"(-----END [A-Z ]+ CERTIFICATE-----)"), r"***REDACTED***"),
]


def _redact_pem_blocks(lines: list[str]) -> list[str]:
    """Redact multi-line PEM private key / certificate blocks.

    Line-by-line regex only catches BEGIN/END headers, leaving the base64
    body exposed. This pre-filter removes the entire PEM block.
    """
    result: list[str] = []
    in_pem = False
    for line in lines:
        if re.search(r"-----BEGIN\s+([A-Z ]+\s+)?(PRIVATE KEY|CERTIFICATE)-----", line):
            in_pem = True
            result.append("***REDACTED***")
            continue
        if re.search(r"-----END\s+([A-Z ]+\s+)?(PRIVATE KEY|CERTIFICATE)-----", line):
            in_pem = False
            result.append("***REDACTED***")
            continue
        if in_pem:
            continue
        result.append(line)
    return result


def _redact_credentials(line: str) -> str:
    """Redact credentials from a line.

    Replaces API keys, passwords, tokens, and secrets with ***REDACTED***.
    Skips common placeholder values.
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

    lines = _redact_pem_blocks(lines)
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

    lines = _redact_pem_blocks(lines)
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
