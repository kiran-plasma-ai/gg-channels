#!/usr/bin/env python3
"""Compare wire output stream with messages the bot actually sent.

Run on the gateway to see side-by-side what the wire contained and what
was sent to Telegram:
    uv run python scripts/compare_wire_telegram.py websites

The script reads:
1. The active wire.jsonl for the project (same path the bot uses)
2. The bot's sent-messages log (~/.cache/gg-channels/sent-messages.jsonl)

It prints the most recent wire output and the most recent Telegram messages
sent by the bot for that project, so you can compare them.

Note: This script does NOT read incoming Telegram messages (that would
conflict with the running bot). Check the Telegram chat directly for
incoming user messages.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from ggchannels.telegram.adapter import (
    WireTailReader,
    _detect_wire_state,
    _find_kimi_wire_path,
)


def _find_sent_log_files() -> list[Path]:
    """Find all token-scoped sent-message logs."""
    log_dir = Path.home() / ".cache" / "gg-channels"
    if not log_dir.exists():
        return []
    return sorted(
        log_dir.glob("sent-messages-*.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _load_sent_messages(
    project: str, log_files: list[Path], limit: int = 10
) -> list[dict]:
    """Load recent sent messages for a project from all token-scoped logs."""
    messages: list[dict] = []
    for log_file in log_files:
        try:
            with open(log_file, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                        if record.get("project") == project:
                            messages.append(record)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            continue

    # Return most recent first
    messages.sort(key=lambda r: r.get("ts", 0), reverse=True)
    return messages[:limit]


def _format_timestamp(ts: float | None) -> str:
    """Format timestamp for display."""
    if ts is None:
        return "unknown"
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _format_lines(lines: list[str], max_chars: int = 800) -> str:
    """Format lines for display, truncating if necessary."""
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... ({len(text) - max_chars} more chars)"
    return text or "(empty)"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compare wire output with bot-sent Telegram messages."
    )
    parser.add_argument("project", help="Project/session name (e.g. websites)")
    parser.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Number of recent sent messages to show (default: 5)",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=800,
        help="Max characters per message to display (default: 800)",
    )
    args = parser.parse_args()

    wire_path = _find_kimi_wire_path(args.project)
    if wire_path is None:
        print(f"ERROR: No wire file found for project '{args.project}'")
        return 1

    state = _detect_wire_state(args.project)

    print("=" * 70)
    print(f" Stream comparison for project: {args.project}")
    print("=" * 70)
    print(f"Wire path: {wire_path}")
    print(f"Wire size: {wire_path.stat().st_size:,} bytes")
    print(f"Wire state: {state.name}")
    print()

    # Read current wire output (fresh reader = latest response regardless of turn)
    reader = WireTailReader(wire_path)
    wire_content = reader.read_latest()

    print("-" * 70)
    print(" WIRE OUTPUT (what the bot detects)")
    print("-" * 70)
    print(_format_lines(wire_content, args.max_chars))
    print()

    # Read sent messages logs (token-scoped)
    log_files = _find_sent_log_files()
    sent = _load_sent_messages(args.project, log_files, args.limit)

    print("-" * 70)
    print(f" TELEGRAM MESSAGES SENT BY BOT ({len(sent)} recent)")
    print("-" * 70)
    if not sent:
        print("No messages sent yet (or log file does not exist).")
    else:
        for i, record in enumerate(sent, 1):
            ts = _format_timestamp(record.get("ts"))
            chat_id = record.get("chat_id", "unknown")
            text = record.get("text", "")
            print(f"  #{i} [{ts}] chat={chat_id}")
            print(_format_lines(text.splitlines(), args.max_chars))
            print()

    print("=" * 70)
    if wire_content and not sent:
        print("RESULT: Wire has content, but bot has not sent anything yet.")
        print("Possible causes:")
        print("  - No Telegram chat is registered for this project")
        print("  - Dedup filtered the content as already-seen")
        print("  - Bot send failed (check journalctl --user -u gg-telegram)")
    elif wire_content and sent:
        print("RESULT: Wire has content and bot has sent messages.")
        print("Compare the two blocks above to see if they match.")
    else:
        print("RESULT: No new wire output detected.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
