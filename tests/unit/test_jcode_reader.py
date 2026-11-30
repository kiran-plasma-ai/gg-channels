"""Tests for the jcode (checkpoint + journal) transcript reader and dispatch."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import ggchannels.telegram.adapter as adapter_module
from ggchannels.core import AgentState
from ggchannels.telegram.adapter import (
    JcodeTailReader,
    _detect_provider_errors_for,
    _detect_wire_state,
    _drop_transcript_caches,
    _extract_transcript_pending_question,
    _extract_transcript_text,
    _extract_transcript_text_latest,
    _find_jcode_session_path_uncached,
    _get_jcode_reader,
    _resolve_agent,
    _structured_transcript,
)


def _user(
    text: str, message_id: str = "u1", *, display_role: str | None = None
) -> dict:
    message = {
        "id": message_id,
        "role": "user",
        "content": [{"type": "text", "text": text}],
    }
    if display_role is not None:
        message["display_role"] = display_role
    return message


def _tool_result(message_id: str = "t1") -> dict:
    return {
        "id": message_id,
        "role": "user",
        "content": [{"type": "tool_result", "content": "tool output"}],
    }


def _assistant(message_id: str, blocks: list[dict], *, role: str = "assistant") -> dict:
    return {"id": message_id, "role": role, "content": blocks}


def _text(value: str) -> dict:
    return {"type": "text", "text": value}


def _tool_use() -> dict:
    return {"type": "tool_use", "name": "bash", "input": {"command": "ls"}}


def _reader(monkeypatch: pytest.MonkeyPatch, messages: list[dict]) -> JcodeTailReader:
    monkeypatch.setattr(adapter_module, "_jcode_messages", lambda _path: messages)
    return JcodeTailReader(Path("/tmp/session_x.json"))


class TestJcodeTailReaderText:
    """Only the turn's final answer is delivered, once."""

    def test_returns_final_answer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reader = _reader(
            monkeypatch,
            [_user("hi"), _assistant("a1", [_text("Done.")])],
        )
        assert reader.read() == ["Done."]

    def test_skips_tool_narration(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An assistant row that still requests a tool is not the answer."""
        reader = _reader(
            monkeypatch,
            [
                _user("hi"),
                _assistant("a1", [_text("Let me check."), _tool_use()]),
                _tool_result(),
                _assistant("a2", [_text("All set.")]),
            ],
        )
        assert reader.read() == ["All set."]

    def test_work_in_progress_returns_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reader = _reader(
            monkeypatch,
            [
                _user("hi"),
                _assistant("a1", [{"type": "reasoning", "text": "thinking"}]),
                _assistant("a2", [_tool_use()]),
                _tool_result(),
            ],
        )
        assert reader.read() == []

    def test_message_not_returned_twice(self, monkeypatch: pytest.MonkeyPatch) -> None:
        messages = [_user("hi"), _assistant("a1", [_text("Done.")])]
        reader = _reader(monkeypatch, messages)
        assert reader.read() == ["Done."]
        assert reader.read() == []

    def test_next_turn_delivers_new_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        messages = [_user("hi"), _assistant("a1", [_text("one")])]
        reader = _reader(monkeypatch, messages)
        assert reader.read() == ["one"]

        messages.extend([_user("again", "u2"), _assistant("a2", [_text("two")])])
        assert reader.read() == ["two"]

    def test_injected_context_does_not_start_a_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reader = _reader(
            monkeypatch,
            [
                _user("hi"),
                _assistant("a1", [_text("answer")]),
                _user("<system>reminder</system>", "s1", display_role="system"),
            ],
        )
        assert reader.read() == ["answer"]

    def test_read_latest_returns_last_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reader = _reader(
            monkeypatch,
            [
                _user("hi"),
                _assistant("a1", [_text("one")]),
                _user("again", "u2"),
                _assistant("a2", [_text("two")]),
            ],
        )
        assert reader.read_latest() == ["two"]

    def test_messages_without_ids_are_deduped_by_content(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        messages = [
            {"role": "user", "content": [_text("hi")]},
            {"role": "assistant", "content": [_text("Done.")]},
        ]
        reader = _reader(monkeypatch, messages)
        assert reader.read() == ["Done."]
        assert reader.read() == []

    def test_compacted_history_returns_only_last_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No user row (compacted/restored) must not replay every old answer."""
        reader = _reader(
            monkeypatch,
            [
                _assistant("a1", [_text("old one")]),
                _assistant("a2", [_text("old two")]),
                _assistant("a3", [_text("latest")]),
            ],
        )
        assert reader.read() == ["latest"]


class TestJcodeTranscriptDispatch:
    """jcode joins kimi/omp on the shared dispatch layer."""

    def test_structured_transcript_returns_jcode_kind(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = Path("/tmp/jcode-session.json")
        monkeypatch.setattr(
            adapter_module, "_resolve_agent", lambda _p: ("jcode", "marker")
        )
        monkeypatch.setattr(adapter_module, "_find_jcode_session_path", lambda _p: path)
        assert _structured_transcript("proj", "jcode") == (path, "jcode-session")

    def test_structured_transcript_falls_back_to_omp(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        omp = Path("/tmp/omp.jsonl")
        monkeypatch.setattr(
            adapter_module, "_resolve_agent", lambda _p: ("jcode", "marker")
        )
        monkeypatch.setattr(adapter_module, "_find_jcode_session_path", lambda _p: None)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda _p: omp)
        assert _structured_transcript("proj", "jcode") == (omp, "omp-session")

    def test_extract_helpers_route_jcode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        messages = [_user("hi"), _assistant("a1", [_text("hello")])]
        monkeypatch.setattr(adapter_module, "_jcode_messages", lambda _path: messages)
        adapter_module._jcode_readers.clear()
        path = Path("/tmp/session_dispatch.json")

        assert _extract_transcript_text(path, "jcode-session") == ["hello"]

        adapter_module._jcode_readers.clear()
        assert _extract_transcript_text_latest(path, "jcode-session") == ["hello"]

    def test_pending_question_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """jcode approvals are a TUI modal; no machine-readable question."""
        path = Path("/tmp/session_q.json")
        assert _extract_transcript_pending_question(path, "jcode-session") is None

    def test_state_uses_pane_for_jcode(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The journal lags; the pane is the live state source."""
        path = tmp_path / "session.json"
        path.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(
            adapter_module, "_resolve_agent", lambda _p: ("jcode", "marker")
        )
        monkeypatch.setattr(adapter_module, "_find_jcode_session_path", lambda _p: path)
        monkeypatch.setattr(
            adapter_module, "detect_state", lambda _p: AgentState.WORKING
        )
        assert _detect_wire_state("proj", "jcode") == AgentState.WORKING

    def test_provider_errors_fall_back_to_pane(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        path = tmp_path / "session.json"
        path.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(
            adapter_module,
            "_structured_transcript",
            lambda _project, _agent=None: (path, "jcode-session"),
        )
        lines = ["403 You've reached your usage limit for this billing cycle"]
        quota, timeout = _detect_provider_errors_for("proj", 1_000, lines)
        assert "usage limit" in (quota or "")
        assert timeout is None

    def test_resolve_agent_uses_jcode_transcript(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        path = tmp_path / "session.json"
        path.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(adapter_module, "recorded_agent", lambda _p: None)
        monkeypatch.setattr(adapter_module, "window_agent_hint", lambda _p: None)
        monkeypatch.setattr(adapter_module, "_find_jcode_session_path", lambda _p: path)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda _p: None)
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda _p: None)
        assert _resolve_agent("proj") == ("jcode", "transcript")

    def test_drop_caches_evicts_jcode_readers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        path = tmp_path / "session.json"
        adapter_module._jcode_readers.clear()
        adapter_module._jcode_session_cache["proj"] = (path, time.time())
        _get_jcode_reader(path, "scope")

        _drop_transcript_caches("proj", path)

        assert not adapter_module._jcode_readers
        assert "proj" not in adapter_module._jcode_session_cache

    def test_find_session_path_is_working_dir_aware(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A sandboxed session can live outside ~/<project>."""
        expected = tmp_path / "session.json"
        calls: list[str | None] = []

        def fake_find(project: str, *, working_dir: str | None = None) -> Path | None:
            calls.append(working_dir)
            return expected if working_dir is not None else None

        monkeypatch.setattr("gg_core.core.jcode.find_jcode_session_path", fake_find)
        monkeypatch.setattr(
            adapter_module, "get_project_path", lambda _p: "/srv/elsewhere"
        )
        assert _find_jcode_session_path_uncached("proj") == expected
        assert calls == [None, "/srv/elsewhere"]

    def test_stale_fallback_transcript_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A previous agent's old transcript must not be replayed."""
        old = tmp_path / "omp.jsonl"
        old.write_text("{}", encoding="utf-8")
        stale = time.time() - adapter_module._TRANSCRIPT_FALLBACK_MAX_AGE - 60
        os.utime(old, (stale, stale))
        monkeypatch.setattr(
            adapter_module, "_resolve_agent", lambda _p: ("jcode", "marker")
        )
        monkeypatch.setattr(adapter_module, "_find_jcode_session_path", lambda _p: None)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda _p: old)
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda _p: None)
        assert _structured_transcript("proj", "jcode") == (None, "none")

    def test_fresh_fallback_transcript_is_used(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fresh = tmp_path / "omp.jsonl"
        fresh.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(
            adapter_module, "_resolve_agent", lambda _p: ("jcode", "marker")
        )
        monkeypatch.setattr(adapter_module, "_find_jcode_session_path", lambda _p: None)
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda _p: fresh)
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda _p: None)
        assert _structured_transcript("proj", "jcode") == (fresh, "omp-session")


class TestJcodeModel:
    def test_current_model_reads_journal_meta(self, tmp_path: Path) -> None:
        path = tmp_path / "session.json"
        path.write_text("{}", encoding="utf-8")
        journal = tmp_path / "session.journal.jsonl"
        journal.write_text(
            json.dumps({"meta": {"model": "deepseek-flash"}, "append_messages": []})
            + "\n",
            encoding="utf-8",
        )
        assert adapter_module._jcode_current_model(path) == "deepseek-flash"

    def test_current_model_dispatches_for_jcode(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        path = tmp_path / "session.json"
        path.write_text("{}", encoding="utf-8")
        journal = tmp_path / "session.journal.jsonl"
        journal.write_text(
            json.dumps({"meta": {"model": "gpt-5.2"}, "append_messages": []}) + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            adapter_module,
            "_structured_transcript",
            lambda project, agent=None: (path, "jcode-session"),
        )
        assert adapter_module._current_model("proj", "jcode") == "gpt-5.2"
