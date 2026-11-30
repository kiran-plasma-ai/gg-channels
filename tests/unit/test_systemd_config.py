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


def test_sandbox_template_runs_omp() -> None:
    """The sandbox template must run omp and bind its state directory."""
    repo_root = Path(__file__).parent.parent.parent
    template = (
        repo_root / "systemd" / "user" / "gg@.service.d" / "sandbox.conf.template"
    )
    assert template.exists(), "sandbox template should exist"
    content = template.read_text()
    assert "kimi-cli" not in content, "sandbox template must not use old kimi-cli"
    assert "%h/.local/bin/omp" in content, "sandbox template should run the omp binary"
    assert "%h/.omp" in content, "sandbox template should bind omp's state dir"


def test_docent_sandbox_runs_jcode_with_state_and_cache() -> None:
    """The docent sandbox must bind everything jcode writes."""
    repo_root = Path(__file__).parent.parent.parent
    example = (
        repo_root
        / "systemd"
        / "user"
        / "gg@.service.d"
        / "sandbox-docent.conf.example"
    )
    assert example.exists(), "docent sandbox example should exist"
    content = example.read_text()
    assert "%h/.local/bin/jcode" in content, "docent sandbox should run jcode"
    assert "%h/.jcode" in content, "docent sandbox should bind jcode's state dir"
    assert "%h/.config/jcode" in content, "docent sandbox should bind jcode config"
    assert "%h/.cache/jcode" in content, (
        "docent sandbox should bind jcode's cache (Mermaid renders)"
    )
