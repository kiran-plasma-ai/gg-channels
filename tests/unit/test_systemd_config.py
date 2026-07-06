"""Tests for systemd drop-in configuration files."""

from __future__ import annotations

from pathlib import Path


def test_agent_conf_uses_new_kimi() -> None:
    """The default agent.conf drop-in must use the new kimi-code CLI."""
    repo_root = Path(__file__).parent.parent.parent
    agent_conf = repo_root / "systemd" / "user" / "gg@.service.d" / "agent.conf"
    assert agent_conf.exists(), "agent.conf drop-in should exist"
    content = agent_conf.read_text()
    assert "kimi-cli" not in content, "agent.conf must not use old kimi-cli"
    assert ".kimi-code/bin/kimi" in content, "agent.conf should use new kimi-code"


def test_sandbox_template_uses_new_kimi() -> None:
    """The sandbox template must use the new kimi-code CLI."""
    repo_root = Path(__file__).parent.parent.parent
    template = (
        repo_root / "systemd" / "user" / "gg@.service.d" / "sandbox.conf.template"
    )
    assert template.exists(), "sandbox template should exist"
    content = template.read_text()
    assert "kimi-cli" not in content, "sandbox template must not use old kimi-cli"
    assert ".kimi-code/bin/kimi" in content, "sandbox template should use new kimi-code"
