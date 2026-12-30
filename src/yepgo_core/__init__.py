"""Shared lightweight coding agent core for YepGo CLI and Desktop."""
from .engine import AgentEngine, AgentFault, StreamTruncatedError, TurnResult
from .prompt import build_system_prompt, format_project_identity
from .session import SessionStore, compact_messages_threshold, estimate_tokens
from .tools_core import CoreToolkit, FileReadCache
from .tools_registry import CORE_EDIT_NAMES, CORE_READ_NAMES, ToolRegistry, tool_group
from .transport import ConnectionPool, get_connection_pool, open_pooled_model

__all__ = [
    "AgentEngine",
    "AgentFault",
    "CORE_EDIT_NAMES",
    "CORE_READ_NAMES",
    "ConnectionPool",
    "CoreToolkit",
    "FileReadCache",
    "SessionStore",
    "StreamTruncatedError",
    "ToolRegistry",
    "TurnResult",
    "build_system_prompt",
    "compact_messages_threshold",
    "estimate_tokens",
    "format_project_identity",
    "get_connection_pool",
    "open_pooled_model",
    "tool_group",
]
