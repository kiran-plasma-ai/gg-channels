"""Tests for WireTailReader incremental wire file reader."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import ggchannels.telegram.adapter
from ggchannels.telegram.adapter import (
    WireQuotaReader,
    WireTailReader,
    WireTailStateReader,
    _detect_wire_state,
    _extract_kimi_wire_text,
    _get_question_option_label,
    _get_wire_reader,
)


class TestWireTailReader:
    """Test WireTailReader incremental reading and deduplication."""

    def _make_wire_file(self, events: list[dict]) -> Path:
        """Create a temporary wire.jsonl file with given events."""
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with open(fd, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
        return Path(path)

    def test_empty_file_returns_empty(self) -> None:
        """Reading an empty file should return empty list."""
        path = self._make_wire_file([])
        reader = WireTailReader(path)
        assert reader.read() == []

    def test_reads_assistant_text(self) -> None:
        """Should extract assistant text from finalized message."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Hi there!"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["Hi there!"]

    def test_second_read_returns_empty_if_no_new_content(self) -> None:
        """Second read without new data should return empty."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Hi there!"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        assert reader.read() == ["Hi there!"]
        assert reader.read() == []

    def test_reads_new_appended_content(self) -> None:
        """Should read newly appended content on second read."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "First"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        assert reader.read() == ["First"]

        # Append new turn
        with open(path, "a") as f:
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "again"}],
                        },
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Second"}],
                        },
                    }
                )
                + "\n"
            )

        assert reader.read() == ["Second"]

    def test_prefers_finalized_over_live_parts(self) -> None:
        """Should prefer finalized assistant messages over live generation chunks."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "text", "text": "Li"},
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "text", "text": "ve"},
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Finalized"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["Finalized"]

    def test_falls_back_to_live_parts_when_no_finalized(self) -> None:
        """Should fall back to live parts when no finalized message exists."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "text", "text": "Live"},
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "text", "text": " text"},
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["Live", " text"]

    def test_deduplicates_same_content(self) -> None:
        """Should return empty if content hash hasn't changed."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Same"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        assert reader.read() == ["Same"]
        # Re-read same file — should dedup
        assert reader.read() == []

    def test_detects_file_truncation(self) -> None:
        """Should detect when file is truncated and reset."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Original"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        assert reader.read() == ["Original"]

        # Truncate file and write new content
        with open(path, "w") as f:
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "new"}],
                        },
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Truncated"}],
                        },
                    }
                )
                + "\n"
            )

        result = reader.read()
        assert result == ["Truncated"]

    def test_skips_malformed_lines(self) -> None:
        """Should skip malformed JSON lines gracefully."""
        fd, path_str = tempfile.mkstemp(suffix=".jsonl")
        with open(fd, "w") as f:
            f.write(
                '{"type": "context.append_message", "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]}}\n'
            )
            f.write("not json\n")
            f.write(
                '{"type": "context.append_message", "message": {"role": "assistant", "content": [{"type": "text", "text": "Good"}]}}\n'
            )
        path = Path(path_str)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["Good"]

    def test_position_tracks_end_of_file(self) -> None:
        """Position should track end of file after reading."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Hi"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        reader.read()
        assert reader._position > 0

    def test_only_returns_after_last_user_message(self) -> None:
        """Should only return assistant text after the last user message."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "first"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Old"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "second"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "New"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["New"]

    def test_no_user_message_returns_all_visible(self) -> None:
        """If no user message exists, should return all assistant text."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "No user"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["No user"]

    def test_empty_assistant_content_returns_empty(self) -> None:
        """Should return empty if assistant content is empty."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {"role": "assistant", "content": []},
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        assert reader.read() == []

    def test_multiple_finalized_text_parts(self) -> None:
        """Should collect all text parts from assistant content."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Part one. "},
                        {"type": "text", "text": "Part two."},
                    ],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["Part one. ", "Part two."]

    def test_content_hash_changes_with_new_text(self) -> None:
        """Content hash should change when new text is appended."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "First"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        reader.read()
        old_hash = reader._last_returned_hash

        # Append new response
        with open(path, "a") as f:
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "again"}],
                        },
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Second"}],
                        },
                    }
                )
                + "\n"
            )

        reader.read()
        assert reader._last_returned_hash != old_hash

    def test_file_disappeared_returns_empty(self) -> None:
        """If file is deleted, should return empty and handle gracefully."""
        path = self._make_wire_file(
            [
                {
                    "type": "context.append_message",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Hi"}],
                    },
                },
            ]
        )
        reader = WireTailReader(path)
        reader.read()
        path.unlink()
        assert reader.read() == []

    def test_get_wire_reader_caches_instance(self) -> None:
        """_get_wire_reader should return the same instance for same path."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Hi"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader1 = _get_wire_reader(path)
        reader2 = _get_wire_reader(path)
        assert reader1 is reader2

    def test_extract_kimi_wire_text_integration(self) -> None:
        """_extract_kimi_wire_text should work through the cache."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Integration test"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        result = _extract_kimi_wire_text(path)
        assert result == ["Integration test"]
        # Second call should return empty (already read)
        assert _extract_kimi_wire_text(path) == []

    def test_prunes_old_events_after_extraction(self) -> None:
        """Should prune events before last user message to prevent memory leak."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "first"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Old response"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "second"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "New response"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["New response"]
        # After pruning, only events from the last user message onward remain
        assert len(reader._events) == 2  # user + assistant
        # The old user and assistant events should be gone
        assert all(
            event.get("message", {}).get("content", [{}])[0].get("text") != "first"
            for event in reader._events
        )

    def test_pruning_preserves_correct_extraction(self) -> None:
        """After pruning, subsequent reads should still work correctly."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "first"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Old"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        assert reader.read() == ["Old"]
        assert len(reader._events) <= 2

        # Append a new turn
        with open(path, "a") as f:
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "second"}],
                        },
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "New"}],
                        },
                    }
                )
                + "\n"
            )

        result = reader.read()
        assert result == ["New"]

    def test_ignores_system_reminder_pseudo_user_messages(self) -> None:
        """System-reminder pseudo-messages should not reset response window."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "real user question"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "text", "text": "Real answer"},
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "<system-reminder>\nThe TodoList tool has not been updated",
                        }
                    ],
                },
            },
            {"type": "context.append_loop_event", "event": {"type": "step.begin"}},
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "think", "text": "thinking"},
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        # Should still extract the real answer, not reset to empty because of system reminder
        assert result == ["Real answer"]

    def test_system_reminder_followed_by_real_response(self) -> None:
        """If agent produces text after a system reminder, still extract it."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "real user question"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "<system-reminder>\nsomething"}
                    ],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "text", "text": "Answer after reminder"},
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["Answer after reminder"]

    def test_turn_prompt_resets_response_window(self) -> None:
        """turn.prompt should be treated as a real user message boundary."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "first question"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "text", "text": "Old answer"},
                },
            },
            {
                "type": "turn.prompt",
                "input": [{"type": "text", "text": "second question"}],
                "origin": {"kind": "user"},
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "text", "text": "New answer"},
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["New answer"]

    def test_turn_prompt_skips_system_reminder(self) -> None:
        """turn.prompt with system-reminder text should not reset response window."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "real question"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "part": {"type": "text", "text": "Real answer"},
                },
            },
            {
                "type": "turn.prompt",
                "input": [{"type": "text", "text": "<system-reminder>\nSomething"}],
                "origin": {"kind": "user"},
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        result = reader.read()
        assert result == ["Real answer"]

    def test_compaction_system_message_does_not_reset_window(self) -> None:
        """Compaction output injected as a <system> user message is ignored."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "First answer"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "<system>Previous context has been compacted. Here is the compaction output:</system>",
                        },
                        {
                            "type": "text",
                            "text": "<current_focus>keep working</current_focus>",
                        },
                    ],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Second answer"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        # The compaction pseudo-message is ignored, so the response window still
        # starts from the real user message. Both assistant replies are returned;
        # in normal polling the first one is already deduped.
        assert reader.read() == ["First answer", "Second answer"]

    def test_truncation_preserves_dedup(self) -> None:
        """A rewritten wire file with already-seen content must not be re-sent."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Original"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        assert reader.read() == ["Original"]

        # Simulate compaction/rotation: rewrite the same content from scratch.
        with open(path, "w") as f:
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "hello"}],
                        },
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "context.append_message",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Original"}],
                        },
                    }
                )
                + "\n"
            )

        assert reader.read() == []


class TestWireTailStateReader:
    """Test WireTailStateReader incremental state detection."""

    def _make_wire_file(self, events: list[dict]) -> Path:
        """Create a temporary wire.jsonl file with given events."""
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with open(fd, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
        return Path(path)

    def test_idle_when_no_steps(self) -> None:
        """Should return False when there are no open steps."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailStateReader(path)
        assert reader.is_working() is False

    def test_working_with_open_step(self) -> None:
        """Should return True when a step.begin has no matching step.end."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {"type": "step.begin", "uuid": "step-1"},
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailStateReader(path)
        assert reader.is_working() is True

    def test_idle_after_step_end(self) -> None:
        """Should return False after step.end closes the step."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {"type": "step.begin", "uuid": "step-1"},
            },
            {
                "type": "context.append_loop_event",
                "event": {"type": "step.end", "uuid": "step-1"},
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailStateReader(path)
        assert reader.is_working() is False

    def test_incremental_state_detection(self) -> None:
        """Should detect state changes from appended events."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailStateReader(path)
        assert reader.is_working() is False

        # Append a step begin
        with open(path, "a") as f:
            f.write(
                json.dumps(
                    {
                        "type": "context.append_loop_event",
                        "event": {"type": "step.begin", "uuid": "step-1"},
                    }
                )
                + "\n"
            )

        assert reader.is_working() is True

        # Append step end
        with open(path, "a") as f:
            f.write(
                json.dumps(
                    {
                        "type": "context.append_loop_event",
                        "event": {"type": "step.end", "uuid": "step-1"},
                    }
                )
                + "\n"
            )

        assert reader.is_working() is False

    def test_multiple_open_steps(self) -> None:
        """Should return True if any step is still open."""
        events = [
            {
                "type": "context.append_loop_event",
                "event": {"type": "step.begin", "uuid": "step-1"},
            },
            {
                "type": "context.append_loop_event",
                "event": {"type": "step.begin", "uuid": "step-2"},
            },
            {
                "type": "context.append_loop_event",
                "event": {"type": "step.end", "uuid": "step-1"},
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailStateReader(path)
        assert reader.is_working() is True

    def test_truncation_resets_state(self) -> None:
        """Should reset and re-detect state when file is truncated."""
        events = [
            {
                "type": "context.append_loop_event",
                "event": {"type": "step.begin", "uuid": "step-1"},
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailStateReader(path)
        assert reader.is_working() is True

        # Truncate to empty
        with open(path, "w"):
            pass

        assert reader.is_working() is False

    def test_window_size_limits_memory(self) -> None:
        """Should only keep the last WINDOW_SIZE events."""
        fd, path_str = tempfile.mkstemp(suffix=".jsonl")
        with open(fd, "w") as f:
            for i in range(150):
                f.write(
                    json.dumps(
                        {
                            "type": "context.append_loop_event",
                            "event": {"type": "step.begin", "uuid": f"step-{i}"},
                        }
                    )
                    + "\n"
                )
        path = Path(path_str)
        reader = WireTailStateReader(path)
        reader.is_working()
        assert len(reader._recent_events) == 100

    def test_detect_wire_state_returns_idle(self) -> None:
        """_detect_wire_state should return IDLE for a project with no open steps."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
        ]
        path = self._make_wire_file(events)

        # Temporarily monkey-patch the wire path finder
        original_find = ggchannels.telegram.adapter._find_kimi_wire_path
        try:
            ggchannels.telegram.adapter._find_kimi_wire_path = lambda project: path
            from ggchannels.core import AgentState

            assert _detect_wire_state("test-project") == AgentState.IDLE
        finally:
            ggchannels.telegram.adapter._find_kimi_wire_path = original_find

    def test_detect_wire_state_returns_working(self) -> None:
        """_detect_wire_state should return WORKING for a project with open step."""
        events = [
            {
                "type": "context.append_loop_event",
                "event": {"type": "step.begin", "uuid": "step-1"},
            },
        ]
        path = self._make_wire_file(events)

        original_find = ggchannels.telegram.adapter._find_kimi_wire_path
        try:
            ggchannels.telegram.adapter._find_kimi_wire_path = lambda project: path
            from ggchannels.core import AgentState

            assert _detect_wire_state("test-project") == AgentState.WORKING
        finally:
            ggchannels.telegram.adapter._find_kimi_wire_path = original_find

    def test_extracts_ask_user_question(self) -> None:
        """Should extract AskUserQuestion tool calls as formatted text with keyboard."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-1",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {
                                "header": "Next step",
                                "question": "What should I improve?",
                                "options": [
                                    {"label": "SEO", "description": "Structured data"},
                                    {
                                        "label": "Mobile",
                                        "description": "Responsive layout",
                                    },
                                ],
                            }
                        ]
                    },
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        question = reader.read_pending_question()
        assert question is not None
        assert "What should I improve?" in question.text
        assert "SEO" in question.text
        assert "Mobile" in question.text
        assert question.reply_markup is not None
        assert len(question.reply_markup.inline_keyboard) == 1
        assert len(question.reply_markup.inline_keyboard[0]) == 2

    def test_question_not_returned_twice(self) -> None:
        """AskUserQuestion should be returned only once."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-1",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {"question": "What next?", "options": [{"label": "Yes"}]}
                        ]
                    },
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        q1 = reader.read_pending_question()
        assert q1 is not None
        assert "What next?" in q1.text
        assert reader.read_pending_question() is None

    def test_read_pending_question(self) -> None:
        """read_pending_question returns latest unanswered question."""
        events = [
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-old",
                    "toolCallId": "q-old",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {"question": "Old?", "options": [{"label": "Old"}]}
                        ]
                    },
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.result",
                    "toolCallId": "q-old",
                    "result": {"output": "yes"},
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-new",
                    "toolCallId": "q-new",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {"question": "New?", "options": [{"label": "New"}]}
                        ]
                    },
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        q = reader.read_pending_question()
        assert q is not None
        assert "New?" in q.text
        assert "Old?" not in q.text

    def test_read_pending_question_none_when_answered(self) -> None:
        """read_pending_question returns None when latest question is answered."""
        events = [
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-1",
                    "toolCallId": "q-1",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {"question": "What?", "options": [{"label": "Yes"}]}
                        ]
                    },
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.result",
                    "toolCallId": "q-1",
                    "result": {"output": "ok"},
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        assert reader.read_pending_question() is None

    def test_read_pending_question_answered_with_distinct_uuids(self) -> None:
        """kimi-code uses different uuid and toolCallId for the same call.

        The question event carries uuid=<question-uuid> and
        toolCallId=call_00_...; its answer's tool.result references the
        question via parentUuid. Regression: an answered question must not be
        re-returned as pending after a restart just because the recorded
        answer id (toolCallId) differs from the question's uuid.
        """
        events = [
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "b2dbc476-6d31-4c8d-bd66-d19fa700ff2c",
                    "toolCallId": "call_00_f6QAHHvMFJinWYvIIUTN3300",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {
                                "question": "Should one pricing card be highlighted?",
                                "options": [{"label": "No highlight"}],
                            }
                        ]
                    },
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.result",
                    "parentUuid": "b2dbc476-6d31-4c8d-bd66-d19fa700ff2c",
                    "toolCallId": "call_00_f6QAHHvMFJinWYvIIUTN3300",
                    "result": {"output": "yes"},
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        assert reader.read_pending_question() is None

    def test_pending_question_after_restart_not_resurrected(self) -> None:
        """A fresh reader (simulating a bot restart) must not re-send an answered question.

        Regression: before, the answered set only recorded toolCallId while the
        pending check compared uuid, so every process restart re-delivered the
        last answered question.
        """
        question_call = {
            "type": "context.append_loop_event",
            "event": {
                "type": "tool.call",
                "uuid": "9cca2e52-80b8-4e71-9550-b05cc5a0b054",
                "toolCallId": "call_00_Kn1LW9CkeuQ2H63u2lmt4749",
                "name": "AskUserQuestion",
                "args": {
                    "questions": [
                        {
                            "question": "Placement?",
                            "options": [{"label": "Homepage strip"}],
                        }
                    ]
                },
            },
        }
        answer_result = {
            "type": "context.append_loop_event",
            "event": {
                "type": "tool.result",
                "parentUuid": "9cca2e52-80b8-4e71-9550-b05cc5a0b054",
                "toolCallId": "call_00_Kn1LW9CkeuQ2H63u2lmt4749",
                "result": {"output": "Homepage strip"},
            },
        }
        # Stage 1: question delivered while still pending (no answer yet).
        path = self._make_wire_file([question_call])
        reader = WireTailReader(path)
        q = reader.read_pending_question()
        assert q is not None  # delivered to the user, awaiting their click

        # Stage 2: the answer lands in the wire.
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(answer_result) + "\n")

        # Simulated restart: a brand-new reader on the full file must NOT
        # re-deliver the now-answered question.
        fresh = WireTailReader(path)
        assert fresh.read_pending_question() is None

    def test_optionless_question_returns_plain_text(self) -> None:
        """An AskUserQuestion with no options should still be sent as text."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-1",
                    "name": "AskUserQuestion",
                    "args": {"questions": [{"question": "What next?", "options": []}]},
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        question = reader.read_pending_question()
        assert question is not None
        assert "What next?" in question.text
        assert question.reply_markup is None

    def test_long_button_text_truncated(self) -> None:
        """Button text longer than 64 characters should be truncated."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-1",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {
                                "question": "Pick?",
                                "options": [{"label": "A", "description": "x" * 100}],
                            }
                        ]
                    },
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        question = reader.read_pending_question()
        assert question is not None
        button = question.reply_markup.inline_keyboard[0][0]
        assert len(button.text) == 64

    def test_multi_question_callback_data(self) -> None:
        """Callback data should encode both question and option indices."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-1",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {"question": "Q0?", "options": [{"label": "A0"}]},
                            {
                                "question": "Q1?",
                                "options": [{"label": "A1"}, {"label": "A2"}],
                            },
                        ]
                    },
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        question = reader.read_pending_question()
        assert question is not None
        keyboard = question.reply_markup.inline_keyboard
        assert len(keyboard) == 2
        parts00 = keyboard[0][0].callback_data.split(":")
        assert parts00[2] == "0" and parts00[3] == "0"
        parts10 = keyboard[1][0].callback_data.split(":")
        assert parts10[2] == "1" and parts10[3] == "0"
        parts11 = keyboard[1][1].callback_data.split(":")
        assert parts11[2] == "1" and parts11[3] == "1"

    def test_callback_lookup_uses_short_id(self) -> None:
        """_get_question_option_label should resolve the stable short hash."""
        events = [
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-1",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {
                                "question": "Pick?",
                                "options": [{"label": "Yes"}, {"label": "No"}],
                            }
                        ]
                    },
                },
            },
        ]
        path = self._make_wire_file(events)
        reader = WireTailReader(path)
        question = reader.read_pending_question()
        assert question is not None
        parts = question.reply_markup.inline_keyboard[0][1].callback_data.split(":")
        short_id, qidx, idx = parts[1], int(parts[2]), int(parts[3])
        assert _get_question_option_label(path, short_id, qidx, idx) == "No"

    def test_callback_lookup_does_not_mutate_production_reader(self) -> None:
        """Callback lookup with a fresh reader must not advance the cached reader."""
        events = [
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "tool.call",
                    "uuid": "q-1",
                    "name": "AskUserQuestion",
                    "args": {
                        "questions": [
                            {"question": "Pick?", "options": [{"label": "Yes"}]}
                        ]
                    },
                },
            },
        ]
        path = self._make_wire_file(events)
        cached = _get_wire_reader(path)
        question = cached.read_pending_question()
        assert question is not None
        position_before = cached._position
        parts = question.reply_markup.inline_keyboard[0][0].callback_data.split(":")
        _get_question_option_label(path, parts[1], int(parts[2]), int(parts[3]))
        assert cached._position == position_before


def _turn_ended(
    reason: str, *, code: str = "", message: str = "", time_ms: int = 0
) -> dict:
    """Build a turn.ended wire event."""
    ev: dict = {"type": "turn.ended", "agentId": "main", "reason": reason}
    if time_ms:
        ev["time"] = time_ms
    if code or message:
        err: dict = {"code": code, "message": message}
        if code:
            err["details"] = {"statusCode": 403, "requestId": None}
        ev["error"] = err
    return ev


class TestWireQuotaReader:
    """WireQuotaReader reports only fresh, real quota failures."""

    def _make_wire_file(self, events: list[dict]) -> Path:
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with open(fd, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")
        return Path(path)

    def test_detects_quota_failed_turn(self) -> None:
        """A failed turn with a provider quota error is reported."""
        after = 1_000_000_000_000
        events = [
            _turn_ended(
                "failed",
                code="provider.auth_error",
                message="403 You've reached your weekly (7-day) usage limit. "
                "Your quota will reset when the current 7-day window ends.",
                time_ms=after + 5000,
            )
        ]
        path = self._make_wire_file(events)
        reader = WireQuotaReader(path)
        err = reader.read_new_quota_failure(after_ms=after)
        assert err is not None
        assert "usage limit" in err

    def test_completed_turn_not_reported(self) -> None:
        """A completed turn (e.g. after a model switch) is not a quota failure."""
        after = 1_000_000_000_000
        events = [
            _turn_ended("completed", time_ms=after + 5000),
        ]
        path = self._make_wire_file(events)
        reader = WireQuotaReader(path)
        assert reader.read_new_quota_failure(after_ms=after) is None

    def test_stale_failure_ignored(self) -> None:
        """Failures older than the pending message are not re-reported."""
        after = 1_000_000_000_000
        events = [
            _turn_ended(
                "failed",
                code="provider.auth_error",
                message="403 You've reached your weekly usage limit.",
                time_ms=after - 60000,
            )
        ]
        path = self._make_wire_file(events)
        reader = WireQuotaReader(path)
        assert reader.read_new_quota_failure(after_ms=after) is None

    def test_non_quota_failure_ignored(self) -> None:
        """A failed turn without a provider quota code is not reported."""
        after = 1_000_000_000_000
        events = [
            _turn_ended(
                "failed",
                code="provider.api_error",
                message="Connection reset by peer",
                time_ms=after + 5000,
            )
        ]
        path = self._make_wire_file(events)
        reader = WireQuotaReader(path)
        assert reader.read_new_quota_failure(after_ms=after) is None

    def test_reports_only_new_events(self) -> None:
        """Once consumed, the same failure is not reported a second time."""
        after = 1_000_000_000_000
        events = [
            _turn_ended(
                "failed",
                code="provider.auth_error",
                message="403 You've reached your weekly usage limit.",
                time_ms=after + 5000,
            )
        ]
        path = self._make_wire_file(events)
        reader = WireQuotaReader(path)
        assert reader.read_new_quota_failure(after_ms=after) is not None
        assert reader.read_new_quota_failure(after_ms=after) is None

    def test_failure_appended_after_read_is_seen(self) -> None:
        """A quota failure landing after the previous check is detected."""
        after = 1_000_000_000_000
        path = self._make_wire_file([_turn_ended("completed", time_ms=after + 1000)])
        reader = WireQuotaReader(path)
        assert reader.read_new_quota_failure(after_ms=after) is None

        with open(path, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    _turn_ended(
                        "failed",
                        code="provider.auth_error",
                        message="403 usage limit reached",
                        time_ms=after + 9000,
                    )
                )
                + "\n"
            )
        err = reader.read_new_quota_failure(after_ms=after)
        assert err is not None
