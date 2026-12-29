"""Amendment 1 admission-guard tests for SPEC-WRITER-STALL."""

from __future__ import annotations

import os
import sqlite3
import threading
from concurrent.futures import Future
from datetime import UTC, datetime, timedelta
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
from saltmdb.daemon import client as daemon_client
from saltmdb.daemon import protocol

__all__ = ["setUpModule", "tearDownModule"]


class WriterStallAmendment1Tests(_DaemonStallTestCase):
    db_filename = "amend1.db"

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

    def _fail_first_registration(self, slot_id: int, session_id: str):
        release, holder = _hold_writer(self.coordinator)
        try:
            with (
                patch.object(config, "DAEMON_BEST_EFFORT_WRITE_WAIT_S", 0.05),
                patch(
                    "saltmdb.db.agent_sessions.record_session",
                    side_effect=RuntimeError("first reg failed"),
                ),
            ):
                old_cap = self._hello(slot_id, session_id)
                old_record = self.state._agent_sessions[slot_id]
                self.assertIsNotNone(old_cap)
                release.set()
                holder.result(timeout=3.0)
                _run_with_deadline(lambda: self.coordinator.submit("barrier", lambda _c: None))
        finally:
            release.set()
        return old_record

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

    def _read_ended_at(self, session_id: str):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(
                "SELECT ended_at FROM _agent_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        finally:
            conn.close()

    def test_reconnect_stale_registration_failure_does_not_refuse_new_write_and_goodbye_drains(
        self,
    ):
        old_record = self._fail_first_registration(30, "s-reconn")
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
        ended_row = self._read_ended_at("s-reconn")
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
