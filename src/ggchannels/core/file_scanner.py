"""File upload scanner for Telegram bot uploads.

Multi-layer scanning inspired by deploy_service.py:
1. Forbidden file extensions
2. Sensitive filenames
3. Symlink check
4. ClamAV scan
5. Linux Malware Detect (maldet)
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

# File extensions that are forbidden in uploads
FORBIDDEN_EXTS = {
    ".php",
    ".sh",
    ".py",
    ".pyc",
    ".pyo",
    ".pyw",
    ".pyz",
    ".pl",
    ".rb",
    ".exe",
    ".dll",
    ".bat",
    ".cmd",
    ".ps1",
    ".vbs",
    ".js",
    ".jar",
    ".com",
    ".scr",
    ".wsf",
    ".hta",
    ".egg",
    ".whl",
    ".so",
    ".dylib",
}
SENSITIVE_NAMES = {".env", ".env.local", ".env.production", ".htpasswd"}
SENSITIVE_SUFFIXES = (".key", ".pem", "id_rsa", "id_ed25519", ".p12", ".pfx")


class ScanError(Exception):
    """Raised when a file fails any security scan."""

    pass


def scan_file(file_path: Path) -> None:
    """Scan a single uploaded file for security issues.

    Args:
        file_path: Path to the file to scan

    Raises:
        ScanError: If the file fails any security check
    """
    if not file_path.exists():
        raise ScanError("File not found")

    if not file_path.is_file():
        raise ScanError("Not a regular file")

    # Layer 1: Symlink check (defense in depth — do this first)
    if file_path.is_symlink():
        raise ScanError("Symlinks are not allowed")

    # Layer 2a: Forbidden extensions
    if file_path.suffix.lower() in FORBIDDEN_EXTS:
        raise ScanError(f"Forbidden file type: {file_path.suffix}")

    # Layer 2b: Sensitive filenames
    if file_path.name in SENSITIVE_NAMES:
        raise ScanError(f"Sensitive filename: {file_path.name}")

    # Also block files ending with sensitive names (e.g., config.env)
    if any(file_path.name.endswith(name) for name in SENSITIVE_NAMES):
        raise ScanError(f"Sensitive filename: {file_path.name}")

    if any(file_path.name.endswith(s) for s in SENSITIVE_SUFFIXES):
        raise ScanError(f"Sensitive filename: {file_path.name}")

    # Layer 3: ClamAV scan
    try:
        result = subprocess.run(
            ["clamscan", "--infected", str(file_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        logger.warning(f"ClamAV unavailable or timed out for {file_path}: {e}")
        result = None

    if result is not None:
        if result.returncode == 1:
            logger.warning(f"ClamAV detected infection in {file_path}: {result.stdout}")
            raise ScanError("Virus/malware detected by ClamAV")
        elif result.returncode == 2:
            logger.error(
                f"ClamAV scan error for {file_path}: {result.stderr or result.stdout}"
            )
            # Don't block on scanner errors, but log them prominently

    # Layer 4: optional maldet scan (disabled by default — requires env var)
    if os.environ.get("GG_MALDET_ENABLED", "").lower() == "true":
        try:
            result = subprocess.run(
                ["maldet", "-a", str(file_path)],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            logger.warning(f"maldet unavailable or timed out for {file_path}: {e}")
            result = None

        if result is not None and result.returncode != 0:
            output = result.stdout.lower()
            if "malware hit" in output or "scan report" in output:
                logger.warning(
                    f"maldet detected malware in {file_path}: {result.stdout}"
                )
                raise ScanError("Malware detected by maldet")
            logger.debug(
                f"maldet scan note for {file_path}: {result.stderr or result.stdout}"
            )

    logger.info(f"File scan passed: {file_path.name}")


def scan_directory(dir_path: Path) -> list[tuple[Path, str]]:
    """Scan all files in a directory recursively.

    Returns:
        List of (file_path, error_message) tuples for any failed scans
    """
    errors: list[tuple[Path, str]] = []
    for file_path in dir_path.rglob("*"):
        # Skip symlinks to prevent directory traversal
        if file_path.is_symlink():
            continue
        if not file_path.is_file():
            continue
        try:
            scan_file(file_path)
        except ScanError as e:
            errors.append((file_path, str(e)))
    return errors
