"""Tests for file scanner security checks."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ggchannels.core.file_scanner import ScanError, scan_directory, scan_file


class TestScanFileBasics:
    """Basic file existence and type checks."""

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        missing = tmp_path / "not_here.txt"
        with pytest.raises(ScanError, match="File not found"):
            scan_file(missing)

    def test_directory_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ScanError, match="Not a regular file"):
            scan_file(tmp_path)


class TestForbiddenExtensions:
    """Forbidden extension blocking."""

    @pytest.mark.parametrize(
        "ext",
        [
            ".php",
            ".sh",
            ".py",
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
        ],
    )
    def test_forbidden_extension_blocked(self, tmp_path: Path, ext: str) -> None:
        file_path = tmp_path / f"test{ext}"
        file_path.write_text("evil")
        with pytest.raises(ScanError, match="Forbidden file type"):
            scan_file(file_path)

    def test_allowed_extension_passes(self, tmp_path: Path) -> None:
        file_path = tmp_path / "test.txt"
        file_path.write_text("hello")
        # Should not raise (ClamAV/maldet may be unavailable)
        scan_file(file_path)


class TestSensitiveNames:
    """Sensitive filename blocking."""

    @pytest.mark.parametrize(
        "name",
        [
            ".env",
            ".env.local",
            ".env.production",
            ".htpasswd",
            "config.env",
            "server.key",
            "cert.pem",
            "id_rsa",
            "id_ed25519",
            "wallet.p12",
            "bundle.pfx",
        ],
    )
    def test_sensitive_name_blocked(self, tmp_path: Path, name: str) -> None:
        file_path = tmp_path / name
        file_path.write_text("secret")
        with pytest.raises(ScanError, match="Sensitive filename"):
            scan_file(file_path)


class TestSymlinkBlocking:
    """Symlink blocking."""

    def test_symlink_blocked(self, tmp_path: Path) -> None:
        real_file = tmp_path / "real.txt"
        real_file.write_text("hello")
        link = tmp_path / "link.txt"
        link.symlink_to(real_file)
        with pytest.raises(ScanError, match="Symlinks are not allowed"):
            scan_file(link)


class TestClamAV:
    """ClamAV scan behavior."""

    def test_clamav_infected_blocks(self, tmp_path: Path) -> None:
        file_path = tmp_path / "virus.txt"
        file_path.write_text("infected")

        mock_result = MagicMock()
        mock_result.returncode = 1
        mock_result.stdout = "Virus found"

        with (
            patch("subprocess.run", return_value=mock_result),
            pytest.raises(ScanError, match="Virus/malware detected by ClamAV"),
        ):
            scan_file(file_path)

    def test_clamav_unavailable_passes(self, tmp_path: Path) -> None:
        file_path = tmp_path / "safe.txt"
        file_path.write_text("hello")

        with patch("subprocess.run", side_effect=FileNotFoundError("clamscan")):
            scan_file(file_path)  # Should not raise

    def test_clamav_error_logs_but_allows(self, tmp_path: Path) -> None:
        file_path = tmp_path / "safe.txt"
        file_path.write_text("hello")

        mock_result = MagicMock()
        mock_result.returncode = 2
        mock_result.stdout = ""
        mock_result.stderr = "LibClamAV Error"

        with patch("subprocess.run", return_value=mock_result):
            scan_file(file_path)  # Should not raise


class TestMaldet:
    """maldet scan behavior (now opt-in via env var)."""

    def test_maldet_malware_hit_blocks(self, tmp_path: Path) -> None:
        file_path = tmp_path / "suspicious.txt"
        file_path.write_text("evil")

        # First subprocess.run = ClamAV (clean)
        clamav_result = MagicMock()
        clamav_result.returncode = 0
        # Second subprocess.run = maldet (hit)
        maldet_result = MagicMock()
        maldet_result.returncode = 1
        maldet_result.stdout = "Malware hit found"

        with (
            patch.dict(os.environ, {"GG_MALDET_ENABLED": "true"}),
            patch("subprocess.run", side_effect=[clamav_result, maldet_result]),
            pytest.raises(ScanError, match="Malware detected by maldet"),
        ):
            scan_file(file_path)

    def test_maldet_unavailable_passes(self, tmp_path: Path) -> None:
        file_path = tmp_path / "safe.txt"
        file_path.write_text("hello")

        clamav_result = MagicMock()
        clamav_result.returncode = 0

        with (
            patch.dict(os.environ, {"GG_MALDET_ENABLED": "true"}),
            patch(
                "subprocess.run",
                side_effect=[clamav_result, FileNotFoundError("maldet")],
            ),
        ):
            scan_file(file_path)  # Should not raise


class TestScanDirectory:
    """Directory recursive scanning."""

    def test_scan_directory_finds_issues(self, tmp_path: Path) -> None:
        safe = tmp_path / "safe.txt"
        safe.write_text("hello")
        bad = tmp_path / "bad.php"
        bad.write_text("evil")
        link = tmp_path / "link.txt"
        link.symlink_to(safe)

        errors = scan_directory(tmp_path)
        bad_paths = [str(e[0]) for e in errors]
        assert str(bad) in bad_paths
        # Symlinks should be skipped, not error
        assert str(link) not in bad_paths
