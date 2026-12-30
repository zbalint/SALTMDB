"""Input validation, safety, and transcript tests for the Mistral Vibe SALTMDB hook adapter."""

import json
import os
import stat
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _vibe_support import load_adapter, run_hook

import _saltmdb_vibe_events as vibe_events
import _saltmdb_vibe_transcript as vibe_transcript

vibe_hook = load_adapter()


class TestVibeHookInputAndTranscript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, payload, env=None, raw_stdin=None):
        return run_hook(payload, self.home, env=env, raw_stdin=raw_stdin)

    def _transcript_path(self, session_id="s1"):
        return self.home / ".saltmdb" / "hooks" / "vibe" / f"{session_id}.jsonl"

    def test_invalid_session_id_does_nothing(self):
        for bad in ("../x", "..", ".", "a/b", "", "x" * 129, "bad id"):
            proc = self._run({"hook_event_name": "pre_agent", "session_id": bad, "prompt": "hi"})
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, b"")
        self.assertFalse((self.home / ".saltmdb").exists())

    def test_oversize_payload_does_nothing(self):
        big = (
            b'{"hook_event_name":"pre_agent","session_id":"s1","prompt":"'
            + (b"a" * (8 * 1024 * 1024 + 10))
            + b'"}'
        )
        proc = self._run(None, raw_stdin=big)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        self.assertFalse(self._transcript_path().exists())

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
        proc = self._run({"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "hello"})
        self.assertEqual(proc.returncode, 0)
        transcript = self._transcript_path()
        self.assertEqual(stat.S_IMODE(transcript.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(transcript.stat().st_mode), 0o600)

    def test_symlinked_vibe_dir_and_transcript_are_not_written_through(self):
        target_dir = self.home / "outside"
        target_dir.mkdir()
        hooks_dir = self.home / ".saltmdb" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "vibe").symlink_to(target_dir)

        proc = self._run({"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "secret"})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(list(target_dir.iterdir()), [])

        # Replace symlink with real dir and symlink transcript file instead.
        (hooks_dir / "vibe").unlink()
        (hooks_dir / "vibe").mkdir(mode=0o700)
        outside_file = target_dir / "victim.jsonl"
        outside_file.write_text("original\n", encoding="utf-8")
        self._transcript_path().symlink_to(outside_file)
        proc = self._run({"hook_event_name": "pre_agent", "session_id": "s1", "prompt": "secret"})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "original\n")

    def test_session_start_prunes_old_files(self):
        transcript = self._transcript_path("old")
        transcript.parent.mkdir(parents=True, mode=0o700)
        transcript.write_text("{}\n", encoding="utf-8")
        old_time = time.time() - 8 * 86400
        os.utime(transcript, (old_time, old_time))

        self._run({"hook_event_name": "session_start", "session_id": "s1", "source": "startup"})
        self.assertFalse(transcript.exists())

    def test_child_payload_omits_other_harness_keys(self):
        event = vibe_events.build_event(
            {
                "hook_event_name": "post_agent",
                "session_id": "s1",
                "turn_id": "t1",
                "model": "m",
                "conversationId": "c1",
                "cwd": "/tmp",
                "response_text": "hello",
            }
        )
        assert event is not None
        captured = vibe_hook.build_child_payload(event, Path("/tmp/s1.jsonl"))
        for forbidden in ("turn_id", "model", "conversationId"):
            self.assertNotIn(forbidden, captured)
        self.assertEqual(captured["last_assistant_message"], "hello")

    def test_transcript_compaction_keeps_first_search_and_stays_under_cap(self):
        transcript = self._transcript_path("s1")
        transcript.parent.mkdir(parents=True, mode=0o700)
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
        transcript.write_text("\n".join([first_search] + [big_line] * 190) + "\n", encoding="utf-8")
        self.assertGreater(transcript.stat().st_size, 16 * 1024 * 1024)

        vibe_transcript.compact_transcript_if_needed(transcript)
        self.assertLessEqual(transcript.stat().st_size, 8 * 1024 * 1024 + len(first_search) + 10)
        self.assertEqual(transcript.read_text(encoding="utf-8").splitlines()[0], first_search)
        self.assertEqual(stat.S_IMODE(transcript.stat().st_mode), 0o600)

    def test_compaction_with_repeated_searches_and_uneven_lines(self):
        transcript = self._transcript_path("s2")
        transcript.parent.mkdir(parents=True, mode=0o700)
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

        vibe_transcript.compact_transcript_if_needed(transcript)
        self.assertLessEqual(transcript.stat().st_size, 8 * 1024 * 1024 + len(first_search) + 10)
        kept_lines = transcript.read_text(encoding="utf-8").splitlines()
        self.assertEqual(kept_lines[0], first_search)
        self.assertEqual(kept_lines.count(first_search), 1)

    def test_compaction_ignores_user_prompt_mentioning_search_memory(self):
        transcript = self._transcript_path("s3")
        transcript.parent.mkdir(parents=True, mode=0o700)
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
        transcript.write_text(
            "\n".join([user_mention, real_search] + [big_line] * 190) + "\n", encoding="utf-8"
        )
        self.assertGreater(transcript.stat().st_size, 16 * 1024 * 1024)

        vibe_transcript.compact_transcript_if_needed(transcript)
        kept = transcript.read_text(encoding="utf-8").splitlines()
        self.assertEqual(kept[0], real_search)
        self.assertNotIn(user_mention, kept)

    def test_log_event_event_type_sanitized_and_truncated(self):
        oversize = "saltmdb-stop-critique-prompt " + ("e" * 120_000)
        self._run(
            {
                "hook_event_name": "post_tool",
                "session_id": "s1",
                "tool_name": "mcp_saltmdb.log_event",
                "tool_input": {"event_type": oversize, "error_code": "E1"},
                "tool_status": "success",
                "tool_output_text": json.dumps({"status": "ok"}),
            }
        )
        record = json.loads(self._transcript_path().read_text(encoding="utf-8").splitlines()[0])
        ev_type = record["message"]["content"][0]["input"]["event_type"]
        self.assertEqual(len(ev_type), vibe_transcript.MAX_STRING_CHARS)
        self.assertTrue(ev_type.startswith("saltmdb-stop-critique-quoted "))
        self.assertNotIn("saltmdb-stop-critique-prompt", ev_type)

    def test_adjacent_sentinels_are_all_rewritten(self):
        text = "done saltmdb-stop-critique-prompt-saltmdb-stop-critique-prompt"
        self._run({"hook_event_name": "post_agent", "session_id": "s1", "response_text": text})
        transcript = self._transcript_path().read_text(encoding="utf-8")
        self.assertNotIn("critique-prompt", transcript)
        self.assertEqual(transcript.count("critique-quoted"), 2)


class TestVibeHooksExample(unittest.TestCase):
    def test_example_names_each_event_in_type(self):
        # Vibe 3.2.9 takes the event name as ``type`` and rejects an ``event`` key.
        example = Path(__file__).resolve().parents[1] / "vibe-hooks-example.toml"
        hooks = tomllib.loads(example.read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(
            [hook["type"] for hook in hooks],
            ["session_start", "pre_agent", "pre_tool", "post_tool", "post_agent", "session_end"],
        )
        self.assertFalse([hook for hook in hooks if "event" in hook])


if __name__ == "__main__":
    unittest.main()
