"""Trace-capture tests for the Mistral Vibe SALTMDB hook adapter."""

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _vibe_support import load_adapter, make_fake_daemon, run_hook, write_identity

import _saltmdb_vibe_capture as vibe_capture

vibe_hook = load_adapter()


class TestVibeHookTraceCapture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.db_path = self.home / "test.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_capture_off_writes_no_turn_state(self):
        run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "turn_id": "t1", "prompt": "hi"},
            self.home,
        )
        self.assertFalse((self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json").exists())

    def test_capture_on_without_identity_keeps_turns(self):
        run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "turn_id": "t1", "prompt": "hi"},
            self.home,
            env={"SALTMDB_TRACE_CAPTURE_ENABLED": "1"},
        )
        turns_file = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json"
        self.assertTrue(turns_file.is_file())
        self.assertEqual(stat.S_IMODE(turns_file.stat().st_mode), 0o600)
        run_hook(
            {
                "hook_event_name": "post_agent",
                "session_id": "s1",
                "turn_id": "t1",
                "response_text": "ok",
            },
            self.home,
            env={"SALTMDB_TRACE_CAPTURE_ENABLED": "1"},
        )
        turns = json.loads(turns_file.read_text(encoding="utf-8"))
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["final"], "ok")

    def test_foreign_store_memory_adds_no_write(self):
        env = {"SALTMDB_TRACE_CAPTURE_ENABLED": "true"}
        run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "turn_id": "t1", "prompt": "hi"},
            self.home,
            env=env,
        )
        run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_foreign.store_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {"memory_id": "m-bad"}}),
            },
            self.home,
            env=env,
        )
        turns = json.loads(
            (self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(turns[0]["writes"], [])

    def test_identity_rejects_wrong_agent_id_and_wrong_parent_pid(self):
        my_pid = os.getpid()
        ppid = os.getppid()
        # Wrong agent_id
        write_identity(
            self.home, ppid, self.db_path, {"agent_id": "copilot", "adapter_pid": my_pid}
        )
        with patch.object(
            vibe_capture, "_proc_ppid", side_effect=lambda p: ppid if p == my_pid else 1
        ):
            self.assertIsNone(vibe_capture.find_identity(self.home, my_pid))

        # Wrong adapter parent pid (hook still walks to ppid, adapter reports a different parent)
        fake_adapter = 55555
        write_identity(
            self.home, ppid, self.db_path, {"agent_id": "vibe", "adapter_pid": fake_adapter}
        )

        def _fake_ppid(p):
            if p == my_pid:
                return ppid
            if p == fake_adapter:
                return 999999
            return 1

        with (
            patch.object(vibe_capture, "_proc_ppid", side_effect=_fake_ppid),
            patch.object(vibe_capture, "_pid_alive", return_value=True),
        ):
            self.assertIsNone(vibe_capture.find_identity(self.home, my_pid))

        # Matching identity succeeds
        write_identity(self.home, ppid, self.db_path, {"agent_id": "vibe", "adapter_pid": my_pid})
        with patch.object(
            vibe_capture,
            "_proc_ppid",
            side_effect=lambda p: ppid if p == my_pid else 1,
        ):
            ident = vibe_capture.find_identity(self.home, my_pid)
            self.assertIsNotNone(ident)
            self.assertEqual(ident["agent_id"], "vibe")

    def test_flush_sends_start_link_complete_in_order_and_keeps_first_answer(self):
        calls, cleanup = make_fake_daemon(
            self.home, self.db_path, lambda tool, kwargs: {"ok": True, "result": {"status": "ok"}}
        )
        self.addCleanup(cleanup)
        my_pid = os.getpid()
        parent_pid = 4242
        write_identity(
            self.home, parent_pid, self.db_path, {"agent_id": "vibe", "adapter_pid": my_pid}
        )

        env = {"SALTMDB_TRACE_CAPTURE_ENABLED": "yes"}
        turns_file = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json"
        vibe_hook.run(
            {"hook_event_name": "pre_agent", "session_id": "s1", "turn_id": "t1", "prompt": "p1"},
            self.home,
            env,
            my_pid,
        )
        vibe_hook.run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.store_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {"memory_id": "m-1"}}),
            },
            self.home,
            env,
            my_pid,
        )
        # First answer recorded, simulate denied flush by passing final twice.
        turns = vibe_capture.load_turns(turns_file)
        turns = vibe_capture.update_turns_post_agent(
            turns, {"turn_id": "t1", "response_text": "first"}
        )
        turns = vibe_capture.update_turns_post_agent(
            turns, {"turn_id": "t1", "response_text": "second"}
        )
        vibe_capture.save_turns(turns_file, turns)

        with patch.object(
            vibe_capture,
            "_proc_ppid",
            side_effect=lambda p: parent_pid if p == my_pid else 1,
        ):
            vibe_hook.run(
                {
                    "hook_event_name": "post_agent",
                    "session_id": "s1",
                    "turn_id": "t1",
                    "response_text": "third",
                },
                self.home,
                env,
                my_pid,
            )

        self.assertEqual(
            [c[0] for c in calls],
            ["capture_trace_start", "capture_trace_memory_link", "capture_trace_complete"],
        )
        self.assertEqual(calls[0][1]["harness"], "vibe")
        self.assertEqual(calls[1][1]["entity_id"], "m-1")
        self.assertEqual(calls[2][1]["final_assistant_message"], "first")
        self.assertFalse(turns_file.exists())

    def test_failed_or_rejected_rpc_keeps_turn_and_mixed_flush_removes_only_ok_turn(self):
        def _handler(tool, kwargs):
            if kwargs.get("harness_turn_id") == "t2":
                return {"ok": True, "result": {"status": "rejected"}}
            return {"ok": True, "result": {"status": "ok"}}

        _, cleanup = make_fake_daemon(self.home, self.db_path, _handler)
        self.addCleanup(cleanup)
        my_pid = os.getpid()
        parent_pid = 4243
        write_identity(
            self.home, parent_pid, self.db_path, {"agent_id": "vibe", "adapter_pid": my_pid}
        )

        env = {"SALTMDB_TRACE_CAPTURE_ENABLED": "on"}
        turns_file = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json"
        turns_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vibe_capture.save_turns(
            turns_file,
            [
                {"turn_id": "t1", "prompt": "p1", "writes": [], "final": "a1"},
                {"turn_id": "t2", "prompt": "p2", "writes": [], "final": "a2"},
            ],
        )
        with patch.object(
            vibe_capture,
            "_proc_ppid",
            side_effect=lambda p: parent_pid if p == my_pid else 1,
        ):
            vibe_hook.run(
                {"hook_event_name": "session_end", "session_id": "s1", "reason": "exit"},
                self.home,
                env,
                my_pid,
            )
        remaining = vibe_capture.load_turns(turns_file)
        self.assertEqual([t["turn_id"] for t in remaining], ["t2"])

    def test_post_agent_flush_keeps_turn_without_final(self):
        _, cleanup = make_fake_daemon(
            self.home, self.db_path, lambda tool, kwargs: {"ok": True, "result": {"status": "ok"}}
        )
        self.addCleanup(cleanup)
        my_pid = os.getpid()
        parent_pid = 4245
        write_identity(
            self.home, parent_pid, self.db_path, {"agent_id": "vibe", "adapter_pid": my_pid}
        )

        turns_file = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json"
        turns_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vibe_capture.save_turns(
            turns_file,
            [
                {"turn_id": "t-open", "prompt": "p-open", "writes": [], "final": None},
                {"turn_id": "t-done", "prompt": "p-done", "writes": [], "final": "a-done"},
            ],
        )
        with patch.object(
            vibe_capture,
            "_proc_ppid",
            side_effect=lambda p: parent_pid if p == my_pid else 1,
        ):
            vibe_hook.run(
                {
                    "hook_event_name": "post_agent",
                    "session_id": "s1",
                    "turn_id": "t-done",
                    "response_text": "a-done",
                },
                self.home,
                {"SALTMDB_TRACE_CAPTURE_ENABLED": "1"},
                my_pid,
            )
        remaining = vibe_capture.load_turns(turns_file)
        self.assertEqual([t["turn_id"] for t in remaining], ["t-open"])

    def test_stalled_daemon_respects_flush_budget(self):
        def _slow(tool, kwargs):
            time.sleep(1.2)
            return {"ok": True, "result": {"status": "ok"}}

        calls, cleanup = make_fake_daemon(self.home, self.db_path, _slow)
        self.addCleanup(cleanup)
        my_pid = os.getpid()
        parent_pid = 4244
        write_identity(
            self.home, parent_pid, self.db_path, {"agent_id": "vibe", "adapter_pid": my_pid}
        )

        turns_file = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json"
        turns_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vibe_capture.save_turns(
            turns_file,
            [
                {"turn_id": "t1", "prompt": "p1", "writes": [], "final": "a1"},
                {"turn_id": "t2", "prompt": "p2", "writes": [], "final": "a2"},
            ],
        )
        start = time.monotonic()
        with patch.object(
            vibe_capture,
            "_proc_ppid",
            side_effect=lambda p: parent_pid if p == my_pid else 1,
        ):
            vibe_hook.run(
                {"hook_event_name": "session_end", "session_id": "s1", "reason": "exit"},
                self.home,
                {"SALTMDB_TRACE_CAPTURE_ENABLED": "1"},
                my_pid,
            )
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 4.0)
        # Budget (1 s) is spent after the first call, so t2 never starts.
        self.assertEqual(len(calls), 1)
        remaining = vibe_capture.load_turns(turns_file)
        self.assertEqual([t["turn_id"] for t in remaining], ["t1", "t2"])

    def test_turn_caps_drop_oldest(self):
        turns = [
            {"turn_id": f"t{i}", "prompt": "x", "writes": [], "final": None} for i in range(105)
        ]
        trimmed = vibe_capture.trim_turns(turns, self.home, "pre_agent")
        self.assertEqual(len(trimmed), 100)
        self.assertEqual(trimmed[0]["turn_id"], "t5")


if __name__ == "__main__":
    unittest.main()
