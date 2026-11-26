"""Voice server startup configuration."""

from __future__ import annotations

from typing import Any

import pytest

import ggchannels.voice.server as server_module


class TestVoiceBindHost:
    """The voice socket has no auth, so it must stay on loopback by default."""

    def _run_main(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        calls: dict[str, Any] = {}
        monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: calls.update(kwargs))
        server_module.main()
        return calls

    def test_binds_loopback_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GG_VOICE_HOST", raising=False)
        assert self._run_main(monkeypatch)["host"] == "127.0.0.1"

    def test_host_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        all_interfaces = "0.0.0.0"  # nosec B104 — a config value, uvicorn.run is patched
        monkeypatch.setenv("GG_VOICE_HOST", all_interfaces)
        assert self._run_main(monkeypatch)["host"] == all_interfaces
