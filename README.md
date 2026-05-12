# gg-channels

Telegram and Voice adapters for GitGantt.

## Adapters

- **Telegram Bot** (`ggchannels.telegram`) — Polls tmux sessions and forwards agent responses to Telegram chats
- **Voice Server** (`ggchannels.voice`) — WebSocket server for real-time voice interaction with agents

## Install

```bash
uv sync
```

## Telegram Adapter

```bash
# Run the bot
uv run python -m ggchannels.telegram --token YOUR_BOT_TOKEN --project gg-manager
```

Or via systemd: `systemctl --user start gg-telegram`

### Features
- Per-chat project switching (`/switch <project>`)
- Agent state detection (WORKING/IDLE) for typing indicators
- Deduplication to prevent repeated messages
- Smart error detection after 30s idle
- Typing leak prevention: large capture window (1000 lines) + idle skip logic
- Rate limiting (2 s per chat) and per-chat concurrency
- **File uploads**: Documents and photos saved to the project directory
- Production-hardened: startup retry, graceful shutdown, health endpoint (`:8080/health`)
- PTB best practices: generous timeouts, concurrent updates, global error handler

## Voice Server

```bash
# Run the WebSocket server
uv run uvicorn ggchannels.voice.server:app --port 3456
```

Or via systemd: `systemctl --user start gg-voice`

### Features
- Real-time bidirectional WebSocket communication
- Response waiting with timeout (90s max)
- History persistence via JSON
- Thinking/progress updates while agent is working

## Dependencies

- **gg-core**: Session management, extraction, tmux utilities
- **libtmux**: Tmux pane capture and send
- **python-telegram-bot**: Telegram Bot API
- **fastapi** + **websockets** + **uvicorn**: Voice server stack

## Testing

```bash
uv run pytest
```
