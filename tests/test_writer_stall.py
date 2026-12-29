"""Tests for SPEC-WRITER-STALL: bounded best-effort waits, slow-write logging, and CALL_TIMEOUT."""

from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from saltmdb import config
from saltmdb.daemon import client as daemon_client
from saltmdb.daemon import protocol
from saltmdb.daemon.db_write_coordinator import (
    DbWriteCoordinator,
)
from saltmdb.daemon.server import _DaemonState
from saltmdb.db.schema import init_db
from saltmdb.domain.services import trace_service
from saltmdb.mcp import tools
from saltmdb.mcp.identity import SESSION_IDENTITY


_MODULE_TMP: tempfile.TemporaryDirectory[str] | None = None
_MODULE_ENV_PATCH = None


def setUpModule() -> None:
    global _MODULE_TMP, _MODULE_ENV_PATCH
    _MODULE_TMP = tempfile.TemporaryDirectory(prefix="writer-stall-module-")
    module_db = str(Path(_MODULE_TMP.name) / "module.db")
    _MODULE_ENV_PATCH = patch.dict(os.environ, {"SALTMDB_DB_PATH": module_db})
    _MODULE_ENV_PATCH.start()


def tearDownModule() -> None:
    global _MODULE_TMP, _MODULE_ENV_PATCH
    if _MODULE_ENV_PATCH is not None:
        _MODULE_ENV_PATCH.stop()
        _MODULE_ENV_PATCH = None
    if _MODULE_TMP is not None:
        _MODULE_TMP.cleanup()
        _MODULE_TMP = None


def _run_with_deadline(fn, timeout: float = 2.0):
    """Run ``fn`` on a daemon thread and join with a deadline, returning its value or raising."""
    box: list[object] = []
    err: list[BaseException] = []

    def _target():
        try:
            box.append(fn())
        except BaseException as exc:  # pragma: no cover - test helper
            err.append(exc)

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        raise TimeoutError(f"call did not finish within {timeout:.2f}s")
    if err:
        raise err[0]
    return box[0] if box else None


def _wait_until(predicate, timeout: float = 3.0, message: str = "condition not met") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(message)


def _hold_writer(coordinator: DbWriteCoordinator) -> tuple[threading.Event, Future]:
    entered = threading.Event()
    release = threading.Event()

    def _blocker(_conn):
        entered.set()
        release.wait(timeout=10.0)

    fut = coordinator.submit("holder", _blocker, priority="foreground", wait=False)
    assert isinstance(fut, Future)
    assert entered.wait(timeout=5.0), "writer did not start blocker job"
    return release, fut


class WriterStallCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "writer.db")
        conn = init_db(self.db_path)
        conn.close()
        self.coordinator = DbWriteCoordinator(self.db_path)
        self.coordinator.start()

    def tearDown(self):
        self.coordinator.shutdown(2)
        self.tmp.cleanup()

    def test_slow_job_logs_label_wait_run_and_queue_depth(self):
        with (
            patch.object(config, "DAEMON_SLOW_WRITE_LOG_S", 0.05),
            self.assertLogs("saltmdb.daemon.db_write_coordinator", level="WARNING") as logs,
        ):
            _run_with_deadline(
                lambda: self.coordinator.submit("slow_write", lambda _c: time.sleep(0.08)),
                timeout=3.0,
            )
        joined = "\n".join(logs.output)
        self.assertIn("slow_write", joined)
        self.assertIn("wait_s=", joined)
        self.assertIn("run_s=", joined)
        self.assertIn("queue_depth=", joined)

    def test_long_wait_logs_active_label_once_and_slow_job_on_settle(self):
        release, holder = _hold_writer(self.coordinator)
        try:
            with (
                patch.object(config, "DAEMON_SLOW_WRITE_LOG_S", 0.05),
                self.assertLogs("saltmdb.daemon.db_write_coordinator", level="WARNING") as logs,
            ):
                t = threading.Thread(
                    target=lambda: self.coordinator.submit("waiter", lambda _c: "ok"),
                    daemon=True,
                )
                t.start()
                _wait_until(
                    lambda: any(
                        "Waiting for DB write job" in m and "label=waiter" in m for m in logs.output
                    ),
                    timeout=3.0,
                    message="wait warning not emitted before deadline",
                )
                release.set()
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                holder.result(timeout=3.0)
        finally:
            release.set()
        wait_warnings = [
            msg
            for msg in logs.output
            if "Waiting for DB write job" in msg and "label=waiter" in msg
        ]
        self.assertEqual(len(wait_warnings), 1)
        self.assertIn("active_label=holder", wait_warnings[0])
        self.assertIn("queue_depth=", wait_warnings[0])

    def test_fast_job_logs_no_warning(self):
        logger = logging.getLogger("saltmdb.daemon.db_write_coordinator")
        records: list[logging.LogRecord] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = _Capture(level=logging.WARNING)
        logger.addHandler(handler)
        try:
            with patch.object(config, "DAEMON_SLOW_WRITE_LOG_S", 5.0):
                _run_with_deadline(
                    lambda: self.coordinator.submit("fast_write", lambda _c: 1), timeout=3.0
                )
        finally:
            logger.removeHandler(handler)
        self.assertEqual(records, [])

    def test_job_raising_timeout_error_propagates_unchanged(self):
        """Contract test: TimeoutError raised by a job propagates to the caller."""

        def _boom(_c):
            raise TimeoutError("boom timeout")

        with self.assertRaises(TimeoutError) as ctx:
            _run_with_deadline(lambda: self.coordinator.submit("timeout_job", _boom), timeout=3.0)
        self.assertEqual(str(ctx.exception), "boom timeout")

    def test_slow_failing_job_logs_warning_and_raises(self):
        def _slow_boom(_c):
            time.sleep(0.08)
            raise RuntimeError("write exploded")

        with (
            patch.object(config, "DAEMON_SLOW_WRITE_LOG_S", 0.05),
            self.assertLogs("saltmdb.daemon.db_write_coordinator", level="WARNING") as logs,
            self.assertRaisesRegex(RuntimeError, "write exploded"),
        ):
            _run_with_deadline(
                lambda: self.coordinator.submit("slow_fail", _slow_boom), timeout=3.0
            )
        self.assertTrue(any("slow_fail" in m and "run_s=" in m for m in logs.output))

    def test_submit_maintenance_logs_slow_and_returns_value(self):
        with (
            patch.object(config, "DAEMON_SLOW_WRITE_LOG_S", 0.05),
            self.assertLogs("saltmdb.daemon.db_write_coordinator", level="WARNING") as logs,
        ):
            res = _run_with_deadline(
                lambda: self.coordinator.submit_maintenance(
                    "maint_slow", lambda _c: (time.sleep(0.08), "done")[1]
                ),
                timeout=3.0,
            )
        self.assertEqual(res, "done")
        self.assertTrue(any("maint_slow" in m for m in logs.output))

    def test_nested_submit_runs_inline_contract(self):
        """Contract test: nested submit executes inline on the writer transaction connection."""
        result = _run_with_deadline(
            lambda: self.coordinator.submit(
                "outer",
                lambda c: self.coordinator.submit("inner", lambda inner_c: inner_c is c),
            ),
            timeout=3.0,
        )
        self.assertTrue(result)

    def test_expired_best_effort_wait_logs_once(self):
        from saltmdb.daemon.db_write_coordinator import settle_best_effort

        release, holder = _hold_writer(self.coordinator)
        try:
            with (
                patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                self.assertLogs("saltmdb.daemon.db_write_coordinator", level="WARNING") as logs,
            ):
                fut = self.coordinator.submit("be_job", lambda _c: "late", wait=False)
                pending = _run_with_deadline(
                    lambda: settle_best_effort(self.coordinator, fut, "be_job"),
                    timeout=1.5,
                )
                self.assertIs(pending, fut)
                release.set()
                holder.result(timeout=3.0)
                assert pending is not None
                pending.result(timeout=3.0)
        finally:
            release.set()
        expiry = [m for m in logs.output if "Best-effort DB write wait expired" in m]
        self.assertEqual(len(expiry), 1)
        self.assertIn("label=be_job", expiry[0])
        self.assertIn("active_label=holder", expiry[0])
        self.assertIn("queue_depth=", expiry[0])


class WriterStallServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "server.db")
        self._env_patch = patch.dict(os.environ, {"SALTMDB_DB_PATH": self.db_path})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        conn = init_db(self.db_path)
        conn.close()
        self.coordinator = DbWriteCoordinator(self.db_path)
        self.coordinator.start()
        self.state = _DaemonState(self.db_path, key="k", foreground=True)
        self.state.auth_token = "tok"
        self.state.coordinator = self.coordinator

    def tearDown(self):
        self.coordinator.shutdown(2)
        self.tmp.cleanup()

    def _read_session_row(self, session_id: str):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(
                "SELECT session_id, agent_id, cwd, started_at, ended_at "
                "FROM _agent_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()

    def test_hello_succeeds_while_writer_held_and_persists_after_release(self):
        release, holder = _hold_writer(self.coordinator)
        try:
            with patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05):
                resp = _run_with_deadline(
                    lambda: self.state.handle_request(
                        protocol.build_request(
                            "hello",
                            {"agent_session_id": "s-held", "cwd": "/w", "agent_id": "a1"},
                            token="tok",
                        ),
                        session_id=10,
                    ),
                    timeout=1.5,
                )
            self.assertTrue(resp["ok"])
            self.assertIn("caller_agent_session_capability", resp["result"])
            release.set()
            holder.result(timeout=3.0)
            _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
        finally:
            release.set()
        row = self._read_session_row("s-held")
        self.assertIsNotNone(row)
        self.assertEqual(row[1], "a1")
        self.assertEqual(row[2], "/w")
        self.assertIsNone(row[4])

    def test_close_agent_session_returns_while_writer_held_and_persists_after_release(self):
        resp = self.state.handle_request(
            protocol.build_request(
                "hello",
                {"agent_session_id": "s-close", "cwd": "/w", "agent_id": "a1"},
                token="tok",
            ),
            session_id=11,
        )
        self.assertTrue(resp["ok"])
        release, holder = _hold_writer(self.coordinator)
        try:
            with patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05):
                _run_with_deadline(lambda: self.state.close_agent_session(11), timeout=1.5)
            release.set()
            holder.result(timeout=3.0)
            _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
        finally:
            release.set()
        row = self._read_session_row("s-close")
        self.assertIsNotNone(row)
        self.assertIsNotNone(row[4])

    def test_registration_failure_after_bound_logs_and_revokes_capability(self):
        release, holder = _hold_writer(self.coordinator)
        try:
            with (
                patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                patch(
                    "saltmdb.db.agent_sessions.record_session",
                    side_effect=RuntimeError("late db failure"),
                ),
            ):
                resp = _run_with_deadline(
                    lambda: self.state.handle_request(
                        protocol.build_request(
                            "hello",
                            {"agent_session_id": "s-late-fail", "cwd": "/w"},
                            token="tok",
                        ),
                        session_id=12,
                    ),
                    timeout=1.5,
                )
                self.assertTrue(resp["ok"])
                cap = resp["result"]["caller_agent_session_capability"]

                # Before failure settles, valid capability is accepted and wrong one rejected.
                record, err = self.state._validate_caller_session(
                    "r1",
                    {
                        "caller_agent_session_id": "s-late-fail",
                        "caller_agent_session_capability": cap,
                    },
                )
                self.assertIsNone(err)
                self.assertIsNotNone(record)
                self.state._release_caller_lease(record)

                _, wrong_err = self.state._validate_caller_session(
                    "r2",
                    {
                        "caller_agent_session_id": "s-late-fail",
                        "caller_agent_session_capability": "wrong-cap",
                    },
                )
                self.assertEqual(wrong_err["error"]["code"], protocol.CALLER_SESSION_INVALID)

                with self.assertLogs(
                    "saltmdb.daemon.db_write_coordinator", level="WARNING"
                ) as logs:
                    release.set()
                    holder.result(timeout=3.0)
                    _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
        finally:
            release.set()

        joined_logs = "\n".join(logs.output)
        self.assertIn("failed after wait expiry", joined_logs)
        self.assertIn("error_type=RuntimeError", joined_logs)
        self.assertNotIn("late db failure", joined_logs)
        _, revoked_err = self.state._validate_caller_session(
            "r3",
            {
                "caller_agent_session_id": "s-late-fail",
                "caller_agent_session_capability": cap,
            },
        )
        self.assertEqual(revoked_err["error"]["code"], protocol.CALLER_SESSION_INVALID)
        self.assertIn(12, self.state._sessions)
        self.assertIn(12, self.state._agent_sessions)

    def test_late_failure_immediate_done_future_revokes_and_replaced_slot_untouched(self):
        from saltmdb.daemon.server import _AgentSession

        old_record = _AgentSession("s-race", "cap-old")
        new_record = _AgentSession("s-race-new", "cap-new")
        done_fail: Future[None] = Future()
        done_fail.set_exception(RuntimeError("failed right before attach"))

        # Same record still in slot -> marked closing.
        self.state._agent_sessions[20] = old_record
        done_fail.add_done_callback(
            lambda fut: self.state._revoke_session_on_failed_registration(20, old_record, fut)
        )
        self.assertTrue(old_record.closing)

        # Replaced slot -> new record untouched.
        self.state._agent_sessions[21] = new_record
        stale_record = _AgentSession("s-stale", "cap-stale")
        done_fail.add_done_callback(
            lambda fut: self.state._revoke_session_on_failed_registration(21, stale_record, fut)
        )
        self.assertFalse(new_record.closing)

    def test_hello_publishes_record_before_attaching_revoking_callback(self):
        failed_future: Future[None] = Future()
        failed_future.set_exception(RuntimeError("already failed"))
        with patch("saltmdb.daemon.server.settle_best_effort", return_value=failed_future):
            resp = _run_with_deadline(
                lambda: self.state.handle_request(
                    protocol.build_request(
                        "hello",
                        {"agent_session_id": "s-pub-order", "cwd": "/w"},
                        token="tok",
                    ),
                    session_id=22,
                ),
                timeout=1.5,
            )
        self.assertTrue(resp["ok"])
        cap = resp["result"]["caller_agent_session_capability"]
        self.assertTrue(cap)
        self.assertTrue(self.state._agent_sessions[22].closing)
        _, err = self.state._validate_caller_session(
            "r-pub",
            {
                "caller_agent_session_id": "s-pub-order",
                "caller_agent_session_capability": cap,
            },
        )
        self.assertEqual(err["error"]["code"], protocol.CALLER_SESSION_INVALID)

    def test_goodbye_with_outstanding_lease_still_drains_and_closes(self):
        resp = self.state.handle_request(
            protocol.build_request(
                "hello",
                {"agent_session_id": "s-lease", "cwd": "/w"},
                token="tok",
            ),
            session_id=30,
        )
        cap = resp["result"]["caller_agent_session_capability"]
        rec, err = self.state._validate_caller_session(
            "r1",
            {"caller_agent_session_id": "s-lease", "caller_agent_session_capability": cap},
        )
        self.assertIsNone(err)
        self.assertIsNotNone(rec)
        # Simulate late-failure marking closing while lease is held.
        rec.closing = True

        done = threading.Event()

        def _goodbye():
            self.state.begin_goodbye(30)
            done.set()

        t = threading.Thread(target=_goodbye, daemon=True)
        rec.closing = False
        t.start()
        _wait_until(
            lambda: rec.closing,
            timeout=3.0,
            message="begin_goodbye did not mark record closing",
        )
        self.assertFalse(done.is_set())
        self.state._release_caller_lease(rec)
        t.join(timeout=2.0)
        self.assertTrue(done.is_set())

    def test_non_string_hello_fields_rejected_before_queueing(self):
        bad_values = [0, False, [], {}, None, 123, ["x"]]
        for field in ("agent_session_id", "agent_id", "cwd"):
            for value in bad_values:
                with self.subTest(field=field, value=value):
                    params = {"agent_session_id": "valid-id", "cwd": "/w", "agent_id": "a1"}
                    params[field] = value
                    with patch.object(self.coordinator, "submit") as submit_mock:
                        resp = self.state.handle_request(
                            protocol.build_request("hello", params, token="tok"),
                            session_id=50,
                        )
                    self.assertFalse(resp["ok"])
                    self.assertEqual(resp["error"]["code"], protocol.MALFORMED_REQUEST)
                    self.assertNotIn(50, self.state._sessions)
                    submit_mock.assert_not_called()

    def test_held_writer_and_begin_draining_logs_dropped_close(self):
        resp = self.state.handle_request(
            protocol.build_request(
                "hello",
                {"agent_session_id": "s-drain", "cwd": "/w"},
                token="tok",
            ),
            session_id=60,
        )
        self.assertTrue(resp["ok"])
        release, holder = _hold_writer(self.coordinator)
        try:
            with (
                patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                self.assertLogs("saltmdb.daemon.db_write_coordinator", level="WARNING") as logs,
            ):
                _run_with_deadline(lambda: self.state.close_agent_session(60), timeout=1.5)
                self.coordinator.begin_draining()
                release.set()
                holder.result(timeout=3.0)
        finally:
            release.set()
        self.assertTrue(
            any("close_agent_session" in m and "failed after wait expiry" in m for m in logs.output)
        )

    def test_concurrent_hellos_complete_within_bound(self):
        release, holder = _hold_writer(self.coordinator)
        try:
            with patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05):
                results: list[dict] = []
                lock = threading.Lock()

                def _hello(i: int):
                    r = self.state.handle_request(
                        protocol.build_request(
                            "hello",
                            {"agent_session_id": f"conc-{i}", "cwd": "/w"},
                            token="tok",
                        ),
                        session_id=100 + i,
                    )
                    with lock:
                        results.append(r)

                threads = [
                    threading.Thread(target=_hello, args=(i,), daemon=True) for i in range(5)
                ]
                t0 = time.monotonic()
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=2.0)
                    self.assertFalse(t.is_alive())
                elapsed = time.monotonic() - t0
                self.assertEqual(len(results), 5)
                self.assertTrue(all(r["ok"] for r in results))
                self.assertLess(elapsed, 1.5)
        finally:
            release.set()
            holder.result(timeout=3.0)


class WriterStallTraceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "trace.db")
        self.conn = init_db(self.db_path)
        now = datetime.now(UTC)
        old = (now - timedelta(seconds=7200)).isoformat()
        fresh = now.isoformat()
        self.conn.execute(
            "INSERT INTO _agent_sessions (session_id, started_at, last_activity_at, ended_at) "
            "VALUES ('ended-sess', ?, ?, ?)",
            (old, old, fresh),
        )
        self.conn.execute(
            "INSERT INTO _agent_sessions (session_id, started_at, last_activity_at, ended_at) "
            "VALUES ('live-sess', ?, ?, NULL)",
            (fresh, fresh),
        )
        rows = [
            (
                "t-ended",
                "ended-sess",
                "a1",
                "codex",
                "hs1",
                "ht1",
                "pending",
                "p1",
                "h1",
                fresh,
                fresh,
            ),
            ("t-old", "live-sess", "a1", "codex", "hs1", "ht2", "pending", "p2", "h2", old, old),
            (
                "t-fresh",
                "live-sess",
                "a1",
                "codex",
                "hs1",
                "ht3",
                "pending",
                "p3",
                "h3",
                fresh,
                fresh,
            ),
            (
                "t-done",
                "ended-sess",
                "a1",
                "codex",
                "hs1",
                "ht4",
                "completed",
                "p4",
                "h4",
                old,
                old,
            ),
        ]
        self.conn.executemany(
            """
            INSERT INTO conversation_traces
                (id, agent_session_id, agent_id, harness, harness_session_id,
                 harness_turn_id, status, user_prompt, user_prompt_hash, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        self.conn.commit()
        self.coordinator = DbWriteCoordinator(self.db_path)
        self.coordinator.start()

    def tearDown(self):
        self.coordinator.shutdown(2)
        self.conn.close()
        self.tmp.cleanup()

    def test_reads_derive_incomplete_while_writer_held_and_sweep_persists_after_release(self):
        release, holder = _hold_writer(self.coordinator)
        try:
            with patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05):
                search_res = _run_with_deadline(
                    lambda: trace_service.search_traces(
                        db_path=self.db_path, coordinator=self.coordinator, limit=10
                    ),
                    timeout=1.5,
                )
                get_ended = _run_with_deadline(
                    lambda: trace_service.get_trace(
                        "t-ended", db_path=self.db_path, coordinator=self.coordinator
                    ),
                    timeout=1.5,
                )
                get_old = _run_with_deadline(
                    lambda: trace_service.get_trace(
                        "t-old", db_path=self.db_path, coordinator=self.coordinator
                    ),
                    timeout=1.5,
                )
                get_fresh = _run_with_deadline(
                    lambda: trace_service.get_trace(
                        "t-fresh", db_path=self.db_path, coordinator=self.coordinator
                    ),
                    timeout=1.5,
                )
                get_done = _run_with_deadline(
                    lambda: trace_service.get_trace(
                        "t-done", db_path=self.db_path, coordinator=self.coordinator
                    ),
                    timeout=1.5,
                )

            statuses = {item["trace_id"]: item["status"] for item in search_res["data"]["results"]}
            self.assertEqual(statuses["t-ended"], "incomplete")
            self.assertEqual(statuses["t-old"], "incomplete")
            self.assertEqual(statuses["t-fresh"], "pending")
            self.assertEqual(statuses["t-done"], "completed")
            self.assertEqual(get_ended["data"]["status"], "incomplete")
            self.assertEqual(get_old["data"]["status"], "incomplete")
            self.assertEqual(get_fresh["data"]["status"], "pending")
            self.assertEqual(get_done["data"]["status"], "completed")

            release.set()
            holder.result(timeout=3.0)
            _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
        finally:
            release.set()

        persisted = dict(self.conn.execute("SELECT id, status FROM conversation_traces").fetchall())
        self.assertEqual(persisted["t-ended"], "incomplete")
        self.assertEqual(persisted["t-old"], "incomplete")
        self.assertEqual(persisted["t-fresh"], "pending")
        self.assertEqual(persisted["t-done"], "completed")

    def test_concurrent_trace_searches_complete_within_bound(self):
        release, holder = _hold_writer(self.coordinator)
        try:
            with patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05):
                results: list[dict] = []
                lock = threading.Lock()

                def _search():
                    r = trace_service.search_traces(
                        db_path=self.db_path, coordinator=self.coordinator, limit=10
                    )
                    with lock:
                        results.append(r)

                threads = [threading.Thread(target=_search, daemon=True) for _ in range(5)]
                t0 = time.monotonic()
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=2.0)
                    self.assertFalse(t.is_alive())
                self.assertEqual(len(results), 5)
                self.assertTrue(all(r["status"] == "ok" for r in results))
                self.assertLess(time.monotonic() - t0, 1.5)
        finally:
            release.set()
            holder.result(timeout=3.0)


class WriterStallTimeoutTests(unittest.TestCase):
    def setUp(self):
        SESSION_IDENTITY.reset()
        SESSION_IDENTITY.configure_agent_id("test_agent")
        self.backend = tools.RpcBackend()

    def tearDown(self):
        SESSION_IDENTITY.reset()

    def _info(self) -> dict:
        return {"service_port": 12345, "auth_token": "tok"}

    def test_receive_timeout_raises_call_timeout(self):
        class _FakeSock:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def settimeout(self, _t):
                pass

        with (
            patch.object(daemon_client.socket, "create_connection", return_value=_FakeSock()),
            patch.object(daemon_client.protocol, "send_frame"),
            patch.object(
                daemon_client.protocol, "recv_frame", side_effect=TimeoutError("timed out")
            ),
            self.assertRaises(daemon_client.DaemonRpcError) as ctx,
        ):
            daemon_client._send_call_request(self._info(), "tool_call", {})
        self.assertEqual(ctx.exception.code, "CALL_TIMEOUT")

    def test_send_timeout_raises_call_timeout(self):
        class _FakeSock:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def settimeout(self, _t):
                pass

        with (
            patch.object(daemon_client.socket, "create_connection", return_value=_FakeSock()),
            patch.object(
                daemon_client.protocol, "send_frame", side_effect=TimeoutError("send timed out")
            ),
            self.assertRaises(daemon_client.DaemonRpcError) as ctx,
        ):
            daemon_client._send_call_request(self._info(), "tool_call", {})
        self.assertEqual(ctx.exception.code, "CALL_TIMEOUT")

    def test_connect_timeout_still_retries_contract(self):
        """Contract test: a connect TimeoutError is retried by call_method."""
        with (
            patch.object(daemon_client, "ensure_daemon_running", return_value=self._info()),
            patch.object(
                daemon_client.socket,
                "create_connection",
                side_effect=[TimeoutError("connect timed out"), OSError("refused")],
            ) as conn_mock,
            self.assertRaises(daemon_client.DaemonRpcError) as ctx,
        ):
            daemon_client.call_method("/tmp/x.db", "ping", {})
        self.assertEqual(conn_mock.call_count, 2)
        self.assertEqual(ctx.exception.code, "CONNECT_FAILED")

    def test_call_method_recv_timeout_does_not_retry(self):
        class _FakeSock:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def settimeout(self, _t):
                pass

        with (
            patch.object(daemon_client, "ensure_daemon_running", return_value=self._info()),
            patch.object(
                daemon_client.socket, "create_connection", return_value=_FakeSock()
            ) as conn_mock,
            patch.object(daemon_client.protocol, "send_frame"),
            patch.object(
                daemon_client.protocol, "recv_frame", side_effect=TimeoutError("recv timed out")
            ),
            self.assertRaises(daemon_client.DaemonRpcError) as ctx,
        ):
            daemon_client.call_method("/tmp/x.db", "tool_call", {"tool": "search_traces"})
        self.assertEqual(conn_mock.call_count, 1)
        self.assertEqual(ctx.exception.code, "CALL_TIMEOUT")

    def test_read_timeout_returns_daemon_timeout_without_retry(self):
        with patch.object(
            daemon_client,
            "call",
            side_effect=daemon_client.DaemonRpcError("CALL_TIMEOUT", "timed out"),
        ) as call_mock:
            result = self.backend.call("search_traces", {})
        self.assertEqual(call_mock.call_count, 1)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["errors"][0]["code"], "DAEMON_TIMEOUT")

    def test_write_timeout_returns_lost_write_with_timeout_advice(self):
        with patch.object(
            daemon_client,
            "call",
            side_effect=daemon_client.DaemonRpcError("CALL_TIMEOUT", "timed out"),
        ) as call_mock:
            result = self.backend.call("store_memory", {})
        self.assertEqual(call_mock.call_count, 1)
        self.assertEqual(result["status"], "DAEMON_CONNECTION_LOST_DURING_WRITE")
        self.assertEqual(result["tool"], "store_memory")
        advice = result["advice"].lower()
        self.assertIn("did not answer in time", advice)
        self.assertIn("unknown", advice)
        self.assertIn("check before retrying", advice)

    def test_timeout_on_read_retry_returns_daemon_timeout(self):
        with patch.object(
            daemon_client,
            "call",
            side_effect=[
                daemon_client.DaemonRpcError("MID_CALL_FAILURE", "dropped"),
                daemon_client.DaemonRpcError("CALL_TIMEOUT", "timed out"),
            ],
        ) as call_mock:
            result = self.backend.call("search_tags", {})
        self.assertEqual(call_mock.call_count, 2)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["errors"][0]["code"], "DAEMON_TIMEOUT")

    def test_dropped_connection_still_retries_read_contract(self):
        """Contract test: MID_CALL_FAILURE still retries a read once."""
        with patch.object(
            daemon_client,
            "call",
            side_effect=[
                daemon_client.DaemonRpcError("MID_CALL_FAILURE", "dropped"),
                {"status": "ok", "data": [], "warnings": []},
            ],
        ) as call_mock:
            result = self.backend.call("search_tags", {})
        self.assertEqual(call_mock.call_count, 2)
        self.assertEqual(result["status"], "ok")

    def test_unknown_tool_timeout_reraises(self):
        with (
            patch.object(
                daemon_client,
                "call",
                side_effect=daemon_client.DaemonRpcError("CALL_TIMEOUT", "timed out"),
            ),
            self.assertRaises(daemon_client.DaemonRpcError) as ctx,
        ):
            self.backend.call("ephemeral_unknown_tool", {})
        self.assertEqual(ctx.exception.code, "CALL_TIMEOUT")

    def test_second_caller_session_invalid_not_retried_again(self):
        class _FakeSession:
            _agent_session_id = "sess-1"

            def __init__(self):
                self._state_lock = threading.RLock()
                self.reconnects = 0

            def ensure_fresh(self):
                pass

            @property
            def session_metadata(self):
                return ("sess-1", "cap-1")

            def force_reconnect(self):
                self.reconnects += 1

        session = _FakeSession()
        invalid_resp = {
            "ok": False,
            "error": {"code": protocol.CALLER_SESSION_INVALID, "message": "closing"},
        }
        with (
            patch.object(daemon_client, "ensure_daemon_running", return_value=self._info()),
            patch.object(
                daemon_client, "_send_call_request", return_value=invalid_resp
            ) as send_mock,
            self.assertRaises(daemon_client.DaemonRpcError) as ctx,
        ):
            daemon_client.call_method(
                "/tmp/x.db",
                "tool_call",
                {},
                _session=session,
                _caller_agent_session_id="sess-1",
            )
        self.assertEqual(ctx.exception.code, protocol.CALLER_SESSION_INVALID)
        self.assertEqual(session.reconnects, 1)
        self.assertEqual(send_mock.call_count, 2)

    def test_every_public_read_tool_passes_timeout_envelope_unchanged(self):
        timeout_env = {
            "status": "rejected",
            "errors": [{"code": "DAEMON_TIMEOUT", "message": "timed out"}],
            "warnings": [],
        }

        class _TimeoutBackend:
            def call(self, _tool_name, _kwargs):
                return timeout_env

        prev = tools._set_backend_for_test(_TimeoutBackend())
        try:
            public_calls = {
                "search_memory": lambda: tools.search_memory(query="q"),
                "search_tags": lambda: tools.search_tags(query="q"),
                "list_predicates": lambda: tools.list_predicates(query="q"),
                "get_memory": lambda: tools.get_memory(memory_id="id-1"),
                "get_memories": lambda: tools.get_memories(memory_ids=["id-1"]),
                "get_lineage": lambda: tools.get_lineage(memory_id="id-1"),
                "get_related_memories": lambda: tools.get_related_memories(memory_id="id-1"),
                "retrieve_context": lambda: tools.retrieve_context(memory_ids=["id-1"]),
                "get_events": lambda: tools.get_events(),
                "search_traces": lambda: tools.search_traces(),
                "get_trace": lambda: tools.get_trace(trace_id="t-1"),
            }
            for name, fn in public_calls.items():
                with self.subTest(tool=name):
                    res = fn()
                    self.assertEqual(res, timeout_env)
        finally:
            tools._set_backend_for_test(prev)


class WriterStallAmendment1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "amend1.db")
        self._env_patch = patch.dict(os.environ, {"SALTMDB_DB_PATH": self.db_path})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        conn = init_db(self.db_path)
        conn.close()
        self.coordinator = DbWriteCoordinator(self.db_path)
        self.coordinator.start()
        self.state = _DaemonState(self.db_path, key="k", foreground=True)
        self.state.auth_token = "tok"
        self.state.coordinator = self.coordinator

    def tearDown(self):
        self.coordinator.shutdown(2)
        self.tmp.cleanup()

    def _count(self, table: str) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        finally:
            conn.close()

    def _session_exists(self, session_id: str) -> bool:
        conn = sqlite3.connect(self.db_path)
        try:
            return (
                conn.execute(
                    "SELECT 1 FROM _agent_sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                is not None
            )
        finally:
            conn.close()

    def _tool_req(self, tool: str, kwargs: dict, session_id: str, cap: str) -> dict:
        return protocol.build_request(
            "tool_call",
            {
                "tool": tool,
                "kwargs": kwargs,
                "caller_agent_session_id": session_id,
                "caller_agent_session_capability": cap,
            },
            token="tok",
        )

    def _hello(self, slot_id: int, session_id: str) -> str:
        resp = _run_with_deadline(
            lambda: self.state.handle_request(
                protocol.build_request(
                    "hello",
                    {"agent_session_id": session_id, "cwd": "/w", "agent_id": "test_agent"},
                    token="tok",
                ),
                session_id=slot_id,
            ),
            timeout=1.5,
        )
        self.assertTrue(resp["ok"], resp)
        return str(resp["result"]["caller_agent_session_capability"])

    def test_queued_write_commits_once_when_provisional_registration_succeeds(self):
        release, holder = _hold_writer(self.coordinator)
        try:
            with patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05):
                cap = self._hello(1, "s-ok")
                box: list[dict] = []
                t = threading.Thread(
                    target=lambda: box.append(
                        self.state.handle_request(
                            self._tool_req(
                                "log_event",
                                {
                                    "agent_id": "test_agent",
                                    "agent_session_id": "s-ok",
                                    "type": "info",
                                    "content": "hello world",
                                },
                                "s-ok",
                                cap,
                            )
                        )
                    ),
                    daemon=True,
                )
                t.start()
                _wait_until(
                    lambda: self.coordinator.telemetry()["queue_depth"] >= 2,
                    timeout=3.0,
                    message="write was not queued behind registration",
                )
                release.set()
                holder.result(timeout=3.0)
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
        finally:
            release.set()
        self.assertTrue(box[0]["ok"], box[0])
        self.assertTrue(self._session_exists("s-ok"))
        self.assertEqual(self._count("events"), 1)

    def test_queued_writes_refused_when_provisional_registration_fails(self):
        cases = [
            (
                "log_event",
                "events",
                {
                    "agent_id": "test_agent",
                    "type": "info",
                    "content": "must not commit",
                },
            ),
            (
                "store_memory",
                "entities",
                {
                    "agent_id": "test_agent",
                    "title": "[Test] Refused memory",
                    "content": "This memory must never commit after failed registration.",
                    "tags": ["#test"],
                    "scope": "shared",
                },
            ),
        ]
        for idx, (tool_name, table, kwargs) in enumerate(cases):
            with self.subTest(tool=tool_name):
                sid = f"s-fail-{idx}"
                release, holder = _hold_writer(self.coordinator)
                try:
                    with (
                        patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                        patch(
                            "saltmdb.db.agent_sessions.record_session",
                            side_effect=RuntimeError("boom registration"),
                        ),
                    ):
                        cap = self._hello(10 + idx, sid)
                        box: list[dict] = []
                        t = threading.Thread(
                            target=lambda: box.append(
                                self.state.handle_request(
                                    self._tool_req(
                                        tool_name,
                                        {**kwargs, "agent_session_id": sid},
                                        sid,
                                        cap,
                                    )
                                )
                            ),
                            daemon=True,
                        )
                        t.start()
                        _wait_until(
                            lambda: self.coordinator.telemetry()["queue_depth"] >= 2,
                            timeout=3.0,
                            message=f"{tool_name} write was not queued behind registration",
                        )
                        release.set()
                        holder.result(timeout=3.0)
                        t.join(timeout=15.0)
                        self.assertFalse(t.is_alive())
                finally:
                    release.set()
                self.assertFalse(box[0]["ok"], box[0])
                self.assertEqual(box[0]["error"]["code"], protocol.CALLER_SESSION_INVALID)
                self.assertFalse(self._session_exists(sid))
                self.assertEqual(self._count(table), 0)

    def test_failure_after_lease_and_before_dispatch_still_refuses_write(self):
        release, holder = _hold_writer(self.coordinator)
        try:
            with (
                patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                patch(
                    "saltmdb.db.agent_sessions.record_session",
                    side_effect=RuntimeError("late before dispatch"),
                ),
            ):
                cap = self._hello(20, "s-between")
                real_dispatch = self.state.handle_request
                original_validate = self.state._validate_caller_session

                def _validate_then_fail(request_id, params):
                    rec, err = original_validate(request_id, params)
                    release.set()
                    holder.result(timeout=3.0)
                    # Wait for the failed registration job to settle BEFORE dispatch_tool runs.
                    _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
                    return rec, err

                with patch.object(
                    self.state, "_validate_caller_session", side_effect=_validate_then_fail
                ):
                    resp = real_dispatch(
                        self._tool_req(
                            "log_event",
                            {
                                "agent_id": "test_agent",
                                "agent_session_id": "s-between",
                                "type": "info",
                                "content": "should be refused",
                            },
                            "s-between",
                            cap,
                        )
                    )
        finally:
            release.set()
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(resp["error"]["code"], protocol.CALLER_SESSION_INVALID)
        self.assertEqual(self._count("events"), 0)

    def test_search_traces_and_sweep_exempt_when_registration_failed_after_lease(self):
        now = datetime.now(UTC)
        old = (now - timedelta(seconds=7200)).isoformat()
        fresh = now.isoformat()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO _agent_sessions (session_id, started_at, last_activity_at, ended_at) "
                "VALUES ('ended-sweep', ?, ?, ?)",
                (old, old, fresh),
            )
            conn.execute(
                """
                INSERT INTO conversation_traces
                    (id, agent_session_id, agent_id, harness, harness_session_id,
                     harness_turn_id, status, user_prompt, user_prompt_hash, created_at, updated_at)
                VALUES ('t-sweep-exempt', 'ended-sweep', 'test_agent', 'codex', 'hs1',
                        'ht-sweep', 'pending', 'p', 'h', ?, ?)
                """,
                (fresh, fresh),
            )
            conn.commit()
        finally:
            conn.close()

        release, holder = _hold_writer(self.coordinator)
        try:
            with (
                patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                patch(
                    "saltmdb.db.agent_sessions.record_session",
                    side_effect=RuntimeError("late before search_traces"),
                ),
            ):
                cap = self._hello(25, "s-sweep-exempt")
                original_validate = self.state._validate_caller_session

                def _validate_then_fail(request_id, params):
                    rec, err = original_validate(request_id, params)
                    release.set()
                    holder.result(timeout=3.0)
                    _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
                    return rec, err

                with patch.object(
                    self.state, "_validate_caller_session", side_effect=_validate_then_fail
                ):
                    resp = self.state.handle_request(
                        self._tool_req(
                            "search_traces",
                            {"limit": 10},
                            "s-sweep-exempt",
                            cap,
                        )
                    )
                _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
        finally:
            release.set()

        self.assertTrue(resp["ok"], resp)
        self.assertEqual(resp["result"]["status"], "ok")
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT status FROM conversation_traces WHERE id = 't-sweep-exempt'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "incomplete")

    def test_cancelled_registration_future_refuses_write(self):
        from saltmdb.daemon.server import _AgentSession

        cancelled_future: Future[None] = Future()
        cancelled_future.cancel()
        record = _AgentSession("s-cancelled", "cap-cancelled", registration=cancelled_future)
        self.state._agent_sessions[26] = record
        resp = self.state.handle_request(
            self._tool_req(
                "log_event",
                {
                    "agent_id": "test_agent",
                    "agent_session_id": "s-cancelled",
                    "type": "info",
                    "content": "must not commit on cancelled registration",
                },
                "s-cancelled",
                "cap-cancelled",
            )
        )
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(resp["error"]["code"], protocol.CALLER_SESSION_INVALID)
        self.assertEqual(self._count("events"), 0)

    def test_reconnect_stale_registration_failure_does_not_refuse_new_write_and_goodbye_drains(
        self,
    ):
        release, holder = _hold_writer(self.coordinator)
        try:
            with (
                patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                patch(
                    "saltmdb.db.agent_sessions.record_session",
                    side_effect=RuntimeError("first reg failed"),
                ),
            ):
                old_cap = self._hello(30, "s-reconn")
                old_record = self.state._agent_sessions[30]
                self.assertIsNotNone(old_cap)
                # Release writer while the patch is still active so the first registration fails.
                release.set()
                holder.result(timeout=3.0)
                _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
        finally:
            release.set()

        self.assertTrue(old_record.closing)
        release2, holder2 = _hold_writer(self.coordinator)
        try:
            with patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05):
                new_cap = self._hello(30, "s-reconn")
                new_record = self.state._agent_sessions[30]
                box: list[dict] = []
                t = threading.Thread(
                    target=lambda: box.append(
                        self.state.handle_request(
                            self._tool_req(
                                "log_event",
                                {
                                    "agent_id": "test_agent",
                                    "agent_session_id": "s-reconn",
                                    "type": "info",
                                    "content": "after reconnect",
                                },
                                "s-reconn",
                                new_cap,
                            )
                        )
                    ),
                    daemon=True,
                )
                t.start()
                _wait_until(
                    lambda: new_record.leases == 1
                    and self.coordinator.telemetry()["queue_depth"] >= 2,
                    timeout=3.0,
                    message="write lease or queue entry did not appear",
                )

                goodbye_done = threading.Event()
                gt = threading.Thread(
                    target=lambda: (
                        self.state.begin_goodbye(30),
                        self.state.close_agent_session(30),
                        goodbye_done.set(),
                    ),
                    daemon=True,
                )
                gt.start()
                _wait_until(
                    lambda: new_record.closing,
                    timeout=3.0,
                    message="goodbye did not mark session closing",
                )
                self.assertFalse(goodbye_done.is_set())

                release2.set()
                holder2.result(timeout=3.0)
                t.join(timeout=3.0)
                gt.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertTrue(goodbye_done.is_set())
                _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
        finally:
            release2.set()
        self.assertTrue(box[0]["ok"], box[0])
        self.assertEqual(self._count("events"), 1)
        conn = sqlite3.connect(self.db_path)
        try:
            ended_row = conn.execute(
                "SELECT ended_at FROM _agent_sessions WHERE session_id = 's-reconn'"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(ended_row)
        self.assertIsNotNone(ended_row[0])

    def _start_rpc_server(self):
        from saltmdb.daemon.server import _RpcRequestHandler, _ThreadingRpcServer

        srv = _ThreadingRpcServer(("127.0.0.1", 0), _RpcRequestHandler)
        srv.daemon_state = self.state
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        info = {
            "service_port": srv.server_address[1],
            "auth_token": "tok",
            "daemon_pid": os.getpid(),
            "db_path": self.db_path,
        }
        return srv, info

    def _call_log_event_in_thread(self, sess, session_id: str, cap: str, content: str):
        box: list[dict] = []
        err: list[BaseException] = []

        def _do_call():
            try:
                box.append(
                    daemon_client.call_method(
                        self.db_path,
                        "tool_call",
                        {
                            "tool": "log_event",
                            "kwargs": {
                                "agent_id": "test_agent",
                                "agent_session_id": session_id,
                                "type": "info",
                                "content": content,
                            },
                            "caller_agent_session_id": session_id,
                            "caller_agent_session_capability": cap,
                        },
                        _session=sess,
                        _caller_agent_session_id=session_id,
                    )
                )
            except BaseException as exc:
                err.append(exc)

        t = threading.Thread(target=_do_call, daemon=True)
        t.start()
        return t, box, err

    def test_adapter_retries_refused_write_once_and_commits_with_session_row(self):
        from saltmdb.db import agent_sessions as db_agent_sessions

        srv, info = self._start_rpc_server()
        orig_record = db_agent_sessions.record_session
        calls = {"n": 0}

        def _fail_first_then_ok(conn, sid, cwd, started_at, agent_id=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("first hello fails late")
            return orig_record(conn, sid, cwd, started_at, agent_id)

        try:
            release, holder = _hold_writer(self.coordinator)
            with (
                patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                patch.object(daemon_client, "ensure_daemon_running", return_value=info),
                patch.object(daemon_client.discovery, "read", return_value=info),
                patch(
                    "saltmdb.db.agent_sessions.record_session",
                    side_effect=_fail_first_then_ok,
                ),
            ):
                sess = daemon_client.SessionConnection(
                    self.db_path, session_id="s-adapter-ok", cwd="/w", agent_id="test_agent"
                )
                _run_with_deadline(sess.open, timeout=1.5)
                _, cap = sess.session_metadata
                assert cap is not None
                t, box, err = self._call_log_event_in_thread(
                    sess, "s-adapter-ok", cap, "retried once"
                )
                _wait_until(
                    lambda: self.coordinator.telemetry()["queue_depth"] >= 2,
                    timeout=3.0,
                    message="adapter write was not queued behind first registration",
                )
                release.set()
                holder.result(timeout=3.0)
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive(), "adapter worker still alive")
                sess.close()
                self.assertFalse(err, err)
                self.assertEqual(len(box), 1)
                self.assertTrue(self._session_exists("s-adapter-ok"))
                self.assertEqual(self._count("events"), 1)
        finally:
            release.set()
            srv.shutdown()
            srv.server_close()

    def test_adapter_surfaces_second_refused_write_when_both_registrations_fail_late(self):
        srv, info = self._start_rpc_server()
        hello_count = {"n": 0}
        orig_hello = self.state._handle_hello
        rel2_box: list[tuple[threading.Event, Future]] = []
        second_hello_returned = threading.Event()

        def _hold_second_hello(request_id, session_id, params):
            hello_count["n"] += 1
            if hello_count["n"] == 2:
                rel2, h2 = _hold_writer(self.coordinator)
                rel2_box.append((rel2, h2))
                resp = orig_hello(request_id, session_id, params)
                second_hello_returned.set()
                return resp
            return orig_hello(request_id, session_id, params)

        release_b, holder_b = _hold_writer(self.coordinator)
        try:
            with (
                patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                patch.object(daemon_client, "ensure_daemon_running", return_value=info),
                patch.object(daemon_client.discovery, "read", return_value=info),
                patch.object(self.state, "_handle_hello", side_effect=_hold_second_hello),
                patch(
                    "saltmdb.db.agent_sessions.record_session",
                    side_effect=RuntimeError("always fails late"),
                ),
            ):
                sess = daemon_client.SessionConnection(
                    self.db_path, session_id="s-adapter-fail", cwd="/w", agent_id="test_agent"
                )
                _run_with_deadline(sess.open, timeout=1.5)
                _, cap = sess.session_metadata
                assert cap is not None
                t, _box, err = self._call_log_event_in_thread(
                    sess, "s-adapter-fail", cap, "must fail twice"
                )
                _wait_until(
                    lambda: self.coordinator.telemetry()["queue_depth"] >= 2,
                    timeout=3.0,
                    message="adapter write was not queued behind first registration",
                )
                release_b.set()
                holder_b.result(timeout=3.0)
                self.assertTrue(
                    second_hello_returned.wait(timeout=3.0),
                    "second hello did not return past the best-effort bound",
                )
                rel2, h2 = rel2_box[0]
                rel2.set()
                h2.result(timeout=3.0)
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive(), "adapter worker still alive")
                sess.close()
                self.assertEqual(len(err), 1)
                self.assertIsInstance(err[0], daemon_client.DaemonRpcError)
                self.assertEqual(err[0].code, protocol.CALLER_SESSION_INVALID)
                self.assertFalse(self._session_exists("s-adapter-fail"))
                self.assertEqual(self._count("events"), 0)
        finally:
            release_b.set()
            for rel2, _h2 in rel2_box:
                rel2.set()
            srv.shutdown()
            srv.server_close()
