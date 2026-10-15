"""Tests for the omp (oh-my-pi) session transcript reader and dispatch."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

import ggchannels.telegram.adapter as adapter_module
from ggchannels.core import AgentState
from ggchannels.telegram.adapter import (
    OmpTailReader,
    _detect_provider_errors_for,
    _detect_wire_state,
    _drop_transcript_caches,
    _extract_omp_text,
    _extract_transcript_pending_question,
    _extract_transcript_text,
    _get_omp_question_option_label,
    _structured_transcript,
)

_TITLE_SLOT = (
    '{"type":"title","v":1,"title":"t","source":"auto",'
    '"updatedAt":"2026-01-01T00:00:00.000Z","pad":"                                "}'
)


def _user(text: str, entry_id: str = "u1") -> dict:
    return {
        "type": "message",
        "id": entry_id,
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def _assistant(
    entry_id: str,
    blocks: list[dict],
    stop: str = "stop",
    timestamp: float = 1_700_000_000_000,
) -> dict:
    return {
        "type": "message",
        "id": entry_id,
        "message": {
            "role": "assistant",
            "content": blocks,
            "stopReason": stop,
            "timestamp": timestamp,
        },
    }


def _text(value: str) -> dict:
    return {"type": "text", "text": value}


def _thinking(value: str) -> dict:
    return {"type": "thinking", "thinking": value}


def _ask(call_id: str, questions: list[dict]) -> dict:
    return {
        "type": "message",
        "id": f"a-{call_id}",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "toolCall",
                    "id": call_id,
                    "name": "ask",
                    "arguments": {"questions": questions},
                }
            ],
            "stopReason": "toolUse",
        },
    }


def _tool_result(call_id: str) -> dict:
    return {
        "type": "message",
        "id": f"r-{call_id}",
        "message": {"role": "toolResult", "toolCallId": call_id, "content": []},
    }


def _session(entries: list[dict], name: str = "session.jsonl") -> Path:
    """Write a session JSONL (with omp's fixed-width title slot) to a temp file."""
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    with open(fd, "w", encoding="utf-8") as handle:
        handle.write(_TITLE_SLOT + "\n")
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
    return Path(path)


def _append(path: Path, entries: list[dict]) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")


class TestOmpTailReaderText:
    """Text extraction from omp sessions uses assistant text blocks only."""

    def test_empty_file_returns_empty(self) -> None:
        assert OmpTailReader(_session([])).read() == []

    def test_returns_only_text_blocks(self) -> None:
        """Thinking and tool calls must never reach Telegram."""
        path = _session(
            [
                _user("hello"),
                _assistant(
                    "a1",
                    [
                        _thinking("let me think"),
                        _text("Running ls."),
                        {
                            "type": "toolCall",
                            "id": "c1",
                            "name": "bash",
                            "arguments": {},
                        },
                    ],
                    stop="toolUse",
                ),
            ]
        )
        assert OmpTailReader(path).read() == ["Running ls."]

    def test_second_read_is_empty(self) -> None:
        path = _session([_user("hi"), _assistant("a1", [_text("Done.")])])
        reader = OmpTailReader(path)
        assert reader.read() == ["Done."]
        assert reader.read() == []

    def test_reads_appended_messages_incrementally(self) -> None:
        path = _session(
            [_user("hi"), _assistant("a1", [_text("first")], stop="toolUse")]
        )
        reader = OmpTailReader(path)
        assert reader.read() == ["first"]

        _append(path, [_assistant("a2", [_text("second")])])
        assert reader.read() == ["second"]

    def test_ignores_previous_turns(self) -> None:
        path = _session(
            [
                _user("old question", "u1"),
                _assistant("a1", [_text("old answer")]),
                _user("new question", "u2"),
                _assistant("a2", [_text("new answer")]),
            ]
        )
        reader = OmpTailReader(path)
        assert reader.read() == ["new answer"]

    def test_read_latest_ignores_turn_boundaries(self) -> None:
        path = _session(
            [
                _user("old", "u1"),
                _assistant("a1", [_text("old answer")]),
                _user("new", "u2"),
            ]
        )
        assert OmpTailReader(path).read_latest() == ["old answer"]

    def test_prunes_finished_turns(self) -> None:
        """Memory must stay bounded on long sessions."""
        entries: list[dict] = []
        for i in range(5):
            entries.append(_user(f"q{i}", f"u{i}"))
            entries.append(_assistant(f"a{i}", [_text(f"answer {i}")]))
        path = _session(entries)
        reader = OmpTailReader(path)
        reader.read()
        assert len(reader._entries) <= 2

    def test_skips_malformed_lines(self) -> None:
        fd, name = tempfile.mkstemp(suffix=".jsonl")
        with open(fd, "w", encoding="utf-8") as handle:
            handle.write("not json\n")
            handle.write(json.dumps(_assistant("a1", [_text("ok")])) + "\n")
        assert OmpTailReader(Path(name)).read() == ["ok"]

    def test_content_hash_dedup_across_rewrite(self) -> None:
        """A rewritten session with the same content is not re-sent."""
        path = _session([_user("hi"), _assistant("a1", [_text("same")])])
        reader = OmpTailReader(path)
        assert reader.read() == ["same"]

        # Same content, new entry id and truncated file (simulates compaction).
        path.write_text(
            _TITLE_SLOT + "\n" + json.dumps(_assistant("b1", [_text("same")])) + "\n",
            encoding="utf-8",
        )
        assert reader.read() == []

    def test_extract_omp_text_uses_cached_reader(self) -> None:
        path = _session([_user("hi"), _assistant("a1", [_text("cached")])])
        assert _extract_omp_text(path) == ["cached"]
        assert _extract_omp_text(path) == []


class TestOmpTailReaderState:
    """State detection follows the newest decisive entry."""

    def test_idle_for_completed_turn(self) -> None:
        path = _session([_user("hi"), _assistant("a1", [_text("Done.")])])
        assert OmpTailReader(path).is_working() is False

    def test_working_for_pending_user_message(self) -> None:
        path = _session([_user("hi")])
        assert OmpTailReader(path).is_working() is True

    def test_working_for_tool_use(self) -> None:
        path = _session([_assistant("a1", [_text("wip")], stop="toolUse")])
        assert OmpTailReader(path).is_working() is True

    def test_working_for_running_tool(self) -> None:
        path = _session(
            [
                _assistant("a1", [_text("wip")], stop="toolUse"),
                {"type": "custom", "id": "c1", "customType": "tool_execution_start"},
            ]
        )
        assert OmpTailReader(path).is_working() is True

    def test_idle_after_session_exit(self) -> None:
        path = _session(
            [
                _assistant("a1", [_text("Done.")]),
                {"type": "custom", "id": "c2", "customType": "session_exit"},
            ]
        )
        assert OmpTailReader(path).is_working() is False

    def test_non_decisive_entries_are_skipped(self) -> None:
        path = _session(
            [
                _assistant("a1", [_text("Done.")]),
                {"type": "model_change", "id": "m1", "model": "x"},
                {"type": "custom", "id": "c3", "customType": "system-prompt-digest"},
            ]
        )
        assert OmpTailReader(path).is_working() is False

    def test_incremental_state_detection(self) -> None:
        path = _session([_assistant("a1", [_text("Done.")])])
        reader = OmpTailReader(path)
        assert reader.is_working() is False

        _append(path, [_user("next")])
        assert reader.is_working() is True


class TestOmpTailReaderQuestions:
    """omp's ``ask`` tool maps onto the same Telegram question object."""

    _QUESTIONS = [
        {
            "id": "q1",
            "header": "Deploy",
            "question": "Ship it?",
            "options": [
                {"label": "Yes", "description": "Deploy to prod"},
                {"label": "No"},
            ],
        }
    ]

    def test_extracts_question_with_keyboard(self) -> None:
        call_id = "call_ask_1"
        path = _session([_ask(call_id, self._QUESTIONS)])
        question = OmpTailReader(path).read_pending_question()

        assert question is not None
        assert "Deploy" in question.text
        assert "🤔 Ship it?" in question.text
        assert "• Yes — Deploy to prod" in question.text
        assert question.reply_markup is not None
        rows = question.reply_markup.inline_keyboard
        assert [button.text for button in rows[0]] == ["Deploy to prod", "No"]
        assert question.question_uuid == call_id

    def test_question_not_returned_twice(self) -> None:
        path = _session([_ask("call_ask_2", self._QUESTIONS)])
        reader = OmpTailReader(path)
        assert reader.read_pending_question() is not None
        assert reader.read_pending_question() is None

    def test_answered_question_not_returned(self) -> None:
        path = _session(
            [
                _ask("call_ask_3", self._QUESTIONS),
                _tool_result("call_ask_3"),
            ]
        )
        assert OmpTailReader(path).read_pending_question() is None

    def test_question_without_options_is_plain_text(self) -> None:
        path = _session([_ask("call_ask_4", [{"id": "q", "question": "Which dir?"}])])
        question = OmpTailReader(path).read_pending_question()
        assert question is not None
        assert question.reply_markup is None
        assert "🤔 Which dir?" in question.text

    def test_callback_lookup_uses_short_id(self) -> None:
        import hashlib

        call_id = "call_ask_5"
        path = _session([_ask(call_id, self._QUESTIONS)])
        short_id = hashlib.sha256(call_id.encode()).hexdigest()[:12]

        assert _get_omp_question_option_label(path, short_id, 0, 0) == "Yes"
        assert _get_omp_question_option_label(path, short_id, 0, 1) == "No"
        assert _get_omp_question_option_label(path, "deadbeef", 0, 0) is None


class TestOmpTailReaderErrors:
    """Failed omp turns surface provider errors."""

    @staticmethod
    def _failed_session(error_message: str, timestamp: float = 2_000) -> Path:
        return _session(
            [
                {
                    "type": "message",
                    "id": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [],
                        "stopReason": "error",
                        "errorMessage": error_message,
                        "timestamp": timestamp,
                    },
                }
            ]
        )

    def test_error_message_is_returned(self) -> None:
        path = self._failed_session("403 You've reached your usage limit")
        assert (
            OmpTailReader(path).read_new_error()
            == "403 You've reached your usage limit"
        )

    def test_after_ms_filters_stale_failure(self) -> None:
        path = self._failed_session("old failure", timestamp=1_000)
        assert OmpTailReader(path).read_new_error(after_ms=2_000) is None

    def test_completed_turn_is_not_an_error(self) -> None:
        path = _session([_assistant("a1", [_text("fine")])])
        assert OmpTailReader(path).read_new_error() is None

    def test_provider_error_detection_classifies_quota(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = self._failed_session("403 usage limit for this billing cycle")
        monkeypatch.setattr(
            adapter_module,
            "_structured_transcript",
            lambda _project, _agent=None: (path, "omp-session"),
        )
        quota, timeout = _detect_provider_errors_for("proj", 1_000, [])
        assert "usage limit" in (quota or "")
        assert timeout is None

    def test_provider_error_detection_classifies_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = self._failed_session("Request exceeded the 900-second timeout limit")
        monkeypatch.setattr(
            adapter_module,
            "_structured_transcript",
            lambda _project, _agent=None: (path, "omp-session"),
        )
        quota, timeout = _detect_provider_errors_for("proj", 1_000, [])
        assert quota is None
        assert "900-second" in (timeout or "")


class TestTranscriptDispatch:
    """Kimi wire and omp session transcripts share one dispatch layer."""

    def test_prefers_agent_own_kind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        omp = Path("/tmp/omp-session.jsonl")
        wire = Path("/tmp/wire.jsonl")
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda _p: omp)
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda _p: wire)

        assert _structured_transcript("proj", "omp") == (omp, "omp-session")
        assert _structured_transcript("proj", "kimi") == (wire, "kimi-wire")

    def test_falls_back_to_other_kind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A session without a recorded agent still resolves by format."""
        wire = Path("/tmp/wire.jsonl")
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda _p: None)
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda _p: wire)

        assert _structured_transcript("proj", "omp") == (wire, "kimi-wire")

    def test_none_when_nothing_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda _p: None)
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda _p: None)
        assert _structured_transcript("proj", "omp") == (None, "none")

    def test_state_detection_uses_omp_reader(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = _session([_user("hi")])
        monkeypatch.setattr(adapter_module, "_find_omp_session_path", lambda _p: path)
        monkeypatch.setattr(adapter_module, "_find_kimi_wire_path", lambda _p: None)
        adapter_module._omp_state_readers.clear()

        assert _detect_wire_state("proj", "omp") == AgentState.WORKING

        _append(path, [_assistant("a1", [_text("Done.")])])
        assert _detect_wire_state("proj", "omp") == AgentState.IDLE

    def test_dispatch_helpers_route_by_kind(self) -> None:
        path = _session([_user("hi"), _assistant("a1", [_text("hello")])])
        adapter_module._omp_readers.clear()
        assert _extract_transcript_text(path, "omp-session") == ["hello"]

        ask_path = _session([_ask("call_9", [{"id": "q", "question": "Go?"}])])
        adapter_module._omp_readers.clear()
        question = _extract_transcript_pending_question(ask_path, "omp-session")
        assert question is not None and "Go?" in question.text

    def test_drop_caches_evicts_omp_readers(self) -> None:
        path = _session([_user("hi"), _assistant("a1", [_text("hello")])])
        adapter_module._omp_readers.clear()
        assert _extract_omp_text(path) == ["hello"]
        assert str(path) in adapter_module._omp_readers

        _drop_transcript_caches("proj", path)
        assert str(path) not in adapter_module._omp_readers


class TestIncrementalReadTornLines:
    """A torn final line (writer mid-append) must not be lost forever."""

    def test_torn_final_line_survives_until_complete(self, tmp_path: Path) -> None:
        path = tmp_path / "session.jsonl"
        path.write_text(_TITLE_SLOT + "\n")
        reader = OmpTailReader(path)

        user_line = json.dumps(_user("hi")) + "\n"
        assistant_raw = json.dumps(_assistant("a1", [_text("hello")]))
        cut = len(assistant_raw) // 2
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(user_line)
            handle.write(assistant_raw[:cut])  # torn mid-append

        # The torn tail must not be consumed yet.
        events = reader._read_new_events()
        assert [e["id"] for e in events if e.get("type") == "message"] == ["u1"]

        # Completing the line (with its newline) yields it on the next read.
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(assistant_raw[cut:] + "\n")
        events = reader._read_new_events()
        assert [e["id"] for e in events if e.get("type") == "message"] == ["a1"]

    def test_complete_line_without_trailing_newline_is_consumed(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "session.jsonl"
        path.write_text(_TITLE_SLOT + "\n" + json.dumps(_user("hi")))
        reader = OmpTailReader(path)
        events = reader._read_new_events()
        assert [e["id"] for e in events if e.get("type") == "message"] == ["u1"]
