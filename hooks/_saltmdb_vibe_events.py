"""Shared event model and tool-name mapping for the Mistral Vibe SALTMDB hook adapter.

Leaf module (standard library only): defines the immutable ``Event`` value passed through the
transcript, capture, and script-runner modules, plus payload string/tool helpers.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

SALTMDB_DIR = ".saltmdb"
_SALTMDB_PREFIX = "mcp_saltmdb."
RISKY_MAPPED_TOOLS = frozenset({"Bash", "Write", "Edit"})
_TOOL_NAME_MAP = {
    "file_system.bash": "Bash",
    "process.start": "Bash",
    "file_system.write_file": "Write",
    "file_system.edit": "Edit",
    "file_system.read_file": "Read",
}
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")


@dataclass(frozen=True)
class Event:
    """Normalized representation of one incoming Mistral Vibe hook event."""

    name: str
    session_id: str
    is_subagent: bool
    raw_tool: str
    mapped_tool: str
    saltmdb_tool: str | None
    is_ok_saltmdb: bool
    payload: dict[str, Any]


def as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def valid_session_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if value in (".", ".."):
        return False
    return bool(_SESSION_ID_RE.fullmatch(value))


def saltmdb_tool_name(raw_tool: str) -> str | None:
    if raw_tool.startswith(_SALTMDB_PREFIX) and len(raw_tool) > len(_SALTMDB_PREFIX):
        return raw_tool[len(_SALTMDB_PREFIX) :]
    return None


def map_tool_name(raw_tool: str) -> str:
    mapped = _TOOL_NAME_MAP.get(raw_tool)
    if mapped is not None:
        return mapped
    if raw_tool.startswith("mcp_") and "." in raw_tool:
        server, tool = raw_tool[4:].split(".", 1)
        if server and tool:
            return f"mcp__{server}__{tool}"
    return raw_tool


def is_successful_saltmdb(payload: dict[str, Any], raw_tool: str) -> bool:
    if saltmdb_tool_name(raw_tool) is None:
        return False
    if payload.get("tool_status") != "success":
        return False
    output = as_str(payload.get("tool_output_text"))
    try:
        parsed = json.loads(output)
    except (ValueError, RecursionError):
        return False
    return isinstance(parsed, dict) and parsed.get("status") == "ok"


def resolve_sessions(payload: dict[str, Any]) -> tuple[str, bool] | None:
    parent_id = payload.get("parent_session_id")
    if parent_id is not None:
        return (parent_id, True) if valid_session_id(parent_id) else None
    session_id = payload.get("session_id")
    return (session_id, False) if valid_session_id(session_id) else None


def build_event(payload: dict[str, Any]) -> Event | None:
    name = as_str(payload.get("hook_event_name"))
    resolved = resolve_sessions(payload)
    if not name or resolved is None:
        return None
    session_id, is_subagent = resolved
    raw_tool = as_str(payload.get("tool_name"))
    return Event(
        name=name,
        session_id=session_id,
        is_subagent=is_subagent,
        raw_tool=raw_tool,
        mapped_tool=map_tool_name(raw_tool),
        saltmdb_tool=saltmdb_tool_name(raw_tool),
        is_ok_saltmdb=is_successful_saltmdb(payload, raw_tool),
        payload=payload,
    )
