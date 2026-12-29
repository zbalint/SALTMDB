#!/usr/bin/env python3
"""SALTMDB Mistral Vibe lifecycle-hook adapter.

Translates Vibe hook events into Claude-shaped payloads for the existing SALTMDB hook scripts,
maintains a minimal synthetic transcript projected only from trusted structural fields, and
optionally captures conversation traces over loopback RPC to the daemon.

Always exits 0, prints nothing or one JSON object in Vibe's reply format, and logs failures to
``~/.saltmdb/hooks/vibe-hook.log`` (event names, exception types and script names only).
Standard library only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

MAX_STDIN_BYTES = 8 * 1024 * 1024
MAX_STRING_CHARS = 100_000
TRANSCRIPT_MAX_BYTES = 16 * 1024 * 1024
TRANSCRIPT_KEEP_BYTES = 8 * 1024 * 1024
TURN_MAX_COUNT = 100
TURN_MAX_BYTES = 4 * 1024 * 1024
PRUNE_MAX_AGE_SECS = 7 * 86400
EVENT_BUDGET_S = 40.0
SCRIPT_TIMEOUT_S = 20.0
FLUSH_BUDGET_S = 10.0
SESSION_END_FLUSH_BUDGET_S = 1.0
MAX_PROC_DEPTH = 6

_SALTMDB_DIR = ".saltmdb"
_SALTMDB_PREFIX = "mcp_saltmdb."
_CAPTURE_ON_VALUES = frozenset({"1", "true", "yes", "on"})
_RISKY_MAPPED_TOOLS = frozenset({"Bash", "Write", "Edit"})
_NUDGE_TOOLS = frozenset({"store_memory", "search_memory"})
_TRACE_WRITE_TOOLS = frozenset(
    {"store_memory", "revise_memory", "supersede_memory", "consolidate_memories"}
)
_TOOL_NAME_MAP = {
    "file_system.bash": "Bash",
    "process.start": "Bash",
    "file_system.write_file": "Write",
    "file_system.edit": "Edit",
    "file_system.read_file": "Read",
}

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
_SENTINEL_RE = re.compile(r"(saltmdb-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*?)-prompt")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

_HOOKS_DIR = Path(__file__).resolve().parent


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _valid_session_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(_SESSION_ID_RE.fullmatch(value))
        and value not in (".", "..")
    )


def _saltmdb_tool_name(raw_tool: str) -> str | None:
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


def _is_successful_saltmdb(payload: dict[str, Any], raw_tool: str) -> bool:
    if _saltmdb_tool_name(raw_tool) is None:
        return False
    if payload.get("tool_status") != "success":
        return False
    output = _as_str(payload.get("tool_output_text"))
    try:
        parsed = json.loads(output)
    except (ValueError, RecursionError):
        return False
    return isinstance(parsed, dict) and parsed.get("status") == "ok"


def _sanitize_text(text: str) -> str:
    return _SENTINEL_RE.sub(r"\1-quoted", text)[:MAX_STRING_CHARS]


def _extract_seen_ids(output_text: str) -> list[str]:
    seen: dict[str, None] = {}
    for match in _UUID_RE.finditer(output_text):
        seen.setdefault(match.group(0).lower(), None)
    return list(seen)


def _dir_ok_not_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _ensure_safe_dir(home: Path, create_vibe: bool = True) -> Path | None:
    saltmdb_dir = home / _SALTMDB_DIR
    hooks_dir = saltmdb_dir / "hooks"
    vibe_dir = hooks_dir / "vibe"
    if not _dir_ok_not_symlink(hooks_dir) or not _dir_ok_not_symlink(vibe_dir):
        return None
    try:
        saltmdb_dir.mkdir(parents=True, exist_ok=True)
        if not hooks_dir.exists():
            hooks_dir.mkdir(mode=0o700)
        if not _dir_ok_not_symlink(hooks_dir):
            return None
        if not create_vibe:
            return hooks_dir
        if not vibe_dir.exists():
            vibe_dir.mkdir(mode=0o700)
        if not _dir_ok_not_symlink(vibe_dir):
            return None
        os.chmod(vibe_dir, 0o700)
        return vibe_dir
    except OSError:
        return None


def _open_regular(path: Path, flags: int, mode: int = 0o600) -> int | None:
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags | no_follow, mode)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        if flags & (os.O_WRONLY | os.O_RDWR):
            os.fchmod(fd, mode)
        return fd
    except OSError:
        os.close(fd)
        return None


def _log_error(home: Path, event: str, message: str) -> None:
    hooks_dir = _ensure_safe_dir(home, create_vibe=False)
    if hooks_dir is None:
        return
    log_path = hooks_dir / "vibe-hook.log"
    fd = _open_regular(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    if fd is None:
        return
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {event} {message}\n".encode("utf-8", "replace")
    try:
        with os.fdopen(fd, "ab") as handle:
            handle.write(line)
    except OSError:
        pass


def _append_line(path: Path, record: dict[str, Any]) -> bool:
    fd = _open_regular(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    if fd is None:
        return False
    encoded = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        return True
    except OSError:
        return False


def _atomic_write_bytes(path: Path, data: bytes) -> bool:
    if path.exists():
        try:
            st = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        tmp_path = Path(tmp_name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
        tmp_path = None
        return True
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_regular_bytes(path: Path) -> bytes | None:
    fd = _open_regular(path, os.O_RDONLY)
    if fd is None:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            return handle.read()
    except OSError:
        return None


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
    return any(
        isinstance(block, dict)
        and block.get("type") == "tool_use"
        and block.get("name") == "mcp__saltmdb__search_memory"
        for block in content
    )


def compact_transcript_if_needed(path: Path) -> None:
    try:
        st = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode) or st.st_size <= TRANSCRIPT_MAX_BYTES:
        return
    raw = _read_regular_bytes(path)
    if raw is None:
        return
    lines = raw.splitlines(keepends=True)
    first_search: bytes | None = None
    for line in lines:
        if _is_search_memory_record(line):
            first_search = line
            break
    budget = TRANSCRIPT_KEEP_BYTES
    kept: list[bytes] = []
    used = 0
    for line in reversed(lines):
        if used + len(line) > budget and kept:
            break
        kept.append(line)
        used += len(line)
    kept.reverse()
    if (
        first_search is not None
        and (not kept or kept[0] != first_search)
        and first_search not in kept
    ):
        kept.insert(0, first_search)
    _atomic_write_bytes(path, b"".join(kept))


def _prune_old_files(vibe_dir: Path) -> None:
    cutoff = time.time() - PRUNE_MAX_AGE_SECS
    try:
        entries = list(vibe_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            st = os.lstat(entry)
            if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                entry.unlink()
        except OSError:
            continue


def _project_post_tool(
    payload: dict[str, Any], raw_tool: str, mapped_tool: str, is_ok_saltmdb: bool
) -> dict[str, Any] | None:
    if is_ok_saltmdb:
        tool_in: dict[str, str] = {}
        if _saltmdb_tool_name(raw_tool) == "log_event":
            raw_in = payload.get("tool_input")
            if isinstance(raw_in, dict):
                ev_type = raw_in.get("event_type")
                err_code = raw_in.get("error_code")
                if isinstance(ev_type, str):
                    tool_in["event_type"] = _sanitize_text(ev_type)
                if isinstance(err_code, str):
                    tool_in["error_code"] = _sanitize_text(err_code)
        output_text = _as_str(payload.get("tool_output_text"))
        return {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": mapped_tool, "input": tool_in}]},
            "seen_ids": _extract_seen_ids(output_text),
        }
    if mapped_tool in _RISKY_MAPPED_TOOLS:
        return {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": mapped_tool, "input": {}}]},
        }
    return None


def _append_event_transcript(
    transcript_path: Path,
    event: str,
    payload: dict[str, Any],
    raw_tool: str,
    mapped_tool: str,
    is_ok_saltmdb: bool,
) -> None:
    record: dict[str, Any] | None = None
    if event == "pre_agent":
        record = {"type": "user", "content": _sanitize_text(_as_str(payload.get("prompt")))}
    elif event == "post_tool":
        record = _project_post_tool(payload, raw_tool, mapped_tool, is_ok_saltmdb)
    elif event == "post_agent":
        text = _sanitize_text(_as_str(payload.get("response_text")))
        record = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    if record is not None:
        _append_line(transcript_path, record)
        compact_transcript_if_needed(transcript_path)


def build_child_payload(
    payload: dict[str, Any],
    event: str,
    session_id: str,
    transcript_path: Path,
    mapped_tool: str,
) -> dict[str, Any]:
    child: dict[str, Any] = {
        "session_id": session_id,
        "transcript_path": str(transcript_path),
        "cwd": _as_str(payload.get("cwd")),
        "hook_event_name": event,
        "source": _as_str(payload.get("source")),
        "prompt": _as_str(payload.get("prompt")),
        "tool_name": mapped_tool,
        "tool_input": payload.get("tool_input"),
        "tool_response": _as_str(payload.get("tool_output_text")),
    }
    if event == "post_agent":
        child["last_assistant_message"] = _as_str(payload.get("response_text"))
    return child


_SIMPLE_EVENT_SCRIPTS = {
    "session_start": ["saltmdb-session-start-bootstrap.py"],
    "pre_agent": ["saltmdb-prompt-submit-digest-retry.py"],
    "post_agent": [
        "saltmdb-stop-critique-gate.py",
        "saltmdb-stop-retrieval-outcome-gate.py",
        "saltmdb-stop-related-memories.py",
    ],
}


def _scripts_for_event(
    event: str,
    mapped_tool: str,
    saltmdb_tool: str | None,
    is_ok_saltmdb: bool,
    is_subagent: bool,
) -> list[str]:
    if is_subagent:
        return (
            ["saltmdb-pre-tool-search-gate.py"]
            if event == "pre_tool" and mapped_tool in _RISKY_MAPPED_TOOLS
            else []
        )
    if event in _SIMPLE_EVENT_SCRIPTS:
        return list(_SIMPLE_EVENT_SCRIPTS[event])
    if event == "pre_tool" and mapped_tool in _RISKY_MAPPED_TOOLS:
        return ["saltmdb-pre-tool-search-gate.py"]
    if event == "post_tool" and is_ok_saltmdb:
        if saltmdb_tool in _NUDGE_TOOLS:
            return ["saltmdb-post-tool-response-nudges.py"]
        if saltmdb_tool == "log_event":
            return ["saltmdb-post-tool-failure-circuit-breaker.py"]
    return []


def _merge_script_output(event: str, stdout: str, merged: dict[str, list[str]]) -> None:
    stripped = stdout.strip()
    if not stripped:
        return
    try:
        obj = json.loads(stripped)
    except ValueError:
        if event in ("session_start", "pre_agent"):
            merged["additional_context"].append(stripped)
        return
    if not isinstance(obj, dict):
        return
    hso = obj.get("hookSpecificOutput")
    hso_dict = hso if isinstance(hso, dict) else {}
    denied = (
        obj.get("decision") in ("block", "deny")
        or obj.get("permissionDecision") == "deny"
        or hso_dict.get("permissionDecision") == "deny"
    )
    if denied:
        reason = (
            obj.get("reason")
            or obj.get("permissionDecisionReason")
            or hso_dict.get("permissionDecisionReason")
            or ""
        )
        merged["deny_reasons"].append(str(reason))
    ctx = obj.get("additionalContext") or hso_dict.get("additionalContext")
    if isinstance(ctx, str) and ctx:
        merged["additional_context"].append(ctx)
    sys_msg = obj.get("systemMessage")
    if isinstance(sys_msg, str) and sys_msg:
        merged["system_messages"].append(sys_msg)


def _format_reply(merged: dict[str, list[str]]) -> dict[str, Any] | None:
    reply: dict[str, Any] = {}
    if merged["deny_reasons"]:
        reply["decision"] = "deny"
        reply["reason"] = "\n\n".join(merged["deny_reasons"])
    if merged["additional_context"]:
        reply["hook_specific_output"] = {
            "additional_context": "\n\n".join(merged["additional_context"])
        }
    if merged["system_messages"]:
        reply["system_message"] = "\n\n".join(merged["system_messages"])
    return reply or None


def _run_scripts(
    home: Path,
    event: str,
    scripts: list[str],
    child_payload: dict[str, Any],
    environ: dict[str, str],
) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {
        "deny_reasons": [],
        "additional_context": [],
        "system_messages": [],
    }
    deadline = time.monotonic() + EVENT_BUDGET_S
    payload_bytes = json.dumps(child_payload).encode("utf-8")
    for script_name in scripts:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _log_error(home, event, f"{script_name} BudgetExhausted")
            continue
        timeout = min(SCRIPT_TIMEOUT_S, remaining)
        script_path = _HOOKS_DIR / script_name
        try:
            proc = subprocess.run(
                [sys.executable, str(script_path)],
                input=payload_bytes,
                env=environ,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            _log_error(home, event, f"{script_name} TimeoutExpired")
            continue
        except OSError as exc:
            _log_error(home, event, f"{script_name} {type(exc).__name__}")
            continue
        if proc.returncode != 0:
            _log_error(home, event, f"{script_name} ExitCode{proc.returncode}")
            continue
        _merge_script_output(event, proc.stdout.decode("utf-8", errors="replace"), merged)
    return merged


def _capture_enabled(environ: dict[str, str]) -> bool:
    return environ.get("SALTMDB_TRACE_CAPTURE_ENABLED", "").strip().lower() in _CAPTURE_ON_VALUES


def _load_capture_module() -> Any:
    path = _HOOKS_DIR / "saltmdb-stop-trace-capture.py"
    spec = importlib.util.spec_from_file_location("_saltmdb_trace_capture_shared", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_turns(path: Path) -> list[dict[str, Any]]:
    raw = _read_regular_bytes(path)
    if not raw:
        return []
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def trim_turns(turns: list[dict[str, Any]], home: Path, event: str) -> list[dict[str, Any]]:
    dropped = False
    while turns and (
        len(turns) > TURN_MAX_COUNT
        or len(json.dumps(turns, separators=(",", ":")).encode("utf-8")) > TURN_MAX_BYTES
    ):
        turns.pop(0)
        dropped = True
    if dropped:
        _log_error(home, event, "TurnsTrimmed")
    return turns


def save_turns(path: Path, turns: list[dict[str, Any]]) -> None:
    if not turns:
        try:
            path.unlink()
        except OSError:
            pass
        return
    data = json.dumps(turns, separators=(",", ":")).encode("utf-8")
    _atomic_write_bytes(path, data)


def _update_turns_pre_agent(turns: list[dict[str, Any]], payload: dict[str, Any]) -> None:
    turn_id = _as_str(payload.get("turn_id"))
    if not turn_id:
        return
    turns.append(
        {
            "turn_id": turn_id,
            "prompt": _as_str(payload.get("prompt")),
            "writes": [],
            "final": None,
        }
    )


def _update_turns_post_tool(
    turns: list[dict[str, Any]], saltmdb_tool: str, output_text: str, capture_mod: Any
) -> None:
    if not turns or saltmdb_tool not in _TRACE_WRITE_TOOLS or capture_mod is None:
        return
    ids = capture_mod._written_ids(saltmdb_tool, output_text)
    if ids:
        turns[-1].setdefault("writes", []).extend([[saltmdb_tool, eid] for eid in ids])


def update_turns_post_agent(turns: list[dict[str, Any]], payload: dict[str, Any]) -> None:
    if not turns:
        return
    turn_id = _as_str(payload.get("turn_id"))
    target = None
    if turn_id:
        for turn in reversed(turns):
            if turn.get("turn_id") == turn_id:
                target = turn
                break
    if target is None:
        target = turns[-1]
    if target.get("final") is None:
        target["final"] = _as_str(payload.get("response_text"))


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


def find_identity(home: Path, start_pid: int) -> dict[str, Any] | None:
    pid: int | None = start_pid
    for _ in range(MAX_PROC_DEPTH):
        pid = _proc_ppid(pid) if pid is not None else None
        if pid is None or pid <= 1:
            return None
        path = home / _SALTMDB_DIR / f"copilot_adapter_{pid}.json"
        raw = _read_regular_bytes(path)
        if not raw:
            continue
        try:
            info = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(info, dict):
            continue
        adapter_pid = info.get("adapter_pid")
        if (
            info.get("agent_id") == "vibe"
            and isinstance(info.get("agent_session_id"), str)
            and bool(info["agent_session_id"])
            and isinstance(info.get("db_path"), str)
            and bool(info["db_path"])
            and isinstance(adapter_pid, int)
            and not isinstance(adapter_pid, bool)
            and adapter_pid > 0
            and _pid_alive(adapter_pid)
            and _proc_ppid(adapter_pid) == pid
        ):
            return info
    return None


def _call_ok(capture_mod: Any, port: int, token: str, tool: str, kwargs: dict[str, Any]) -> bool:
    result = capture_mod.call_tool(port, token, tool, kwargs)
    return isinstance(result, dict) and result.get("status") == "ok"


def _flush_turn(
    capture_mod: Any,
    port: int,
    token: str,
    identity: dict[str, Any],
    session_id: str,
    turn: dict[str, Any],
    event: str,
    deadline: float,
) -> bool:
    base = {
        "agent_id": identity["agent_id"],
        "agent_session_id": identity["agent_session_id"],
        "harness_turn_id": turn["turn_id"],
    }
    calls: list[tuple[str, dict[str, Any]]] = [
        (
            "capture_trace_start",
            {
                **base,
                "harness": "vibe",
                "harness_session_id": session_id,
                "user_prompt": turn.get("prompt", ""),
            },
        )
    ]
    for write in turn.get("writes") or []:
        if isinstance(write, list) and len(write) == 2:
            calls.append(
                (
                    "capture_trace_memory_link",
                    {**base, "just_run_tool_name": write[0], "entity_id": write[1]},
                )
            )
    has_final = turn.get("final") is not None
    if has_final:
        calls.append(
            (
                "capture_trace_complete",
                {**base, "final_assistant_message": turn["final"]},
            )
        )
    for tool_name, kwargs in calls:
        if time.monotonic() >= deadline:
            return False
        if not _call_ok(capture_mod, port, token, tool_name, kwargs):
            return False
    return has_final or event == "session_end"


def _flush_turns(
    home: Path,
    session_id: str,
    turns: list[dict[str, Any]],
    event: str,
    capture_mod: Any,
    start_pid: int,
) -> list[dict[str, Any]]:
    if not turns or capture_mod is None:
        return turns
    # shortcut: the adapter keys on COPILOT_LOADER_PID when set, so capture does not work for a
    # Vibe started from inside Copilot.
    # shortcut: several sessions sharing one vibe-app-server would share one identity file
    # (upgrade when Vibe's shared app server becomes default); turns of a session that never calls
    # a SALTMDB tool are never recorded; /proc makes capture Linux-only.
    identity = find_identity(home, start_pid)
    if identity is None:
        return turns
    daemon = capture_mod._daemon(home, identity["db_path"])
    if daemon is None:
        return turns
    port, token = daemon
    budget = SESSION_END_FLUSH_BUDGET_S if event == "session_end" else FLUSH_BUDGET_S
    deadline = time.monotonic() + budget
    remaining: list[dict[str, Any]] = []
    for turn in turns:
        try:
            done = _flush_turn(
                capture_mod, port, token, identity, session_id, turn, event, deadline
            )
        except Exception as exc:  # noqa: BLE001 -- flush failure must keep the turn and never block
            _log_error(home, event, f"flush {type(exc).__name__}")
            done = False
        if not done:
            remaining.append(turn)
    return remaining


def _read_stdin_payload() -> dict[str, Any] | None:
    raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    if not raw or len(raw) > MAX_STDIN_BYTES:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _resolve_sessions(payload: dict[str, Any]) -> tuple[str, bool] | None:
    parent_id = payload.get("parent_session_id")
    if parent_id is not None:
        return (parent_id, True) if _valid_session_id(parent_id) else None
    session_id = payload.get("session_id")
    return (session_id, False) if _valid_session_id(session_id) else None


def run(
    payload: dict[str, Any],
    home: Path,
    environ: dict[str, str],
    pid: int | None = None,
) -> dict[str, Any] | None:
    event = _as_str(payload.get("hook_event_name"))
    resolved = _resolve_sessions(payload)
    if not event or resolved is None:
        return None
    session_id, is_subagent = resolved
    vibe_dir = _ensure_safe_dir(home, create_vibe=True)
    if vibe_dir is None:
        return None
    if event == "session_start" and not is_subagent:
        _prune_old_files(vibe_dir)

    raw_tool = _as_str(payload.get("tool_name"))
    mapped_tool = map_tool_name(raw_tool)
    saltmdb_tool = _saltmdb_tool_name(raw_tool)
    is_ok_saltmdb = _is_successful_saltmdb(payload, raw_tool)
    transcript_path = vibe_dir / f"{session_id}.jsonl"
    turns_path = vibe_dir / f"{session_id}.turns.json"

    capture_on = (not is_subagent) and _capture_enabled(environ)
    capture_mod = _load_capture_module() if capture_on else None
    turns: list[dict[str, Any]] = []
    if capture_on:
        turns = load_turns(turns_path)
        if event == "pre_agent":
            _update_turns_pre_agent(turns, payload)
        elif event == "post_tool" and is_ok_saltmdb and saltmdb_tool:
            _update_turns_post_tool(
                turns, saltmdb_tool, _as_str(payload.get("tool_output_text")), capture_mod
            )
        elif event == "post_agent":
            update_turns_post_agent(turns, payload)
        turns = trim_turns(turns, home, event)
        save_turns(turns_path, turns)

    if not is_subagent:
        _append_event_transcript(
            transcript_path, event, payload, raw_tool, mapped_tool, is_ok_saltmdb
        )

    scripts = _scripts_for_event(event, mapped_tool, saltmdb_tool, is_ok_saltmdb, is_subagent)
    child_payload = build_child_payload(payload, event, session_id, transcript_path, mapped_tool)
    merged = _run_scripts(home, event, scripts, child_payload, environ)
    reply = _format_reply(merged)

    if not is_subagent and event == "post_agent" and reply and reply.get("decision") == "deny":
        _append_line(
            transcript_path,
            {"type": "user", "content": f"Stop hook feedback: {reply.get('reason', '')}"},
        )
        compact_transcript_if_needed(transcript_path)

    should_flush = capture_on and (
        event == "session_end"
        or (event == "post_agent" and not (reply and reply.get("decision") == "deny"))
    )
    if should_flush:
        remaining = _flush_turns(home, session_id, turns, event, capture_mod, pid or os.getpid())
        save_turns(turns_path, remaining)

    return reply


def main() -> None:
    try:
        payload = _read_stdin_payload()
        if payload is not None:
            reply = run(payload, Path.home(), dict(os.environ), os.getpid())
            if reply is not None:
                json.dump(reply, sys.stdout)
                sys.stdout.write("\n")
    except Exception as exc:  # noqa: BLE001 -- hook must always exit 0
        try:
            _log_error(Path.home(), "main", type(exc).__name__)
        except Exception:  # noqa: BLE001 -- never break the harness
            pass
    sys.exit(0)


if __name__ == "__main__":
    main()
