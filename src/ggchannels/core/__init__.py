"""ggchannels core - formatters and deduplication."""

from gg_core import (
    SessionError,
    SessionExists,
    list_sessions,
    start_session,
)
from gg_core.cleaning import TOOL_INDICATORS
from gg_core.core import (
    DEFAULT_AGENT,
    AgentState,
    CleanedLine,
    Deduplicator,
    LineType,
    capture_pane,
    detect_quota_error,
    detect_state,
    detect_state_from_lines,
    extract_agent_output,
    extract_since_last_input,
    get_dedup,
    get_latest_response,
    get_pane,
    infer_agent,
    infer_agent_from_window,
    is_idle_from_lines,
    is_working_from_lines,
    normalize_agent,
    recorded_agent,
    resolve_agent,
    send_keys,
    validate_project,
    window_agent_hint,
)

from .file_scanner import ScanError, scan_directory, scan_file
from .file_uploader import detect_created_files, format_file_list
from .formatters import format_for_telegram, format_for_voice, format_status
from .tmux import (
    capture_tmux,
    get_project_path,
    send_key_tmux,
    send_to_tmux,
    strip_ansi,
    tmux_session_exists,
)

__all__ = [
    # Agent (from gg-core)
    "DEFAULT_AGENT",
    "infer_agent",
    "infer_agent_from_window",
    "normalize_agent",
    "recorded_agent",
    "resolve_agent",
    "validate_project",
    "window_agent_hint",
    # Session management (from gg-core)
    "SessionError",
    "SessionExists",
    "list_sessions",
    "start_session",
    # Cleaning (from gg-core)
    "TOOL_INDICATORS",
    # Extraction (from gg-core)
    "AgentState",
    "CleanedLine",
    "LineType",
    "extract_agent_output",
    "extract_since_last_input",
    "get_latest_response",
    "detect_state",
    "detect_state_from_lines",
    "is_working_from_lines",
    "is_idle_from_lines",
    "detect_quota_error",
    # Tmux (from gg-core)
    "capture_pane",
    "get_pane",
    "send_keys",
    # Tmux wrappers (local, with error handling)
    "capture_tmux",
    "get_project_path",
    "send_key_tmux",
    "send_to_tmux",
    "strip_ansi",
    "tmux_session_exists",
    # Formatters
    "format_for_telegram",
    "format_for_voice",
    "format_status",
    # Deduplicator
    "Deduplicator",
    "get_dedup",
    # File scanner
    "ScanError",
    "scan_directory",
    "scan_file",
    # File uploader
    "detect_created_files",
    "format_file_list",
]
