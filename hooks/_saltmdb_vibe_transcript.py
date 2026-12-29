"""Synthetic transcript projection, sentinel sanitizing, and compaction for Mistral Vibe.

Uses ``_saltmdb_vibe_events`` and ``_saltmdb_vibe_files`` only (standard library only).
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from _saltmdb_vibe_events import RISKY_MAPPED_TOOLS, Event, as_str
from _saltmdb_vibe_files import append_line, atomic_write_bytes, read_regular_bytes

MAX_STRING_CHARS = 100_000
TRANSCRIPT_MAX_BYTES = 16 * 1024 * 1024
TRANSCRIPT_KEEP_BYTES = 8 * 1024 * 1024

_SENTINEL_RE = re.compile(r"(saltmdb-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*?)-prompt")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def sanitize_text(text: str) -> str:
    return _SENTINEL_RE.sub(r"\1-quoted", text)[:MAX_STRING_CHARS]


def _extract_seen_ids(output_text: str) -> list[str]:
    seen: dict[str, None] = {}
    for match in _UUID_RE.finditer(output_text):
        seen.setdefault(match.group(0).lower(), None)
    return list(seen)


def _is_search_tool_use_block(block: object) -> bool:
    if not isinstance(block, dict):
        return False
    return block.get("type") == "tool_use" and block.get("name") == "mcp__saltmdb__search_memory"


def _is_search_memory_record(line: bytes) -> bool:
    if b"search_memory" not in line:
        return False
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return False
    if not isinstance(record, dict) or record.get("type") != "assistant":
        return False
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return False
    return any(_is_search_tool_use_block(block) for block in content)


def _find_first_search_line(lines: list[bytes]) -> bytes | None:
    for line in lines:
        if _is_search_memory_record(line):
            return line
    return None


def _tail_lines(lines: list[bytes], budget: int) -> list[bytes]:
    kept: list[bytes] = []
    used = 0
    for line in reversed(lines):
        if used + len(line) > budget and kept:
            break
        kept.append(line)
        used += len(line)
    kept.reverse()
    return kept


def _needs_compaction(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > TRANSCRIPT_MAX_BYTES


def compact_transcript_if_needed(path: Path) -> None:
    if not _needs_compaction(path):
        return
    raw = read_regular_bytes(path)
    if raw is None:
        return
    lines = raw.splitlines(keepends=True)
    first_search = _find_first_search_line(lines)
    kept = _tail_lines(lines, TRANSCRIPT_KEEP_BYTES)
    if first_search is not None and first_search not in kept:
        kept.insert(0, first_search)
    atomic_write_bytes(path, b"".join(kept))


def _log_event_input(payload: dict[str, Any]) -> dict[str, str]:
    raw_in = payload.get("tool_input")
    if not isinstance(raw_in, dict):
        return {}
    result: dict[str, str] = {}
    for key in ("event_type", "error_code"):
        value = raw_in.get(key)
        if isinstance(value, str):
            result[key] = sanitize_text(value)
    return result


def _project_post_tool(event: Event) -> dict[str, Any] | None:
    if event.is_ok_saltmdb:
        tool_in = _log_event_input(event.payload) if event.saltmdb_tool == "log_event" else {}
        output_text = as_str(event.payload.get("tool_output_text"))
        return {
            "type": "assistant",
            "message": {
                "content": [{"type": "tool_use", "name": event.mapped_tool, "input": tool_in}]
            },
            "seen_ids": _extract_seen_ids(output_text),
        }
    if event.mapped_tool in RISKY_MAPPED_TOOLS:
        return {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": event.mapped_tool, "input": {}}]},
        }
    return None


def _record_for_event(event: Event) -> dict[str, Any] | None:
    if event.name == "pre_agent":
        return {"type": "user", "content": sanitize_text(as_str(event.payload.get("prompt")))}
    if event.name == "post_tool":
        return _project_post_tool(event)
    if event.name == "post_agent":
        text = sanitize_text(as_str(event.payload.get("response_text")))
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    return None


def append_event_transcript(transcript_path: Path, event: Event) -> None:
    record = _record_for_event(event)
    if record is not None:
        append_line(transcript_path, record)
        compact_transcript_if_needed(transcript_path)


def append_feedback_line(transcript_path: Path, reason: str) -> None:
    append_line(transcript_path, {"type": "user", "content": f"Stop hook feedback: {reason}"})
    compact_transcript_if_needed(transcript_path)
