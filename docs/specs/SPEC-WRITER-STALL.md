# SPEC-WRITER-STALL: a slow write must not stall reads and connects

## 0. Status

LOCKED (2026-12-29).

- Backlog item: BL-091. context_id `saltmdb-writer-stall`.
- Baseline: commit `29487ec`; `./verify` on the same source tree: 3763 passed, 10 skipped.
- Location and branch: worktree `scratch-worktrees/writer-stall`, branch
  `feature/daemon-writer-stall`. Use the worktree's own `.venv` (`uv sync --extra dev`).
- Test seams: `DbWriteCoordinator`, `_DaemonState`, `daemon_client.call_method`, `RpcBackend.call`,
  `trace_service.search_traces` / `get_trace`.
- Scope (may edit): `src/saltmdb/config.py`, `src/saltmdb/daemon/db_write_coordinator.py`,
  `src/saltmdb/daemon/server.py` (`_record_agent_session`, `close_agent_session`),
  `src/saltmdb/daemon/client.py` (`_send_call_request`, and the comment near the hello read that
  promises durable registration), `src/saltmdb/domain/services/trace_service.py`
  (`_run_read_sweep`, `_sweep_abandoned_traces`, `_trace_search_rows`,
  `get_trace`), `src/saltmdb/mcp/tools.py` (`_rpc_dispatch_with_recovery`,
  `_rpc_read_retry`, their response helpers and `_search_envelope`), `tests/test_writer_stall.py` (new),
  `tests/test_daemon_server.py`, `tests/test_daemon_client.py`, `tests/test_db_write_coordinator.py`,
  `tests/test_mcp_tools.py`, `tests/test_trace_service.py`, `tests/test_rpc_backend_starting.py`
  (only assertions this change invalidates, plus new cases), `docs/architecture.md`,
  `docs/BACKLOG.md` (row BL-091).
- Does not touch: `dispatch.py`, `MUTATING_TOOLS`, schema, hooks, the hello client timeouts.
- Hand-off rule: the developer leaves the diff uncommitted and unmerged for review.

## 1. Why

On a busy host, calls from several agents hung for over 100 s and then failed. The daemon stayed up.
All writes run on one writer thread, and three request paths that are not writes wait for it without
a limit: session hello (`record_agent_session`), goodbye (`close_agent_session`) and the trace sweep
in `search_traces` / `get_trace`. One slow write therefore stalls connecting, disconnecting and those
reads. Nothing logs which write was slow. A read that times out is retried once, doubling the wait to
about 120 s, and then surfaces as a generic error.

The disk stall itself is outside SALTMDB. This change bounds what waits behind it.

Rejected: dropping the trace sweep from reads (stale `pending` traces); making the three writes
never wait (changes visible behaviour on a healthy daemon); a second writer connection (breaks the
single-writer design).

## 2. Decisions

- D1. A best-effort write is waited for at most `DAEMON_BEST_EFFORT_WRITE_WAIT_S = 2.0`. After that
  the request proceeds. The job stays queued and runs unless the daemon drains first: a shutdown,
  including the idle grace shutdown 30 s after the last goodbye, fails queued jobs, and the session
  row is then reconciled as orphaned at the next start. Every late failure is logged.
- D2. The three best-effort writes are `record_agent_session`, `close_agent_session` and the trace
  sweep. Within the wait, behaviour is unchanged, including hello rejecting a failed registration.
- D3. The foreground queue is FIFO, so an admitted registration runs before any later foreground
  write from that session. A background activity update may overtake it and then changes nothing.
  `record_agent_session` and `close_agent_session` take their timestamp when the request arrives,
  not when the job runs.
- D3a. Hello is not refused because the writer is busy: that would make the MCP server fail to
  connect, which is the harm being fixed. If a registration fails after the bound, the daemon marks that session's record `closing`, so the next call gets `CALLER_SESSION_INVALID` and the adapter
  says hello again, retrying the registration. A failure within the bound rejects hello as before.
  Registration rejects a present non-string `agent_session_id`, `agent_id` or `cwd`, falsy values
  included, before queueing, and unregisters the session as other registration failures do.
  Order matters, because a done-callback on a finished future runs at once: publish the record
  first, then attach the revoking callback, then answer hello. Under `_leases_changed`, the callback
  acts only if the session slot still holds that same record object (slot ids can be reused). The
  record is marked, not popped, and `_sessions` keeps the id, so held leases, goodbye drain and close
  work as before. A call already accepted is not undone. The adapter reconnects and resends once; a
  second invalidation reaches the caller.
- D4. A trace read never shows an abandoned trace as `pending`, whether or not the sweep has run:
  `search_traces` and `get_trace` report `incomplete` for a pending row that meets the sweep's own
  condition. The condition (pending, and the session ended or `created_at` older than the cutoff) is written
  once and used by both the sweep, with its optional scopes and timeout, and the reads, which alias
  the table `ct`. It reads committed data: a queued goodbye does not count yet, and an older queued
  completion may later turn a shown `incomplete` into `completed`.
- D5. The coordinator logs a WARNING for a job whose queue wait plus run time exceeds
  `DAEMON_SLOW_WRITE_LOG_S = 5.0` (label, wait seconds, run seconds, queue depth), and, while a
  caller has waited that long for an unfinished job, one WARNING naming the job it waits for, the
  active job label and the queue depth. When a best-effort wait expires, one WARNING with the same
  three facts (a stall in which nobody waits longer). Logs hold labels and numbers only.
- D6. A call whose socket times out (`DAEMON_RPC_CALL_TIMEOUT_S`, unchanged) raises
  `DaemonRpcError("CALL_TIMEOUT", message)`. A read is not retried; it returns
  the standard rejection envelope `rejected([error("DAEMON_TIMEOUT", advice)])`, and every public
  read tool passes that envelope through unchanged, never as an empty success. A write returns the existing
  `DAEMON_CONNECTION_LOST_DURING_WRITE` response with advice that says the daemon did not answer in
  time, the outcome is unknown, and to check before retrying. Connection losses that are not
  timeouts behave as before.

## 3. Changes per file

- `config.py`: the two constants, next to `DAEMON_RPC_CALL_TIMEOUT_S`.
- `db_write_coordinator.py`:
  - `_execute_job`: measure wait (`enqueued_at` to start) and run time; apply D5 after the job
    settles, for success and failure.
  - `submit` / `submit_maintenance` with `wait=True`: wait with
    `concurrent.futures.wait([future], timeout=DAEMON_SLOW_WRITE_LOG_S)`; if not done, log once
    (D5), then `future.result()`. A job's own exception, including `TimeoutError`, propagates
    unchanged.
  - New module function `settle_best_effort(coordinator, submitted, label)`, where `submitted` is
    the value of `submit(..., wait=False)`. If it is not a `Future`, return `None`. Otherwise wait up
    to `DAEMON_BEST_EFFORT_WRITE_WAIT_S`. When done, raise its exception if any and return `None`.
    When not, log the expiry warning (label, `active_label` and `queue_depth` read with `.get` from
    `coordinator.telemetry()`), add a done-callback that logs a late failure, and return the
    pending `Future` so the caller can attach its own callback.
- `server.py`: `_record_agent_session` and `close_agent_session` submit with `wait=False` and pass
  the result to `settle_best_effort`, inside the existing error handling.
- `trace_service.py`: `_run_read_sweep` does the same for its coordinator branch. A submit that
  raises behaves as before.
- `client.py` `_send_call_request`: catch `TimeoutError` from send or receive before the existing
  `(OSError, FrameError)` clause and raise `CALL_TIMEOUT`. The connect phase is unchanged.
- `mcp/tools.py` `_search_envelope`: return a dict whose `status` is `rejected` unchanged, before
  any result handling (the other read wrappers already do).
- `server.py` comments that say registration is written before hello succeeds, and the matching
  `_run_read_sweep` comment, are corrected.
- In `db_write_coordinator.py`, `submit` has a `wait` parameter, so call `concurrent.futures.wait`
  by a qualified name. Keep the inline return for nested submits and the current callback order.
- `mcp/tools.py`: handle `CALL_TIMEOUT` as in D6 next to `MID_CALL_FAILURE`, also when it is raised
  by the retry in `_rpc_read_retry`. A tool in neither tool set re-raises.
- `docs/architecture.md`: one paragraph in the daemon section: best-effort writes are bounded,
  slow writes are logged, a timed-out call is reported as such.

## 4. Out of scope

Why the disk stalls; the timeout being per socket operation rather than total; calls of one adapter
queueing behind each other on its session lock; `capture_trace_memory_link` consuming an item whose
write reply was lost, and public tools treating `DAEMON_STARTING` as a result (both existed before;
record them in the BL-091 row as follow-ups); adapter start-up time (BL-016); the MCP client dropping a server; moving other
work off the writer thread; new telemetry fields; the daemon-side hello client timeouts.

## 5. Acceptance

New tests fail on `29487ec` first unless marked contract. Hold the writer with a job that blocks on
an `Event`; shorten the two constants by patching them. No test sleeps for a real 60 s.

1. With the writer held, hello succeeds within the bound, and the registration row exists after the
   writer is released.
2. With the writer held, `close_agent_session` returns within the bound; the row gets `ended_at`
   after release.
3. With the writer held, `search_traces` and `get_trace` return their data.
4. Contract: a registration that fails within the bound still rejects hello; an idle writer's
   hello, goodbye and sweep have taken effect when the call returns.
5. A registration that fails after the bound is logged, does not raise, and the next call with that
   capability gets `CALLER_SESSION_INVALID`; before the failure it is accepted and a wrong one is
   rejected. Also: a future that fails just as the callback is attached still revokes; a replaced
   slot is left alone; goodbye with an outstanding lease still drains and closes; a second
   invalidation is not retried again. Non-string `agent_session_id`, truthy and falsy, rejects hello.
   A held writer plus `coordinator.begin_draining()` through the shutdown path logs the dropped
   close. With the writer held, both reads show ended-session and old pending traces as
   `incomplete`, keep fresh pending and terminal ones, and the sweep persists it after release.
6. D5: a slow job logs label, wait and run; a long wait logs the active label once; a fast job logs
   nothing; a job raising `TimeoutError` still raises it to the caller; an expired best-effort wait logs once;
   `submit_maintenance`, a slow failing job and a nested submit behave. Held writers are released in
   `finally`, and every call that could block runs on a thread joined with a deadline.
7. D6 (public wrappers: assert `status == "rejected"` and `errors[0]["code"] == "DAEMON_TIMEOUT"`;
   every wrapper case except `search_memory`, the unknown-tool re-raise, and nested submit and
   `TimeoutError` propagation in item 6 are contract tests): a receive timeout gives `CALL_TIMEOUT`; a read returns `DAEMON_TIMEOUT` after exactly one
   call; a write returns the lost-write status with the timeout advice; a timeout on the retry of a
   dropped read is also `DAEMON_TIMEOUT`; a dropped connection still retries a read (contract);
   a send timeout behaves like a receive timeout; a connect timeout still retries (contract); a tool
   in neither set re-raises. For every public tool in `READ_TOOLS`, a backend returning the timeout
   envelope yields that envelope unchanged.
8. Several concurrent hellos and trace searches against a held writer all complete within the bound.
9. Mutation check in a scratch copy: restore each blocking wait in turn, and remove the no-retry
   rule; name the failing test for each.
10. `./verify` exits 0, run only after the architect confirms no other heavy run is active.
    `scripts/prepush-fast.sh` exits 0. `scripts/codescene-count.sh compare` of a scan of `29487ec`
    and a `scan --index` of the staged change adds no finding, or each is explained; unstage after.

## 6. Claims about existing code

| Claim | Where | Verified how |
| --- | --- | --- |
| `submit(wait=True)` blocks on `future.result()` with no timeout | `daemon/db_write_coordinator.py` `submit` | read |
| Hello waits for `record_agent_session`; goodbye for `close_agent_session` | `daemon/server.py` `_record_agent_session`, `close_agent_session` | read; seen delayed in a daemon log |
| Only the trace reads queue a write and wait | `daemon/dispatch.py` `MUTATING_TOOLS`, `_dispatch_tool_inner`; grep of `coordinator.submit` | read |
| Touch-session already uses `wait=False` with a failure callback | `daemon/server.py` | read |
| A receive timeout becomes `MID_CALL_FAILURE`, and reads retry once | `daemon/client.py` `_send_call_request`, `mcp/tools.py` `_rpc_dispatch_with_recovery` | read |
| `MID_CALL_FAILURE` has no other consumer | grep of `src` | read |
| Test fakes of `submit` return the operation's value, not a `Future`, for `wait=False` | `tests/test_daemon_server.py` `_ImmediateCoordinator` | read |
| `_list_result`, `get_*`, `retrieve_context`, `get_events` and trace wrappers keep a rejection envelope; `_search_envelope` turns it into an empty success | `mcp/tools.py` | read |
| Draining fails queued jobs | `db_write_coordinator.py` `begin_draining` | read |
| `CALLER_SESSION_INVALID` makes the adapter reconnect and resend once | `daemon/client.py` `_response_requests_retry` | read |
| The sweep's condition is: pending, and the session ended or the trace older than 3600 s | `trace_service.py` `_sweep_abandoned_traces` | read |
| A test pins `("record_agent_session", "foreground", True)` and must change to `False` | `tests/test_daemon_server.py:122` | read |

## Amendment 1: no write commits for a session whose registration failed

Owner decision (2026-12-29). Supersedes D3a's "a call already accepted is not undone" for writes.

**Why.** A write accepted under a provisional capability is queued behind the registration. If the
registration then fails, D3a still lets that write commit with no session row, so the session is
missing from the viewer and the handover digest.

**D7.** A tool write is checked on the writer thread, when its job starts: if the caller's
registration job failed or was cancelled, the job runs nothing and the daemon answers
`CALLER_SESSION_INVALID`. The adapter's existing path then says hello again and resends once. The
FIFO lane guarantees the registration has finished by then. The check reads the registration
`Future` itself, so it does not depend on callback order. Each session record holds its own future,
so a reconnect is judged by the new one only.

Only `tool:…` jobs are checked. The read-side `trace-sweep:…` cleanup (not attributed to the
caller), session open, touch and close, and telemetry are exempt. A job the daemon cancels while
draining never runs and keeps its shutdown error.

**Changes** (`daemon/server.py` only; `dispatch.py` stays untouched):
- `_AgentSession` gains `registration: Future | None`, set to what `settle_best_effort` returns (the
  pending future, else `None`).
- A new exception type for the refused write.
- `_handle_tool_call`: when the caller record's `registration` is not `None`, finished or not (a failure can land between
  lease and dispatch), pass `dispatch_tool` a
  thin wrapper around the coordinator. Its `submit` wraps only jobs labelled `tool:…` with the check
  and passes `priority` and `wait` on; every other attribute delegates to the coordinator. Capture that future from the record itself, never from `closing` or a new lookup. Raise the new
  exception before calling the job's function, only for a failed or cancelled future. Catch it
  inside the existing lease `try`/`finally`, before the outer handler turns it into
  `INTERNAL_ERROR`, and return the `CALLER_SESSION_INVALID` error response. With `registration`
  `None` the coordinator is passed as now. `submit` keeps its defaults.
- D3a's revocation callback stays: it rejects calls that arrive after the failure.

Not covered: background telemetry rows, and calls that carry no caller session (CLI).

**Acceptance** (added to section 5; same held-writer and deadline rules):
11. Write queued, registration then succeeds: the write commits once.
12. Write queued, registration then fails: nothing commits, the response is
    `CALLER_SESSION_INVALID`, and `store_memory` and `log_event` are both covered.
13. Through the adapter client: that refused write is resent once after a new hello and commits once
    with a session row. The second registration is held past the best-effort bound (an early failure rejects hello
    instead); its refusal reaches the caller and commits nothing.
14. After a reconnect, a stale registration's failure does not refuse the new record's writes, and
    goodbye with that write outstanding still drains and closes.
15. A failure that lands after the lease is taken and before dispatch still refuses the write.
16. Mutation: removing the execution-time check fails item 12; checking only an unfinished future
    fails item 15.

**Claims about existing code**

| Claim | Where | Verified how |
| --- | --- | --- |
| Every mutating tool is submitted with a label starting `tool:` | `daemon/dispatch.py` `_dispatch_tool_inner` | read |
| `dispatch_tool` is given the coordinator by `_handle_tool_call` | `daemon/server.py` | read |
| `CALLER_SESSION_INVALID` is retried once after a forced reconnect, for reads and writes | `daemon/client.py` `_response_requests_retry` | read |
| Future done-callbacks and results are set on the writer thread before the next job starts | `daemon/db_write_coordinator.py` `_execute_job` | read |
