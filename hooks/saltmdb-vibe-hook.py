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

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _saltmdb_vibe_capture import (
    capture_enabled,
    flush_turns,
    load_capture_module,
    prepare_flush,
    record_turn_event,
    save_turns,
)
from _saltmdb_vibe_events import (
    RISKY_MAPPED_TOOLS,
    Event,
    as_str,
    build_event,
    map_tool_name,
)
from _saltmdb_vibe_files import ensure_safe_dir, log_error, prune_old_files
from _saltmdb_vibe_transcript import append_event_transcript, append_feedback_line

_HOOKS_DIR = Path(__file__).resolve().parent

__all__ = ["build_child_payload", "main", "map_tool_name", "run"]

MAX_STDIN_BYTES = 8 * 1024 * 1024
EVENT_BUDGET_S = 40.0
SCRIPT_TIMEOUT_S = 20.0
_POST_TOOL_SCRIPTS = {
    "store_memory": "saltmdb-post-tool-response-nudges.py",
    "search_memory": "saltmdb-post-tool-response-nudges.py",
    "log_event": "saltmdb-post-tool-failure-circuit-breaker.py",
}
_SIMPLE_EVENT_SCRIPTS = {
    "session_start": ["saltmdb-session-start-bootstrap.py"],
    "pre_agent": ["saltmdb-prompt-submit-digest-retry.py"],
    "post_agent": [
        "saltmdb-stop-critique-gate.py",
        "saltmdb-stop-retrieval-outcome-gate.py",
        "saltmdb-stop-related-memories.py",
    ],
}


def build_child_payload(event: Event, transcript_path: Path) -> dict[str, Any]:
    payload = event.payload
    child: dict[str, Any] = {
        "session_id": event.session_id,
        "transcript_path": str(transcript_path),
        "cwd": as_str(payload.get("cwd")),
        "hook_event_name": event.name,
        "source": as_str(payload.get("source")),
        "prompt": as_str(payload.get("prompt")),
        "tool_name": event.mapped_tool,
        "tool_input": payload.get("tool_input"),
        "tool_response": as_str(payload.get("tool_output_text")),
    }
    if event.name == "post_agent":
        child["last_assistant_message"] = as_str(payload.get("response_text"))
    return child


def _post_tool_scripts(event: Event) -> list[str]:
    if not event.is_ok_saltmdb or event.saltmdb_tool is None:
        return []
    script = _POST_TOOL_SCRIPTS.get(event.saltmdb_tool)
    return [script] if script is not None else []


def _scripts_for_event(event: Event) -> list[str]:
    is_risky_pre_tool = event.name == "pre_tool" and event.mapped_tool in RISKY_MAPPED_TOOLS
    if is_risky_pre_tool:
        return ["saltmdb-pre-tool-search-gate.py"]
    if event.is_subagent:
        return []
    if event.name in _SIMPLE_EVENT_SCRIPTS:
        return list(_SIMPLE_EVENT_SCRIPTS[event.name])
    if event.name == "post_tool":
        return _post_tool_scripts(event)
    return []


def _is_denied(obj: dict[str, Any], hso: dict[str, Any]) -> bool:
    if obj.get("decision") in ("block", "deny"):
        return True
    return obj.get("permissionDecision") == "deny" or hso.get("permissionDecision") == "deny"


def _deny_reason(obj: dict[str, Any], hso: dict[str, Any]) -> str:
    reason = obj.get("reason") or obj.get("permissionDecisionReason")
    if reason:
        return str(reason)
    return str(hso.get("permissionDecisionReason") or "")


def _merge_json_output(obj: dict[str, Any], merged: dict[str, list[str]]) -> None:
    hso = obj.get("hookSpecificOutput")
    hso_dict = hso if isinstance(hso, dict) else {}
    if _is_denied(obj, hso_dict):
        merged["deny_reasons"].append(_deny_reason(obj, hso_dict))
    ctx = obj.get("additionalContext") or hso_dict.get("additionalContext")
    if isinstance(ctx, str) and ctx:
        merged["additional_context"].append(ctx)
    sys_msg = obj.get("systemMessage")
    if isinstance(sys_msg, str) and sys_msg:
        merged["system_messages"].append(sys_msg)


def _merge_script_output(event_name: str, stdout: str, merged: dict[str, list[str]]) -> None:
    stripped = stdout.strip()
    if not stripped:
        return
    try:
        obj = json.loads(stripped)
    except ValueError:
        if event_name in ("session_start", "pre_agent"):
            merged["additional_context"].append(stripped)
        return
    if isinstance(obj, dict):
        _merge_json_output(obj, merged)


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


def _run_one_script(
    script_name: str, payload_bytes: bytes, environ: dict[str, str], timeout: float
) -> tuple[str | None, str | None]:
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
        return None, f"{script_name} TimeoutExpired"
    except OSError as exc:
        return None, f"{script_name} {type(exc).__name__}"
    if proc.returncode != 0:
        return None, f"{script_name} ExitCode{proc.returncode}"
    return proc.stdout.decode("utf-8", errors="replace"), None


def _run_scripts(
    home: Path,
    event: Event,
    transcript_path: Path,
    environ: dict[str, str],
) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {
        "deny_reasons": [],
        "additional_context": [],
        "system_messages": [],
    }
    deadline = time.monotonic() + EVENT_BUDGET_S
    payload_bytes = json.dumps(build_child_payload(event, transcript_path)).encode("utf-8")
    for script_name in _scripts_for_event(event):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log_error(home, event.name, f"{script_name} BudgetExhausted")
            continue
        stdout, error = _run_one_script(
            script_name, payload_bytes, environ, min(SCRIPT_TIMEOUT_S, remaining)
        )
        if error is not None:
            log_error(home, event.name, error)
        elif stdout is not None:
            _merge_script_output(event.name, stdout, merged)
    return merged


def _read_stdin_payload() -> dict[str, Any] | None:
    raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    if not raw or len(raw) > MAX_STDIN_BYTES:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_deny_reply(reply: dict[str, Any] | None) -> bool:
    return bool(reply) and reply.get("decision") == "deny"


def _should_append_feedback(event: Event, reply: dict[str, Any] | None) -> bool:
    if event.is_subagent or event.name != "post_agent":
        return False
    return _is_deny_reply(reply)


def _should_flush(capture_on: bool, event_name: str, reply: dict[str, Any] | None) -> bool:
    if not capture_on:
        return False
    if event_name == "session_end":
        return True
    return event_name == "post_agent" and not _is_deny_reply(reply)


def _maybe_prune(vibe_dir: Path, event: Event) -> None:
    if event.name == "session_start" and not event.is_subagent:
        prune_old_files(vibe_dir)


def _prepare_capture(
    turns_path: Path, event: Event, home: Path, environ: dict[str, str]
) -> tuple[bool, Any, list[dict[str, Any]]]:
    if event.is_subagent or not capture_enabled(environ):
        return False, None, []
    capture_mod = load_capture_module()
    turns = record_turn_event(turns_path, event, home, capture_mod)
    return True, capture_mod, turns


def _maybe_append_feedback(
    transcript_path: Path, event: Event, reply: dict[str, Any] | None
) -> None:
    if _should_append_feedback(event, reply):
        assert reply is not None
        append_feedback_line(transcript_path, reply.get("reason", ""))


def run(
    payload: dict[str, Any],
    home: Path,
    environ: dict[str, str],
    pid: int | None = None,
) -> dict[str, Any] | None:
    event = build_event(payload)
    if event is None:
        return None
    vibe_dir = ensure_safe_dir(home, create_vibe=True)
    if vibe_dir is None:
        return None
    _maybe_prune(vibe_dir, event)

    transcript_path = vibe_dir / f"{event.session_id}.jsonl"
    turns_path = vibe_dir / f"{event.session_id}.turns.json"
    _, capture_mod, turns = _prepare_capture(turns_path, event, home, environ)

    if not event.is_subagent:
        append_event_transcript(transcript_path, event)

    reply = _format_reply(_run_scripts(home, event, transcript_path, environ))
    _maybe_append_feedback(transcript_path, event, reply)

    # turns is empty when capture is off; with nothing pending there is no identity or daemon lookup.
    if _should_flush(bool(turns), event.name, reply):
        ctx = prepare_flush(home, event, capture_mod, pid or os.getpid())
        save_turns(turns_path, flush_turns(turns, ctx, home))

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
            log_error(Path.home(), "main", type(exc).__name__)
        except Exception:  # noqa: BLE001 -- never break the harness
            pass
    sys.exit(0)


if __name__ == "__main__":
    main()
