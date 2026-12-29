"""Shared environment isolation, helpers, and base TestCase for writer-stall tests."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

from saltmdb.daemon.db_write_coordinator import DbWriteCoordinator
from saltmdb.daemon.server import _DaemonState
from saltmdb.db.schema import init_db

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


class _DaemonStallTestCase(unittest.TestCase):
    db_filename = "daemon.db"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / self.db_filename)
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
