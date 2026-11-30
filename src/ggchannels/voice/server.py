"""Voice WebSocket server adapter.

Provides WebSocket interface to GitGantt sessions.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

# list_sessions and validate_project now re-exported from ggchannels.core
from starlette.datastructures import URL

from ggchannels import __version__
from ggchannels.core import (
    DEFAULT_AGENT,
    AgentState,
    capture_tmux,
    detect_state_from_lines,
    extract_since_last_input,
    format_for_voice,
    get_dedup,
    get_latest_response,
    list_sessions,
    resolve_agent,
    send_to_tmux,
    validate_project,
)

logger = logging.getLogger(__name__)


def _agent_for(project: str) -> str:
    """Agent for a project: recorded marker, then tmux window, then default."""
    try:
        return str(resolve_agent(project))
    except Exception:
        # gg_core is imported untyped, so DEFAULT_AGENT is Any at type-check time.
        return str(DEFAULT_AGENT)


def _latest_output(session: VoiceSession, full_lines: list[str]) -> list[str]:
    """Latest agent output for a session.

    omp and jcode have no ``✨`` pane marker, so their tmux fallback would speak
    the user's own echo and TUI chrome; read the structured transcript instead
    (gg-core dispatches to the right reader). Other agents keep the existing
    pane-based extraction.
    """
    if session.agent in ("omp", "jcode"):
        structured = get_latest_response(session.project, session.agent)
        if structured:
            return list(structured)
    return list(extract_since_last_input(full_lines, agent=session.agent))

# Configuration
DEFAULT_PROJECT = os.environ.get("GG_VOICE_PROJECT", "gg-manager")
VOICE_PORT: int
try:
    VOICE_PORT = int(os.environ.get("GG_VOICE_PORT", "3456"))
except ValueError:
    VOICE_PORT = 3456
INCLUDE_PREFIX = os.environ.get("GG_VOICE_PREFIX", "false").lower() == "true"
DATA_DIR = Path.home() / ".local" / "share" / "gg-channels"
HISTORY_FILE = DATA_DIR / "voice_history.json"
PREFS_FILE = DATA_DIR / "voice_prefs.json"

# Timing
MAX_RESPONSE_WAIT = 90.0
POLL_INTERVAL = 1.0
SESSION_TIMEOUT_SECONDS = 1800  # 30 minutes
CLEANUP_INTERVAL_SECONDS = 300  # 5 minutes

app = FastAPI(title="GitGantt Voice Interface")


@dataclass
class VoiceSession:
    """WebSocket voice session."""

    session_id: str
    websocket: WebSocket
    project: str = DEFAULT_PROJECT
    agent: str = DEFAULT_AGENT  # Agent type
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_activity: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    waiting_for_response: bool = False
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_json(self, data: dict) -> bool:
        """Send JSON to websocket."""
        async with self._lock:
            try:
                await self.websocket.send_json(data)
                return True
            except Exception as e:
                logger.error(f"Send error: {e}")
                return False


# Session management
sessions: dict[str, VoiceSession] = {}
sessions_lock = asyncio.Lock()


def load_prefs() -> dict:
    """Load voice preferences."""
    if PREFS_FILE.exists():
        try:
            return cast(dict, json.loads(PREFS_FILE.read_text()))
        except Exception:
            pass
    return {}


def save_prefs(prefs: dict) -> None:
    """Save voice preferences."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        PREFS_FILE.write_text(json.dumps(prefs, indent=2))
    except Exception as e:
        logger.error(f"Save prefs error: {e}")


def load_history(project: str, limit: int = 10) -> list[dict]:
    """Load conversation history."""
    if HISTORY_FILE.exists():
        try:
            data: dict[str, list] = json.loads(HISTORY_FILE.read_text())
            return cast(list[dict], data.get(project, [])[-limit:])
        except Exception:
            pass
    return []


def save_history(project: str, entry: dict) -> None:
    """Save conversation history entry."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        data = json.loads(HISTORY_FILE.read_text()) if HISTORY_FILE.exists() else {}
        if project not in data:
            data[project] = []
        data[project].append(entry)
        data[project] = data[project][-50:]
        HISTORY_FILE.write_text(json.dumps(data, indent=2, default=str))
    except Exception as e:
        logger.error(f"Save history error: {e}")


def _capture_tmux(project: str, lines: int = 50) -> list[str]:
    """Capture output from tmux.

    Treats a missing session as empty output so the voice server can time out
    gracefully rather than crashing.
    """
    return capture_tmux(project, lines) or []


def _send_to_tmux(project: str, message: str) -> bool:
    """Send message to tmux."""
    return send_to_tmux(project, message)  # type: ignore[no-any-return]


async def wait_for_response(session: VoiceSession) -> str | None:
    """Wait for agent to respond.

    Polls tmux until agent reaches idle state or timeout.
    Uses deduplication to avoid sending duplicate content.
    """
    dedup = get_dedup()
    dedup.reset(session.session_id)
    start_time = time.time()
    accumulated_lines: list[str] = []

    await asyncio.sleep(0.5)  # Initial delay

    while time.time() - start_time < MAX_RESPONSE_WAIT:
        await asyncio.sleep(POLL_INTERVAL)

        all_lines = _capture_tmux(session.project, lines=1000)
        new_lines = dedup.get_new_lines(session.session_id, all_lines)
        state = detect_state_from_lines(all_lines)

        if state == AgentState.IDLE:
            dedup.reset(session.session_id)
            full_lines = _capture_tmux(session.project, lines=1000)
            output = _latest_output(session, full_lines)
            formatted = format_for_voice(output)
            logger.info(
                f"Voice response [{session.session_id}]: {len(output)} lines, "
                f"{len(formatted)} chars: {formatted[:80]!r}"
            )
            return formatted  # type: ignore[no-any-return]

        if new_lines:
            accumulated_lines.extend(new_lines)

        # Still working - send thinking indicator
        elapsed = int(time.time() - start_time)
        await session.send_json(
            {
                "type": "thinking",
                "text": f"Working... ({elapsed}s)",
            }
        )

    # Timeout - return partial response
    dedup.reset(session.session_id)
    full_lines = _capture_tmux(session.project, lines=1000)
    output = _latest_output(session, full_lines)
    formatted = format_for_voice(output) if output else None
    if formatted:
        logger.info(
            f"Voice timeout response [{session.session_id}]: {len(output)} lines, "
            f"{len(formatted)} chars: {formatted[:80]!r}"
        )
    return formatted


@app.on_event("startup")
async def startup() -> None:
    """Server startup."""
    logger.info(f"Voice server starting on port {VOICE_PORT}")
    asyncio.create_task(cleanup_expired_sessions())


@app.get("/health")
async def health_check() -> dict:
    """Health check."""
    return {"status": "ok", "service": "gg-voice"}


@app.get("/")
async def root() -> RedirectResponse:
    """Redirect root to voice UI."""
    return RedirectResponse(url=URL("/ui/"))


@app.get("/api/status")
async def status() -> dict:
    """Server status with version info."""
    return {
        "service": "gg-voice",
        "version": __version__,
        "port": VOICE_PORT,
        "default_project": DEFAULT_PROJECT,
        "ui_url": "/ui/",
    }


@app.get("/api/projects")
async def list_projects() -> dict:
    """List active gitgantt projects."""
    try:
        projects = list_sessions()
    except Exception:
        projects = []

    return {
        "projects": [
            {
                "name": name,
                "state": "active",
                "emoji": "▶️",
            }
            for name in projects
        ]
    }


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """Handle WebSocket connections."""
    await websocket.accept()

    session_id = str(uuid.uuid4())[:8]
    prefs = load_prefs()
    project = prefs.get("project", DEFAULT_PROJECT)
    agent = _agent_for(project)

    session = VoiceSession(
        session_id=session_id,
        websocket=websocket,
        project=project,
        agent=agent,
    )

    async with sessions_lock:
        sessions[session_id] = session

    logger.info(f"Session {session_id} connected, project: {project}, agent: {agent}")

    # Send connection info
    await session.send_json(
        {
            "type": "connected",
            "session_id": session_id,
            "project": project,
            "history": load_history(project),
        }
    )

    try:
        while True:
            msg = await websocket.receive_text()
            data = json.loads(msg)
            msg_type = data.get("type")

            session.last_activity = datetime.now(timezone.utc)

            if msg_type == "message":
                await handle_message(session, data)
            elif msg_type == "switch_project":
                await handle_switch_project(session, data)
            elif msg_type == "get_history":
                await session.send_json(
                    {
                        "type": "history",
                        "history": load_history(session.project),
                    }
                )
            elif msg_type == "ping":
                await session.send_json({"type": "pong"})

    except WebSocketDisconnect:
        logger.info(f"Session {session_id} disconnected")
    except Exception:
        logger.exception(f"Session {session_id} error")
    finally:
        async with sessions_lock:
            sessions.pop(session_id, None)


async def handle_message(session: VoiceSession, data: dict) -> None:
    """Handle user message."""
    text = data.get("text", "").strip()
    if not text:
        return

    if session.waiting_for_response:
        await session.send_json(
            {
                "type": "error",
                "message": "Already processing a message",
            }
        )
        return

    # Save to history
    save_history(
        session.project,
        {
            "role": "user",
            "content": text,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )

    # Send to tmux (with optional prefix)
    formatted = f"[Voice:{session.session_id}] {text}" if INCLUDE_PREFIX else text
    success = _send_to_tmux(session.project, formatted)

    if not success:
        await session.send_json(
            {
                "type": "error",
                "message": "Failed to send to agent",
            }
        )
        return

    # Wait for response
    session.waiting_for_response = True
    await session.send_json({"type": "thinking", "text": "Processing..."})

    try:
        response = await wait_for_response(session)

        if response:
            save_history(
                session.project,
                {
                    "role": "agent",
                    "content": response,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                },
            )
            await session.send_json(
                {
                    "type": "agent_response",
                    "text": response,
                }
            )
        else:
            await session.send_json(
                {
                    "type": "error",
                    "message": "No response received",
                }
            )
    finally:
        session.waiting_for_response = False


async def handle_switch_project(session: VoiceSession, data: dict) -> None:
    """Handle project switch."""
    new_project = data.get("project", "").strip()

    try:
        validate_project(new_project)
    except Exception:
        await session.send_json(
            {
                "type": "error",
                "message": f"Invalid project: {new_project}",
            }
        )
        return

    session.project = new_project
    session.agent = _agent_for(new_project)  # Resolve agent for new project

    prefs = load_prefs()
    prefs["project"] = new_project
    save_prefs(prefs)

    await session.send_json(
        {
            "type": "project_changed",
            "project": new_project,
            "history": load_history(new_project),
        }
    )


async def cleanup_expired_sessions() -> None:
    """Periodically cleanup expired sessions."""
    try:
        while True:
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
            now = time.time()
            async with sessions_lock:
                expired = [
                    sid
                    for sid, s in sessions.items()
                    if now - s.last_activity.timestamp() > SESSION_TIMEOUT_SECONDS
                ]
                for sid in expired:
                    del sessions[sid]
                    logger.info(f"Cleaned up expired session {sid}")
    except asyncio.CancelledError:
        logger.info("Cleanup task cancelled")


def main() -> None:
    """CLI entry point."""
    import uvicorn

    static_dir = Path(__file__).parent / "static"
    app.mount("/ui", StaticFiles(directory=str(static_dir), html=True), name="static")

    # Loopback by default: the socket has no authentication.
    host = os.environ.get("GG_VOICE_HOST", "127.0.0.1")
    uvicorn.run(app, host=host, port=VOICE_PORT, lifespan="off")


if __name__ == "__main__":
    main()


__all__ = ["app", "main"]
