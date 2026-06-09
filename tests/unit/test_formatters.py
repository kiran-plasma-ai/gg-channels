"""Tests for output formatters and credential redaction."""

from __future__ import annotations

from ggchannels.core.formatters import (
    _redact_credentials,
    _redact_pem_blocks,
    format_for_telegram,
    format_for_voice,
)


class TestRedactCredentials:
    """Credential redaction patterns."""

    def test_api_key_redacted(self) -> None:
        line = "api_key=sk-abc123def456ghi789"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result
        assert "sk-abc" not in result

    def test_password_redacted(self) -> None:
        line = "password=SuperSecret123!"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result
        assert "SuperSecret" not in result

    def test_aws_key_redacted(self) -> None:
        line = "AWS Access Key: AKIAIOSFODNN7EXAMPLE"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result
        assert "AKIA" not in result

    def test_google_api_key_redacted(self) -> None:
        line = "key = AIzaSyDdI0hCZtE6vySjMm-WEfRq3CPzqKqqsHI"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result

    def test_stripe_key_redacted(self) -> None:
        line = "stripe_key = sk_live_" "1234567890abcdef12345678"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result

    def test_github_token_redacted(self) -> None:
        line = "token = ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result

    def test_github_fine_grained_token_redacted(self) -> None:
        line = "token = github_pat_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result

    def test_slack_token_redacted(self) -> None:
        line = "slack = xoxb-" "1234567890123-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result

    def test_jwt_redacted(self) -> None:
        line = "jwt = eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dummy"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result

    def test_bearer_token_redacted(self) -> None:
        line = "Authorization: Bearer abcdef1234567890"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result

    def test_database_url_redacted(self) -> None:
        line = "DATABASE_URL=postgresql://user:pass@localhost/db"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result

    def test_placeholder_preserved(self) -> None:
        """Placeholder values should NOT be redacted."""
        line = "api_key=none"
        result = _redact_credentials(line)
        assert result == "api_key=none"

    def test_placeholder_null_preserved(self) -> None:
        line = "password=null"
        result = _redact_credentials(line)
        assert result == "password=null"

    def test_placeholder_changeme_preserved(self) -> None:
        line = "token=changeme"
        result = _redact_credentials(line)
        assert result == "token=changeme"

    def test_pem_header_redacted(self) -> None:
        line = "-----BEGIN RSA PRIVATE KEY-----"
        result = _redact_credentials(line)
        assert "***REDACTED***" in result


class TestRedactPemBlocks:
    """Multi-line PEM block redaction."""

    def test_pem_private_key_block_redacted(self) -> None:
        lines = [
            "Here is your key:",
            "-----BEGIN RSA PRIVATE KEY-----",
            "MIIEpAIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHB7MqK8k7f5l2Ewk2Xe",
            "lxQ7j4sH5L2W2vU3yF1xS2j3k4l5m6n7o8p9q0r1s2t3u4v5w6x7y8z9",
            "-----END RSA PRIVATE KEY-----",
            "Done.",
        ]
        result = _redact_pem_blocks(lines)
        assert result == [
            "Here is your key:",
            "***REDACTED***",
            "***REDACTED***",
            "Done.",
        ]
        # Key material must not leak
        assert "MIIEpAIBAAKCAQEA" not in result

    def test_certificate_block_redacted(self) -> None:
        lines = [
            "-----BEGIN CERTIFICATE-----",
            "MIIDXTCCAkWgAwIBAgIJAJC1HiIAZAiUMA0GCSqGSIb3",
            "-----END CERTIFICATE-----",
        ]
        result = _redact_pem_blocks(lines)
        # BEGIN and END are replaced; middle line is dropped entirely
        assert result == ["***REDACTED***", "***REDACTED***"]

    def test_no_pem_unchanged(self) -> None:
        lines = ["Hello world", "No keys here"]
        result = _redact_pem_blocks(lines)
        assert result == lines


class TestFormatForTelegram:
    """Telegram formatter."""

    def test_basic_formatting(self) -> None:
        lines = ["Hello", "World"]
        result = format_for_telegram(lines)
        assert result == "Hello\nWorld"

    def test_empty_lines_filtered(self) -> None:
        lines = ["Hello", "", "  ", "World"]
        result = format_for_telegram(lines)
        assert result == "Hello\nWorld"

    def test_truncation(self) -> None:
        lines = ["x" * 5000]
        result = format_for_telegram(lines, max_chars=100)
        assert len(result) == 100
        assert result.endswith("...")

    def test_credentials_redacted(self) -> None:
        lines = ["api_key=sk-secret12345678901234567890"]
        result = format_for_telegram(lines)
        assert "***REDACTED***" in result

    def test_pem_block_redacted(self) -> None:
        lines = [
            "Here is the key:",
            "-----BEGIN RSA PRIVATE KEY-----",
            "MIIEpAIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHB7MqK8k7f5l2Ewk2Xe",
            "-----END RSA PRIVATE KEY-----",
        ]
        result = format_for_telegram(lines)
        assert "MIIEpAIBAAKCAQEA" not in result
        assert result.count("***REDACTED***") >= 2

    def test_empty_input(self) -> None:
        assert format_for_telegram([]) == ""


class TestFormatForVoice:
    """Voice formatter."""

    def test_basic_formatting(self) -> None:
        lines = ["Hello", "World"]
        result = format_for_voice(lines)
        assert result == "Hello. World"

    def test_truncation(self) -> None:
        lines = ["x" * 500]
        result = format_for_voice(lines, max_chars=100)
        assert len(result) == 100
        assert result.endswith("...")

    def test_credentials_redacted(self) -> None:
        lines = ["password=supersecret"]
        result = format_for_voice(lines)
        assert "***REDACTED***" in result

    def test_pem_block_redacted(self) -> None:
        lines = [
            "Key:",
            "-----BEGIN RSA PRIVATE KEY-----",
            "MIIEpAIBAAKCAQEAsecret",
            "-----END RSA PRIVATE KEY-----",
        ]
        result = format_for_voice(lines)
        assert "MIIEpAIBAAKCAQEAsecret" not in result

    def test_empty_input(self) -> None:
        assert format_for_voice([]) == ""
