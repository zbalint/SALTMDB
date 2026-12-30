"""Coordinator tests for SPEC-WRITER-STALL: bounded waits and slow-write logging."""

from __future__ import annotations

import logging
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from _writer_stall_support import (
    _hold_writer,
    _run_with_deadline,
    _wait_until,
    setUpModule,
    tearDownModule,
)
from saltmdb import config
from saltmdb.daemon.db_write_coordinator import DbWriteCoordinator
from saltmdb.db.schema import init_db

__all__ = ["setUpModule", "tearDownModule"]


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
