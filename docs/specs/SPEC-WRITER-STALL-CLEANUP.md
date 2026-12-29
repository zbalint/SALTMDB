# SPEC-WRITER-STALL-CLEANUP: the writer-stall fix adds no CodeScene finding

## 0. Status

LOCKED.

**Scope:** edit `src/saltmdb/mcp/tools.py`, `src/saltmdb/daemon/server.py`,
`src/saltmdb/daemon/client.py` and `tests/test_writer_stall.py`; create
`tests/_writer_stall_support.py` and `tests/test_writer_stall_*.py`; existing daemon or MCP test
files only to add the missing rejection tests of §3. Does not touch `trace_service.py`, the schema,
the protocol, the coordinator, `hooks/`, CI or configuration, or `docs/` other than this file.
Location: worktree `scratch-worktrees/writer-stall`, branch `feature/daemon-writer-stall`.
Test seams: `tools._rpc_dispatch_with_recovery`, `client._send_call_request`,
`_DaemonState` request handling. Context: `saltmdb-writer-stall`.

## 1. Why

`cs delta 29487ec c19bfdf` reports nine new findings from the fix (`SPEC-WRITER-STALL.md`). The
owner's rule is that a change introduces no new CodeScene finding. This is a restructure only:
behaviour, including the provenance, admission and unknown-outcome contracts of
`SPEC-WRITER-STALL.md`, stays exactly as committed.

Rejected: waivers or rule configuration (forbidden); netting new findings against fixed ones
(forbidden); splitting `server.py`, `client.py` or `tools.py` into modules (their size findings
predate the fix; unrelated restructuring).

## 2. Source changes

Keep every listed signature. New helpers are private and live next to their caller.

**`mcp/tools.py`, `_rpc_dispatch_with_recovery(db_path, tool_name, kwargs)`** (Complex Method).
Move the per-code decisions into two helpers:

- `_rpc_call_timeout_response(tool_name)`: read tool, the timeout read response; write tool, the
  lost-write response with `timeout=True`.
- `_rpc_connection_lost_response(db_path, tool_name, kwargs)`: read tool, `_rpc_read_retry`; write
  tool, the lost-write response.

Each returns a module-level `_UNHANDLED` sentinel for any other tool, never `None`: a successful
retry may return `None` and must be returned as is. The caller keeps `DaemonStartingError` first,
picks the helper by `e.code` (`CALL_TIMEOUT`, `MID_CALL_FAILURE`), and for any other code or
`_UNHANDLED` re-raises the original exception with a bare `raise`. Exceptions from the retry
propagate as now.

**`daemon/server.py`**

- `_RegistrationGuardedCoordinator.submit` (Complex Conditional): a module-level
  `_registration_failed(registration) -> bool` holds the test, evaluated inside `_guarded` at job
  execution time, never at submit time. It must not call `exception()` on a cancelled or
  unfinished future.
- `_DaemonState._record_agent_session` (Complex Method): extract
  `_submit_session_registration(agent_session_id, params) -> Future | None` (the submit and
  `settle_best_effort`), `_publish_agent_session(session_id, agent_session_id, pending) -> str`
  (capability, record, lock, done callback; returns the capability) and
  `_registration_error_code(exc) -> str`. Publication stays before the callback is attached. Submit
  and publish are called inside the existing `try`; `_registration_error_code` is called in the
  `except` after unregister and log. It returns `DAEMON_SHUTTING_DOWN` first on a matching
  `str(exc)`, then on a `CoordinatorUsageError` with that `code` (early returns, not one combined
  expression); otherwise `INTERNAL_ERROR`. The coordinator may be passed in or re-narrowed locally
  for mypy.
- `_DaemonState._handle_tool_call` (Complex Method): extract a validation helper (unknown tool, no
  coordinator, kwargs not an object, `owner_id`, in that order, then caller-session validation
  stays after them) that returns either the error response or the validated tool and kwargs, and
  `_dispatch_for_caller(request_id, tool, kwargs, caller_record) -> dict` (guarded or plain
  coordinator, dispatch, `_RegistrationFailedError` mapping, lease release in `finally`). Keep
  `params.get("kwargs") or {}`. Any non-`None` registration is guarded, done or not. The lease is
  released exactly where it is now: for dispatch and response construction, including exceptions.
  The touch and the guard construction stay outside that `try`, as now; widening the release is a
  behaviour change and out of scope.

**`daemon/client.py`, `_send_call_request(info, method, params)`** (Complex Method). Extract
`_exchange_frame(sock, request)`: send and receive only, raising `_CallTimeout` from `TimeoutError`
first and `_MidCallFailure` from `OSError`/`FrameError`, both with `from e`; the caller still raises
`DaemonRpcError` from those. `settimeout`, `build_request` and the socket context stay in the
caller. A connect failure propagates as now.

If a named shape still raises a finding, extract one more private helper and say so in the REPORT.

## 3. Test changes

Split `tests/test_writer_stall.py` (1368 lines of code, five classes) by subject:

- `tests/_writer_stall_support.py`: module environment isolation (`setUpModule`,
  `tearDownModule`), the shared helpers, and a base `TestCase` holding the duplicated temp database,
  coordinator and `_DaemonState` set-up and tear-down.
- `tests/test_writer_stall.py` (coordinator), `_server.py`, `_trace.py`, `_timeout.py`,
  `_admission.py` (the `WriterStallAmendment1Tests` class).

Every new test module imports `setUpModule` and `tearDownModule`, so no test can open the default
database path. Same class names, test names and assertions (38 tests). The two large methods
(`WriterStallTraceTests.setUp` and
`test_reconnect_stale_registration_failure_does_not_refuse_new_write_and_goodbye_drains`) are
shortened by moving set-up or an exercise phase into named helpers, never by dropping or merging
assertions. The kept coordinator file has the module hooks too; re-export them under their own
names so ruff sees no unused import without a `noqa`.

First, on the unchanged code, add tests where no existing test pins the behaviour; they pass before
and after:

- each tool-call rejection (code and message), one case with combined faults showing the
  precedence, and a truthy non-object `kwargs`;
- a failed `hello` submit giving `DAEMON_SHUTTING_DOWN` by message, the same by
  `CoordinatorUsageError.code`, and `INTERNAL_ERROR` for another error (the existing draining test
  rejects before registration);
- a dropped read whose retry returns `None` yields `None`.

## 4. Claims about existing code

| claim | file:line | verified how |
|---|---|---|
| `_send_call_request` is used by a test by name | `tests/test_daemon_sink_port.py` | grep |
| `tools._rpc_dispatch_with_recovery` is monkeypatched by name | `tests/test_mcp_graph_tools_v2.py` | grep |
| the dispatch function branches on two codes and re-raises otherwise | `mcp/tools.py:309` | read |
| `submit` wraps only `tool:` labels | `daemon/server.py:67` | read |
| the two set-ups in the server and amendment classes are identical but for the file name | `tests/test_writer_stall.py:256`, `:976` | read |

## 5. Out of scope

Any behaviour, message, log or timing change; the degraded size and mean-complexity findings that
predate the fix (report their before and after numbers); `get_trace`'s existing Large Method
finding; BL-091; isolating the whole suite from the default database path.

## 6. Acceptance

Tests run only with a disposable `HOME`, `SALTMDB_DB_PATH` and `XDG_RUNTIME_DIR`, using the
worktree's `.venv`.

1. Every test of the old `tests/test_writer_stall.py` exists with the same class and name
   (`pytest --collect-only -q` before and after differs only by file); added tests are listed.
2. `cs delta 29487ec --staged` (it covers the committed fix plus the staged change) shows no
   "New issue", and no degraded finding that `cs delta 29487ec c19bfdf` did not already show. A
   network or token failure is not a pass.
3. `scripts/codescene-count.sh scan 29487ec`, `scripts/codescene-count.sh scan --index`, then
   `compare <base dir> <index dir>` with the directories the scans print. `compare` exits 0 even on
   increases: read it; no delta is positive and the "added" table is empty.
4. Mutation checks in a scratch copy, each killed by a named test: guard not applied; receive
   timeout mapped to `MID_CALL_FAILURE`; timed-out write re-raised; dropped read not retried;
   done callback not attached; caller lease not released; `owner_id` check removed.
5. No new `noqa`. `./verify` exits 0 and `scripts/prepush-fast.sh` exits 0.
