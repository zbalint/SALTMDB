# SPEC: Mistral Vibe harness support (hooks and trace capture)

## 0. Status

LOCKED. Location: main checkout, branch `develop`. Context id: `saltmdb-vibe-harness`.
Public test seams: the hook script's stdin/stdout/exit code, the files it writes under `HOME`,
the daemon RPC calls it makes, and the schema migration.

Scope (may be edited or created): `hooks/saltmdb-vibe-hook.py`, `hooks/vibe-hooks-example.toml`,
`hooks/_saltmdb_hook_common.py` (transcript allowlist only), `hooks/README.md`,
`hooks/tests/test_vibe_hook.py`, `src/saltmdb/db/schema.py`,
`src/saltmdb/domain/services/trace_service.py`, `src/saltmdb/mcp/tools.py` (the `harness`
`Literal` only), `tests/test_vibe_harness.py`, `tests/test_omp_harness.py` and
`tests/test_copilot_harness.py` (expected harness sets only), `INSTALL.md`, `SECURITY.md`,
`docs/architecture.md`, `docs/BACKLOG.md`.
Does not touch: the other hook scripts, `mcp/copilot_session.py`, `mcp/server.py`, `daemon/`.

## 1. Why

Mistral Vibe can register an MCP server and command hooks, but its hook payloads, reply format
and tool names differ from every harness the shipped hooks know, and it keeps no transcript file
the hooks can read. One adapter script translates Vibe events for the existing hook scripts and
captures conversation traces.

Rejected: parsing Vibe's session journal (an internal, hash-chained format); editing each
existing hook to learn Vibe's format (changes five scripts for one harness); publishing a new
adapter identity file (the existing one is already keyed on the parent process id).

Observed behaviour of Vibe 3.2.9, probed on a live install; the adapter depends on it:
- Hook events: `session_start` (`source`), `pre_agent` (`prompt`, `turn_id`), `pre_tool`,
  `post_tool` (`tool_name`, `tool_input`, `tool_status`, `tool_output_text`), `post_agent`
  (`response_text`, `turn_id`), `session_end` (`reason`). All carry `session_id`,
  `parent_session_id`, `cwd`, `transcript_path` (a directory).
- Tool names are `mcp_<server>.<tool>`, `file_system.bash`, `file_system.write_file`,
  `file_system.edit`, `file_system.read_file`, `process.start`.
- Replies: `{"decision": "deny", "reason": ...}` blocks a tool or, at `post_agent`, retries the
  turn under the same `turn_id` without a new `pre_agent`;
  `{"hook_specific_output": {"additional_context": ...}}` adds context; `system_message` shows a
  line. Non-JSON stdout is a hook failure.
- One MCP server process per session, child of `vibe-app-server`, started at the first tool call
  and stopped on `/clear` and on exit. A hook's process chain is hook, `sh`, `vibe-app-server`.

## 2. `hooks/saltmdb-vibe-hook.py` (new)

Run as `python3 saltmdb-vibe-hook.py`; the event comes from `hook_event_name`. Python standard
library only. It always exits 0, prints nothing or one JSON object in Vibe's reply format, and
logs failures to `~/.saltmdb/hooks/vibe-hook.log`.

### 2.1 Input rules
- `session_id` must match `[A-Za-z0-9._-]{1,128}` and not be `.` or `..`; otherwise do nothing.
- Read at most 8 MiB from stdin; a larger or invalid payload does nothing.
- A "SALTMDB call" is a tool named `mcp_saltmdb.<t>`. A foreign tool whose name ends the same way
  is never treated as one. A SALTMDB call is "successful" only when `tool_status` is `success`
  and `tool_output_text` parses as a JSON object whose `status` is `ok`; a rejection is a failure.
- `prompt`, `response_text`, `event_type`, `error_code` and `tool_output_text` are used only when
  they are strings; any other type counts as empty.

### 2.2 Synthetic transcript
`~/.saltmdb/hooks/vibe/<session_id>.jsonl`, directory mode 0700, files 0600, one JSON object per
line. The existing gates search raw lines for nested `name`/`tool`/`toolName` keys, so the
transcript is a projection built only from trusted structural fields, never a copy of payloads:
- `pre_agent`: `{"type":"user","content":<prompt>}`.
- `post_tool`, only for a successful SALTMDB call, and for any `Bash`, `Write`, `Edit` call
  whatever its status:
  `{"type":"assistant","message":{"content":[{"type":"tool_use","name":<claude name>,"input":<in>}]}}`
  where `<in>` is `{}`, except for a successful `log_event`: the `event_type` and `error_code`
  strings only. A failed or foreign SALTMDB-like call writes nothing.
- A successful SALTMDB call's line also carries `"seen_ids"`: the full canonical UUIDs found in
  `tool_output_text` (the related-memories hook skips ids already seen; a shortened all-digit
  prefix would not match). It is a key on that line, not a line of its own, so it does not use up
  the circuit breaker's 200-line window.
- `post_agent`: `{"type":"assistant","message":{"content":[{"type":"text","text":<response>}]}}`;
  when the adapter denies, also `{"type":"user","content":"Stop hook feedback: <reason>"}`.
A line is appended before any script for that event runs (the circuit breaker counts its own
entry). In prompts, responses and `error_code`, any stop-hook prompt sentinel
(`saltmdb-<words>-prompt`) has its `-prompt` suffix replaced by `-quoted`, so quoted text cannot
move the critique gate's window; the adapter's own feedback line and the answer markers
(`saltmdb-self-critique-done`, `saltmdb-no-lesson-this-turn`) are kept. Strings over 100000
characters are truncated. Past 16 MiB the file is rewritten as the first `search_memory` line
plus the newest whole lines up to 8 MiB; older risky calls and seen ids are then forgotten. No
state or log path may pass through a symlink below `~/.saltmdb` (check `hooks` and `hooks/vibe`
with `lstat`; do nothing if either is a link); files are opened with `O_NOFOLLOW` and must be
regular files. `session_start` removes files in this directory older than 7 days; this is
best-effort pruning, not a retention guarantee.

Claude name mapping: `file_system.bash` and `process.start` → `Bash`; `file_system.write_file` →
`Write`; `file_system.edit` → `Edit`; `file_system.read_file` → `Read`; `mcp_<s>.<t>` →
`mcp__<s>__<t>`; anything else unchanged.

### 2.3 Calls into existing scripts
Each script next to the adapter runs as a subprocess (argument list, `sys.executable`) with a
Claude-shaped payload on stdin: `session_id`, `transcript_path` (the synthetic file), `cwd`,
`hook_event_name`, `source`, `prompt`, `tool_name` (mapped), `tool_input` (the original object),
`tool_response` (the string `tool_output_text`), and at `post_agent`
`last_assistant_message` (= `response_text`; the related-memories hook does nothing without it).
No `turn_id`, `model` or `conversationId` key (other harness detectors use them). All scripts of
one event share a 40 s budget; each gets the time left, at most 20 s.

| Vibe event | Condition | Script(s) |
| --- | --- | --- |
| `session_start` | | `saltmdb-session-start-bootstrap.py` |
| `pre_agent` | | `saltmdb-prompt-submit-digest-retry.py` |
| `pre_tool` | mapped name is `Bash`, `Write` or `Edit` | `saltmdb-pre-tool-search-gate.py` |
| `post_tool` | successful SALTMDB `store_memory` or `search_memory` | `saltmdb-post-tool-response-nudges.py` |
| `post_tool` | successful SALTMDB `log_event` | `saltmdb-post-tool-failure-circuit-breaker.py` |
| `post_agent` | | `saltmdb-stop-critique-gate.py`, `saltmdb-stop-retrieval-outcome-gate.py`, `saltmdb-stop-related-memories.py` |

Output translation: a reply with `decision` `block` or `deny`, or `permissionDecision` `deny`
(top level or under `hookSpecificOutput`), becomes a Vibe deny. All `post_agent` scripts run and
their reasons are joined by a blank line into one deny. `additionalContext` becomes
`additional_context`; `systemMessage` becomes `system_message`; non-JSON stdout from the
`session_start` or `pre_agent` script becomes `additional_context`. A script that fails, times
out or has no budget left is logged and ignored (the hook fails open).

An event with a non-null `parent_session_id` (a subagent) runs only the `pre_tool` gate, using
the parent's id as `session_id` for both the transcript path and the gate's flag, so a subagent
inherits its parent's search. It writes no transcript and no turn state. As in the other
harnesses, the gate allows the call when there is no transcript at all.

### 2.4 Trace capture
Active only when the hook's own environment has `SALTMDB_TRACE_CAPTURE_ENABLED` set to `1`,
`true`, `yes` or `on`; the MCP server entry needs the same variable, or no identity file exists.
Inactive: no turn state is written and no capture RPC is made (other hooks still call the CLI).

State `~/.saltmdb/hooks/vibe/<session_id>.turns.json` (0600, atomic replace) holds pending turns
in order: `turn_id`, `prompt`, `writes` (list of `[tool, entity_id]`), `final`. At most 100 turns
and 4 MiB; the oldest are dropped and logged.
- `pre_agent` adds the turn.
- `post_tool` carries no `turn_id`: written ids go to the newest pending turn, and are dropped if
  there is none. Ids come from `_written_ids` of `saltmdb-stop-trace-capture.py` (successful
  SALTMDB `store_memory`, `revise_memory`, `supersede_memory`, `consolidate_memories`).
- `post_agent` sets `final` only if unset, so the first answer is kept across gate retries.
- State is saved before any RPC. Flush runs at `post_agent` when the adapter does not deny, and
  at `session_end`. For each pending turn in order: `capture_trace_start` (`harness="vibe"`), each
  `capture_trace_memory_link`, then `capture_trace_complete` if `final` is set. A call succeeded
  only when its result has `status` `ok` (a transport success carrying a rejection did not).
- A turn is removed when all its calls succeeded and either `final` was set or the event is
  `session_end`. Every other turn stays. The state file is unlinked only when it holds no turn;
  leftovers go with the 7-day pruning.
- The flush budget (10 s, 1 s at `session_end`) is a start-next-call budget: no new RPC starts
  after it is spent, and a running RPC keeps the reused 5 s socket timeout. `session_end` is best
  effort: Vibe waits about 2 s for it on exit.

Identity: walk `/proc/<pid>/stat` parents from the hook (at most 6 levels) for the first
`~/.saltmdb/copilot_adapter_<pid>.json` that has `agent_id` equal to `vibe`, non-empty
`agent_session_id` and `db_path`, an `adapter_pid` that is alive and whose parent pid is `<pid>`.
None found: keep the turns. Pending turns are sent under whichever adapter is live when they
flush (one session has one adapter). `# shortcut:` the adapter keys on `COPILOT_LOADER_PID` when
that is set, so capture does not work for a Vibe started from inside Copilot.

Daemon port and token come from the same discovery file and checks as
`saltmdb-stop-trace-capture.py`; load that module with `importlib` and reuse `_daemon`,
`call_tool` and `_written_ids` instead of copying them.

`# shortcut:` comments: several sessions sharing one `vibe-app-server` would share one identity
file (upgrade when Vibe's shared app server becomes default); turns of a session that never
calls a SALTMDB tool are never recorded; `/proc` makes capture Linux-only.

The log `vibe-hook.log` (0600) holds event names, exception types and script names only, never
prompts, tool inputs or tokens.

## 3. `hooks/_saltmdb_hook_common.py`
`_transcript_roots()` gains `home / ".saltmdb" / "hooks" / "vibe"`.

## 4. Schema and harness value
- `db/schema.py`: the `conversation_traces` table definition and `_TRACE_HARNESS_CHECK_NEW`
  gain `'vibe'`; the current opencode-era CHECK string is appended to
  `_TRACE_HARNESS_CHECKS_OLD`; the docstring names `vibe`.
- `trace_service.Harness` and the `capture_trace_start` `harness` `Literal` in `mcp/tools.py`
  gain `"vibe"`.

## 5. Example config and docs
- `hooks/vibe-hooks-example.toml`: one `[[hooks]]` entry each for `session_start`, `pre_agent`,
  `pre_tool`, `post_tool`, `post_agent`, `session_end`, each running the adapter with
  `timeout = 60`.
- `INSTALL.md`: state that trace capture needs `SALTMDB_TRACE_CAPTURE_ENABLED` on both the MCP
  entry and the hook command; a Vibe block under section 4 with `[[mcp_servers]]` (`name = "saltmdb"`,
  `transport = "stdio"`, `startup_timeout_sec = 90`, `env` with `SALTMDB_AGENT_ID = "vibe"`),
  the hooks file location and `~/.vibe/AGENTS.md`.
- `hooks/README.md`, `SECURITY.md`, `docs/architecture.md`: name Vibe where harnesses and trace
  sources are listed; state that the synthetic transcript holds prompts and replies (truncated past
  100000 characters) and no tool inputs or outputs, that capture's pending-turn file holds prompts
  and first replies, and that files older than 7 days are pruned only when a new session starts.
- `docs/BACKLOG.md`: row BL-090 for Vibe support.

## 6. Trust boundary
Payload fields carry model- and tool-controlled text.
| Path | Disposition | Abuse-case test |
| --- | --- | --- |
| `session_id` used as a file name escapes the state directory | constrained (2.1) | `../x` creates no file anywhere |
| Tool input or output forges a record that satisfies a gate | removed: inputs are not copied (2.2) | Bash input `{"name":"x_search_memory"}`, a failed `search_memory`, a foreign tool ending in `search_memory`: the gate still denies |
| A foreign tool clears the retrieval-outcome flag or adds trace links | removed: SALTMDB calls only (2.1) | foreign `log_event` leaves the flag; foreign `store_memory` adds no write |
| A planted symlink redirects state writes | constrained: parent `lstat`, `O_NOFOLLOW`, regular files | symlinked transcript and symlinked `vibe` directory are not written through |
| State files expose conversation text to other users | constrained: 0700/0600 | file modes asserted |
| Quoted sentinel text hides a risky turn from the critique gate | removed (2.2) | a prompt holding the sentinel after a Bash call still gets the critique prompt |
| Another process's identity file is picked up | constrained (2.4 identity checks) | wrong `agent_id` and wrong parent pid are ignored |
| Unbounded payloads fill the disk | constrained: per-read and cumulative limits (2.1, 2.2, 2.4) | oversize payload writes nothing; caps enforced |

## 7. Out of scope
Pre-compaction and session-end reminder hooks (Vibe has no compaction hook and ignores
`session_end` output); a2amx; renaming `copilot_session`; Windows and macOS capture; personal
wiring outside this repository.

## 8. Acceptance
- `./verify` exits 0. Baseline on `develop` eb5b45a: 3763 passed, 10 skipped.
- `hooks/tests/test_vibe_hook.py` drives the script as a subprocess with a temporary `HOME` and
  covers: every row of the 2.3 table; each name mapping; a rejected
  SALTMDB result sets no flag and writes no record; a seen memory's repeat CLI row is suppressed;
  repeated searches and uneven line sizes stay under the transcript cap; a stalled fake daemon;
  mixed flush outcomes; a subagent's gate honouring the parent's search; deny translation including two joined
  `post_agent` reasons; the gate denying a Bash call before `search_memory` and allowing it
  after; each row of section 6; capture off writes no turn state; capture with no identity file
  keeps turns; capture with a fake daemon sends start, link, complete in order with the first
  answer; a failed RPC keeps the turn.
- `tests/test_vibe_harness.py`: an opencode-era database accepts `harness="vibe"` after
  migration and keeps its rows, links and messages.
- Mutation check in a scratch copy for the 2.4 flush rules and the 2.1 validation.
- `scripts/prepush-fast.sh` exits 0.
- CodeScene: `scripts/codescene-count.sh compare scratch-codescene/55e6daa42e91db6968ae460ceff7a52b85e70ba7 <candidate>`
  (candidate from `scan --index` with the files staged) shows no `added` finding, or each one is
  explained in the report. Baseline at `eb5b45a`: 1685 findings.
- Live check by the owner after install: one Vibe session produces a trace visible in the viewer.

## 9. Claims about existing code

| Claim | Where | Verified how |
| --- | --- | --- |
| The related-memories hook queries only with `last_assistant_message` | `hooks/saltmdb-stop-related-memories.py` `_query_rows` | read |
| The search gate matches `name`/`tool`/`toolName` keys on any transcript line and allows an empty transcript | `hooks/saltmdb-pre-tool-search-gate.py` | read |
| The circuit breaker counts `"event_type": "issue"` lines holding the error code | `hooks/saltmdb-post-tool-failure-circuit-breaker.py` | read |
| Transcripts are read only under an allowlist that lacks `~/.saltmdb/hooks/vibe` | `hooks/_saltmdb_hook_common.py` `_transcript_roots` | read |
| The adapter publishes `copilot_adapter_<COPILOT_LOADER_PID, else ppid>.json` for any harness when capture is enabled, and removes it on close | `src/saltmdb/mcp/server.py`, `mcp/copilot_session.py` | read |
| `capture_trace_complete` never overwrites a completed trace | `domain/services/trace_service.py` | read |
| Harness CHECK is widened from a list of old strings and refuses unknown ones | `src/saltmdb/db/schema.py` `_allow_trace_harnesses` | read |
| Only two test files pin the current harness set | `tests/test_omp_harness.py`, `tests/test_copilot_harness.py` | grep for `opencode` |
| `post_tool` payloads carry no `turn_id`; exit waits 2 s for `session_end` | Vibe `app_server/_hook_runner.py`, `_host_hooks.py` | read, probed |
