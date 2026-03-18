"""Output formatters for different channels."""

from __future__ import annotations

from gg_core.cleaning import TOOL_INDICATORS


def format_for_telegram(
    lines: list[str],
    max_chars: int = 4000,
) -> str:
    """Format agent output for Telegram.

    Filters out tool call indicators and joins with newlines.

    Args:
        lines: List of text lines
        max_chars: Maximum characters (Telegram limit is 4096)

    Returns:
        Formatted text string
    """
    if not lines:
        return ""

    filtered = [
        line.strip()
        for line in lines
        if line.strip() and not any(ind in line for ind in TOOL_INDICATORS)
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

    Filters out tool calls (TTS shouldn't read "Used Shell" etc.).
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
        line.strip()
        for line in lines
        if line.strip() and not any(ind in line for ind in TOOL_INDICATORS)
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
