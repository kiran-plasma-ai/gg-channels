"""Tests for file upload detection and path traversal protection."""

from __future__ import annotations

from pathlib import Path

from ggchannels.core.file_uploader import detect_created_files, format_file_list


class TestDetectCreatedFiles:
    """File creation detection from agent output."""

    def test_detects_created_file(self, tmp_path: Path) -> None:
        file_path = tmp_path / "test.txt"
        file_path.write_text("hello")
        lines = ["Created test.txt"]
        result = detect_created_files(lines, tmp_path)
        assert result == [file_path]

    def test_detects_multiple_patterns(self, tmp_path: Path) -> None:
        file_path = tmp_path / "output.md"
        file_path.write_text("# Hello")
        lines = ["Wrote output.md"]
        result = detect_created_files(lines, tmp_path)
        assert result == [file_path]

    def test_detects_extensionless_file(self, tmp_path: Path) -> None:
        """Extensionless files like Makefile, Dockerfile should be detected."""
        makefile = tmp_path / "Makefile"
        makefile.write_text("all:")
        lines = ["Created Makefile"]
        result = detect_created_files(lines, tmp_path)
        assert result == [makefile]

    def test_detects_dotfile(self, tmp_path: Path) -> None:
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text("*.pyc")
        lines = ["Created .gitignore"]
        result = detect_created_files(lines, tmp_path)
        assert result == [gitignore]

    def test_skips_nonexistent_files(self, tmp_path: Path) -> None:
        lines = ["Created does_not_exist.txt"]
        result = detect_created_files(lines, tmp_path)
        assert result == []

    def test_deduplicates_same_file(self, tmp_path: Path) -> None:
        file_path = tmp_path / "test.txt"
        file_path.write_text("hello")
        lines = ["Created test.txt", "Wrote test.txt"]
        result = detect_created_files(lines, tmp_path)
        assert result == [file_path]


class TestPathTraversalProtection:
    """Security: path traversal attempts are blocked."""

    def test_blocks_traversal_to_parent(self, tmp_path: Path) -> None:
        lines = ["Created ../secret.txt"]
        result = detect_created_files(lines, tmp_path)
        assert result == []

    def test_blocks_traversal_to_root(self, tmp_path: Path) -> None:
        lines = ["Created /etc/passwd"]
        result = detect_created_files(lines, tmp_path)
        assert result == []

    def test_blocks_nested_traversal(self, tmp_path: Path) -> None:
        lines = ["Created ../../etc/passwd"]
        result = detect_created_files(lines, tmp_path)
        assert result == []

    def test_allows_subdirectory(self, tmp_path: Path) -> None:
        sub = tmp_path / "sub"
        sub.mkdir()
        file_path = sub / "file.txt"
        file_path.write_text("hello")
        lines = ["Created sub/file.txt"]
        result = detect_created_files(lines, tmp_path)
        assert result == [file_path]

    def test_blocks_symlink_escape(self, tmp_path: Path) -> None:
        """Even if a symlink exists outside, resolve() + relative_to() blocks it."""
        # Create a symlink inside tmp_path pointing outside
        outside = tmp_path.parent / "outside.txt"
        outside.write_text("secret")
        link = tmp_path / "link.txt"
        link.symlink_to(outside)
        lines = ["Created link.txt"]
        result = detect_created_files(lines, tmp_path)
        assert result == []


class TestFormatFileList:
    """File list formatting."""

    def test_empty_list(self) -> None:
        assert format_file_list([]) == ""

    def test_single_file(self, tmp_path: Path) -> None:
        file_path = tmp_path / "test.txt"
        file_path.write_text("hello")
        result = format_file_list([file_path])
        assert "test.txt" in result
        assert "B" in result

    def test_file_size_mb(self, tmp_path: Path) -> None:
        file_path = tmp_path / "big.bin"
        file_path.write_bytes(b"x" * (3 * 1024 * 1024))
        result = format_file_list([file_path])
        assert "3.0 MB" in result

    def test_file_size_kb(self, tmp_path: Path) -> None:
        file_path = tmp_path / "medium.bin"
        file_path.write_bytes(b"x" * (150 * 1024))
        result = format_file_list([file_path])
        assert "150.0 KB" in result
