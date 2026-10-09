"""Tests for /model switching (kimi picker + omp selector) and /switch state."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import ggchannels.telegram.adapter as adapter_module
from ggchannels.telegram.adapter import (
    ModelChoice,
    _agent_ui_model,
    _current_model,
    _find_model_choice,
    _kimi_current_model_alias,
    _kimi_display_name,
    _kimi_picker_highlight,
    _model_choices,
    _model_specs_match,
    _omp_current_model,
    _perform_model_switch,
    _structured_transcript,
    _switch_model_kimi,
    _switch_model_omp,
    _ui_confirms_model,
)


def _jsonl(entries: list[dict]) -> Path:
    """Write transcript entries to a temp JSONL file."""
    fd, name = tempfile.mkstemp(suffix=".jsonl")
    with open(fd, "w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
    return Path(name)


def _append_jsonl(path: Path, entry: dict) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def _wire_with_alias(alias: str) -> Path:
    return _jsonl(
        [
            {"type": "metadata"},
            {"type": "profile.bind", "modelAlias": alias},
        ]
    )


def _omp_session_with_model(model: str) -> Path:
    return _jsonl([{"type": "model_change", "id": "m1", "model": model}])


class TestModelSpecsMatch:
    """Spec comparison tolerates a missing provider prefix."""

    def test_exact_and_id_only(self) -> None:
        assert _model_specs_match("deepseek/deepseek-v4-flash", "deepseek/deepseek-v4-flash")
        assert _model_specs_match("deepseek-v4-flash", "deepseek/deepseek-v4-flash")
        assert _model_specs_match("DEEPSEEK/DeepSeek-V4-Flash", "deepseek/deepseek-v4-flash")

    def test_different_models(self) -> None:
        assert not _model_specs_match("kimi-code/k3", "kimi-code/k3-256k")
        assert not _model_specs_match(None, "kimi-code/k3")
        assert not _model_specs_match("", "kimi-code/k3")


class TestModelCatalog:
    """Catalog lookup and GG_TELEGRAM_MODELS override."""

    def test_lookup_by_key_and_spec(self) -> None:
        assert _find_model_choice("deepseek-v4-flash").spec == "deepseek/deepseek-v4-flash"
        assert _find_model_choice("kimi-code/k3").label == "K3"
        assert _find_model_choice("nope/nothing") is not None  # legacy spec kept
        assert _find_model_choice("nonsense") is None

    def test_defaults_cover_both_families(self) -> None:
        specs = {choice.spec for choice in _model_choices()}
        assert "deepseek/deepseek-v4-flash" in specs
        assert "kimi-code/k3" in specs
        assert all("/" in spec for spec in specs)

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _model_choices.cache_clear()
        monkeypatch.setenv(
            "GG_TELEGRAM_MODELS",
            "vendor/model-a|Model A|🅰️, bad-entry, vendor/model-b|Model B",
        )
        try:
            choices = _model_choices()
            assert [c.spec for c in choices] == ["vendor/model-a", "vendor/model-b"]
            assert choices[0].icon == "🅰️"
            assert choices[1].icon == "🤖"
            assert choices[0].key == "vendor-model-a"
        finally:
            _model_choices.cache_clear()


class TestCurrentModel:
    """Reading the current model from either transcript."""

    def test_kimi_last_alias_wins(self) -> None:
        wire = _jsonl(
            [
                {"type": "profile.bind", "modelAlias": "kimi-code/k3"},
                {"type": "other", "modelAlias": "ignored/not-a-bind"},
                {"type": "config.update", "modelAlias": "deepseek/deepseek-v4-flash"},
            ]
        )
        assert _kimi_current_model_alias(wire) == "deepseek/deepseek-v4-flash"

    def test_kimi_missing_file(self) -> None:
        assert _kimi_current_model_alias(None) is None
        assert _kimi_current_model_alias(Path("/nonexistent/wire.jsonl")) is None

    def test_omp_last_model_change(self) -> None:
        session = _jsonl(
            [
                {"type": "model_change", "model": "deepseek/deepseek-v4-flash"},
                {"type": "message", "message": {"role": "user", "content": []}},
                {"type": "model_change", "model": "kimi-code/k3"},
            ]
        )
        assert _omp_current_model(session) == "kimi-code/k3"
        assert _omp_current_model(None) is None

    def test_stale_event_outside_the_window_is_unknown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A model event that scrolled out of the scan budget must not be
        reported as the current one — unknown is safer than stale."""
        monkeypatch.setattr(adapter_module, "_MODEL_SCAN_CHUNK", 2048)
        monkeypatch.setattr(adapter_module, "_MODEL_SCAN_MAX_CHUNKS", 2)
        wire = _wire_with_alias("kimi-code/k3")  # at the head of the file
        with open(wire, "a", encoding="utf-8") as handle:
            for i in range(5000):
                handle.write(json.dumps({"type": "noise", "i": i, "pad": "x" * 64}) + "\n")
        assert _kimi_current_model_alias(wire) is None

    def test_finds_the_newest_event_several_chunks_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(adapter_module, "_MODEL_SCAN_CHUNK", 2048)
        monkeypatch.setattr(adapter_module, "_MODEL_SCAN_MAX_CHUNKS", 8)
        wire = _wire_with_alias("kimi-code/k3")  # older bind at the head
        with open(wire, "a", encoding="utf-8") as handle:
            for i in range(60):
                handle.write(json.dumps({"type": "noise", "i": i, "pad": "x" * 64}) + "\n")
            handle.write(
                json.dumps(
                    {"type": "config.update", "modelAlias": "deepseek/deepseek-v4-flash"}
                )
                + "\n"
            )
            for i in range(60):
                handle.write(json.dumps({"type": "noise", "i": i, "pad": "x" * 64}) + "\n")
        assert _kimi_current_model_alias(wire) == "deepseek/deepseek-v4-flash"

    def test_current_model_routes_by_transcript_kind(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        omp = _omp_session_with_model("deepseek/deepseek-v4-flash")
        kimi = _wire_with_alias("kimi-code/k3")
        monkeypatch.setattr(
            adapter_module, "_structured_transcript", lambda p, a=None: (omp, "omp-session")
        )
        assert _current_model("proj", "omp") == "deepseek/deepseek-v4-flash"

        monkeypatch.setattr(
            adapter_module, "_structured_transcript", lambda p, a=None: (kimi, "kimi-wire")
        )
        assert _current_model("proj", "kimi") == "kimi-code/k3"

        monkeypatch.setattr(
            adapter_module, "_structured_transcript", lambda p, a=None: (None, "none")
        )
        assert _current_model("proj", "kimi") is None


class TestKimiDisplayName:
    """kimi's own display names come from its config.toml."""

    def test_resolves_display_name(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        (tmp_path / "config.toml").write_text(
            '[models."deepseek/deepseek-v4-flash"]\n'
            'model = "deepseek-v4-flash"\n'
            'display_name = "DeepSeek V4 Flash"\n'
            '[models."kimi-code/k3"]\n'
            'display_name = "K3"\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path))
        assert _kimi_display_name("deepseek/deepseek-v4-flash") == "DeepSeek V4 Flash"
        assert _kimi_display_name("kimi-code/k3") == "K3"
        assert _kimi_display_name("vendor/unknown") is None

    def test_missing_config(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path / "nope"))
        assert _kimi_display_name("kimi-code/k3") is None


class TestKimiPickerHighlight:
    """Reading the picker's highlighted row keeps selection unambiguous."""

    _PICKER = [
        " Select a model  (type to search)",
        "   All   deepseek   Kimi Code",
        "     DeepSeek V4 Pro        deepseek",
        "   ❯ DeepSeek V4 Flash      deepseek",
        "   Thinking  (←→ to switch)",
    ]

    def test_row_returned_when_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(adapter_module, "capture_tmux", lambda p, n: self._PICKER)
        assert _kimi_picker_highlight("proj") == "DeepSeek V4 Flash      deepseek"

    def test_none_when_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(adapter_module, "capture_tmux", lambda p, n: ["just a prompt"])
        assert _kimi_picker_highlight("proj") is None

    def test_empty_when_no_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adapter_module,
            "capture_tmux",
            lambda p, n: [" Select a model  (type to search)", "   no matches"],
        )
        assert _kimi_picker_highlight("proj") == ""


class TestSwitchModelOmp:
    """omp switches in-session and is confirmed from its transcript."""

    def test_already_on_model_is_a_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _omp_session_with_model("kimi-code/k3")
        monkeypatch.setattr(
            adapter_module, "_structured_transcript", lambda p, a=None: (session, "omp-session")
        )
        sent: list[str] = []
        monkeypatch.setattr(adapter_module, "send_to_tmux", lambda p, m: sent.append(m) or True)

        ok, detail = _switch_model_omp("proj", _find_model_choice("kimi-code/k3"))

        assert ok is True and detail == "already on this model"
        assert sent == []

    def test_confirms_from_transcript(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _omp_session_with_model("deepseek/deepseek-v4-flash")
        monkeypatch.setattr(
            adapter_module, "_structured_transcript", lambda p, a=None: (session, "omp-session")
        )
        monkeypatch.setattr(adapter_module.time, "sleep", lambda _s: None)

        def fake_send(_project: str, message: str) -> bool:
            assert message == "/switch kimi-code/k3"
            _append_jsonl(session, {"type": "model_change", "model": "kimi-code/k3"})
            return True

        monkeypatch.setattr(adapter_module, "send_to_tmux", fake_send)
        assert _switch_model_omp("proj", _find_model_choice("kimi-code/k3")) == (True, "")

    def test_unconfirmed_switch_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _omp_session_with_model("deepseek/deepseek-v4-flash")
        monkeypatch.setattr(
            adapter_module, "_structured_transcript", lambda p, a=None: (session, "omp-session")
        )
        monkeypatch.setattr(adapter_module.time, "sleep", lambda _s: None)
        monkeypatch.setattr(adapter_module, "send_to_tmux", lambda p, m: True)
        monkeypatch.setattr(
            adapter_module,
            "capture_tmux",
            lambda p, n: ["Unknown model: vendor/nope. Use /model to list models."],
        )

        ok, detail = _switch_model_omp(
            "proj", _find_model_choice("vendor/nope"), timeout=0.01
        )

        assert ok is False
        assert "Unknown model" in detail

    def test_fresh_session_confirmed_from_the_composer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fresh omp session has no transcript until its first turn."""
        monkeypatch.setattr(
            adapter_module, "_structured_transcript", lambda p, a=None: (None, "none")
        )
        monkeypatch.setattr(adapter_module.time, "sleep", lambda _s: None)
        shown = {"model": "DeepSeek V4 Flash"}
        monkeypatch.setattr(
            adapter_module, "_agent_ui_model", lambda p: shown["model"]
        )
        commands: list[str] = []

        def fake_send(_project: str, message: str) -> bool:
            commands.append(message)
            shown["model"] = "K3"  # omp prints its switch confirmation
            return True

        monkeypatch.setattr(adapter_module, "send_to_tmux", fake_send)

        assert _switch_model_omp("proj", _find_model_choice("kimi-code/k3")) == (True, "")
        assert commands == ["/switch kimi-code/k3"]

    def test_unconfirmed_without_transcript(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            adapter_module, "_structured_transcript", lambda p, a=None: (None, "none")
        )
        monkeypatch.setattr(adapter_module.time, "sleep", lambda _s: None)
        monkeypatch.setattr(adapter_module, "_agent_ui_model", lambda p: "DeepSeek V4 Flash")
        monkeypatch.setattr(adapter_module, "send_to_tmux", lambda p, m: True)
        monkeypatch.setattr(adapter_module, "capture_tmux", lambda p, n: [])

        ok, _ = _switch_model_omp(
            "proj", _find_model_choice("kimi-code/k3"), timeout=0.01
        )
        assert ok is False


class TestUiModelConfirmation:
    """Pane-based confirmation, used when no transcript can confirm."""

    def test_omp_composer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adapter_module,
            "capture_tmux",
            lambda p, n: [
                " π > ◒ DeepSeek V4 Flash > 📁 ~/proj > $0.00 ↓ ▶─0.8%──────┃──1M─",
            ],
        )
        assert _agent_ui_model("proj") == "DeepSeek V4 Flash"
        assert _ui_confirms_model("proj", _find_model_choice("deepseek/deepseek-v4-flash"))
        assert not _ui_confirms_model("proj", _find_model_choice("kimi-code/k3"))

    def test_kimi_switch_confirmation_line(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adapter_module,
            "capture_tmux",
            lambda p, n: [
                " Switched to DeepSeek V4 Flash with thinking on.",
                " ✦ Kimi Code Desktop is here",
            ],
        )
        assert _agent_ui_model("proj") == "DeepSeek V4 Flash"
        assert _ui_confirms_model("proj", _find_model_choice("deepseek/deepseek-v4-flash"))

    def test_exact_match_rejects_the_256k_variant(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Substring matching would wrongly confirm K3 from a K3-256k UI."""
        monkeypatch.setattr(
            adapter_module, "capture_tmux", lambda p, n: [" Switched to K3-256k with thinking on."]
        )
        assert not _ui_confirms_model("proj", _find_model_choice("kimi-code/k3"))
        assert _ui_confirms_model("proj", _find_model_choice("kimi-code/k3-256k"))

    def test_name_normalization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adapter_module, "capture_tmux", lambda p, n: [" π > ◒ DeepSeek-V4.1-Flash > 📁 x > $0"]
        )
        assert _ui_confirms_model("proj", _find_model_choice("deepseek/deepseek-flash"))

    def test_no_ui_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(adapter_module, "capture_tmux", lambda p, n: [])
        assert _agent_ui_model("proj") is None
        assert not _ui_confirms_model("proj", _find_model_choice("kimi-code/k3"))


class TestSwitchModelKimi:
    """kimi switches through its picker, guarded by the highlighted row."""

    def _patches(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        wire: Path,
        highlight: str | None,
        display: str | None = "DeepSeek V4 Flash",
        on_enter: dict | None = None,
    ) -> tuple[list[str], list[str]]:
        commands: list[str] = []
        keys: list[str] = []

        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: wire)
        monkeypatch.setattr(adapter_module, "_kimi_display_name", lambda spec: display)
        monkeypatch.setattr(adapter_module, "_kimi_picker_highlight", lambda p: highlight)
        # No real pane in unit tests: the UI confirmation must not fire.
        monkeypatch.setattr(adapter_module, "capture_tmux", lambda p, n: [])
        monkeypatch.setattr(adapter_module.time, "sleep", lambda _s: None)
        monkeypatch.setattr(
            adapter_module, "send_to_tmux", lambda p, m: commands.append(m) or True
        )

        def fake_key(_project: str, key: str) -> bool:
            keys.append(key)
            if key == "Enter" and on_enter:
                _append_jsonl(wire, on_enter)
            return True

        monkeypatch.setattr(adapter_module, "send_key_tmux", fake_key)
        return commands, keys

    def test_searches_by_alias_and_confirms(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """kimi resolves the argument as a model alias, not a display name."""
        wire = _wire_with_alias("kimi-code/k3")
        commands, keys = self._patches(
            monkeypatch,
            wire=wire,
            highlight="DeepSeek V4 Flash      deepseek",
            on_enter={"type": "config.update", "modelAlias": "deepseek/deepseek-v4-flash"},
        )

        ok, detail = _switch_model_kimi(
            "proj", _find_model_choice("deepseek/deepseek-v4-flash")
        )

        assert (ok, detail) == (True, "")
        assert commands == ["/model deepseek/deepseek-v4-flash"]
        assert keys == ["Enter"]

    def test_mismatched_row_is_aborted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wire = _wire_with_alias("kimi-code/k3")
        commands, keys = self._patches(
            monkeypatch,
            wire=wire,
            highlight="DeepSeek V4.1 Flash    deepseek",
        )

        ok, detail = _switch_model_kimi(
            "proj", _find_model_choice("deepseek/deepseek-v4-flash")
        )

        assert ok is False
        assert "instead of" in detail
        assert keys == ["Escape"]  # never selects a different model

    def test_unknown_alias_reports_kimi_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No picker + an error line on screen = kimi rejected the alias."""
        wire = _wire_with_alias("kimi-code/k3")
        _commands, self._patches_keys = self._patches(
            monkeypatch, wire=wire, highlight=None
        )
        monkeypatch.setattr(
            adapter_module,
            "capture_tmux",
            lambda p, n: [" Error: Unknown model alias: vendor/nope"],
        )
        ok, detail = _switch_model_kimi("proj", _find_model_choice("vendor/nope"))
        assert ok is False and "Unknown model alias" in detail
        # No picker was opened, so nothing needs closing.
        assert self._patches_keys == []

    def test_no_picker_but_already_applied(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A direct apply (no picker) still counts as success."""
        wire = _wire_with_alias("deepseek/deepseek-v4-flash")
        self._patches(monkeypatch, wire=wire, highlight=None)
        ok, detail = _switch_model_kimi(
            "proj", _find_model_choice("deepseek/deepseek-v4-flash")
        )
        assert (ok, detail) == (True, "")

    def test_no_match_aborts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wire = _wire_with_alias("kimi-code/k3")
        _, keys = self._patches(monkeypatch, wire=wire, highlight="")
        ok, detail = _switch_model_kimi("proj", _find_model_choice("kimi-code/k3"))
        assert ok is False and "no kimi model matched" in detail
        assert keys == ["Escape"]

    def test_unconfirmed_switch_fails_and_closes_the_picker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wire = _wire_with_alias("kimi-code/k3")
        _commands, keys = self._patches(
            monkeypatch, wire=wire, highlight="DeepSeek V4 Flash    deepseek"
        )
        ok, detail = _switch_model_kimi(
            "proj", _find_model_choice("deepseek/deepseek-v4-flash"), timeout=0.01
        )
        assert ok is False
        assert "still on" in detail and "kimi-code/k3" in detail
        assert keys == ["Enter", "Escape"]

    def test_unknown_spec_without_display_name_still_selects(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No kimi config entry: search the spec and rely on transcript checks."""
        wire = _wire_with_alias("kimi-code/k3")
        commands, keys = self._patches(
            monkeypatch,
            wire=wire,
            highlight="some row",
            display=None,
            on_enter={"type": "config.update", "modelAlias": "vendor/new-model"},
        )
        ok, _ = _switch_model_kimi(
            "proj", _find_model_choice("vendor/new-model"), timeout=0.01
        )
        assert commands == ["/model vendor/new-model"]
        assert ok is True and keys == ["Enter"]


class TestPerformModelSwitch:
    """Dispatch to the agent's own switch path."""

    def test_unsupported_agent(self) -> None:
        ok, detail = _perform_model_switch("proj", "coder", _find_model_choice("kimi-code/k3"))
        assert ok is False
        assert "kimi and omp" in detail

    def test_routes_to_omp(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adapter_module, "_switch_model_omp", lambda p, c, **kw: (True, "sent")
        )
        assert _perform_model_switch("proj", "omp", _find_model_choice("kimi-code/k3")) == (
            True,
            "sent",
        )

    def test_routes_to_kimi(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adapter_module, "_switch_model_kimi", lambda p, c, **kw: (False, "nope")
        )
        assert _perform_model_switch("proj", "kimi", _find_model_choice("kimi-code/k3")) == (
            False,
            "nope",
        )


class TestChatStateOnSwitch:
    """Per-request state must not leak across projects."""

    def test_reset_request_state_clears_request_fields(self) -> None:
        from ggchannels.telegram.adapter import ChatState

        chat = ChatState(chat_id=1)
        chat.waiting_since = time.time()
        chat.waiting_idle_since = time.time()
        chat.typing_start = time.time()
        chat.typing_timeout_hit = True
        chat.outgoing_text = ["stale"]
        chat.outgoing_question = MagicMock()
        chat.quota_notified = True
        chat.timeout_notified = True
        chat.pending_quota_error = "quota"
        chat.pending_timeout_error = "timeout"
        chat.last_quota_check = time.time()
        chat.messages_sent = 7

        chat.reset_request_state()

        assert chat.waiting_since is None
        assert chat.waiting_idle_since is None
        assert chat.typing_start is None
        assert chat.typing_timeout_hit is False
        assert chat.outgoing_text is None
        assert chat.outgoing_question is None
        assert chat.quota_notified is False
        assert chat.timeout_notified is False
        assert chat.pending_quota_error is None
        assert chat.pending_timeout_error is None
        assert chat.last_quota_check is None
        assert chat.messages_sent == 7  # metrics survive

    @pytest.mark.asyncio
    async def test_switch_project_clears_pending_request(self, adapter_fixture) -> None:
        adapter, _ = adapter_fixture
        chat = adapter.get_chat(123)
        chat.waiting_since = time.time()
        chat.outgoing_text = ["from the old project"]
        chat.quota_notified = True

        await adapter.set_chat_project(123, "other-project")

        assert chat.project == "other-project"
        assert chat.waiting_since is None
        assert chat.outgoing_text is None
        assert chat.quota_notified is False
        assert chat.agent == "kimi"  # from the mocked resolve_agent


class TestModelHandlers:
    """The /model menu and its callbacks."""

    @staticmethod
    def _update(chat_id: int = 123):
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.message.reply_text = AsyncMock()
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        return update

    @pytest.mark.asyncio
    async def test_menu_lists_catalog_and_current_model(
        self, adapter_fixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter, _ = adapter_fixture
        monkeypatch.setattr(
            adapter_module, "_current_model", lambda p, a: "kimi-code/k3"
        )
        update = self._update()

        await adapter._handle_model(update, MagicMock())

        header = update.message.reply_text.call_args.args[0]
        keyboard = update.message.reply_text.call_args.kwargs["reply_markup"]
        assert "kimi-code/k3" in header
        assert "(kimi)" in header
        keys = [row[0].callback_data for row in keyboard.inline_keyboard]
        assert keys[0] == "model:deepseek-v4-flash"
        assert len(keys) == len(_model_choices())

    @pytest.mark.asyncio
    async def test_callback_reports_verified_switch(
        self, adapter_fixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter, _ = adapter_fixture
        monkeypatch.setattr(
            adapter_module, "_perform_model_switch", lambda p, a, c: (True, "")
        )
        monkeypatch.setattr(
            adapter_module, "_current_model", lambda p, a: "deepseek/deepseek-v4-flash"
        )
        chat = adapter.get_chat(123)
        chat.agent = "omp"
        update = self._update()

        handled = await adapter._handle_model_callback(
            update, MagicMock(), "model:deepseek-v4-flash"
        )

        assert handled is True
        text = update.callback_query.edit_message_text.call_args.args[0]
        assert "✅" in text and "DeepSeek V4 Flash" in text
        assert "deepseek/deepseek-v4-flash" in text
        assert "this session only" in text  # omp scope

    @pytest.mark.asyncio
    async def test_callback_reports_kimi_persistence_scope(
        self, adapter_fixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter, _ = adapter_fixture
        monkeypatch.setattr(
            adapter_module, "_perform_model_switch", lambda p, a, c: (True, "")
        )
        monkeypatch.setattr(adapter_module, "_current_model", lambda p, a: "kimi-code/k3")
        update = self._update()

        await adapter._handle_model_callback(update, MagicMock(), "model:kimi-k3")

        text = update.callback_query.edit_message_text.call_args.args[0]
        assert "new sessions use it too" in text

    @pytest.mark.asyncio
    async def test_callback_reports_failure(
        self, adapter_fixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter, _ = adapter_fixture
        monkeypatch.setattr(
            adapter_module,
            "_perform_model_switch",
            lambda p, a, c: (False, "kimi highlighted “K3-256k” instead of “K3”"),
        )
        update = self._update()

        await adapter._handle_model_callback(update, MagicMock(), "model:kimi-k3")

        text = update.callback_query.edit_message_text.call_args.args[0]
        assert "⚠️" in text and "K3-256k" in text
        # The failure path must not claim success, and uses plain text (no
        # parse_mode) because the detail is agent output.
        assert update.callback_query.edit_message_text.call_args.kwargs == {}

    @pytest.mark.asyncio
    async def test_callback_accepts_legacy_spec_and_rejects_unknown(
        self, adapter_fixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter, _ = adapter_fixture
        calls: list[ModelChoice] = []

        def fake_switch(_project: str, _agent: str, choice: ModelChoice):
            calls.append(choice)
            return True, ""

        monkeypatch.setattr(adapter_module, "_perform_model_switch", fake_switch)
        monkeypatch.setattr(adapter_module, "_current_model", lambda p, a: None)
        update = self._update()

        # Old keyboards embedded the spec in the callback data.
        await adapter._handle_model_callback(
            update, MagicMock(), "model:deepseek/deepseek-v4-pro"
        )
        assert calls and calls[0].spec == "deepseek/deepseek-v4-pro"

        assert (
            await adapter._handle_model_callback(update, MagicMock(), "model:bogus") is True
        )
        update.callback_query.answer.assert_awaited_with("Unknown model", show_alert=True)
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_other_callback_data_is_ignored(self, adapter_fixture) -> None:
        adapter, _ = adapter_fixture
        assert (
            await adapter._handle_model_callback(self._update(), MagicMock(), "q:abc")
            is False
        )

    @pytest.mark.asyncio
    async def test_projects_listing_shows_agents(
        self, adapter_fixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter, _ = adapter_fixture
        monkeypatch.setattr(adapter_module, "list_sessions", lambda: ["alpha", "beta"])
        monkeypatch.setattr(
            adapter_module,
            "_project_agent",
            lambda project: "omp" if project == "alpha" else "kimi",
        )
        chat = adapter.get_chat(123)
        chat.project = "beta"
        update = self._update()

        await adapter._handle_projects(update, MagicMock())

        text = update.message.reply_text.call_args.args[0]
        assert "`alpha` (omp)" in text
        assert "▶ `beta` (kimi)" in text


class TestAgentResolution:
    """Agent resolution must identify systemd-started sessions too."""

    def test_marker_wins_over_transcripts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: "omp")
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: Path("/tmp/x"))
        assert adapter_module._resolve_agent_for("proj") == "omp"

    def test_live_transcript_beats_window_inference(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: a sandboxed docent/voice session has no marker and its
        window name is the wrapper shell, so only the transcript identifies it."""
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: None)
        # The wrapper's window name is uninformative about the agent.
        monkeypatch.setattr(adapter_module, "window_agent_hint", lambda p: None)
        wire = _wire_with_alias("kimi-code/k3")
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: wire)
        monkeypatch.setattr(
            adapter_module, "_find_omp_session_path", lambda p: None
        )

        assert adapter_module._resolve_agent_for("gg-docent") == "kimi"

    def test_newest_transcript_wins(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: None)
        monkeypatch.setattr(adapter_module, "window_agent_hint", lambda p: None)
        stale = _jsonl([{"type": "profile.bind", "modelAlias": "kimi-code/k3"}])
        fresh = _jsonl([{"type": "model_change", "model": "deepseek/deepseek-v4-flash"}])
        import os

        os.utime(stale, (1_000_000_000, 1_000_000_000))
        os.utime(fresh, (2_000_000_000, 2_000_000_000))
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: stale)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda p: fresh)

        assert adapter_module._resolve_agent_for("proj") == "omp"

    def test_window_hint_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A window that names an agent is trusted over an old transcript."""
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: None)
        monkeypatch.setattr(adapter_module, "window_agent_hint", lambda p: "omp")
        monkeypatch.setattr(
            adapter_module, "_find_kimi_wire_path", lambda p: _wire_with_alias("kimi-code/k3")
        )
        assert adapter_module._resolve_agent_for("proj") == "omp"

    def test_falls_back_to_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: None)
        monkeypatch.setattr(adapter_module, "window_agent_hint", lambda p: None)
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: None)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda p: None)
        assert adapter_module._resolve_agent_for("proj") == adapter_module.DEFAULT_AGENT


class TestTranscriptSelection:
    """Transcript selection must follow live evidence, not a stale hint.

    Regression: oil_crisis kept a 5-day-old kimi wire after the project moved
    to omp. The bot's persisted chat.agent said "kimi", so it read the stale
    wire and swallowed the omp reply entirely.
    """

    def test_stale_hint_cannot_shadow_the_live_transcript(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: "omp")
        monkeypatch.setattr(
            adapter_module, "window_agent_hint", lambda p: "kimi"  # even the window lies
        )
        stale_wire = _wire_with_alias("kimi-code/k3")
        live_omp = _omp_session_with_model("deepseek/deepseek-flash")
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: stale_wire)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda p: live_omp)

        assert _structured_transcript("oil_crisis", "kimi") == (
            live_omp,
            "omp-session",
        )

    def test_hint_used_only_when_evidence_is_inconclusive(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: None)
        monkeypatch.setattr(adapter_module, "window_agent_hint", lambda p: None)
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: None)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda p: None)

        assert _structured_transcript("proj", "omp") == (None, "none")

    def test_resolution_reports_its_source(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: "omp")
        assert adapter_module._resolve_agent("p") == ("omp", "marker")

        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: None)
        monkeypatch.setattr(adapter_module, "window_agent_hint", lambda p: "kimi")
        assert adapter_module._resolve_agent("p") == ("kimi", "window")

        monkeypatch.setattr(adapter_module, "window_agent_hint", lambda p: None)
        wire = _wire_with_alias("kimi-code/k3")
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: wire)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda p: None)
        assert adapter_module._resolve_agent("p") == ("kimi", "transcript")

        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: None)
        assert adapter_module._resolve_agent("p") == (
            str(adapter_module.DEFAULT_AGENT),
            "default",
        )

    @pytest.mark.asyncio
    async def test_seed_and_extraction_agree_despite_a_stale_agent(
        self, adapter_fixture, monkeypatch: pytest.MonkeyPatch, record_delivery
    ) -> None:
        """The dedup seed must read the same transcript polling will."""
        adapter, tmp_path = adapter_fixture
        chat = adapter.get_chat(123)
        chat.project = "oil_crisis"
        chat.agent = "kimi"  # stale value loaded from disk

        stale_wire = _wire_with_alias("kimi-code/k3")
        live_omp = _jsonl(
            [
                {"type": "message", "id": "u1", "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}},
                {"type": "message", "id": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "omp reply"}], "stopReason": "stop"}},
            ]
        )
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda p: "omp")
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda p: stale_wire)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda p: live_omp)

        # Seeding only happens for a chat that has already received something.
        record_delivery(adapter, 123, "oil_crisis", live_omp.stat().st_mtime)

        seeded = []
        dedup = adapter_module.get_dedup()
        dedup.check_and_add.side_effect = lambda project, line: seeded.append(line) or True

        await adapter._seed_dedup(chat)

        assert _structured_transcript("oil_crisis", chat.agent)[1] == "omp-session"
        # The seed came from the omp transcript, not the stale kimi wire.
        assert seeded == ["omp reply"]
