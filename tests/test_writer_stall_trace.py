"""Trace-service tests for SPEC-WRITER-STALL: derived incomplete status under a held writer."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from _writer_stall_support import (
    _hold_writer,
    _run_with_deadline,
    setUpModule,
    tearDownModule,
)
from saltmdb import config
from saltmdb.daemon.db_write_coordinator import DbWriteCoordinator
from saltmdb.db.schema import init_db
from saltmdb.domain.services import trace_service

__all__ = ["setUpModule", "tearDownModule"]


def _seed_traces(conn) -> None:
    now = datetime.now(UTC)
    old = (now - timedelta(seconds=7200)).isoformat()
    fresh = now.isoformat()
    conn.execute(
        "INSERT INTO _agent_sessions (session_id, started_at, last_activity_at, ended_at) "
        "VALUES ('ended-sess', ?, ?, ?)",
        (old, old, fresh),
    )
    conn.execute(
        "INSERT INTO _agent_sessions (session_id, started_at, last_activity_at, ended_at) "
        "VALUES ('live-sess', ?, ?, NULL)",
        (fresh, fresh),
    )
    rows = [
        ("t-ended", "ended-sess", "a1", "codex", "hs1", "ht1", "pending", "p1", "h1", fresh, fresh),
        ("t-old", "live-sess", "a1", "codex", "hs1", "ht2", "pending", "p2", "h2", old, old),
        ("t-fresh", "live-sess", "a1", "codex", "hs1", "ht3", "pending", "p3", "h3", fresh, fresh),
        ("t-done", "ended-sess", "a1", "codex", "hs1", "ht4", "completed", "p4", "h4", old, old),
    ]
    conn.executemany(
        """
        INSERT INTO conversation_traces
            (id, agent_session_id, agent_id, harness, harness_session_id,
             harness_turn_id, status, user_prompt, user_prompt_hash, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()


class WriterStallTraceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "trace.db")
        self.conn = init_db(self.db_path)
        _seed_traces(self.conn)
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
