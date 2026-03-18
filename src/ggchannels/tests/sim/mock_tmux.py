"""Mock framework for testing ggchannels without real tmux.

Provides mock implementations of libtmux classes that return
predefined output from fixtures.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

# Default fixture directory
FIXTURE_DIR = Path(__file__).parent.parent / "tests" / "fixtures"


@dataclass
class MockPane:
    """Mock tmux pane that returns fixture content."""

    lines: list[str] = field(default_factory=list)
    session_name: str = ""
    window_index: int = 0
    pane_index: int = 0

    def capture_pane(self, start: int = -50, end: int = -1) -> list[str]:
        """Capture pane content.

        Args:
            start: Start line (negative = from end)
            end: End line (negative = from end)

        Returns:
            List of lines
        """
        if not self.lines:
            return []

        # Handle negative indices
        start_idx = len(self.lines) + start if start < 0 else start
        end_idx = len(self.lines) + end if end < 0 else end

        # Clamp to valid range
        start_idx = max(0, start_idx)
        end_idx = min(len(self.lines), end_idx)

        if start_idx >= end_idx:
            return []

        return self.lines[start_idx:end_idx]

    def send_keys(self, keys: str) -> None:
        """Mock send keys - does nothing in fixture mode."""
        pass


@dataclass
class MockWindow:
    """Mock tmux window."""

    name: str = ""
    index: str = "0"
    panes: list[MockPane] = field(default_factory=list)
    active_pane: MockPane | None = None

    def __post_init__(self) -> None:
        if self.active_pane is None and self.panes:
            self.active_pane = self.panes[0]


@dataclass
class MockSession:
    """Mock tmux session."""

    session_name: str = ""
    windows: list[MockWindow] = field(default_factory=list)
    active_window: MockWindow | None = None

    def __post_init__(self) -> None:
        if self.active_window is None and self.windows:
            self.active_window = self.windows[0]


class MockServer:
    """Mock tmux Server class."""

    def __init__(self) -> None:
        self.sessions: MockSessionLookup = MockSessionLookup()
        self._fixtures_loaded: bool = False

    def new_session(
        self,
        session_name: str,
        **kwargs: object,
    ) -> MockSession:
        """Create a new mock session."""
        window = MockWindow(name=session_name)
        pane = MockPane(session_name=session_name)
        window.panes.append(pane)

        session = MockSession(session_name=session_name)
        session.windows.append(window)

        self.sessions.add(session)
        return session

    def has_session(self, name: str) -> bool:
        """Check if session exists."""
        return self.sessions.has(name)

    def list_sessions(self) -> list[str]:
        """List all session names."""
        return self.sessions.list_names()


class MockSessionLookup:
    """In-memory session storage."""

    def __init__(self) -> None:
        self._sessions: dict[str, MockSession] = {}

    def add(self, session: MockSession) -> None:
        self._sessions[session.session_name] = session

    def get(self, name: str) -> MockSession | None:
        return self._sessions.get(name)

    def has(self, name: str) -> bool:
        return name in self._sessions

    def list_names(self) -> list[str]:
        return list(self._sessions.keys())


def load_fixture(name: str) -> list[str]:
    """Load fixture file by name.

    Args:
        name: Fixture name (e.g., "kimi_working")

    Returns:
        List of lines from fixture
    """
    # Try both with and without .json extension
    for filename in [f"{name}.json", name]:
        fixture_path = FIXTURE_DIR / filename
        if fixture_path.exists():
            try:
                data = json.loads(fixture_path.read_text())
                if isinstance(data, list):
                    return data
            except (json.JSONDecodeError, OSError):
                pass

    # Return empty list if not found (for testing)
    return []


def create_mock_pane(fixture_name: str) -> MockPane:
    """Create a mock pane with fixture content.

    Args:
        fixture_name: Name of fixture to load

    Returns:
        MockPane with loaded lines
    """
    lines = load_fixture(fixture_name)
    return MockPane(lines=lines)


def create_mock_server(fixture_name: str) -> MockServer:
    """Create a mock server with a session containing fixture.

    Args:
        fixture_name: Name of fixture to load

    Returns:
        MockServer with session
    """
    server = MockServer()
    pane = create_mock_pane(fixture_name)
    window = MockWindow(panes=[pane], active_pane=pane)
    session = MockSession(session_name="test", windows=[window])
    server.sessions.add(session)
    return server


__all__ = [
    "MockPane",
    "MockWindow",
    "MockSession",
    "MockServer",
    "MockSessionLookup",
    "load_fixture",
    "create_mock_pane",
    "create_mock_server",
]
