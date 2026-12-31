"""Tests for the daemon SlowCallMonitor watchdog and RPC label allowlist."""

import logging
import threading
from unittest import mock

import pytest

from saltmdb import config
from saltmdb.daemon import server, slow_call_monitor
from saltmdb.daemon.dispatch import DISPATCH_TABLE
from saltmdb.daemon.slow_call_monitor import SlowCallMonitor


class _FakeClock:
    def __init__(self, initial: float = 0.0):
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_finished_call_logs_only_at_or_above_threshold(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
        with monitor.track("ping"):
            clock.advance(config.DAEMON_SLOW_CALL_LOG_S - 0.1)
        assert caplog.records == []

        with monitor.track("tool_call:search_memory"):
            clock.advance(config.DAEMON_SLOW_CALL_LOG_S)

    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert message.startswith(
        "Slow RPC call finished label=tool_call:search_memory call=2 elapsed_s=5.000 "
    )
    assert "majflt=" in message


def test_check_reports_at_each_threshold_once(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    def _in_flight_messages() -> list[str]:
        return [
            r.getMessage() for r in caplog.records if "Slow RPC call in flight" in r.getMessage()
        ]

    with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
        with monitor.track("ping"):
            clock.advance(9.9)
            monitor.check()
            assert _in_flight_messages() == []

            clock.advance(0.1)
            monitor.check()
            assert len(_in_flight_messages()) == 1
            assert "elapsed_s=10.0 " in _in_flight_messages()[0]

            clock.advance(1.0)
            monitor.check()
            assert len(_in_flight_messages()) == 1

            clock.advance(19.0)
            monitor.check()
            assert len(_in_flight_messages()) == 2
            assert "elapsed_s=30.0 " in _in_flight_messages()[1]

            clock.advance(25.0)
            monitor.check()
            assert len(_in_flight_messages()) == 3
            assert "elapsed_s=55.0 " in _in_flight_messages()[2]

            clock.advance(100.0)
            monitor.check()
            assert len(_in_flight_messages()) == 3


def test_check_consumes_multiple_passed_thresholds_in_one_pass(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
        with monitor.track("ping"):
            clock.advance(60.0)
            monitor.check()
            assert [
                r.getMessage()
                for r in caplog.records
                if "Slow RPC call in flight" in r.getMessage()
            ]
            in_flight = [
                r.getMessage()
                for r in caplog.records
                if "Slow RPC call in flight" in r.getMessage()
            ]
            assert len(in_flight) == 1
            assert "elapsed_s=60.0 " in in_flight[0]

            clock.advance(1.0)
            monitor.check()
            in_flight_after = [
                r.getMessage()
                for r in caplog.records
                if "Slow RPC call in flight" in r.getMessage()
            ]
            assert len(in_flight_after) == 1


def test_in_flight_report_names_blocked_function_in_tracked_thread(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)
    entered = threading.Event()
    release = threading.Event()

    def _blocked_worker_target() -> None:
        with monitor.track("tool_call:search_memory"):
            entered.set()
            release.wait(timeout=5)

    worker = threading.Thread(target=_blocked_worker_target, daemon=True)
    worker.start()
    try:
        assert entered.wait(timeout=5)
        clock.advance(10.5)
        with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
            monitor.check()
    finally:
        release.set()
        worker.join(timeout=5)

    in_flight = [
        r.getMessage() for r in caplog.records if "Slow RPC call in flight" in r.getMessage()
    ]
    assert len(in_flight) == 1
    assert "Slow RPC call in flight label=tool_call:search_memory call=1" in in_flight[0]
    assert "in _blocked_worker_target" in in_flight[0]


def test_exception_inside_track_unregisters_call(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    with pytest.raises(RuntimeError, match="boom"):
        with monitor.track("ping"):
            raise RuntimeError("boom")

    clock.advance(20.0)
    with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
        monitor.check()
    assert caplog.records == []


def test_late_pass_logs_lateness_line(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
        monitor.check()
        assert caplog.records == []

        clock.advance(config.DAEMON_SLOW_CALL_TICK_S + config.DAEMON_SLOW_CALL_LOG_S + 0.5)
        monitor.check()

    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "Slow-call monitor pass was late by 5.5s " in message


def test_reused_thread_never_reports_previous_label_or_call_id(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    with monitor.track("hello"):
        clock.advance(1.0)

    with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
        with monitor.track("tool_call:search_memory"):
            clock.advance(10.0)
            monitor.check()

    in_flight = [
        r.getMessage() for r in caplog.records if "Slow RPC call in flight" in r.getMessage()
    ]
    assert len(in_flight) == 1
    assert "label=tool_call:search_memory call=2 " in in_flight[0]
    assert "label=hello" not in in_flight[0]
    assert "call=1 " not in in_flight[0]


def test_track_preserves_result_and_exception_when_logging_fails():
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    def _run_returning_value() -> str:
        with monitor.track("ping"):
            clock.advance(10.0)
            return "expected-result"

    def _run_raising_value_error() -> None:
        with monitor.track("ping"):
            clock.advance(10.0)
            raise ValueError("expected-error")

    with mock.patch.object(
        slow_call_monitor.logger, "warning", side_effect=RuntimeError("log failure")
    ):
        assert _run_returning_value() == "expected-result"
        with pytest.raises(ValueError, match="expected-error"):
            _run_raising_value_error()


def test_rpc_label_allowlists_known_methods_and_tools():
    assert server._rpc_label({"method": "hello"}) == "hello"
    assert server._rpc_label({"method": "goodbye"}) == "goodbye"
    assert server._rpc_label({"method": "ping"}) == "ping"
    assert server._rpc_label({"method": "viewer_status"}) == "viewer_status"
    assert server._rpc_label({"method": "run_librarian_now"}) == "run_librarian_now"
    assert (
        server._rpc_label({"method": "run_backfill_chunk_embeddings_now"})
        == "run_backfill_chunk_embeddings_now"
    )
    assert server._rpc_label({"method": "create_snapshot_now"}) == "create_snapshot_now"

    known_tool = next(iter(DISPATCH_TABLE))
    assert (
        server._rpc_label({"method": "tool_call", "params": {"tool": known_tool}})
        == f"tool_call:{known_tool}"
    )
    assert server._rpc_label({"method": "tool_call", "params": {"tool": "not_a_tool"}}) == "other"
    assert server._rpc_label({"method": "unknown_method"}) == "other"


@pytest.mark.parametrize(
    "request_payload",
    [
        {"method": "ping\nFAKE LOG LINE"},
        {"method": "tool_call", "params": {"tool": "search_memory\nFAKE LOG LINE"}},
        {"method": ["unhashable"]},
        {"method": "tool_call", "params": {"tool": ["unhashable"]}},
        {"method": "tool_call", "params": "not-a-dict"},
        None,
    ],
)
def test_rpc_label_rejects_injection_and_bad_types(request_payload):
    assert server._rpc_label(request_payload) == "other"


def test_unreadable_proc_reports_unavailable_without_raising(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    with (
        mock.patch("builtins.open", side_effect=OSError("no proc")),
        caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"),
    ):
        with monitor.track("ping"):
            clock.advance(10.0)
            monitor.check()

    assert caplog.records
    in_flight = caplog.records[0].getMessage()
    finished = caplog.records[1].getMessage()
    assert "majflt=unavailable host=unavailable" in in_flight
    assert "majflt=unavailable host=unavailable" in finished


def test_monitor_thread_survives_check_exception_without_logging_message_text(caplog):
    monitor = SlowCallMonitor()
    calls = 0
    second_call = threading.Event()
    sentinel = "SECRET-SENTINEL-CHECK-ERROR"

    def _flaky_check() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError(sentinel)
        second_call.set()

    with (
        mock.patch.object(config, "DAEMON_SLOW_CALL_TICK_S", 0.02),
        mock.patch.object(monitor, "check", side_effect=_flaky_check),
        caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"),
    ):
        monitor.start()
        try:
            assert second_call.wait(timeout=2)
        finally:
            monitor.stop()
            assert monitor._thread is not None
            monitor._thread.join(timeout=2)

    assert calls >= 2
    assert not monitor._thread.is_alive()
    messages = [r.getMessage() for r in caplog.records]
    assert any(m == "Slow-call monitor failed: RuntimeError" for m in messages)
    assert all(sentinel not in m for m in messages)


def test_slow_call_never_logs_kwargs_sentinel(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)
    sentinel = "SECRET-KWARG-SENTINEL-98765"

    def _call_with_secret_kwargs(*, query: str) -> str:
        with monitor.track("tool_call:search_memory"):
            clock.advance(10.0)
            monitor.check()
            return query

    with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
        assert _call_with_secret_kwargs(query=sentinel) == sentinel

    assert len(caplog.records) == 2
    for record in caplog.records:
        assert sentinel not in record.getMessage()


def test_in_flight_stack_caps_at_30_innermost_frames(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)
    entered = threading.Event()
    release = threading.Event()

    def _innermost_blocked_frame() -> None:
        entered.set()
        release.wait(timeout=5)

    def _recurse(depth: int) -> None:
        if depth == 0:
            _innermost_blocked_frame()
            return
        _recurse(depth - 1)

    def _outer_entry_frame() -> None:
        with monitor.track("tool_call:search_memory"):
            _recurse(40)

    worker = threading.Thread(target=_outer_entry_frame, daemon=True)
    worker.start()
    try:
        assert entered.wait(timeout=5)
        clock.advance(10.0)
        with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
            monitor.check()
    finally:
        release.set()
        worker.join(timeout=5)

    in_flight = [
        r.getMessage() for r in caplog.records if "Slow RPC call in flight" in r.getMessage()
    ]
    assert len(in_flight) == 1
    stack_lines = in_flight[0].splitlines()[1:]
    assert len(stack_lines) == 30
    assert "in _innermost_blocked_frame" in stack_lines[-2] or (
        "in _innermost_blocked_frame" in "\n".join(stack_lines[-4:])
    )
    assert all("in _outer_entry_frame" not in line for line in stack_lines)


def test_on_time_passes_spanning_past_threshold_log_no_lateness(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    with caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"):
        monitor.check()
        for _ in range(10):
            clock.advance(config.DAEMON_SLOW_CALL_TICK_S)
            monitor.check()

    assert [r.getMessage() for r in caplog.records if "was late by" in r.getMessage()] == []


def test_majflt_delta_is_end_minus_start(caplog):
    clock = _FakeClock()
    monitor = SlowCallMonitor(clock=clock)

    with (
        mock.patch.object(slow_call_monitor, "_read_majflt", side_effect=[100, 107]),
        caplog.at_level(logging.WARNING, logger="saltmdb.daemon.slow_call_monitor"),
    ):
        with monitor.track("ping"):
            clock.advance(config.DAEMON_SLOW_CALL_LOG_S)

    assert len(caplog.records) == 1
    assert "majflt=7 " in caplog.records[0].getMessage()


def test_host_pressure_maps_load_io_and_memory_distinctly():
    contents = {
        "/proc/pressure/io": "some avg10=9.99\nfull avg10=2.50 avg60=1.00 avg300=0.50 total=10\n",
        "/proc/pressure/memory": "some avg10=8.88\nfull avg10=3.75 avg60=2.00 avg300=1.00 total=20\n",
    }

    def _fake_open(path, *args, **kwargs):
        return mock.mock_open(read_data=contents[path])()

    with (
        mock.patch.object(slow_call_monitor.os, "getloadavg", return_value=(1.25, 0.50, 0.25)),
        mock.patch("builtins.open", side_effect=_fake_open),
    ):
        assert (
            slow_call_monitor._read_host_pressure()
            == "load1=1.25 io_full_avg10=2.50 mem_full_avg10=3.75"
        )


def test_read_majflt_parses_field_12_with_spaces_and_parens_in_comm():
    # Fields: 1=pid, 2=(comm), 3=state([0]), 4..11=distinct ints([1]..[8]), 12=majflt([9]=42).
    stat_line = "1234 (weird (proc) name) S 4 5 6 7 8 9 10 11 42 13 14\n"
    with mock.patch("builtins.open", mock.mock_open(read_data=stat_line)):
        assert slow_call_monitor._read_majflt() == 42


def test_handle_request_returns_routed_response_and_tracks_inflight():
    state = server._DaemonState("/tmp/unused.db", "test-key", foreground=True)
    state.auth_token = "tok"
    observed_active = []
    expected_response = {"id": "req-1", "ok": True, "result": {"status": "ok"}}

    def _fake_session_method(method, request_id, session_id, params):
        assert method == "ping"
        assert request_id == "req-1"
        assert session_id == 42
        assert params == {}
        observed_active.append(list(state.slow_calls._active.values()))
        return expected_response

    with mock.patch.object(state, "_handle_session_method", side_effect=_fake_session_method):
        response = state.handle_request(
            {"id": "req-1", "token": "tok", "method": "ping"}, session_id=42
        )

    assert response == expected_response
    assert len(observed_active) == 1
    assert len(observed_active[0]) == 1
    assert observed_active[0][0].label == "ping"
    assert state.slow_calls._active == {}
