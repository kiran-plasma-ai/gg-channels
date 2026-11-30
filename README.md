# gg-channels

![python](https://img.shields.io/badge/python-3.10%2B-blue)
![telegram](https://img.shields.io/badge/telegram-bot%20%2B%20voice-2CA5E0)
![license](https://img.shields.io/badge/license-MIT-green)

**Drive your AI coding agents from Telegram — or your voice. tmux sessions in, chat messages out.**

Telegram and voice adapters for long-running AI agent sessions managed by
[gg-core](https://github.com/kiran-plasma-ai/gg-core). Start a session on your workstation,
walk away, and keep steering it from your phone: per-chat project switching, live
working/idle typing indicators, file uploads into the project directory, and a
production-hardened bot that survives restarts without losing a message.

## Adapters

- **Telegram bot** (`ggchannels.telegram`) — polls tmux sessions and forwards agent
  responses to Telegram chats, with secret redaction on everything it sends.
- **Voice server** (`ggchannels.voice`) — WebSocket server for real-time voice interaction
  with agents.

## Quickstart

```sh
uv sync

# run the bot against your own bot token (from @BotFather)
uv run python -m ggchannels.telegram --token YOUR_BOT_TOKEN --project myproject

# or the voice WebSocket + web UI server
uv run gg-voice
```

Or via systemd user units (see [`systemd/user/`](systemd/user/)):
`systemctl --user start gg-telegram`. Copy `config/.env.example` to `config/.env` and fill
in your token — the units read it via `EnvironmentFile`; tokens are never committed.

### Network exposure

Both servers bind loopback by default: the Telegram health endpoint on
`127.0.0.1:8080` (`GG_TELEGRAM_HEALTH_HOST`, `GG_TELEGRAM_HEALTH_PORT`) and the voice
server on `127.0.0.1:3456` (`GG_VOICE_HOST`, `GG_VOICE_PORT`).

For LAN or phone access, opt in explicitly: `GG_VOICE_HOST=0.0.0.0 uv run gg-voice`.
The voice socket has **no authentication**, so only expose it on a trusted network or
behind an authenticating reverse proxy. Remote health probes require the same opt-in via
`GG_TELEGRAM_HEALTH_HOST=0.0.0.0`; the payload exposes bot state, not credentials.

## Telegram adapter features

- Per-chat project switching (`/switch <project>`)
- Agent state detection (WORKING/IDLE) driving typing indicators
- Deduplication to prevent repeated messages; smart error detection after 30 s idle
- Typing-leak prevention: large capture window (1000 lines) + idle-skip logic
- **Secret redaction** on outgoing text: API keys, tokens, passwords, PEM blocks (see
  `tests/unit/test_formatters.py` for the fixture catalog)
- Rate limiting (2 s per chat) and per-chat concurrency
- File uploads: documents and photos saved into the project directory (traversal-safe)
- Production-hardened: startup retry, graceful shutdown, health endpoint
  (`127.0.0.1:8080/health` by default), generous PTB timeouts, concurrent updates,
  global error handler

## Voice server features

- Real-time bidirectional WebSocket communication
- Response waiting with timeout (90 s max); thinking/progress updates while the agent works
- History persistence via JSON

## Dependencies

- **[gg-core](https://github.com/kiran-plasma-ai/gg-core)** — session management, extraction,
  tmux utilities (single source of truth for shared logic)
- **libtmux** — tmux pane capture and send
- **python-telegram-bot** — Telegram Bot API
- **fastapi** + **websockets** + **uvicorn** — voice server stack

## Testing

```sh
uv run pytest
```

## Architecture

[REGISTRY.md](REGISTRY.md) documents the module layout. Channel-specific code lives here;
anything shared (session state, extraction, tmux) belongs to gg-core.

## License

[MIT](LICENSE)
