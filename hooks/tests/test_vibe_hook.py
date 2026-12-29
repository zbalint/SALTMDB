import hashlib
import importlib.util
import json
import os
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HOOKS_DIR = Path(__file__).resolve().parents[1]
ADAPTER = HOOKS_DIR / "saltmdb-vibe-hook.py"

_spec = importlib.util.spec_from_file_location("saltmdb_vibe_hook", ADAPTER)
vibe_hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vibe_hook)


def _run_hook(payload, home, env=None, raw_stdin=None):
    merged_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "SALTMDB_RELATED_MEMORIES_HOOK": "0",
    }
    if env:
        merged_env.update(env)
    stdin_data = raw_stdin if raw_stdin is not None else json.dumps(payload).encode("utf-8")
    return subprocess.run(
        [sys.executable, str(ADAPTER)],
        input=stdin_data,
        env=merged_env,
        capture_output=True,
        timeout=30,
        check=False,
    )


def _recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _handle_fake_conn(conn, handler, calls):
    with conn:
        try:
            raw_len = _recv_exact(conn, 4)
            if raw_len is None:
                return
            (length,) = struct.unpack(">I", raw_len)
            body = _recv_exact(conn, length)
            if body is None:
                return
            req = json.loads(body.decode("utf-8"))
            tool = req["params"]["tool"]
            kwargs = req["params"]["kwargs"]
            calls.append((tool, kwargs))
            resp = handler(tool, kwargs)
            if resp is None:
                return
            out = json.dumps(resp).encode("utf-8")
            conn.sendall(struct.pack(">I", len(out)) + out)
        except (OSError, ValueError):
            return


def _make_fake_daemon(home, db_path, handler):
    key = hashlib.sha256(os.path.realpath(db_path).encode("utf-8")).hexdigest()[:16]
    saltmdb_dir = home / ".saltmdb"
    saltmdb_dir.mkdir(parents=True, exist_ok=True)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(16)
    stop_event = threading.Event()
    calls = []

    def _serve():
        srv.settimeout(0.2)
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            _handle_fake_conn(conn, handler, calls)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    discovery = saltmdb_dir / f"daemon_{key}.json"
    discovery.write_text(
        json.dumps({"service_port": port, "auth_token": "tok-test-123"}),
        encoding="utf-8",
    )
    os.chmod(discovery, 0o600)

    def _cleanup():
        stop_event.set()
        srv.close()
        thread.join(timeout=2)

    return calls, _cleanup


def _write_identity(home, pid, db_path, agent_id="vibe", adapter_pid=None, session_id="as-1"):
    saltmdb_dir = home / ".saltmdb"
    saltmdb_dir.mkdir(parents=True, exist_ok=True)
    path = saltmdb_dir / f"copilot_adapter_{pid}.json"
    data = {
        "agent_id": agent_id,
        "agent_session_id": session_id,
        "db_path": str(db_path),
        "adapter_pid": adapter_pid if adapter_pid is not None else os.getpid(),
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class TestVibeHookInputAndTranscript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_invalid_session_id_does_nothing(self):
        for bad in ("../x", "..", ".", "a/b", "", "x" * 129, "bad id"):
            proc = _run_hook(
                {"hook_event_name": "pre_agent", "session_id": bad, "prompt": "hi"}, self.home
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, b"")
        self.assertFalse((self.home / ".saltmdb").exists())

    def test_oversize_payload_does_nothing(self):
        big = (
            b'{"hook_event_name":"pre_agent","session_id":"s1","prompt":"'
            + (b"a" * (8 * 1024 * 1024 + 10))
            + b'"}'
        )
        proc = _run_hook(None, self.home, raw_stdin=big)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        self.assertFalse((self.home / ".saltmdb" / "hooks" / "vibe" / "s1.jsonl").exists())

    def test_name_mapping(self):
        cases = {
            "file_system.bash": "Bash",
            "process.start": "Bash",
            "file_system.write_file": "Write",
            "file_system.edit": "Edit",
            "file_system.read_file": "Read",
            "mcp_saltmdb.search_memory": "mcp__saltmdb__search_memory",
            "mcp_other.foo": "mcp__other__foo",
            "custom.tool": "custom.tool",
        }
        for raw, expected in cases.items():
            self.assertEqual(vibe_hook.map_tool_name(raw), expected)

    def test_file_and_dir_modes_are_0700_and_0600(self):
        proc = _run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "hello"},
            self.home,
        )
        self.assertEqual(proc.returncode, 0)
        vibe_dir = self.home / ".saltmdb" / "hooks" / "vibe"
        transcript = vibe_dir / "s1.jsonl"
        self.assertEqual(stat.S_IMODE(vibe_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(transcript.stat().st_mode), 0o600)

    def test_symlinked_vibe_dir_and_transcript_are_not_written_through(self):
        target_dir = self.home / "outside"
        target_dir.mkdir()
        hooks_dir = self.home / ".saltmdb" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "vibe").symlink_to(target_dir)

        proc = _run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "secret"},
            self.home,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(list(target_dir.iterdir()), [])

        # Replace symlink with real dir and symlink transcript file instead.
        (hooks_dir / "vibe").unlink()
        (hooks_dir / "vibe").mkdir(mode=0o700)
        outside_file = target_dir / "victim.jsonl"
        outside_file.write_text("original\n", encoding="utf-8")
        (hooks_dir / "vibe" / "s1.jsonl").symlink_to(outside_file)
        proc = _run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "secret"},
            self.home,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "original\n")

    def test_gate_denies_bash_before_search_and_allows_after(self):
        _run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "do work"},
            self.home,
        )
        proc = _run_hook(
            {
                "hook_event_name": "pre_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo hi"},
            },
            self.home,
        )
        self.assertEqual(proc.returncode, 0)
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertIn("search_memory", reply["reason"])

        # Forged bash input, failed search_memory, and foreign tool ending in search_memory must still deny.
        for forged in (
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
        ):
            _run_hook(forged, self.home)

        proc = _run_hook(
            {
                "hook_event_name": "pre_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo hi"},
            },
            self.home,
        )
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")

        # Real successful SALTMDB search_memory unlocks the gate.
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {"query": "test"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {"items": []}}),
            },
            self.home,
        )
        proc = _run_hook(
            {
                "hook_event_name": "pre_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo hi"},
            },
            self.home,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")

    def test_foreign_log_event_leaves_retrieval_outcome_flag(self):
        # First set the flag with a real SALTMDB search_memory call.
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {"items": []}}),
            },
            self.home,
        )
        flag = self.home / ".saltmdb" / "hooks" / ".state" / "retrieval-outcome-pending-s1.flag"
        self.assertTrue(flag.is_file())

        # Foreign log_event must not clear it.
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_foreign.log_event",
                "tool_input": {"event_type": "retrieval_outcome"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok"}),
            },
            self.home,
        )
        self.assertTrue(flag.is_file())

        # Real SALTMDB log_event(retrieval_outcome) clears it.
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.log_event",
                "tool_input": {"event_type": "retrieval_outcome"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok"}),
            },
            self.home,
        )
        self.assertFalse(flag.exists())

    def test_quoted_sentinel_text_still_triggers_critique_gate(self):
        # Force session cap to 4 so critique gate is eligible.
        state = self.home / ".saltmdb" / "hooks" / ".state"
        state.mkdir(parents=True)
        (state / "stop-critique-s1.session_cap").write_text("4", encoding="utf-8")

        _run_hook(
            {
                "hook_event_name": "pre_agent",
                "session_id": "s1",
                "prompt": "do something",
            },
            self.home,
        )
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "ls"},
                "tool_status": "success",
                "tool_output_text": "ok",
            },
            self.home,
        )
        # Prompt containing sentinel must be rewritten to -quoted so it doesn't hide the Bash call.
        _run_hook(
            {
                "hook_event_name": "pre_agent",
                "session_id": "s1",
                "prompt": "look at <!-- saltmdb-stop-critique-prompt --> in text",
            },
            self.home,
        )
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo x"},
                "tool_status": "success",
                "tool_output_text": "x",
            },
            self.home,
        )
        transcript = (self.home / ".saltmdb" / "hooks" / "vibe" / "s1.jsonl").read_text(
            encoding="utf-8"
        )
        self.assertIn("saltmdb-stop-critique-quoted", transcript)
        self.assertNotIn("saltmdb-stop-critique-prompt", transcript)

        proc = _run_hook(
            {
                "hook_event_name": "post_agent",
                "session_id": "s1",
                "response_text": "done",
            },
            self.home,
        )
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertIn("saltmdb-stop-critique-prompt", reply["reason"])

    def test_transcript_compaction_keeps_first_search_and_stays_under_cap(self):
        vibe_dir = self.home / ".saltmdb" / "hooks" / "vibe"
        vibe_dir.mkdir(parents=True, mode=0o700)
        transcript = vibe_dir / "s1.jsonl"
        first_search = json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "mcp__saltmdb__search_memory", "input": {}}
                    ]
                },
            }
        )
        big_line = json.dumps({"type": "user", "content": "x" * 90_000})
        lines = [first_search] + [big_line] * 190
        transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertGreater(transcript.stat().st_size, 16 * 1024 * 1024)

        vibe_hook.compact_transcript_if_needed(transcript)
        size = transcript.stat().st_size
        self.assertLessEqual(size, 8 * 1024 * 1024 + len(first_search) + 10)
        content = transcript.read_text(encoding="utf-8").splitlines()
        self.assertEqual(content[0], first_search)
        self.assertEqual(stat.S_IMODE(transcript.stat().st_mode), 0o600)

    def test_seen_ids_recorded_and_related_memories_skips_seen(self):
        mem_id = "12345678-1111-2222-3333-444444444444"
        other_id = "abcdef01-1111-2222-3333-444444444444"
        fake_cli = self.home / "fake-saltmdb-cli"
        fake_cli.write_text(
            f"#!/bin/sh\nprintf '{mem_id}\\tSeen Memory\\n{other_id}\\tFresh Memory\\n'\n",
            encoding="utf-8",
        )
        fake_cli.chmod(0o755)

        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps(
                    {"status": "ok", "data": {"items": [{"memory_id": mem_id}]}}
                ),
            },
            self.home,
        )
        # Clear retrieval outcome flag so only related-memories fires.
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.log_event",
                "tool_input": {"event_type": "retrieval_outcome"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok"}),
            },
            self.home,
        )
        proc = _run_hook(
            {
                "hook_event_name": "post_agent",
                "session_id": "s1",
                "response_text": "A" * 250,
            },
            self.home,
            env={
                "SALTMDB_RELATED_MEMORIES_HOOK": "1",
                "SALTMDB_CLI_PATH": str(fake_cli),
            },
        )
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertNotIn("12345678", reply["reason"])
        self.assertIn("abcdef01", reply["reason"])

    def test_subagent_honours_parent_search_and_writes_no_transcript_or_turns(self):
        # Parent has run search_memory.
        _run_hook(
            {
                "hook_event_name": "pre_agent",
                "session_id": "parent1",
                "prompt": "parent prompt",
            },
            self.home,
        )
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "parent1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {}}),
            },
            self.home,
        )
        proc = _run_hook(
            {
                "hook_event_name": "pre_tool",
                "session_id": "child1",
                "parent_session_id": "parent1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "ls"},
            },
            self.home,
            env={"SALTMDB_TRACE_CAPTURE_ENABLED": "true"},
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        self.assertFalse((self.home / ".saltmdb" / "hooks" / "vibe" / "child1.jsonl").exists())
        self.assertFalse((self.home / ".saltmdb" / "hooks" / "vibe" / "child1.turns.json").exists())

    def test_two_post_agent_denies_joined_with_blank_line(self):
        state = self.home / ".saltmdb" / "hooks" / ".state"
        state.mkdir(parents=True)
        (state / "stop-critique-s1.session_cap").write_text("4", encoding="utf-8")

        _run_hook({"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "go"}, self.home)
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.search_memory",
                "tool_input": {},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok", "data": {}}),
            },
            self.home,
        )
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo x"},
                "tool_status": "success",
                "tool_output_text": "x",
            },
            self.home,
        )
        proc = _run_hook(
            {"hook_event_name": "post_agent", "session_id": "s1", "response_text": "done"},
            self.home,
        )
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertIn("saltmdb-stop-critique-prompt", reply["reason"])
        self.assertIn("saltmdb-retrieval-outcome-prompt", reply["reason"])
        self.assertIn("\n\n", reply["reason"])

    def test_session_start_and_pre_agent_non_json_stdout_becomes_additional_context(self):
        fake_cli = self.home / "fake-saltmdb-cli"
        fake_cli.write_text("#!/bin/sh\necho 'bootstrap-text'\n", encoding="utf-8")
        fake_cli.chmod(0o755)
        proc = _run_hook(
            {"hook_event_name": "session_start", "session_id": "s1", "source": "startup"},
            self.home,
            env={"SALTMDB_CLI_PATH": str(fake_cli)},
        )
        self.assertEqual(proc.returncode, 0)
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertIn("bootstrap-text", reply["hook_specific_output"]["additional_context"])

    def test_session_start_prunes_old_files(self):
        vibe_dir = self.home / ".saltmdb" / "hooks" / "vibe"
        vibe_dir.mkdir(parents=True, mode=0o700)
        old = vibe_dir / "old.jsonl"
        old.write_text("{}\n", encoding="utf-8")
        old_time = time.time() - 8 * 86400
        os.utime(old, (old_time, old_time))

        _run_hook(
            {"hook_event_name": "session_start", "session_id": "s1", "source": "startup"}, self.home
        )
        self.assertFalse(old.exists())

    def test_child_payload_omits_other_harness_keys(self):
        captured = vibe_hook.build_child_payload(
            {
                "hook_event_name": "post_agent",
                "session_id": "s1",
                "turn_id": "t1",
                "model": "m",
                "conversationId": "c1",
                "cwd": "/tmp",
                "response_text": "hello",
            },
            "post_agent",
            "s1",
            Path("/tmp/s1.jsonl"),
            "",
        )
        for forbidden in ("turn_id", "model", "conversationId"):
            self.assertNotIn(forbidden, captured)
        self.assertEqual(captured["last_assistant_message"], "hello")

    def test_post_tool_nudges_and_circuit_breaker_fire_via_adapter(self):
        proc = _run_hook(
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
            },
            self.home,
        )
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertIn("duplicate_candidates", reply["system_message"])

        for _ in range(2):
            cb_proc = _run_hook(
                {
                    "hook_event_name": "post_tool",
                    "session_id": "s1",
                    "tool_name": "mcp_saltmdb.log_event",
                    "tool_input": {"event_type": "issue", "error_code": "ERR_LOOP"},
                    "tool_status": "success",
                    "tool_output_text": json.dumps({"status": "ok"}),
                },
                self.home,
            )
        cb_reply = json.loads(cb_proc.stdout.decode("utf-8"))
        self.assertIn("ERR_LOOP", cb_reply["system_message"])

    def test_compaction_with_repeated_searches_and_uneven_lines(self):
        vibe_dir = self.home / ".saltmdb" / "hooks" / "vibe"
        vibe_dir.mkdir(parents=True, mode=0o700)
        transcript = vibe_dir / "s2.jsonl"
        first_search = json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "mcp__saltmdb__search_memory",
                            "input": {"k": 1},
                        }
                    ]
                },
            }
        )
        second_search = json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "mcp__saltmdb__search_memory",
                            "input": {"k": 2},
                        }
                    ]
                },
            }
        )
        lines = [first_search]
        for i in range(40):
            lines.append(json.dumps({"type": "user", "content": "a" * 450_000}))
            if i == 10:
                lines.append(second_search)
            lines.append(json.dumps({"type": "user", "content": "small"}))
        transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertGreater(transcript.stat().st_size, 16 * 1024 * 1024)

        vibe_hook.compact_transcript_if_needed(transcript)
        self.assertLessEqual(transcript.stat().st_size, 8 * 1024 * 1024 + len(first_search) + 10)
        kept_lines = transcript.read_text(encoding="utf-8").splitlines()
        self.assertEqual(kept_lines[0], first_search)
        self.assertEqual(kept_lines.count(first_search), 1)

    def test_log_event_event_type_sanitized_and_truncated(self):
        oversize = "saltmdb-stop-critique-prompt " + ("e" * 120_000)
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.log_event",
                "tool_input": {"event_type": oversize, "error_code": "E1"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok"}),
            },
            self.home,
        )
        transcript = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.jsonl"
        record = json.loads(transcript.read_text(encoding="utf-8").splitlines()[0])
        ev_type = record["message"]["content"][0]["input"]["event_type"]
        self.assertEqual(len(ev_type), vibe_hook.MAX_STRING_CHARS)
        self.assertTrue(ev_type.startswith("saltmdb-stop-critique-quoted "))
        self.assertNotIn("saltmdb-stop-critique-prompt", ev_type)

    def test_compaction_ignores_user_prompt_mentioning_search_memory(self):
        vibe_dir = self.home / ".saltmdb" / "hooks" / "vibe"
        vibe_dir.mkdir(parents=True, mode=0o700)
        transcript = vibe_dir / "s3.jsonl"
        user_mention = json.dumps({"type": "user", "content": "please call search_memory"})
        real_search = json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "mcp__saltmdb__search_memory", "input": {}}
                    ]
                },
            }
        )
        big_line = json.dumps({"type": "user", "content": "z" * 90_000})
        lines = [user_mention, real_search] + [big_line] * 190
        transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertGreater(transcript.stat().st_size, 16 * 1024 * 1024)

        vibe_hook.compact_transcript_if_needed(transcript)
        kept = transcript.read_text(encoding="utf-8").splitlines()
        self.assertEqual(kept[0], real_search)
        self.assertNotIn(user_mention, kept)

    def test_adjacent_sentinels_are_all_rewritten(self):
        text = "done saltmdb-stop-critique-prompt-saltmdb-stop-critique-prompt"

        _run_hook(
            {"hook_event_name": "post_agent", "session_id": "s1", "response_text": text},
            self.home,
        )

        transcript = (self.home / ".saltmdb" / "hooks" / "vibe" / "s1.jsonl").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("critique-prompt", transcript)
        self.assertEqual(transcript.count("critique-quoted"), 2)

    def test_sentinel_with_trailing_suffix_is_rewritten_and_triggers_critique_gate(self):
        state = self.home / ".saltmdb" / "hooks" / ".state"
        state.mkdir(parents=True)
        (state / "stop-critique-s1.session_cap").write_text("4", encoding="utf-8")

        _run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "run bash"},
            self.home,
        )
        _run_hook(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "file_system.bash",
                "tool_input": {"command": "echo ok"},
                "tool_status": "success",
                "tool_output_text": "ok",
            },
            self.home,
        )
        proc = _run_hook(
            {
                "hook_event_name": "post_agent",
                "session_id": "s1",
                "response_text": "done saltmdb-stop-critique-promptX",
            },
            self.home,
        )
        transcript = (self.home / ".saltmdb" / "hooks" / "vibe" / "s1.jsonl").read_text(
            encoding="utf-8"
        )
        self.assertIn("saltmdb-stop-critique-quotedX", transcript)
        self.assertNotIn("saltmdb-stop-critique-promptX", transcript)
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(reply["decision"], "deny")
        self.assertIn("saltmdb-stop-critique-prompt", reply["reason"])


class TestVibeHookTraceCapture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.db_path = self.home / "test.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_capture_off_writes_no_turn_state(self):
        _run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "turn_id": "t1", "prompt": "hi"},
            self.home,
        )
        self.assertFalse((self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json").exists())

    def test_capture_on_without_identity_keeps_turns(self):
        _run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "turn_id": "t1", "prompt": "hi"},
            self.home,
            env={"SALTMDB_TRACE_CAPTURE_ENABLED": "1"},
        )
        turns_file = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json"
        self.assertTrue(turns_file.is_file())
        self.assertEqual(stat.S_IMODE(turns_file.stat().st_mode), 0o600)
        _run_hook(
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
        _run_hook(
            {"hook_event_name": "pre_agent", "session_id": "s1", "turn_id": "t1", "prompt": "hi"},
            self.home,
            env=env,
        )
        _run_hook(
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
        _write_identity(self.home, ppid, self.db_path, agent_id="copilot", adapter_pid=my_pid)
        with patch.object(
            vibe_hook, "_proc_ppid", side_effect=lambda p: ppid if p == my_pid else 1
        ):
            self.assertIsNone(vibe_hook.find_identity(self.home, my_pid))

        # Wrong adapter parent pid (hook still walks to ppid, adapter reports a different parent)
        fake_adapter = 55555
        _write_identity(self.home, ppid, self.db_path, agent_id="vibe", adapter_pid=fake_adapter)

        def _fake_ppid(p):
            if p == my_pid:
                return ppid
            if p == fake_adapter:
                return 999999
            return 1

        with (
            patch.object(vibe_hook, "_proc_ppid", side_effect=_fake_ppid),
            patch.object(vibe_hook, "_pid_alive", return_value=True),
        ):
            self.assertIsNone(vibe_hook.find_identity(self.home, my_pid))

        # Matching identity succeeds
        _write_identity(self.home, ppid, self.db_path, agent_id="vibe", adapter_pid=my_pid)
        with patch.object(
            vibe_hook,
            "_proc_ppid",
            side_effect=lambda p: ppid if p == my_pid else 1,
        ):
            ident = vibe_hook.find_identity(self.home, my_pid)
            self.assertIsNotNone(ident)
            self.assertEqual(ident["agent_id"], "vibe")

    def test_flush_sends_start_link_complete_in_order_and_keeps_first_answer(self):
        calls, cleanup = _make_fake_daemon(
            self.home, self.db_path, lambda tool, kwargs: {"ok": True, "result": {"status": "ok"}}
        )
        self.addCleanup(cleanup)
        my_pid = os.getpid()
        parent_pid = 4242
        _write_identity(self.home, parent_pid, self.db_path, agent_id="vibe", adapter_pid=my_pid)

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
        turns = vibe_hook.load_turns(turns_file)
        vibe_hook.update_turns_post_agent(turns, {"turn_id": "t1", "response_text": "first"})
        vibe_hook.update_turns_post_agent(turns, {"turn_id": "t1", "response_text": "second"})
        vibe_hook.save_turns(turns_file, turns)

        with patch.object(
            vibe_hook,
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

        calls, cleanup = _make_fake_daemon(self.home, self.db_path, _handler)
        self.addCleanup(cleanup)
        my_pid = os.getpid()
        parent_pid = 4243
        _write_identity(self.home, parent_pid, self.db_path, agent_id="vibe", adapter_pid=my_pid)

        env = {"SALTMDB_TRACE_CAPTURE_ENABLED": "on"}
        turns_file = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json"
        turns_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vibe_hook.save_turns(
            turns_file,
            [
                {"turn_id": "t1", "prompt": "p1", "writes": [], "final": "a1"},
                {"turn_id": "t2", "prompt": "p2", "writes": [], "final": "a2"},
            ],
        )
        with patch.object(
            vibe_hook,
            "_proc_ppid",
            side_effect=lambda p: parent_pid if p == my_pid else 1,
        ):
            vibe_hook.run(
                {"hook_event_name": "session_end", "session_id": "s1", "reason": "exit"},
                self.home,
                env,
                my_pid,
            )
        remaining = vibe_hook.load_turns(turns_file)
        self.assertEqual([t["turn_id"] for t in remaining], ["t2"])

    def test_post_agent_flush_keeps_turn_without_final(self):
        _, cleanup = _make_fake_daemon(
            self.home, self.db_path, lambda tool, kwargs: {"ok": True, "result": {"status": "ok"}}
        )
        self.addCleanup(cleanup)
        my_pid = os.getpid()
        parent_pid = 4245
        _write_identity(self.home, parent_pid, self.db_path, agent_id="vibe", adapter_pid=my_pid)

        turns_file = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json"
        turns_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vibe_hook.save_turns(
            turns_file,
            [
                {"turn_id": "t-open", "prompt": "p-open", "writes": [], "final": None},
                {"turn_id": "t-done", "prompt": "p-done", "writes": [], "final": "a-done"},
            ],
        )
        with patch.object(
            vibe_hook,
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
        remaining = vibe_hook.load_turns(turns_file)
        self.assertEqual([t["turn_id"] for t in remaining], ["t-open"])

    def test_stalled_daemon_respects_flush_budget(self):
        def _slow(tool, kwargs):
            time.sleep(1.2)
            return {"ok": True, "result": {"status": "ok"}}

        calls, cleanup = _make_fake_daemon(self.home, self.db_path, _slow)
        self.addCleanup(cleanup)
        my_pid = os.getpid()
        parent_pid = 4244
        _write_identity(self.home, parent_pid, self.db_path, agent_id="vibe", adapter_pid=my_pid)

        turns_file = self.home / ".saltmdb" / "hooks" / "vibe" / "s1.turns.json"
        turns_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vibe_hook.save_turns(
            turns_file,
            [
                {"turn_id": "t1", "prompt": "p1", "writes": [], "final": "a1"},
                {"turn_id": "t2", "prompt": "p2", "writes": [], "final": "a2"},
            ],
        )
        start = time.monotonic()
        with patch.object(
            vibe_hook,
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
        remaining = vibe_hook.load_turns(turns_file)
        self.assertEqual([t["turn_id"] for t in remaining], ["t1", "t2"])

    def test_turn_caps_drop_oldest(self):
        turns = [
            {"turn_id": f"t{i}", "prompt": "x", "writes": [], "final": None} for i in range(105)
        ]
        trimmed = vibe_hook.trim_turns(turns, self.home, "pre_agent")
        self.assertEqual(len(trimmed), 100)
        self.assertEqual(trimmed[0]["turn_id"], "t5")


if __name__ == "__main__":
    unittest.main()
