"""Daemon server tests for SPEC-WRITER-STALL: hello/close bounds and request validation."""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import Future
from unittest.mock import patch

from _writer_stall_support import (
    _DaemonStallTestCase,
    _hold_writer,
    _run_with_deadline,
    _wait_until,
    setUpModule,
    tearDownModule,
)
from saltmdb import config
from saltmdb.daemon import protocol

__all__ = ["setUpModule", "tearDownModule"]


class WriterStallServerTests(_DaemonStallTestCase):
    db_filename = "server.db"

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

        self.state._agent_sessions[20] = old_record
        done_fail.add_done_callback(
            lambda fut: self.state._revoke_session_on_failed_registration(20, old_record, fut)
        )
        self.assertTrue(old_record.closing)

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

    def _tool_call_rejection_cases(self):
        renamed_msg = (
            "tool kwarg 'owner_id' was renamed 'agent_id'; "
            "restart the MCP adapter on the current SALTMDB version"
        )
        bad_kwargs = ["not-an-object"]
        single = [
            (
                "unknown_tool",
                {"tool": "no_such_tool", "kwargs": {}},
                self.coordinator,
                protocol.UNKNOWN_TOOL,
                "unknown tool: no_such_tool",
            ),
            (
                "no_coordinator",
                {"tool": "search_traces", "kwargs": {}},
                None,
                protocol.INTERNAL_ERROR,
                "database writer unavailable",
            ),
            (
                "truthy_non_object_kwargs",
                {"tool": "search_traces", "kwargs": bad_kwargs},
                self.coordinator,
                protocol.MALFORMED_REQUEST,
                "tool kwargs must be an object",
            ),
            (
                "owner_id_kwarg",
                {"tool": "search_traces", "kwargs": {"owner_id": "legacy"}},
                self.coordinator,
                protocol.MALFORMED_REQUEST,
                renamed_msg,
            ),
        ]
        caller = {"caller_agent_session_id": "only-id"}
        combined = [
            (
                "combined_unknown_beats_all",
                {"tool": "no_such_tool", "kwargs": bad_kwargs, **caller},
                None,
                protocol.UNKNOWN_TOOL,
                "unknown tool: no_such_tool",
            ),
            (
                "combined_no_coordinator_beats_kwargs_and_caller",
                {"tool": "search_traces", "kwargs": bad_kwargs, **caller},
                None,
                protocol.INTERNAL_ERROR,
                "database writer unavailable",
            ),
            (
                "combined_kwargs_beats_caller",
                {"tool": "search_traces", "kwargs": bad_kwargs, **caller},
                self.coordinator,
                protocol.MALFORMED_REQUEST,
                "tool kwargs must be an object",
            ),
            (
                "combined_owner_id_beats_caller",
                {"tool": "search_traces", "kwargs": {"owner_id": "legacy"}, **caller},
                self.coordinator,
                protocol.MALFORMED_REQUEST,
                renamed_msg,
            ),
        ]
        return single + combined

    def test_tool_call_rejections_and_precedence(self):
        saved_coordinator = self.state.coordinator
        try:
            for (
                name,
                params,
                coord,
                expected_code,
                expected_msg,
            ) in self._tool_call_rejection_cases():
                with self.subTest(case=name):
                    self.state.coordinator = coord
                    resp = self.state.handle_request(
                        protocol.build_request("tool_call", params, token="tok")
                    )
                    self.assertFalse(resp["ok"])
                    self.assertEqual(resp["error"]["code"], expected_code)
                    self.assertEqual(resp["error"]["message"], expected_msg)
        finally:
            self.state.coordinator = saved_coordinator

    def test_failed_hello_submit_error_code_mapping(self):
        from saltmdb.daemon.db_write_coordinator import CoordinatorUsageError

        shutting_down_usage = CoordinatorUsageError("coordinator stopped")
        shutting_down_usage.code = protocol.DAEMON_SHUTTING_DOWN  # type: ignore[attr-defined]
        cases = [
            (
                "message_match",
                RuntimeError(protocol.DAEMON_SHUTTING_DOWN),
                protocol.DAEMON_SHUTTING_DOWN,
            ),
            ("usage_error_code", shutting_down_usage, protocol.DAEMON_SHUTTING_DOWN),
            ("other_error", RuntimeError("disk full"), protocol.INTERNAL_ERROR),
        ]
        for idx, (name, exc, expected_code) in enumerate(cases):
            with self.subTest(case=name):
                slot_id = 200 + idx
                with (
                    patch.object(self.coordinator, "submit", side_effect=exc),
                    self.assertLogs("saltmdb.daemon.server", level="ERROR"),
                ):
                    resp = self.state.handle_request(
                        protocol.build_request(
                            "hello",
                            {"agent_session_id": f"s-submit-fail-{idx}", "cwd": "/w"},
                            token="tok",
                        ),
                        session_id=slot_id,
                    )
                self.assertFalse(resp["ok"])
                self.assertEqual(resp["error"]["code"], expected_code)
                self.assertIn(f"failed to record agent session: {exc}", resp["error"]["message"])
                self.assertNotIn(slot_id, self.state._sessions)
                self.assertNotIn(slot_id, self.state._agent_sessions)
