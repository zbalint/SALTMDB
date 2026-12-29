"""Trace capture state, identity discovery, and daemon RPC flushing for Mistral Vibe.

Uses ``_saltmdb_vibe_events`` and ``_saltmdb_vibe_files`` only (standard library only).
Lazily loads ``saltmdb-stop-trace-capture.py`` by file path only when capture is enabled.
"""

from __future__ import annotations

import importlib.util
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from _saltmdb_vibe_events import SALTMDB_DIR, Event, as_str
from _saltmdb_vibe_files import atomic_write_bytes, log_error, read_regular_bytes

TURN_MAX_COUNT = 100
TURN_MAX_BYTES = 4 * 1024 * 1024
FLUSH_BUDGET_S = 10.0
SESSION_END_FLUSH_BUDGET_S = 1.0
MAX_PROC_DEPTH = 6

_CAPTURE_ON_VALUES = frozenset({"1", "true", "yes", "on"})
_TRACE_WRITE_TOOLS = frozenset(
    {"store_memory", "revise_memory", "supersede_memory", "consolidate_memories"}
)
_HOOKS_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class FlushContext:
    """Connection, identity, and deadline shared while flushing pending turns."""

    capture_mod: Any
    port: int
    token: str
    identity: dict[str, Any]
    session_id: str
    event_name: str
    deadline: float


def capture_enabled(environ: dict[str, str]) -> bool:
    return environ.get("SALTMDB_TRACE_CAPTURE_ENABLED", "").strip().lower() in _CAPTURE_ON_VALUES


def load_capture_module() -> Any:
    path = _HOOKS_DIR / "saltmdb-stop-trace-capture.py"
    spec = importlib.util.spec_from_file_location("_saltmdb_trace_capture_shared", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_turns(path: Path) -> list[dict[str, Any]]:
    raw = read_regular_bytes(path)
    if not raw:
        return []
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _exceeds_turn_caps(turns: list[dict[str, Any]]) -> bool:
    if len(turns) > TURN_MAX_COUNT:
        return True
    encoded = json.dumps(turns, separators=(",", ":")).encode("utf-8")
    return len(encoded) > TURN_MAX_BYTES


def trim_turns(turns: list[dict[str, Any]], home: Path, event_name: str) -> list[dict[str, Any]]:
    trimmed = list(turns)
    dropped = False
    while trimmed and _exceeds_turn_caps(trimmed):
        trimmed.pop(0)
        dropped = True
    if dropped:
        log_error(home, event_name, "TurnsTrimmed")
    return trimmed


def save_turns(path: Path, turns: list[dict[str, Any]]) -> None:
    if not turns:
        try:
            path.unlink()
        except OSError:
            pass
        return
    data = json.dumps(turns, separators=(",", ":")).encode("utf-8")
    atomic_write_bytes(path, data)


def _with_pre_agent_turn(
    turns: list[dict[str, Any]], payload: dict[str, Any]
) -> list[dict[str, Any]]:
    turn_id = as_str(payload.get("turn_id"))
    if not turn_id:
        return list(turns)
    entry = {
        "turn_id": turn_id,
        "prompt": as_str(payload.get("prompt")),
        "writes": [],
        "final": None,
    }
    return [*turns, entry]


def _can_record_write(turns: list[dict[str, Any]], event: Event, capture_mod: Any) -> bool:
    if not turns or capture_mod is None:
        return False
    if not event.is_ok_saltmdb or event.saltmdb_tool is None:
        return False
    return event.saltmdb_tool in _TRACE_WRITE_TOOLS


def _with_post_tool_writes(
    turns: list[dict[str, Any]], event: Event, capture_mod: Any
) -> list[dict[str, Any]]:
    if not _can_record_write(turns, event, capture_mod):
        return list(turns)
    assert event.saltmdb_tool is not None  # guaranteed by _can_record_write
    output_text = as_str(event.payload.get("tool_output_text"))
    ids = capture_mod._written_ids(event.saltmdb_tool, output_text)
    if not ids:
        return list(turns)
    updated = list(turns)
    last = dict(updated[-1])
    # A corrupt non-list value must keep failing here, before the transcript is written.
    last.setdefault("writes", []).extend([[event.saltmdb_tool, eid] for eid in ids])
    updated[-1] = last
    return updated


def _find_target_turn_index(turns: list[dict[str, Any]], turn_id: str) -> int:
    if turn_id:
        for idx in range(len(turns) - 1, -1, -1):
            if turns[idx].get("turn_id") == turn_id:
                return idx
    return len(turns) - 1


def update_turns_post_agent(
    turns: list[dict[str, Any]], payload: dict[str, Any]
) -> list[dict[str, Any]]:
    if not turns:
        return []
    idx = _find_target_turn_index(turns, as_str(payload.get("turn_id")))
    if turns[idx].get("final") is not None:
        return list(turns)
    updated = list(turns)
    target = dict(updated[idx])
    target["final"] = as_str(payload.get("response_text"))
    updated[idx] = target
    return updated


def record_turn_event(
    turns_path: Path, event: Event, home: Path, capture_mod: Any
) -> list[dict[str, Any]]:
    turns = load_turns(turns_path)
    if event.name == "pre_agent":
        turns = _with_pre_agent_turn(turns, event.payload)
    elif event.name == "post_tool":
        turns = _with_post_tool_writes(turns, event, capture_mod)
    elif event.name == "post_agent":
        turns = update_turns_post_agent(turns, event.payload)
    turns = trim_turns(turns, home, event.name)
    save_turns(turns_path, turns)
    return turns


def _proc_ppid(pid: int) -> int | None:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        fields = stat_text.rsplit(")", 1)[1].split()
        return int(fields[1])
    except (IndexError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _identity_fields_valid(info: dict[str, Any]) -> bool:
    if info.get("agent_id") != "vibe":
        return False
    if not _nonempty_str(info.get("agent_session_id")):
        return False
    return _nonempty_str(info.get("db_path"))


def _identity_valid(info: dict[str, Any], parent_pid: int) -> bool:
    if not _identity_fields_valid(info):
        return False
    adapter_pid = info.get("adapter_pid")
    if not _positive_int(adapter_pid):
        return False
    assert isinstance(adapter_pid, int)
    return _pid_alive(adapter_pid) and _proc_ppid(adapter_pid) == parent_pid


def _load_identity_file(home: Path, pid: int) -> dict[str, Any] | None:
    raw = read_regular_bytes(home / SALTMDB_DIR / f"copilot_adapter_{pid}.json")
    if not raw:
        return None
    try:
        info = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return info if isinstance(info, dict) else None


def find_identity(home: Path, start_pid: int) -> dict[str, Any] | None:
    pid: int | None = start_pid
    for _ in range(MAX_PROC_DEPTH):
        pid = _proc_ppid(pid) if pid is not None else None
        if pid is None or pid <= 1:
            return None
        info = _load_identity_file(home, pid)
        if info is not None and _identity_valid(info, pid):
            return info
    return None


def _call_ok(ctx: FlushContext, tool: str, kwargs: dict[str, Any]) -> bool:
    result = ctx.capture_mod.call_tool(ctx.port, ctx.token, tool, kwargs)
    return isinstance(result, dict) and result.get("status") == "ok"


def _write_link_calls(base: dict[str, Any], writes: object) -> list[tuple[str, dict[str, Any]]]:
    if not isinstance(writes, list):
        return []
    calls: list[tuple[str, dict[str, Any]]] = []
    for write in writes:
        if isinstance(write, list) and len(write) == 2:
            calls.append(
                (
                    "capture_trace_memory_link",
                    {**base, "just_run_tool_name": write[0], "entity_id": write[1]},
                )
            )
    return calls


def _turn_calls(ctx: FlushContext, turn: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    base = {
        "agent_id": ctx.identity["agent_id"],
        "agent_session_id": ctx.identity["agent_session_id"],
        "harness_turn_id": turn["turn_id"],
    }
    start_kwargs = {
        **base,
        "harness": "vibe",
        "harness_session_id": ctx.session_id,
        "user_prompt": turn.get("prompt", ""),
    }
    calls: list[tuple[str, dict[str, Any]]] = [("capture_trace_start", start_kwargs)]
    calls.extend(_write_link_calls(base, turn.get("writes")))
    if turn.get("final") is not None:
        calls.append(("capture_trace_complete", {**base, "final_assistant_message": turn["final"]}))
    return calls


def _flush_turn(ctx: FlushContext, turn: dict[str, Any]) -> bool:
    for tool_name, kwargs in _turn_calls(ctx, turn):
        if time.monotonic() >= ctx.deadline:
            return False
        if not _call_ok(ctx, tool_name, kwargs):
            return False
    return turn.get("final") is not None or ctx.event_name == "session_end"


def prepare_flush(
    home: Path, event: Event, capture_mod: Any, start_pid: int
) -> FlushContext | None:
    if capture_mod is None:
        return None
    # shortcut: the adapter keys on COPILOT_LOADER_PID when set, so capture does not work for a
    # Vibe started from inside Copilot.
    # shortcut: several sessions sharing one vibe-app-server would share one identity file
    # (upgrade when Vibe's shared app server becomes default); turns of a session that never calls
    # a SALTMDB tool are never recorded; /proc makes capture Linux-only.
    identity = find_identity(home, start_pid)
    if identity is None:
        return None
    daemon = capture_mod._daemon(home, identity["db_path"])
    if daemon is None:
        return None
    port, token = daemon
    budget = SESSION_END_FLUSH_BUDGET_S if event.name == "session_end" else FLUSH_BUDGET_S
    return FlushContext(
        capture_mod=capture_mod,
        port=port,
        token=token,
        identity=identity,
        session_id=event.session_id,
        event_name=event.name,
        deadline=time.monotonic() + budget,
    )


def _flush_one_isolated(ctx: FlushContext, turn: dict[str, Any], home: Path) -> bool:
    try:
        return _flush_turn(ctx, turn)
    except Exception as exc:  # noqa: BLE001 -- flush failure must keep the turn and never block
        log_error(home, ctx.event_name, f"flush {type(exc).__name__}")
        return False


def flush_turns(
    turns: list[dict[str, Any]],
    ctx: FlushContext | None,
    home: Path,
) -> list[dict[str, Any]]:
    if not turns or ctx is None:
        return turns
    return [turn for turn in turns if not _flush_one_isolated(ctx, turn, home)]
