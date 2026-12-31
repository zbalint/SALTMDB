"""Periodic, read-only watchdog for slow in-flight RPC calls.

The daemon logs writer-job latency separately, but a read RPC can block past the client timeout
without queuing a DB write. This monitor tracks active ``handle_request`` calls, reports their
innermost Python call sites and host pressure at configured elapsed thresholds, and logs finished
calls above the slow-call threshold.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import logging
import os
import sys
import threading
import time
from types import FrameType
from typing import NamedTuple

from saltmdb import config

logger = logging.getLogger(__name__)

_MAX_STACK_FRAMES = 30
_HOST_UNAVAILABLE = "host=unavailable"
_STACK_UNAVAILABLE = "stack unavailable"


@dataclass
class _ActiveCall:
    label: str
    call_id: int
    started_at: float
    start_majflt: int | None
    next_report_idx: int = 0


class _DueReport(NamedTuple):
    label: str
    call_id: int
    elapsed_s: float
    start_majflt: int | None
    stack_text: str


def _log_monitor_failure(exc: BaseException) -> None:
    with suppress(Exception):
        logger.warning("Slow-call monitor failed: %s", type(exc).__name__)


def _read_majflt() -> int | None:
    try:
        with open("/proc/self/stat", encoding="utf-8") as stat_file:
            data = stat_file.read()
        close_paren = data.rfind(")")
        if close_paren == -1:
            return None
        fields_after_comm = data[close_paren + 2 :].split()
        # /proc/self/stat field 1=pid, 2=(comm), 3=state (index 0), ..., 12=majflt (index 9).
        if len(fields_after_comm) <= 9:
            return None
        return int(fields_after_comm[9])
    except (OSError, ValueError):
        return None


def _format_majflt_delta(start_majflt: int | None, end_majflt: int | None) -> str:
    if start_majflt is None or end_majflt is None:
        return "unavailable"
    return str(end_majflt - start_majflt)


def _read_pressure_full_avg10(path: str) -> float | None:
    try:
        with open(path, encoding="utf-8") as pressure_file:
            full_line = next((line for line in pressure_file if line.startswith("full ")), None)
    except OSError:
        return None
    if full_line is None:
        return None
    avg10_token = next((tok for tok in full_line.split() if tok.startswith("avg10=")), None)
    if avg10_token is None:
        return None
    try:
        return float(avg10_token.split("=", 1)[1])
    except ValueError:
        return None


def _read_host_pressure() -> str:
    try:
        load1 = os.getloadavg()[0]
    except (AttributeError, OSError):
        return _HOST_UNAVAILABLE
    io_avg10 = _read_pressure_full_avg10("/proc/pressure/io")
    mem_avg10 = _read_pressure_full_avg10("/proc/pressure/memory")
    if io_avg10 is None or mem_avg10 is None:
        return _HOST_UNAVAILABLE
    return f"load1={load1:.2f} io_full_avg10={io_avg10:.2f} mem_full_avg10={mem_avg10:.2f}"


def _format_stack(frame: FrameType | None) -> str:
    if frame is None:
        return _STACK_UNAVAILABLE
    lines: list[str] = []
    current: FrameType | None = frame
    while current is not None and len(lines) < _MAX_STACK_FRAMES:
        code = current.f_code
        lines.append(f"{os.path.basename(code.co_filename)}:{current.f_lineno} in {code.co_name}")
        current = current.f_back
    lines.reverse()
    return "\n".join(lines)


class SlowCallMonitor:
    """Tracks in-flight RPC calls and logs stacks plus host pressure when they run long."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_call_id = 0
        self._active: dict[int, _ActiveCall] = {}
        self._last_check_at: float | None = None

    @contextmanager
    def track(self, label: str) -> Iterator[None]:
        tid = threading.get_ident()
        call: _ActiveCall | None = None
        try:
            call = self._register(tid, label)
        except Exception as exc:
            _log_monitor_failure(exc)
        try:
            yield
        finally:
            if call is not None:
                try:
                    self._finish(tid, call)
                except Exception as exc:
                    _log_monitor_failure(exc)

    def check(self) -> None:
        """Run one watchdog pass, logging due in-flight calls and any late pass."""
        late_by, reports = self._collect_due_reports()
        if late_by is None and not reports:
            return
        host_text = _read_host_pressure()
        if late_by is not None:
            logger.warning("Slow-call monitor pass was late by %.1fs %s", late_by, host_text)
        if not reports:
            return
        current_majflt = _read_majflt()
        for report in reports:
            majflt_text = _format_majflt_delta(report.start_majflt, current_majflt)
            logger.warning(
                "Slow RPC call in flight label=%s call=%d elapsed_s=%.1f majflt=%s %s\n%s",
                report.label,
                report.call_id,
                report.elapsed_s,
                majflt_text,
                host_text,
                report.stack_text,
            )

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="saltmdb-slow-call-monitor"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run(self) -> None:
        while not self._stop_event.wait(config.DAEMON_SLOW_CALL_TICK_S):
            try:
                self.check()
            except Exception as exc:
                _log_monitor_failure(exc)

    def _register(self, tid: int, label: str) -> _ActiveCall:
        started_at = self._clock()
        start_majflt = _read_majflt()
        with self._lock:
            self._next_call_id += 1
            call = _ActiveCall(
                label=label,
                call_id=self._next_call_id,
                started_at=started_at,
                start_majflt=start_majflt,
            )
            self._active[tid] = call
            return call

    def _finish(self, tid: int, call: _ActiveCall) -> None:
        with self._lock:
            if self._active.get(tid) is call:
                del self._active[tid]
        elapsed = self._clock() - call.started_at
        if elapsed < config.DAEMON_SLOW_CALL_LOG_S:
            return
        majflt_text = _format_majflt_delta(call.start_majflt, _read_majflt())
        host_text = _read_host_pressure()
        logger.warning(
            "Slow RPC call finished label=%s call=%d elapsed_s=%.3f majflt=%s %s",
            call.label,
            call.call_id,
            elapsed,
            majflt_text,
            host_text,
        )

    def _consume_due_thresholds(
        self, call: _ActiveCall, elapsed: float, thresholds: tuple[float, ...]
    ) -> bool:
        if call.next_report_idx >= len(thresholds) or elapsed < thresholds[call.next_report_idx]:
            return False
        while (
            call.next_report_idx < len(thresholds) and elapsed >= thresholds[call.next_report_idx]
        ):
            call.next_report_idx += 1
        return True

    def _compute_late_by(self, now: float) -> float | None:
        previous = self._last_check_at
        self._last_check_at = now
        if previous is None:
            return None
        gap_minus_tick = (now - previous) - config.DAEMON_SLOW_CALL_TICK_S
        return gap_minus_tick if gap_minus_tick > config.DAEMON_SLOW_CALL_LOG_S else None

    def _collect_due_reports(self) -> tuple[float | None, list[_DueReport]]:
        thresholds = config.DAEMON_SLOW_CALL_REPORT_S
        with self._lock:
            now = self._clock()
            late_by = self._compute_late_by(now)
            due = [
                (tid, call.label, call.call_id, now - call.started_at, call.start_majflt)
                for tid, call in self._active.items()
                if self._consume_due_thresholds(call, now - call.started_at, thresholds)
            ]
            if not due:
                return late_by, []
            frames = sys._current_frames()
            reports = [
                _DueReport(label, call_id, elapsed, start_majflt, _format_stack(frames.get(tid)))
                for tid, label, call_id, elapsed, start_majflt in due
            ]
            del frames
            return late_by, reports
