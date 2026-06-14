#!/usr/bin/env python3
"""Monitor and compare wire output with what the Telegram bot would send.

Run on the gateway to see what the bot sees from the wire file in real time:
    uv run python scripts/monitor_wire.py websites

This script uses the same wire extraction logic as the Telegram adapter
(_extract_kimi_wire_text) but with a fresh WireTailReader, so it shows
the current latest assistant response. It does NOT interfere with the
running bot (it creates its own reader instance).

For the actual Telegram stream, check the Telegram chat manually or use
/diagnose in the bot.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from ggchannels.telegram.adapter import (
    WireTailReader,
    _detect_wire_state,
    _find_kimi_wire_path,
)


def _format_lines(lines: list[str], max_chars: int = 800) -> str:
    """Format a list of lines for display, truncating if necessary."""
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... ({len(text) - max_chars} more chars)"
    return text or "(empty)"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Monitor wire output for a GitGantt project."
    )
    parser.add_argument("project", help="Project/session name (e.g. websites)")
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Continuously watch for new wire output",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=3.0,
        help="Polling interval in seconds (default: 3.0)",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=800,
        help="Max characters to display per response (default: 800)",
    )
    args = parser.parse_args()

    wire_path = _find_kimi_wire_path(args.project)
    if wire_path is None:
        print(f"ERROR: No wire file found for project '{args.project}'")
        return 1

    print(f"Monitoring wire: {wire_path}")
    print(f"Initial size: {wire_path.stat().st_size:,} bytes")
    print("-" * 60)

    reader = WireTailReader(wire_path)

    if args.watch:
        print("Watching for new output (Ctrl+C to stop)...\n")
        last_state: str | None = None
        try:
            while True:
                state = _detect_wire_state(args.project)
                state_name = "WORKING" if state.name == "WORKING" else "IDLE"
                if state_name != last_state:
                    print(f"[{time.strftime('%H:%M:%S')}] State: {state_name}")
                    last_state = state_name

                content = reader.read()
                if content:
                    print(f"[{time.strftime('%H:%M:%S')}] NEW OUTPUT:")
                    print(_format_lines(content, args.max_chars))
                    print("-" * 60)

                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nStopped.")
    else:
        # One-shot snapshot
        state = _detect_wire_state(args.project)
        print(f"State: {state.name}")
        print(f"Wire size: {wire_path.stat().st_size:,} bytes")
        print()
        print("CURRENT WIRE OUTPUT:")
        content = reader.read()
        print(_format_lines(content, args.max_chars))
        print("-" * 60)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
