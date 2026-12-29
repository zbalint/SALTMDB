# SPEC-VIBE-CLEANUP: the Vibe adapter introduces no CodeScene finding

## 0. Status

LOCKED.

**Scope.** Main checkout, branch `develop`, on top of `428f898`. Edit:
`hooks/saltmdb-vibe-hook.py`; new `hooks/_saltmdb_vibe_files.py`,
`hooks/_saltmdb_vibe_transcript.py`, `hooks/_saltmdb_vibe_events.py`, `hooks/_saltmdb_vibe_capture.py`;
`hooks/tests/test_vibe_hook.py`, new `hooks/tests/_vibe_support.py` and further
`hooks/tests/test_vibe_*.py` files; `hooks/README.md`, root `README.md`, `docs/architecture.md`.
Does not touch `src/`, `tests/`, other hook scripts, `hooks/_saltmdb_hook_common.py`,
`hooks/vibe-hooks-example.toml`, CI or tool configuration. Public seam: the adapter's stdin payload,
stdout reply and the files it writes under `~/.saltmdb/hooks/`. Context `saltmdb-vibe-harness`.

## 1. Why

The project owner requires that a change introduce no new CodeScene finding. `428f898` added about
thirty, all in `hooks/saltmdb-vibe-hook.py` and `hooks/tests/test_vibe_hook.py`
(`cs delta 29487ec 428f898` lists them). This is a behaviour-preserving restructuring.

## 2. Target shape

All modules are stdlib only. Siblings are imported by name; the entry script puts its own directory on `sys.path` before the
sibling imports, so that loading it by file path works too. The tests execute the entry without
registering it in `sys.modules`, so dataclasses live in normally imported siblings, never in the
entry. Imports go one way: events and files are leaves; transcript and capture use them and not
each other; the entry orchestrates; nothing imports the entry. The entry re-exports
`map_tool_name`. `saltmdb-stop-trace-capture.py` stays lazily loaded by path, only with capture on.
Further cohesive splits are allowed where the measured findings require them.

| Module | One responsibility | Public functions |
| --- | --- | --- |
| `_saltmdb_vibe_events.py` | The event shared by the others: the frozen event type, string projection, tool-name mapping and the risky-tool set | `Event`, `map_tool_name` |
| `_saltmdb_vibe_files.py` | Files under `~/.saltmdb/hooks` that never follow a symlink, with their modes | safe directory, open, append line, atomic write, read bytes, error log, prune |
| `_saltmdb_vibe_transcript.py` | The synthetic transcript: what is copied from a payload, sanitizing, compaction | append the record for an event, append stop feedback, compact |
| `_saltmdb_vibe_capture.py` | Trace capture: pending turns, adapter identity, flushing to the daemon | record the event in the turns file, find identity, flush |
| `saltmdb-vibe-hook.py` | Read the payload, resolve the session, run the existing hook scripts, translate the reply | `main`, `run`, `map_tool_name`, `build_child_payload` |

- One frozen dataclass describes an event once (event name, session id, subagent flag, raw and
  mapped tool name, SALTMDB tool name, success flag, payload). It is built in one place and passed
  whole; it replaces the long argument lists. A second small type may carry what a flush needs
  (connection, identity, deadline). No out-parameters, no bag that each step mutates.
- `run(payload, home, environ, pid=None)` keeps its signature and return value and reads as the
  list of steps: resolve, capture, transcript, scripts, reply, feedback line, flush. Turn helpers
  may return the new turns instead of mutating.
- Order of effects is unchanged: with capture on, turns are updated, trimmed and saved (also when
  the capture module fails to load); then the transcript line; then the scripts; then the reply; a
  denied `post_agent` appends the unsanitized feedback line, compacts and does not flush; otherwise
  an eligible `post_agent` or `session_end` flushes and saves before stdout. The flush keeps one
  deadline starting after daemon discovery and isolates each turn's failure.
- File safety keeps exactly today's checks (which paths are lstat-ed, where `O_NOFOLLOW` applies);
  no new guarantee is added or removed, including for the identity file read outside `hooks/`.
- Constants move to the module that uses them, with the same values.
- The existing `# shortcut:` comments move with their code.

## 3. Tests

Split `test_vibe_hook.py` by subject (payload input and transcript; gates and hook scripts; trace
capture), with shared helpers in `_vibe_support.py`. Every existing test survives under the same class and test name with all its assertions. Allowed changes: which module a test calls or patches, shared
fixtures, splitting a long test body into helpers, passing one value object instead of many
arguments to a helper, patching `_proc_ppid` and `_pid_alive` on the module `run` uses, adapting
the turn-helper test to returned values, and adding steps and assertions.

Two additions, so that the mutation checks can fail (both pass on the old code): the subagent test
also sends a child `pre_agent` and asserts the parent transcript is unchanged and no child file
exists; a deny test asserts that the last record is a user record equal to
`Stop hook feedback: ` plus the joined reason.

## 4. Documents

- `hooks/README.md`: the `saltmdb-vibe-hook.py` row names the three helper modules.
- Root `README.md` harness list (about line 30) and the diagram at the top of
  `docs/architecture.md` (about lines 15-16) name Mistral Vibe.

## 5. Out of scope

Any behaviour change, including to what is captured (sessions without a SALTMDB call, subagents,
non-Linux, Vibe started from inside Copilot and a shared app server stay uncaptured as documented).
Rule waivers, `noqa`, CodeScene configuration. Other files' findings.

## 6. Acceptance

Run tests with a disposable home: `HOME=$(mktemp -d)`, `SALTMDB_DB_PATH` inside it,
`XDG_RUNTIME_DIR` inside it. Clear `/tmp/pytest-of-<user>` between full runs if `/tmp` is small.

1. All tests present before the change pass under their old class and test names;
   `pytest --collect-only -q` node names before and after differ only by file.
2. `cs delta 29487ec` on the staged or committed candidate reports no "New issue" in any file.
3. Full-tree check: `scripts/codescene-count.sh scan 29487ec`, `scan --index` of the staged
   candidate, then `compare`: no (path, rule) pair is higher in the candidate than in the base.
   Judge: the compare output.
4. Mutation check in a scratch copy, one each, naming the failing test: identity parent check
   removed; compaction keeps no first search line; sentinel pattern made greedy; flush removes a
   turn whose RPC failed; safe open drops `O_NOFOLLOW`; subagent writes a transcript; feedback line
   not appended after a deny.
5. `./verify` exits 0 and `scripts/prepush-fast.sh` exits 0.
6. No new `noqa` other than ones moved with their line (`git diff` shows each).
