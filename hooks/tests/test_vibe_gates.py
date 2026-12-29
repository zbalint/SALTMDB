"""Gate and child-script tests for the Mistral Vibe SALTMDB hook adapter."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _vibe_support import run_hook


class TestVibeHookInputAndTranscript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, payload, env=None):
        return run_hook(payload, self.home, env=env)

    def _transcript_path(self, session_id="s1"):
        return self.home / ".saltmdb" / "hooks" / "vibe" / f"{session_id}.jsonl"

    def _forged_search_events(self):
        return (
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"name": "x_search_memory"},
                "tool_status": "success",
                "tool_output_text": "{}",
            },
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "error",
                "tool_output_text": json.dumps({"status": "ok", "data": {}}),
            },
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "rejected", "errors": []}),
            },
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_foreign.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {}}),
            },
        )

    def _bash_pre_tool(self):
        return self._run(
            {
                "hook_event_name": "pre_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo hi"},
            }
        )

    def _force_critique_cap(self, session_id="s1"):
        state = self.home / ".saltmdb" / "hooks" / ".state"
        state.mkdir(parents=True)
        (state / f"stop-critique-{session_id}.session_cap").write_text("4", encoding="utf-8")

    def test_gate_denies_bash_before_search_and_allows_after(self):
        self._run({"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "do work"})
        proc = self._bash_pre_tool()
        self.assertEqual(proc.returncode, 0)
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertIn("search_memory", reply["reason"])

        for forged in self._forged_search_events():
            self._run(forged)
        reply = json.loads(self._bash_pre_tool().stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")

        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {"query": "test"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {"items": []}}),
            }
        )
        proc = self._bash_pre_tool()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")

    def test_foreign_log_event_leaves_retrieval_outcome_flag(self):
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {"items": []}}),
            }
        )
        flag = self.home / ".saltmdb" / "hooks" / ".state" / "retrieval-outcome-pending-s1.flag"
        self.assertTrue(flag.is_file())

        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_foreign.log_event",
                "tool_input": {"event_type": "retrieval_outcome"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok"}),
            }
        )
        self.assertTrue(flag.is_file())

        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.log_event",
                "tool_input": {"event_type": "retrieval_outcome"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok"}),
            }
        )
        self.assertFalse(flag.exists())

    def test_quoted_sentinel_text_still_triggers_critique_gate(self):
        self._force_critique_cap()
        self._run({"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "do something"})
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "ls"},
                "tool_status": "success",
                "tool_output_text": "ok",
            }
        )
        self._run(
            {
                "hook_event_name": "pre_agent",
                "session_id": "s1",
                "prompt": "look at <!-- saltmdb-stop-critique-prompt --> in text",
            }
        )
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo x"},
                "tool_status": "success",
                "tool_output_text": "x",
            }
        )
        transcript = self._transcript_path().read_text(encoding="utf-8")
        self.assertIn("saltmdb-stop-critique-quoted", transcript)
        self.assertNotIn("saltmdb-stop-critique-prompt", transcript)

        proc = self._run(
            {"hook_event_name": "post_agent", "session_id": "s1", "response_text": "done"}
        )
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertIn("saltmdb-stop-critique-prompt", reply["reason"])

    def test_seen_ids_recorded_and_related_memories_skips_seen(self):
        mem_id = "12345678-1111-2222-3333-444444444444"
        other_id = "abcdef01-1111-2222-3333-444444444444"
        fake_cli = self.home / "fake-saltmdb-cli"
        fake_cli.write_text(
            f"#!/bin/sh\nprintf '{mem_id}\\tSeen Memory\\n{other_id}\\tFresh Memory\\n'\n",
            encoding="utf-8",
        )
        fake_cli.chmod(0o755)
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps(
                    {"status": "ok", "data": {"items": [{"memory_id": mem_id}]}}
                ),
            }
        )
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.log_event",
                "tool_input": {"event_type": "retrieval_outcome"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok"}),
            }
        )
        proc = self._run(
            {"hook_event_name": "post_agent", "session_id": "s1", "response_text": "A" * 250},
            env={"SALTMDB_RELATED_MEMORIES_HOOK": "1", "SALTMDB_CLI_PATH": str(fake_cli)},
        )
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertNotIn("12345678", reply["reason"])
        self.assertIn("abcdef01", reply["reason"])

    def test_subagent_honours_parent_search_and_writes_no_transcript_or_turns(self):
        self._run(
            {"hook_event_name": "pre_agent", "session_id": "parent1", "prompt": "parent prompt"}
        )
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "parent1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {}}),
            }
        )
        parent_transcript = self._transcript_path("parent1")
        before_child = parent_transcript.read_text(encoding="utf-8")
        proc = self._run(
            {
                "hook_event_name": "pre_tool",
                "session_id": "child1",
                "parent_session_id": "parent1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "ls"},
            },
            env={"SALTMDB_TRACE_CAPTURE_ENABLED": "true"},
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        self._run(
            {
                "hook_event_name": "pre_agent",
                "session_id": "child1",
                "parent_session_id": "parent1",
                "prompt": "child prompt",
            },
            env={"SALTMDB_TRACE_CAPTURE_ENABLED": "true"},
        )
        self.assertEqual(parent_transcript.read_text(encoding="utf-8"), before_child)
        self.assertFalse(self._transcript_path("child1").exists())
        self.assertFalse((self.home / ".saltmdb" / "hooks" / "vibe" / "child1.turns.json").exists())

    def test_two_post_agent_denies_joined_with_blank_line(self):
        self._force_critique_cap()
        self._run({"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "go"})
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {}}),
            }
        )
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo x"},
                "tool_status": "success",
                "tool_output_text": "x",
            }
        )
        proc = self._run(
            {"hook_event_name": "post_agent", "session_id": "s1", "response_text": "done"}
        )
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertIn("saltmdb-stop-critique-prompt", reply["reason"])
        self.assertIn("saltmdb-retrieval-outcome-prompt", reply["reason"])
        self.assertIn("\n\n", reply["reason"])
        last_line = self._transcript_path().read_text(encoding="utf-8").splitlines()[-1]
        self.assertEqual(
            json.loads(last_line),
            {"type": "user", "content": f"Stop hook feedback: {reply['reason']}"},
        )

    def test_session_start_and_pre_agent_non_json_stdout_becomes_additional_context(self):
        fake_cli = self.home / "fake-saltmdb-cli"
        fake_cli.write_text("#!/bin/sh\necho 'bootstrap-text'\n", encoding="utf-8")
        fake_cli.chmod(0o755)
        proc = self._run(
            {"hook_event_name": "session_start", "session_id": "s1", "source": "startup"},
            env={"SALTMDB_CLI_PATH": str(fake_cli)},
        )
        self.assertEqual(proc.returncode, 0)
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertIn("bootstrap-text", reply["hook_specific_output"]["additional_context"])

    def test_post_tool_nudges_and_circuit_breaker_fire_via_adapter(self):
        proc = self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.store_memory",
                "tool_input": {"title": "t"},
                "tool_status": "success",
                "tool_output_text": json.dumps(
                    {
                        "status": "ok",
                        "data": {
                            "memory_id": "m-1",
                            "duplicate_candidates": [{"memory_id": "m-0"}],
                        },
                    }
                ),
            }
        )
        self.assertIn("duplicate_candidates", json.loads(proc.stdout)["system_message"])

        for _ in range(2):
            cb_proc = self._run(
                {
                    "hook_event_name": "post_tool",
                    "session_id": "s1",
                    "tool_name": "mcp_saltmdb.log_event",
                    "tool_input": {"event_type": "issue", "error_code": "ERR_LOOP"},
                    "tool_status": "success",
                    "tool_output_text": json.dumps({"status": "ok"}),
                }
            )
        self.assertIn("ERR_LOOP", json.loads(cb_proc.stdout)["system_message"])

    def test_sentinel_with_trailing_suffix_is_rewritten_and_triggers_critique_gate(self):
        self._force_critique_cap()
        self._run({"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "run bash"})
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo ok"},
                "tool_status": "success",
                "tool_output_text": "ok",
            }
        )
        proc = self._run(
            {
                "hook_event_name": "post_agent",
                "session_id": "s1",
                "response_text": "done saltmdb-stop-critique-promptX",
            }
        )
        transcript = self._transcript_path().read_text(encoding="utf-8")
        self.assertIn("saltmdb-stop-critique-quotedX", transcript)
        self.assertNotIn("saltmdb-stop-critique-promptX", transcript)
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertIn("saltmdb-stop-critique-prompt", reply["reason"])


if __name__ == "__main__":
    unittest.main()
