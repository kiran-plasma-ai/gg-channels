"""File upload detector and sender for agent-generated files.

Detects when the agent creates files and sends them to Telegram chats.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

# Extensions we never auto-send (images clutter chats and are usually side effects)
SKIP_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg"})

# Patterns that indicate file creation in agent output
FILE_CREATION_PATTERNS = [
    # Note: extension is optional to catch files like Makefile, Dockerfile, .gitignore
    re.compile(r"[Cc]reated\s+([\w/\-\.]+(?:\.[\w]+)?)"),
    re.compile(r"[Gg]enerated\s+([\w/\-\.]+(?:\.[\w]+)?)"),
    re.compile(r"[Ww]rote\s+([\w/\-\.]+(?:\.[\w]+)?)"),
    re.compile(r"[Ss]aved\s+([\w/\-\.]+(?:\.[\w]+)?)"),
    re.compile(r"[Uu]pload\s+([\w/\-\.]+(?:\.[\w]+)?)"),
    re.compile(r"📎\s*([\w/\-\.]+(?:\.[\w]+)?)"),
    re.compile(r"`([\w/\-\.]+\.(?:txt|md|json|csv|mp3|mp4|pdf|png|jpg|jpeg|gif|zip))`"),
]


def detect_created_files(lines: list[str], project_path: Path) -> list[Path]:
    """Detect file paths mentioned in agent output.

    Args:
        lines: Lines from tmux output
        project_path: Base path for the project

    Returns:
        List of resolved file paths that exist
    """
    files = []
    seen: set[Path] = set()
    for line in lines:
        for pattern in FILE_CREATION_PATTERNS:
            for match in pattern.finditer(line):
                path_str = match.group(1).strip()
                # Clean up the path
                path_str = path_str.strip("`'\"\n")
                if not path_str:
                    continue
                # Resolve relative to project path
                file_path = (project_path / path_str).resolve()
                # Security: ensure resolved path is still within project_path
                try:
                    file_path.relative_to(project_path.resolve())
                except ValueError:
                    continue  # Path traversal attempt, skip
                if file_path.exists() and file_path.is_file() and file_path not in seen:
                    if file_path.suffix.lower() in SKIP_EXTENSIONS:
                        continue
                    seen.add(file_path)
                    files.append(file_path)
    return files


def format_file_list(files: list[Path]) -> str:
    """Format a list of files for display."""
    if not files:
        return ""
    parts = ["📎 Generated files:"]
    for f in files:
        try:
            size = f.stat().st_size
        except OSError:
            size = 0
        if size > 1024 * 1024:
            size_str = f"{size / 1024 / 1024:.1f} MB"
        elif size > 1024:
            size_str = f"{size / 1024:.1f} KB"
        else:
            size_str = f"{size} B"
        parts.append(f"  • {f.name} ({size_str})")
    return "\n".join(parts)
