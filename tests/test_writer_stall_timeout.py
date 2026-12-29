"""Timeout and recovery tests for SPEC-WRITER-STALL."""

from __future__ import annotations

import threading
import unittest
from unittest.mock import patch

from _writer_stall_support import setUpModule, tearDownModule
from saltmdb.daemon import client as daemon_client
from saltmdb.daemon import protocol
from saltmdb.mcp import tools
from saltmdb.mcp.identity import SESSION_IDENTITY

__all__ = ["setUpModule", "tearDownModule"]


class _FakeSock:
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def settimeout(self, _t):
        pass


class WriterStallTimeoutTests(unittest.TestCase):
    def setUp(self):
        SESSION_IDENTITY.reset()
        SESSION_IDENTITY.configure_agent_id("test_agent")
        self.backend = tools.RpcBackend()

    def tearDown(self):
        SESSION_IDENTITY.reset()

    def _info(self) -> dict:
        return {"service_port": 12345, "auth_token": "tok"}

    def _assert_send_call_timeout(self, *, send_effect=None, recv_effect=None) -> None:
        with (
            patch.object(daemon_client.socket, "create_connection", return_value=_FakeSock()),
            patch.object(daemon_client.protocol, "send_frame", side_effect=send_effect),
            patch.object(daemon_client.protocol, "recv_frame", side_effect=recv_effect),
            self.assertRaises(daemon_client.DaemonRpcError) as ctx,
        ):
            daemon_client._send_call_request(self._info(), "tool_call", {})
        self.assertEqual(ctx.exception.code, "CALL_TIMEOUT")

    def test_receive_timeout_raises_call_timeout(self):
        self._assert_send_call_timeout(recv_effect=TimeoutError("timed out"))

    def test_send_timeout_raises_call_timeout(self):
        self._assert_send_call_timeout(send_effect=TimeoutError("send timed out"))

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

    def _assert_read_daemon_timeout(self, tool_name: str, side_effect, expected_calls: int) -> None:
        with patch.object(daemon_client, "call", side_effect=side_effect) as call_mock:
            result = self.backend.call(tool_name, {})
        self.assertEqual(call_mock.call_count, expected_calls)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["errors"][0]["code"], "DAEMON_TIMEOUT")

    def test_read_timeout_returns_daemon_timeout_without_retry(self):
        self._assert_read_daemon_timeout(
            "search_traces",
            daemon_client.DaemonRpcError("CALL_TIMEOUT", "timed out"),
            expected_calls=1,
        )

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
        self._assert_read_daemon_timeout(
            "search_tags",
            [
                daemon_client.DaemonRpcError("MID_CALL_FAILURE", "dropped"),
                daemon_client.DaemonRpcError("CALL_TIMEOUT", "timed out"),
            ],
            expected_calls=2,
        )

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

    def test_dropped_read_retry_returning_none_yields_none(self):
        with patch.object(
            daemon_client,
            "call",
            side_effect=[
                daemon_client.DaemonRpcError("MID_CALL_FAILURE", "dropped"),
                None,
            ],
        ) as call_mock:
            result = self.backend.call("search_tags", {})
        self.assertEqual(call_mock.call_count, 2)
        self.assertIsNone(result)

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
