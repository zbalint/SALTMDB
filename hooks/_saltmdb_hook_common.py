"""Shared helpers for SALTMDB lifecycle hook scripts.

Not a hook itself -- imported by the saltmdb-*.py scripts in this directory. Kept dependency-free
(stdlib only) since it runs inside whatever bare Python 3 the host harness's hook subprocess has
on PATH, not necessarily SALTMDB's own venv.

Design principle (see README.md "Design principle"): hook script bodies are fully agent-agnostic
-- only *registration* (the harness config snippets) is harness-specific. This module is the
shared implementation of that: alias-tolerant input parsing, redundant multi-schema JSON output,
and best-effort raw-text transcript scanning (not a strict per-harness JSONL schema parse, since
the exact transcript line shape is not authoritatively documented across all three harnesses --
scanning for a recognizable substring pattern is more robust than trusting one assumed schema).
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

_TRANSCRIPT_MAX_BYTES = 256 * 1024 * 1024
_TRANSCRIPT_DENIAL_TRACE = "saltmdb hook: transcript path denied or unreadable"
_transcript_denial_emitted = False

# Merged, case-insensitive read-only tool-name vocabulary (union of Claude Code/Antigravity/
# Copilot's own read-only tools) -- a tool matching this is never gated regardless of
# search_memory history.
READ_ONLY_TOOL_PREFIXES = re.compile(r"^(view|read|grep|list|glob|search|ls|cat|find)", re.I)

# Merged risky tool-name vocabulary used by the Stop-time gates to decide whether a turn touched
# files/commands at all (union of Claude: Edit|Write|NotebookEdit|Bash|PowerShell; Antigravity:
# replace_file_content|write_to_file|run_command).
RISKY_TOOL_NAMES = re.compile(
    r'"name"\s*:\s*"(Edit|Write|NotebookEdit|Bash|PowerShell'
    r"|replace_file_content|write_to_file|run_command)\"",
    re.I,
)


def read_stdin_json() -> dict:
    """Reads and parses the hook's stdin payload. Never raises -- an empty/malformed payload
    (some harnesses may send nothing for events that carry no data) yields {}, and callers
    should fail open (exit 0, no output) rather than crash a hook subprocess."""
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def get_field(data: dict, *aliases: str) -> str:
    """Tries every known field-name alias in turn (e.g. transcript_path/transcriptPath); first
    non-empty match wins. Returns "" if none present -- callers treat that as "unknown", not an
    error, since not every harness sends every field for every event."""
    for alias in aliases:
        val = data.get(alias)
        if val:
            return str(val)
    return ""


def is_antigravity_payload(data: dict) -> bool:
    """Identifies Antigravity's documented camelCase lifecycle payload."""
    return bool(data.get("conversationId"))


def get_session_id(data: dict) -> str:
    """Returns the session identity across Claude, Codex, and Antigravity payloads."""
    return get_field(data, "session_id", "sessionId", "conversation_id", "conversationId")


def get_tool_name(data: dict) -> str:
    """Tool name for the current call, tolerant of both a flat top-level field
    (tool_name/toolName/tool/name -- Claude Code, Antigravity) and Copilot CLI's nested shape.
    Confirmed live (Windows Copilot CLI, PreToolUse): the payload carries no top-level
    tool_name/toolName field at all -- only a `toolCalls` array, e.g.
    `{"toolCalls": [{"name": "bash", ...}]}` -- so a flat-alias-only lookup always returned "" for
    Copilot's PreToolUse, which meant READ_ONLY_TOOL_PREFIXES never matched and every read-only
    call got gated exactly like a risky one."""
    flat = get_field(data, "tool_name", "toolName", "tool", "name")
    if flat:
        return flat
    tool_call = data.get("toolCall")
    if isinstance(tool_call, dict):
        nested = get_field(tool_call, "name", "toolName", "tool_name")
        if nested:
            return nested
    tool_calls = data.get("toolCalls") or data.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls and isinstance(tool_calls[0], dict):
        return get_field(tool_calls[0], "name", "toolName", "tool_name")
    return ""


def _raw_path_ok(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw or not os.path.isabs(raw):
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in raw):
        return None
    return raw


def _transcript_roots() -> tuple[Path, ...]:
    roots: list[Path] = []
    claude_config = os.environ.get("CLAUDE_CONFIG_DIR")
    codex_home = os.environ.get("CODEX_HOME")
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    if claude_config and os.path.isabs(claude_config):
        roots.append(Path(claude_config) / "projects")
    elif home is not None:
        roots.append(home / ".claude" / "projects")
    if codex_home and os.path.isabs(codex_home):
        roots.append(Path(codex_home) / "sessions")
    elif home is not None:
        roots.append(home / ".codex" / "sessions")
    if home is not None:
        roots.extend(
            (
                home / ".copilot" / "session-state",
                home / ".omp" / "agent" / "sessions",
                home / ".saltmdb" / "hooks" / "vibe",
            )
        )
    return tuple(roots)


def read_transcript(raw: object) -> str | None:
    global _transcript_denial_emitted
    if raw is None or raw == "":
        return None
    result: str | None = None
    fd: int | None = None
    try:
        path = _raw_path_ok(raw)
        if path is None:
            raise ValueError("invalid transcript path")
        real = os.path.realpath(path)
        try:
            inside = any(
                os.path.commonpath([os.path.normcase(root_real), os.path.normcase(real)])
                == os.path.normcase(root_real)
                and os.path.normcase(real) != os.path.normcase(root_real)
                for root_real in (os.path.realpath(root) for root in _transcript_roots())
            )
        except ValueError:
            raise ValueError("transcript root comparison failed") from None
        if not inside:
            raise ValueError("transcript path outside allowed roots")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        # shortcut: same-uid parent-directory swaps can race this containment check; re-check /proc/self/fd when shared-home deployments require it.
        fd = os.open(real, flags)
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _TRANSCRIPT_MAX_BYTES:
            raise ValueError("transcript is not a regular file within the size limit")
        with os.fdopen(fd, "rb") as handle:
            fd = None
            data = handle.read(_TRANSCRIPT_MAX_BYTES + 1)
        if len(data) > _TRANSCRIPT_MAX_BYTES:
            raise ValueError("transcript grew beyond the size limit")
        result = data.decode("utf-8", errors="replace")
    except (OSError, ValueError):
        result = None
    finally:
        if fd is not None:
            os.close(fd)
        if result is None and not _transcript_denial_emitted:
            print(_TRANSCRIPT_DENIAL_TRACE, file=sys.stderr)
            _transcript_denial_emitted = True
    return result


def read_transcript_full(transcript_path: str) -> str:
    """Reads a transcript file in full, or "" if unreadable. For checks that need to know
    whether something happened ANYWHERE in the session (e.g. "was search_memory ever called"),
    not just recently -- a bounded tail window would let the check re-trigger deep into a long
    session purely because the matching line scrolled out of the window, which is a real bug a
    fixed-window version of this hook had (caught live: the search-gate hook denied a Bash call
    outright mid-session despite search_memory having already been called many times earlier)."""
    return read_transcript(transcript_path) or ""


def read_transcript_tail(transcript_path: str, max_lines: int = 400) -> str:
    """Reads a transcript file's last max_lines as raw text, or "" if unreadable. Deliberately
    text, not parsed JSONL -- see module docstring. Only appropriate for a check that is
    genuinely about "this turn"/"recently", not "ever this session" -- see read_transcript_full
    for the distinction and why it matters."""
    text = read_transcript(transcript_path)
    return "\n".join(text.splitlines()[-max_lines:]) if text is not None else ""


def read_transcript_from_line(transcript_path: str, start_line: int) -> str:
    """Reads a transcript file from a given 1-indexed line number to EOF, or "" if unreadable."""
    text = read_transcript(transcript_path)
    return "\n".join(text.splitlines()[max(start_line - 1, 0) :]) if text is not None else ""


def find_last_line_matching(transcript_path: str, pattern: str) -> int | None:
    """1-indexed line number of the LAST line matching pattern (plain substring, not regex --
    every caller here searches for a literal sentinel/tool-name string), or None if no match /
    unreadable file."""
    text = read_transcript(transcript_path)
    if text is None:
        return None
    last = None
    for i, line in enumerate(text.splitlines(), start=1):
        if pattern in line:
            last = i
    return last


def emit(payload: dict) -> None:
    """Writes one JSON payload to stdout. Callers build a single dict carrying every harness's
    expected shape redundantly (decision/reason, permissionDecision/permissionDecisionReason,
    hookSpecificOutput/systemMessage) -- see each script's own emit_* helper for its exact shape.
    Unrecognized keys are assumed ignored by harnesses that don't look for them; this needs
    empirical per-harness verification (see README.md)."""
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")


def stop_block_payload(data: dict, reason: str) -> dict:
    """Builds a blocking Stop response for the invoking harness.

    Codex validates Stop output with ``additionalProperties: false`` and accepts only its
    Stop-specific keys. Its input uniquely supplies both ``turn_id`` and ``model``; when those
    fields are present, emit the minimal Claude-compatible ``decision``/``reason`` pair that is
    also valid under Codex's strict schema. Other harnesses keep the redundant compatibility
    fields used by the existing Claude Code/Copilot registrations.
    """
    if is_antigravity_payload(data):
        return {"decision": "continue", "reason": reason}
    if data.get("turn_id") and data.get("model"):
        return {"decision": "block", "reason": reason}
    return {
        "decision": "block",
        "reason": reason,
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
        "hookSpecificOutput": {
            "hookEventName": "Stop",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }


def state_dir() -> Path:
    """Per-user scratch dir for this module's own bookkeeping (pending-flag files, counters).

    Deliberately NOT under ``~/.claude`` -- that would contradict this file's own "agent-agnostic
    script bodies" design principle (see module docstring / README.md): the script *install*
    location legitimately varies per harness (``~/.claude/hooks/`` for Claude Code,
    ``~/.mcp/SALTMDB/hooks/`` for Antigravity, ``~/.copilot/hooks/`` for Copilot CLI), but this
    directory is pure internal state that has nothing to do with which harness is running the
    script -- pinning it to one harness's install convention meant an Antigravity/Copilot install
    silently wrote its state under an unrelated (and possibly nonexistent) ``~/.claude`` tree.
    Mirrors the project's own existing harness-neutral per-user directory convention instead
    (``~/.saltmdb``, e.g. ``daemon/discovery.py``'s discovery-file directory).
    """
    d = Path.home() / ".saltmdb" / "hooks" / ".state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def retrieval_outcome_flag_path(session_id: str) -> Path:
    """Shared state-file path for the search_memory -> retrieval_outcome pending flag: written by
    saltmdb-post-tool-response-nudges.py (on a search_memory call), cleared by
    saltmdb-post-tool-failure-circuit-breaker.py (on a log_event(retrieval_outcome) call) or by
    saltmdb-stop-retrieval-outcome-gate.py itself (once nudged), and read by the latter at Stop.
    Centralized here so the three scripts can't drift on the filename formula.

    This flag-file design deliberately replaces transcript-text turn-boundary scanning for this
    check: PostToolUse hooks receive tool_name/tool_input as structured JSON regardless of
    harness, so tracking state this way needs no assumption about what a given harness's
    transcript JSONL shape looks like (the assumption that caused a confirmed live bug -- see
    memory 74a3b9a2 -- when the old implementation tried to find "the last real user prompt line"
    by scanning for a bare `"type":"user"` substring, which also matches tool-result echo lines).
    """
    return state_dir() / f"retrieval-outcome-pending-{session_id}.flag"


def search_memory_called_flag_path(session_id: str) -> Path:
    """Shared state-file path for "was search_memory called at all this session": written
    (unconditionally, never cleared mid-session) by saltmdb-post-tool-response-nudges.py's
    handle_search_memory on every search_memory call, read by saltmdb-pre-tool-search-gate.py as
    its primary signal for Rule 1 enforcement.

    Structured-PostToolUse-derived, not transcript-text-derived, for the same reason as
    retrieval_outcome_flag_path above -- but here it matters even more: confirmed live (Windows
    Copilot CLI), Copilot's PreToolUse payload carries no transcript_path field at all (unlike its
    own agentStop, which does). Before this flag existed, saltmdb-pre-tool-search-gate.py's only
    signal was a transcript scan keyed off transcript_path -- which was always empty for Copilot's
    PreToolUse, so `read_transcript_full` always returned "" and the gate hit its "can't verify,
    fail open" branch on every single call, permanently allowing every edit/PowerShell/bash call
    on Copilot regardless of whether search_memory had ever been called. This flag doesn't depend
    on transcript_path being present at all.
    """
    return state_dir() / f"search-memory-called-{session_id}.flag"


def digest_pending_path(session_id: str) -> Path:
    """Shared marker for saltmdb-session-start-bootstrap.py and
    saltmdb-prompt-submit-digest-retry.py."""
    return state_dir() / f"digest-pending-{session_id}.json"


def read_digest_pending(path: Path) -> dict[str, object] | None:
    """Read pending parts, ignoring unreadable or malformed markers."""
    try:
        marker = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(marker, dict):
        return None
    missing = marker.get("missing")
    if not isinstance(missing, list) or not all(isinstance(part, str) for part in missing):
        return None
    return marker


def write_digest_pending(
    path: Path,
    missing: list[str],
    attempts: int = 0,
    running_since: float | None = None,
    started_at: float | None = None,
) -> None:
    """Best-effort persistence before slow work or after partial delivery."""
    marker = {"missing": missing, "attempts": attempts, "running_since": running_since}
    if started_at is not None:
        marker["started_at"] = started_at
    try:
        path.write_text(json.dumps(marker))
    except OSError:
        return


def run_cli_bounded(cli: str | None, args: tuple[str, ...], remaining_s: float) -> str | None:
    """Run one CLI command within the caller's remaining monotonic budget."""
    if not cli:
        return None
    limit = min(10, remaining_s)
    if limit < 1.0:
        return None
    try:
        result = subprocess.run(
            [cli, *args], capture_output=True, text=True, timeout=limit, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


HOOK_OUTPUT_MAX_CHARS = 9800
COHORT_SLACK_S = 60
OVERDUE_RESERVE_CHARS = 1400
NOTICE_RESERVE_CHARS = 450
SESSION_DIGEST_MIN_BUDGET = 3500


def session_digest_args(
    core_len: int, overdue_reserve: int, started_at: float | None, *, capped: bool = True
) -> tuple[str, ...]:
    budget = max(
        HOOK_OUTPUT_MAX_CHARS
        - core_len
        - overdue_reserve
        - (NOTICE_RESERVE_CHARS if capped else 0)
        - 4,
        SESSION_DIGEST_MIN_BUDGET,
    )
    args: list[str] = ["session-digest"]
    if capped:
        args.extend(["--max-chars", str(budget)])
    if isinstance(started_at, (int, float)) and not isinstance(started_at, bool):
        try:
            before = datetime.fromtimestamp(started_at - COHORT_SLACK_S, UTC).isoformat(
                timespec="microseconds"
            )
        except (OverflowError, OSError, ValueError):
            pass
        else:
            args.extend(["--before", before])
    return tuple(args)


def cap_hook_output(text: str, cli: str | None) -> str:
    """Keep plain stdout below the harness's context-preview threshold."""
    if len(text) <= HOOK_OUTPUT_MAX_CHARS:
        return text
    command = cli or "saltmdb-cli"
    notice = (
        "\nThe output was cut to fit the harness's 10,000-character limit; full text is available with "
        f"{command} bootstrap-digest and {command} session-digest."
    )
    if len(notice) > HOOK_OUTPUT_MAX_CHARS:
        fixed = (
            "\nThe output was cut to fit the harness's 10,000-character limit; full text is available with "
            " bootstrap-digest and  session-digest."
        )
        command_limit = max((HOOK_OUTPUT_MAX_CHARS - len(fixed)) // 2, 0)
        command = command[:command_limit]
        notice = (
            "\nThe output was cut to fit the harness's 10,000-character limit; full text is available with "
            f"{command} bootstrap-digest and {command} session-digest."
        )
    return text[: HOOK_OUTPUT_MAX_CHARS - len(notice)] + notice


def prune_stale_state(glob_pattern: str, max_age_days: int = 2) -> None:
    """Best-effort cleanup of stale per-session state files older than max_age_days."""
    import time

    cutoff = time.time() - max_age_days * 86400
    for f in state_dir().glob(glob_pattern):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def read_count(state_file: Path) -> int:
    try:
        return int(state_file.read_text().strip())
    except (OSError, ValueError):
        return 0


def write_count(state_file: Path, count: int) -> None:
    try:
        state_file.write_text(str(count))
    except OSError:
        pass


def clear_state(*state_files: Path) -> None:
    for f in state_files:
        try:
            f.unlink()
        except OSError:
            pass


def resolve_cli() -> str | None:
    """Locate the saltmdb-cli executable, most explicit first: (1) the ``SALTMDB_CLI_PATH`` env
    var when that file exists, for a hook subprocess whose PATH lacks the install's bin dir;
    (2) ``saltmdb-cli`` on PATH; (3) the legacy ``~/.mcp/SALTMDB/.venv/bin/saltmdb-cli`` as a
    last resort. The session-start bootstrap hook uses this function too."""
    import os
    import shutil

    override = os.environ.get("SALTMDB_CLI_PATH")
    if override and Path(override).is_file():
        return override
    on_path = shutil.which("saltmdb-cli")
    if on_path:
        return on_path
    legacy = Path.home() / ".mcp" / "SALTMDB" / ".venv" / "bin" / "saltmdb-cli"
    return str(legacy) if legacy.is_file() else None


def run_quiet(cmd: list[str], timeout_secs: int, input_text: str | None = None) -> bool:
    try:
        proc = subprocess.run(
            cmd,
            input=input_text.encode("utf-8") if input_text is not None else None,
            capture_output=True,
            timeout=timeout_secs,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
