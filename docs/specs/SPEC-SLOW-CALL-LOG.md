# SPEC-SLOW-CALL-LOG: the daemon log shows where a slow RPC call is stuck

## 0. Status

LOCKED.

**Scope.** Edit: `src/saltmdb/daemon/slow_call_monitor.py` (new), `src/saltmdb/daemon/server.py`,
`src/saltmdb/config.py`, `tests/test_slow_call_monitor.py` (new), `tests/test_daemon_server_main.py` (fake state only),
`docs/architecture.md`,
`docs/BACKLOG.md`. Does not touch: `daemon/client.py`, `daemon/dispatch.py`,
`daemon/db_write_coordinator.py`, `daemon/embed_stall_monitor.py`, `domain/`, `db/`, `mcp/`.
Location: main checkout, branch `feature/slow-call-log` off `develop`. Public test seams:
`SlowCallMonitor` and `_DaemonState.handle_request`. Task context: `saltmdb-slow-call-log`.

## 1. Why

Read calls have run past the client's 60 s receive timeout on a loaded host while the daemon log
had no line for them. BL-091 logs slow **writer** jobs only; a read such as `search_memory` does
not queue a write before it answers, so nothing records it. Without knowing whether the time goes
into model inference, SQLite, a lock or paging, no fix can be chosen.

Chosen: one watchdog that samples the stack of a call that is still running, plus host pressure.
Rejected: per-stage timers inside the search code (many edits, and they only report stages someone
thought of); logging only after completion (a hung call never completes, and the client has gone
before a late one does); one `threading.Timer` per call (a thread per RPC).

Claims about existing code (read or probed on `develop` at `98c289c`):

| Claim | Where | How |
|---|---|---|
| The slow-job log covers writer jobs only | `daemon/db_write_coordinator.py`, `_log_slow_job`, `_wait_for_result` | read |
| Dispatch telemetry records latency only after the call ends | `daemon/dispatch.py`, `dispatch_tool` `finally` | read |
| Every RPC, hello and goodbye included, passes `_DaemonState.handle_request` | `daemon/server.py`, `_RpcRequestHandler.handle`, `_session_loop` | read |
| Session-loop tests use fake states that only have the handler's methods | `tests/test_daemon_server.py`, session-loop tests | read |
| `main()` tests replace `_DaemonState` with a fake | `tests/test_daemon_server_main.py`, `test_main_starts_probe_thread_before_durable_services` | read |
| The RPC method is caller text until `_route_request` validates it | `daemon/server.py`, `handle_request` | read |
| `/proc/pressure/io` is readable here; `/proc/self/stat` field 12 is `majflt` | host | probed; field number from proc(5) |

## 2. `src/saltmdb/config.py`

Next to `DAEMON_SLOW_WRITE_LOG_S`:

```python
# Slow-call visibility (daemon/slow_call_monitor.py): elapsed times at which a still-running RPC
# call is reported with its stack, and the duration above which a finished call is reported.
DAEMON_SLOW_CALL_REPORT_S = (10.0, 30.0, 55.0)  # 55 s is just before DAEMON_RPC_CALL_TIMEOUT_S
DAEMON_SLOW_CALL_LOG_S = 5.0
DAEMON_SLOW_CALL_TICK_S = 1.0
```

## 3. `src/saltmdb/daemon/slow_call_monitor.py` (new)

`SlowCallMonitor`, stdlib only, shaped like `EmbedStallMonitor` (daemon thread, stop event).

- `__init__(self, *, clock: Callable[[], float] = time.monotonic)`. Thresholds are read from
  `config` at use.
- `track(label: str)`: context manager. Registers the current thread's call under a lock with its
  start time, a process-wide increasing call number and the process major-fault count; removes it
  on exit, exceptions included. On exit, when elapsed >= `DAEMON_SLOW_CALL_LOG_S`, logs one
  WARNING:
  `Slow RPC call finished label=%s call=%d elapsed_s=%.3f majflt=%s %s`
- `check()`: one watchdog pass, public so tests need no sleeping. For each registered call that has
  reached the next unreported value of `DAEMON_SLOW_CALL_REPORT_S`, logs one WARNING:
  `Slow RPC call in flight label=%s call=%d elapsed_s=%.1f majflt=%s %s\n%s`
  where the last field is that thread's stack. A call that passed several thresholds between two
  passes is reported once. At most `len(DAEMON_SLOW_CALL_REPORT_S)` reports per call.
  When the gap since the previous pass exceeds `DAEMON_SLOW_CALL_TICK_S + DAEMON_SLOW_CALL_LOG_S`,
  also logs `Slow-call monitor pass was late by %.1fs %s` (process or host stalled).
- `start()` / `stop()`: the thread runs `check()` every `DAEMON_SLOW_CALL_TICK_S`. An exception
  from `check()` is logged as above and the loop continues.
- `majflt` is the number of major page faults of this process since the call started.
- The host field is `load1=%.2f io_full_avg10=%.2f mem_full_avg10=%.2f` from `os.getloadavg()`,
  `/proc/pressure/io` and `/proc/pressure/memory`. When any source cannot be read (Windows, older
  kernels) it is `host=unavailable`, and `majflt=unavailable` likewise; neither raises.
- Stack: from `sys._current_frames()`, at most the 30 innermost frames, each as
  `file:lineno in function`. No source text, no locals, no arguments. A thread with no frame gives
  `stack unavailable`. `file` is the base name of `f_code.co_filename`, the function is
  `f_code.co_name`; do not use `traceback` formatting.
- Attribution: handler threads are reused (one session loop serves many calls), so a stack must
  belong to the call it is logged for. `check()` reads the frames and builds the stack strings while
  holding the registry lock, keeps no frame reference afterwards, and logs outside the lock.
- One pass consumes every threshold a call has passed; the next pass does not catch up on them.
- "Late by" is the gap since the previous pass minus `DAEMON_SLOW_CALL_TICK_S`; the line is logged
  when that exceeds `DAEMON_SLOW_CALL_LOG_S`.
- Diagnostics never change a call's outcome: a failure while registering, sampling or logging in
  `track` does not replace the wrapped code's result or exception.
- Failures are logged as a fixed warning with the exception type name only
  (`Slow-call monitor failed: %s`), never `logger.exception` or the exception text.
- The stack shows Python call sites only. A call waiting on a worker shows the waiter, and code
  that holds the GIL or a starved process can delay the watchdog past every threshold; the late
  line says that happened, not why.

## 4. `src/saltmdb/daemon/server.py`

- `_DaemonState.__init__`: `self.slow_calls = SlowCallMonitor()`.
- New module function `_rpc_label(request: dict) -> str`: returns `tool_call:<tool>` when the
  method is `tool_call` and the tool is a key of `DISPATCH_TABLE`; the method name when it is one
  of `hello`, `goodbye`, `ping`, `viewer_status`, `run_librarian_now`,
  `run_backfill_chunk_embeddings_now`, `create_snapshot_now`; otherwise `other`. It never returns
  any other caller-supplied text and never raises, whatever the value types (an unhashable tool or
  method gives `other`). It runs before authentication and validation, so it checks that `params`
  is a dict and that method and tool are `str` before any lookup. Responses to malformed or null
  requests stay as they are.
- Rename the current `handle_request` body to `_route_request` (same signature; its existing
  `noqa` moves with it). The new `handle_request` only calls it inside
  `self.slow_calls.track(_rpc_label(request))` and returns its result. Both handler call sites
  stay unchanged, so fake states in existing tests keep working.
- In `main()`, call `state.slow_calls.start()` beside `stall_monitor.start()`. It is not stopped at
  shutdown; the thread is a daemon thread.
- `tests/test_daemon_server_main.py`: the `FakeState` of
  `test_main_starts_probe_thread_before_durable_services` gets `self.slow_calls`, a fake monitor,
  and the test asserts it was started once.

## 5. Docs

- `docs/architecture.md`, after the `Process memory` paragraph: two or three sentences naming the
  slow-call lines, their thresholds, and that they carry code locations and host pressure, never
  arguments.
- `docs/BACKLOG.md`: add `BL-092` (chore, in-progress) "The daemon log shows nothing for a slow
  read call", pointing to this spec. Choosing a fix from the collected lines stays open in that row.

## 6. Out of scope

Making any call faster; timeouts or retries; SQL or model timing inside `domain/`; client-side
logging; time spent receiving a request or sending a response; changing the BL-091 writer-job
logs or `EmbedStallMonitor`; metrics or viewer display. Only work inside `handle_request` is
tracked: the probe-port identify responder, the session close after a goodbye and the shutdown
drain are not. Existing log lines that print caller text are not changed.

## 7. Acceptance

Run tests with an empty `HOME` (some tests reach the default database path).

1. New tests in `tests/test_slow_call_monitor.py`, using an injected clock, no sleeps longer than
   needed to start a thread:
   - a tracked call below 5 s logs nothing; one above logs one `finished` line;
   - `check()` reports at 10, 30 and 55 s once each, and once when several passed together;
   - the in-flight line names the function the tracked thread is blocked in;
   - an exception inside `track` still unregisters the call;
   - a late pass logs the lateness line;
   - a later call on the same thread is never reported under
     the earlier label or call number;
   - `track` returns the wrapped result and raises the wrapped exception even when logging fails;
   - known tools and methods get their own label (a constant `other` must fail);
   - unreadable `/proc` gives `host=unavailable` and `majflt=unavailable` without raising;
   - an exception in one `check()` does not end the thread, and a sentinel in its message is not
     logged;
   - abuse: a request whose method or tool contains a newline and a fake log line, or is a list,
     is labelled `other`;
   - abuse: a slow call whose kwargs hold a sentinel string never puts the sentinel in any record of the monitor's logger, stack included;
   - `handle_request` returns the routed response and the call is registered while it runs.
2. `HOME=$(mktemp -d) .venv/bin/python -m pytest tests/test_slow_call_monitor.py
   tests/test_daemon_server.py tests/test_daemon_server_main.py tests/test_embed_stall_monitor.py -q`
   passes (baseline without the new file: 50 passed).
3. `./verify` exits 0.
4. CodeScene adds no new finding: the developer runs `cs delta` (uncommitted changes) and
   `cs check` on each new file; the architect runs `cs delta develop HEAD` after committing.
5. Mutation check in a scratch copy: break each behaviour in item 1 and name the test that fails.

## Amendment 1

1. **Replaces the `_route_request` bullet of §4.** Renaming the router makes CodeScene report its
   two existing findings as new ones, and the change must add none. `handle_request` keeps its name,
   body, signature and `noqa` line. A module-level decorator `_tracked_rpc` in `server.py` wraps
   it: the wrapper (`functools.wraps`, same signature) calls the undecorated function inside
   `self.slow_calls.track(_rpc_label(request))` and returns its result. No `_route_request` remains.
2. **§4, `main()`.** Starting both monitors through `_start_daemon_monitors(state, stall_monitor)`
   is accepted: the direct call would pass ruff's statement limit.
3. **§7 item 1, one more test.** With a tracked thread blocked more than 30 frames deep, the
   in-flight record holds exactly 30 stack lines, the innermost ones.
4. **§7 item 4.** `cs delta` shows no `introduced` finding. The existing
   `Lines of Code in a Single File` finding of `server.py` grows by the added lines; that is
   accepted.
