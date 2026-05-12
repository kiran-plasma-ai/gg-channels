#!/usr/bin/env python3
"""Debug pipeline for the full gg-channels Telegram pipeline.

Run locally to inspect what the full pipeline does to tmux output:
    capture → clean → extract → dedup → format

Usage:
    uv run python scripts/debug_pipeline.py <project> [lines]

Example:
    uv run python scripts/debug_pipeline.py gg-manager 50
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from gg_core.cleaning import CleanedLine, LineType, TmuxCleaner
from gg_core.core.extraction import extract_agent_output, extract_since_last_input
from gg_core.core.tmux import capture_pane

from ggchannels.core import format_for_telegram, get_dedup


def _line_type_emoji(line_type: LineType) -> str:
    return {
        LineType.EMPTY: "⬜",
        LineType.SEPARATOR: "─",
        LineType.PROMPT_MARKER: "💫",
        LineType.INPUT_MARKER: "✨",
        LineType.TOOL_CALL: "🔧",
        LineType.STATUS_BAR: "📊",
        LineType.BULLET: "•",
        LineType.CONTINUATION: "↳",
        LineType.CONTENT: "📝",
    }.get(line_type, "❓")


def _print_section(title: str, lines: list[str], max_lines: int = 100) -> None:
    print(f"\n{'=' * 60}")
    print(f" {title} ({len(lines)} lines)")
    print("=" * 60)
    for i, line in enumerate(lines[:max_lines], 1):
        print(f"  {i:3d}: {line}")
    if len(lines) > max_lines:
        print(f"  ... ({len(lines) - max_lines} more lines)")


def _print_cleaned(cleaned: list[CleanedLine], max_lines: int = 100) -> None:
    print(f"\n{'=' * 60}")
    print(f" Cleaned Output ({len(cleaned)} lines)")
    print("=" * 60)
    print(f"  {'#':>3} {'Vis':>3} {'Type':<18} Cleaned")
    print(f"  {'-' * 50}")
    for i, cl in enumerate(cleaned[:max_lines], 1):
        vis = "✓" if cl.is_visible else "✗"
        emoji = _line_type_emoji(cl.line_type)
        preview = cl.cleaned[:70] if cl.cleaned else "(empty)"
        print(f"  {i:3d} {vis:>3} {emoji} {cl.line_type.name:<14} {preview}")
    if len(cleaned) > max_lines:
        print(f"  ... ({len(cleaned) - max_lines} more lines)")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Debug full gg-channels cleaning pipeline."
    )
    parser.add_argument("project", help="Tmux session/project name")
    parser.add_argument(
        "lines", nargs="?", type=int, default=50, help="Lines to capture (default: 50)"
    )
    parser.add_argument("--agent", default="kimi", help="Agent type (default: kimi)")
    parser.add_argument("--save", metavar="PATH", help="Save output to file")
    parser.add_argument("--all", action="store_true", help="No truncation")
    args = parser.parse_args()

    from gg_core.core.tmux import get_tmux

    tmux = get_tmux()
    if not tmux.has_session(args.project):
        print(f"ERROR: Session '{args.project}' not found.")
        return 1

    raw_lines = capture_pane(args.project, lines=args.lines)
    if not raw_lines:
        print(f"ERROR: No output from '{args.project}'.")
        return 1

    # Pipeline
    cleaner = TmuxCleaner(args.agent)
    cleaned = cleaner.clean_batch(raw_lines)
    extracted = extract_agent_output(raw_lines, agent=args.agent)
    since_last = extract_since_last_input(raw_lines, agent=args.agent)

    # Dedup simulation (fresh dedup for debug)
    dedup = get_dedup()
    new_lines = []
    for line in since_last:
        if dedup.check_and_add(args.project, line):
            new_lines.append(line)

    formatted = format_for_telegram(new_lines)

    max_lines = 999999 if args.all else 100

    _print_section("Raw Tmux Output", raw_lines, max_lines)
    _print_cleaned(cleaned, max_lines)
    _print_section(
        f"Extracted (since last input) — {len(extracted)} lines",
        [cl.cleaned for cl in extracted],
        max_lines,
    )
    _print_section(
        f"After Deduplication — {len(new_lines)} new lines",
        new_lines,
        max_lines,
    )
    _print_section(
        f"Formatted for Telegram — {len(formatted)} chars",
        [formatted] if formatted else ["(empty)"],
        max_lines,
    )

    if args.save:
        path = Path(args.save)
        with open(path, "w") as f:
            f.write("RAW\n" + "=" * 60 + "\n")
            for line in raw_lines:
                f.write(line + "\n")
            f.write("\nCLEANED\n" + "=" * 60 + "\n")
            for cl in cleaned:
                vis = "V" if cl.is_visible else "H"
                f.write(f"[{vis}] [{cl.line_type.name}] {cl.cleaned}\n")
            f.write("\nEXTRACTED\n" + "=" * 60 + "\n")
            for cl in extracted:
                f.write(f"[{cl.line_type.name}] {cl.cleaned}\n")
            f.write("\nDEDUPED\n" + "=" * 60 + "\n")
            for line in new_lines:
                f.write(line + "\n")
            f.write("\nFORMATTED\n" + "=" * 60 + "\n")
            f.write(formatted + "\n")
        print(f"\n💾 Saved to: {path}")

    visible = sum(1 for cl in cleaned if cl.is_visible)
    print(f"\n{'=' * 60}")
    print(" Summary")
    print("=" * 60)
    print(f"  Raw lines:          {len(raw_lines)}")
    print(f"  Visible cleaned:    {visible} / {len(cleaned)}")
    print(f"  Extracted:          {len(extracted)}")
    print(f"  After dedup:        {len(new_lines)}")
    print(f"  Formatted chars:    {len(formatted)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
