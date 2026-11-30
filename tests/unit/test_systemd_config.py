"""Tests for systemd drop-in configuration files."""

from __future__ import annotations

from pathlib import Path


def test_agent_conf_does_not_pin_the_agent() -> None:
    """agent.conf must stay comment-only so the per-session AGENT_CMD wins."""
    repo_root = Path(__file__).parent.parent.parent
    agent_conf = repo_root / "systemd" / "user" / "gg@.service.d" / "agent.conf"
    assert agent_conf.exists(), "agent.conf drop-in should exist"
    content = agent_conf.read_text()
    active = [
        line
        for line in content.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not any(line.lstrip().startswith("Environment=") for line in active), (
        "agent.conf must not pin AGENT_CMD in an active line"
    )
    assert "kimi-cli" not in content, "agent.conf must not use old kimi-cli"


def test_gg_core_owns_the_session_unit() -> None:
    """gg-core owns gg@.service; a stale copy here would clobber it on deploy."""
    repo_root = Path(__file__).parent.parent.parent
    assert not (repo_root / "systemd" / "user" / "gg@.service").exists()


def test_sandbox_template_wraps_instead_of_pinning_the_agent() -> None:
    """The sandbox must wrap agent.conf, not replace it with a pinned agent."""
    repo_root = Path(__file__).parent.parent.parent
    template = (
        repo_root / "systemd" / "user" / "gg@.service.d" / "sandbox.conf.template"
    )
    assert template.exists(), "sandbox template should exist"
    content = template.read_text()
    assert "kimi-cli" not in content, "sandbox template must not use old kimi-cli"
    assert "AGENT_CMD_WRAPPER=" in content, "sandbox must use the wrapper hook"
    assert '\\"$@\\"' in content, "wrapper must pass the agent argv through"
    assert "' --\"" in content, "wrapper must end with -- so argv follows"
    assert "AGENT_CMD=" not in content, "sandbox must not pin AGENT_CMD"
    assert "%h/.jcode" in content, "sandbox template should bind jcode state"
    assert "%h/.omp" in content, "sandbox template should bind omp's state dir"


def test_docent_sandbox_binds_jcode_state_and_cache() -> None:
    """The docent sandbox must bind everything jcode writes."""
    repo_root = Path(__file__).parent.parent.parent
    example = (
        repo_root / "systemd" / "user" / "gg@.service.d" / "sandbox-docent.conf.example"
    )
    assert example.exists(), "docent sandbox example should exist"
    content = example.read_text()
    assert "AGENT_CMD_WRAPPER=" in content, "docent sandbox should wrap agent.conf"
    assert "%h/.jcode" in content, "docent sandbox should bind jcode's state dir"
    assert "%h/.config/jcode" in content, "docent sandbox should bind jcode config"
    assert "%h/.cache/jcode" in content, (
        "docent sandbox should bind jcode's cache (Mermaid renders)"
    )
