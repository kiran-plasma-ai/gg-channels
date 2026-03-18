"""Conversation simulation for testing adapters.

Simulates the full conversation flow:
1. User message (simulating Telegram/Voice input)
2. Send to tmux
3. Capture output
4. Extract agent response
5. Format for channel
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from libtmux import Server

from ggchannels.core import (
    AgentState,
    detect_state_from_lines,
    extract_since_last_input,
)
from ggchannels.core.formatters import format_for_telegram, format_for_voice


@dataclass
class ConversationResult:
    """Result of a simulated conversation."""

    user_message: str
    agent_output: list[str]
    formatted_output: str
    final_state: AgentState
    channel: str


class TmuxInterface:
    """Interface to tmux for capture and send.

    Uses real libtmux - this is what we're testing.
    """

    def __init__(self) -> None:
        self.server = Server()

    def get_pane(self, session_name: str) -> Any:
        """Get active pane for session."""
        session = self.server.sessions.get(session_name)  # type: ignore[arg-type]
        if not session:
            return None
        window = getattr(session, "active_window", None)
        if not window:
            return None
        return getattr(window, "active_pane", None)

    def send_keys(self, session_name: str, keys: str) -> bool:
        """Send keys to session."""
        try:
            pane = self.get_pane(session_name)
            if not pane:
                return False
            pane.send_keys(keys)
            return True
        except Exception:
            return False

    def capture(self, session_name: str, lines: int = 100) -> list[str]:
        """Capture pane output."""
        pane = self.get_pane(session_name)
        if not pane:
            return []
        return pane.capture_pane(start=-lines)  # type: ignore[no-any-return]


class SimulatedConversation:
    """Simulates a conversation flow for testing."""

    def __init__(
        self,
        tmux: TmuxInterface | None = None,
    ) -> None:
        self.tmux = tmux or TmuxInterface()

    async def send_and_wait(
        self,
        session: str,
        user_message: str,
        channel: str = "telegram",
        timeout: float = 90.0,
        poll_interval: float = 1.0,
    ) -> ConversationResult:
        """Send user message and wait for agent response."""
        source_prefix = f"[{channel.capitalize()}]"
        full_message = f"{source_prefix} {user_message}"
        self.tmux.send_keys(session, full_message)

        agent_output = await self._wait_for_idle(session, timeout, poll_interval)

        if channel == "telegram":
            formatted = format_for_telegram(agent_output)
        else:
            formatted = format_for_voice(agent_output)

        lines = self.tmux.capture(session)
        final_state = detect_state_from_lines(lines)

        return ConversationResult(
            user_message=user_message,
            agent_output=agent_output,
            formatted_output=formatted,
            final_state=final_state,
            channel=channel,
        )

    async def _wait_for_idle(
        self,
        session: str,
        timeout: float,
        poll_interval: float,
    ) -> list[str]:
        """Wait for agent to reach idle state."""
        start_time = time.time()

        while time.time() - start_time < timeout:
            await asyncio.sleep(poll_interval)

            lines = self.tmux.capture(session, lines=50)
            state = detect_state_from_lines(lines)

            if state == AgentState.IDLE:
                return extract_since_last_input(lines)  # type: ignore[no-any-return]

        lines = self.tmux.capture(session)
        return extract_since_last_input(lines)  # type: ignore[no-any-return]


async def simulate(
    session: str,
    user_message: str,
    channel: str = "telegram",
) -> ConversationResult:
    """Simple one-shot simulation."""
    sim = SimulatedConversation()
    return await sim.send_and_wait(session, user_message, channel)


__all__ = [
    "TmuxInterface",
    "SimulatedConversation",
    "ConversationResult",
    "simulate",
]
