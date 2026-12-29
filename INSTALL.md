# SALTMDB Installation Guide

Follow these steps to set up and configure the SALTMDB Model Context Protocol (MCP) server on your local machine.

---

## 1. Prerequisites

* **Python:** Version 3.11 or higher.
* **pip:** Python package manager.
* **SQLite:** Standard library dependency (pre-bundled with Python).

---

## 2. Dependencies

Install all dependencies (including `mcp`, `sqlite-vec`, and `fastembed`) via editable install from the repo root:

```bash
pip install -e .
```

This installs:
- `mcp` — Model Context Protocol JSON-RPC layer
- `sqlite-vec` — SQLite extension for `vec0` vector tables
- `fastembed` — Lightweight ONNX embedding runtime (no PyTorch); uses `onnxruntime` internally

*(Optional)* If you prefer a virtual environment:
```bash
python -m venv .venv
# On Windows (PowerShell):
.venv\Scripts\Activate.ps1
# On Unix:
source .venv/bin/activate
pip install -e .
```

*(Recommended alternative)* This repo ships a committed `uv.lock` for deterministic, reproducible
dependency resolution — see [astral.sh/uv](https://docs.astral.sh/uv/getting-started/installation/):
```bash
uv sync   # creates .venv and installs runtime deps
uv run python -m saltmdb
```

### Environment Variables

- `SALTMDB_DB_PATH`: Custom path to the SQLite database file (default: `~/.saltmdb/saltmdb.db`).
- `SALTMDB_AGENT_ID`: **Required for the MCP adapter.** Stable lowercase agent identity such as
  `codex`, `claude`, or `agent_qa`; must match `^[a-z][a-z0-9_-]{0,63}$`. Put it in each MCP
  server entry's `env` object. It is not an MCP tool argument.

  **Migrating from `SALTMDB_OWNER_ID`:** the old name still works and logs a deprecation warning.
  If both are set, `SALTMDB_AGENT_ID` wins (a second warning names both variables when they differ).
  Rename it in each MCP server entry at your convenience; the fallback will be removed in a later release.
- `SALTMDB_ENABLE_SEMANTIC`: Hybrid FTS5 + Dense Vector RRF search is enabled by default (`true`). Set to `false` (or `0`/`off`/`no`) to disable vector search -- note that with it disabled, `search_memory` calls that pass the public `query` field return an `INTERNAL_ERROR` rejection rather than falling back to FTS-only results; filter/tag-only browsing without `query` still works.
- `SALTMDB_VIEWER_PORT`: Custom port for the database dashboard viewer (default: `8080`), read when the backend daemon starts the in-process viewer thread (see §5 — the `saltmdb-viewer` CLI no longer takes a `--port` flag).
- `SALTMDB_VIEWER_HOST`: **Currently not consumed.** As of the Track B backend-daemon rework, the daemon binds the viewer directly to `127.0.0.1` (`src/saltmdb/daemon/server.py`) regardless of this variable — a known gap introduced by that change, not yet wired through. Loopback-only is the safe default in the meantime; there is no supported way to expose the viewer on the local network right now.
- `SALTMDB_VIEWER_ENABLED`: Set to `false` (or `0`/`off`/`no`) to disable the backend daemon's in-process web viewer thread (default: `true`).
- `SALTMDB_DISABLE_LIBRARIAN`: Set to any non-empty value to suppress all Librarian maintenance-pass triggers (runs in-daemon as of the Track B backend-daemon rework; useful for debugging or controlled environments).
- `SALTMDB_TEST_MODE`: Set to any non-empty value in automated test environments to suppress Librarian maintenance-pass triggers without affecting other behavior.
- `SALTMDB_TRACE_CAPTURE_ENABLED`: Set to `true` (or `1`/`yes`/`on`) in the **MCP server entry's `env`** to enable conversation-trace capture (default: off). The adapter process gates the `capture_trace_*` tools; the shared daemon has no flag. Also register the capture hooks (see [`hooks/README.md`](hooks/README.md)). Traces store prompts and replies verbatim — read [`SECURITY.md`](SECURITY.md) first.
- `SALTMDB_HANDOVER_MAX_CHARS`: Total character budget for `saltmdb-cli session-digest` before the SessionStart hook applies its core/notice reserves (default: `40000`; `0` disables the handover; blank, non-integer or negative values fall back to the default). The hook passes a computed budget and a 60-second current-team cutoff, and keeps capped hook delivery within the 9,800-character limit. Read by the hook's CLI call, so set it in the hook's environment.
- `SALTMDB_LOG_LEVEL`: Backend daemon log level (default: `INFO`).
- `SALTMDB_CONTENT_DUMP_DIR`: Directory where oversized memory content is dumped for `content_file_path` reads (default: `~/.saltmdb/content_dumps`).
- `SALTMDB_RERANKER_MODEL`: Enables the optional ONNX cross-encoder final-reranker stage of `search_memory` with a supported model name (default: unset, RRF ordering; see [`docs/architecture.md`](docs/architecture.md)).
- `SALTMDB_DISABLE_COMMUNITY_DETECTION`: Set to any non-empty value to suppress the background Leiden community-detection recompute used by local `retrieve_context` orphan-community inclusion; also suppressed under `SALTMDB_TEST_MODE`.


### Running the daemon persistently

The daemon can be run without an adapter-owned 30-second idle timer. For a foreground process
that logs to the terminal, run:

```bash
python -m saltmdb.daemon.server --foreground
```

For a detached daemon with output redirected to `~/.saltmdb/logs/<key>/daemon.log`, use:

```bash
saltmdb-cli daemon start
```

On Linux and WSL2, `saltmdb-cli daemon install-service` writes a systemd user unit with the
canonical database path, reloads the user manager, and enables the unit. Add `--no-start` to
enable without starting it, or `--dry-run` to print the unit and planned commands without
writing a file or invoking `systemctl`. WSL2 requires systemd enabled in `/etc/wsl.conf`:
`[boot] systemd=true`; restart WSL after changing it. To start the service at boot without a
login session, run `loginctl enable-linger $USER` yourself; the installer never changes login
manager state. Remove the unit with `saltmdb-cli daemon uninstall-service`.

Daemon lifecycle commands use exit code 0 for success, 1 for a refusal or failure, and 3 for
`daemon status` when no daemon is running or one is starting or stopping. A running status is
one line in the form `running pid=P port=N started_at=T db=PATH`; it never prints the
authentication token. `saltmdb-cli daemon stop` refuses while the unit is active; stop a managed
daemon with `systemctl --user stop saltmdb-daemon`. If the unit is only retrying
(`activating (auto-restart)`), `daemon stop` proceeds and stops the daemon that currently holds
the election, after which the unit can take over.

Adapters still start their own grace-timer daemon when no daemon is reachable. While agent
sessions keep cycling, that adapter-spawned daemon can win the election each time the previous
one exits, so a newly installed unit may not take over until agents are idle for 30 seconds.
Starting with `saltmdb-cli daemon start` while an enabled unit is installed leaves the unit
retrying every 30 seconds after its failed election; use `systemctl --user start
saltmdb-daemon` instead. `daemon status` cannot distinguish a persistent daemon from one spawned
by an adapter.

The unit records the canonical database path from the shell that ran `install-service`. A later
CLI invocation from a shell with a different `SALTMDB_DB_PATH` inspects that different daemon.
A systemd-started daemon does not inherit the shell environment; add viewer or other environment
settings with `systemctl --user edit saltmdb-daemon`. An adapter-spawned daemon copies the
adapter's environment.

### Adapter identity and session lifecycle

`SALTMDB_AGENT_ID` is configured once in each MCP server entry; agents must not pass
`agent_id` as a tool argument. Each adapter process mints one immutable `agent_session_id` and
registers its working directory and configured owner with the daemon. Hello is acknowledged only
after that registration succeeds as a synchronous foreground write through the daemon's
centralized writer. Shutdown during registration returns `DAEMON_SHUTTING_DOWN`; an exhausted
database or invariant failure returns `INTERNAL_ERROR`, rolls back live in-memory registration,
and is not retried as a startup loop. The adapter makes one transparent retry for connection
failure, stale authentication, or daemon shutdown. Every received tool call queues a best-effort,
monotonic `last_activity_at` update.

For each successful hello, the daemon mints an opaque 256-bit capability. It is kept only in
adapter memory and sent only on internal daemon RPCs beside the session ID; it is never part of the
public MCP schema. Metadata-free one-shot CLI calls remain supported. A failed reconnect blocks
the current call instead of sending stale authentication or metadata, and the logical session can
be retried on the next call. Re-registering the same session reopens its row while preserving its
earliest start time and first known `cwd`/owner, advancing activity monotonically, and clearing
`ended_at`.

Goodbye fences new calls, waits for already accepted calls to finish, persists `ended_at` tagged
`ended_reason='goodbye'`, then acknowledges and unregisters. A raw disconnect unregisters without
writing `ended_at`; reconnect with the same logical session is allowed and clears any prior
`ended_at`/`ended_reason`. A row still unclosed when a later daemon incarnation starts up instead
gets backdated and tagged `ended_reason='orphaned'` by `reconcile_orphaned_sessions`. The Viewer
derives live `active` state from the daemon connection registry, renders a stored `ended_at` as
`ended` or `lost` depending on `ended_reason`, and reports `unknown` when daemon liveness cannot
be established or no `ended_at` is set yet. Session rows are retained indefinitely. Initializing
an older `_agent_sessions` table that lacks nullable `cwd` adds that column without discarding
historical rows.

Bulk relation calls use the configured owner as their batch default. Per-item owner overrides are
for trusted in-process callers only; the public MCP wrapper strips them. Bulk consolidation keeps
the configured batch owner, with per-item overrides retained only as an internal compatibility
affordance. `saltmdb-cli orphans` is scoped to `SALTMDB_AGENT_ID`, while `saltmdb-cli corpus-health`
is a whole-corpus administrative report.

> **Mechanical Text Quality Gate & Duplicate Handling:** All writes (`store_memory`) and merges (`consolidate_memories`) undergo sub-millisecond multi-stage pre-embedding quality evaluation (idempotent auto-formatting, prose extraction, Shannon character entropy bounds \[2.5, 5.3\], Word 3-gram/5-gram sequence repetition, Type-Token Ratio, Coleman-Liau readability bounds \[2.0, 26.0\], and MSDI structural density scoring) and Stage A SHA-256 exact hash deduplication before ONNX embedding execution. The gate aggregates every finding into one response instead of failing on the first: only malformed/empty/placeholder content, unmistakable extreme generation loops, and missing required structure at length are hard rejections — entropy/repetition/TTR/readability findings are advisory warnings that never block the write. Duplicate handling runs on every brand-new `store_memory` write: an exact content-hash match is a hard rejection naming the existing entity; FTS-prefiltered candidates are judged primarily by the bundled MiniLM-L6 cross-encoder, and a candidate above the provisional logit threshold always stores and returns `duplicate_candidates` inline, directing the caller to `supersede_memory`/`consolidate_memories`/`manage_relation`. Cosine/lexical comparison is only a genuine model-failure fallback; there is no separate review-token resubmission step. This replaced the two-phase `REVIEW_REQUIRED`/`review_token` disposition gate entirely — see `store_memory`'s own MCP tool description for the full current flow.

> **Note on bundled model:** The `BAAI/bge-small-en-v1.5` ONNX model weights (~66 MB) are pre-bundled directly within the `saltmdb` package for offline execution out of the box. If bundled model files are missing or modified, `fastembed` will fall back to downloading them from Hugging Face automatically.

---

## 3. Database Configuration

By default, SALTMDB initializes and stores the SQLite database in a centralized folder under your user home directory:
* **Default Path:** `~/.saltmdb/saltmdb.db`

### Environment Override
To point the server to a different database path, set the `SALTMDB_DB_PATH` environment variable:
* **Windows (PowerShell):** `$env:SALTMDB_DB_PATH="C:\custom\path\memory.db"`
* **Unix:** `export SALTMDB_DB_PATH="/custom/path/memory.db"`

---

## 4. Registering the MCP Server

> [!IMPORTANT]
> MCP clients launch server processes in a minimal environment and **do not inherit your terminal's PATH**. Using bare `python` or `saltmdb-server` often fails silently. Always use the **full absolute path** to your Python executable.

### Step 1 — Find your Python path

Run this in the terminal where you installed saltmdb:

```bash
# On Windows (PowerShell):
python -c "import sys; print(sys.executable)"

# On macOS / Linux:
python3 -c "import sys; print(sys.executable)"
```

Copy the output path (e.g. `C:\Users\you\AppData\Local\Python\python.exe` or `/home/you/.venv/bin/python`).

---

### A. Google Antigravity CLI (`agy`)
MCP server configuration directory: `~/.gemini/antigravity-cli/mcp/saltmdb/` (or global `~/.gemini/antigravity-cli/settings.json`).

```json
{
  "mcpServers": {
    "saltmdb": {
      "command": "C:\\Users\\YOU\\AppData\\Local\\Python\\python.exe",
      "args": ["-m", "saltmdb"],
      "env": {"SALTMDB_AGENT_ID": "antigravity"}
    }
  }
}
```

Replace `C:\\Users\\YOU\\AppData\\Local\\Python\\python.exe` with your own path from Step 1.
Use double backslashes (`\\`) on Windows.

**Alternative — point directly to the launch script** (if running directly from source tree without package installation):
```json
{
  "mcpServers": {
    "saltmdb": {
      "command": "C:\\Users\\YOU\\AppData\\Local\\Python\\python.exe",
      "args": ["C:\\path\\to\\SALTMDB\\saltmdb_server.py"],
      "env": {"SALTMDB_AGENT_ID": "antigravity"}
    }
  }
}
```

---

### B. Claude Desktop
Config location:
* **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
* **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`

Add the following to the `mcpServers` block (replace paths with your own from Step 1):

**Windows:**
```json
{
  "mcpServers": {
    "saltmdb": {
      "command": "C:\\Users\\YOU\\AppData\\Local\\Python\\python.exe",
      "args": ["-m", "saltmdb"],
      "env": {"SALTMDB_AGENT_ID": "claude"}
    }
  }
}
```

**macOS / Linux:**
```json
{
  "mcpServers": {
    "saltmdb": {
      "command": "/home/you/.venv/bin/python",
      "args": ["-m", "saltmdb"],
      "env": {"SALTMDB_AGENT_ID": "claude"}
    }
  }
}
```

> [!TIP]
> If `-m saltmdb` still fails (e.g. `ModuleNotFoundError`), switch to the script path approach:
> `"args": ["/path/to/SALTMDB/saltmdb_server.py"]`

### C. Mistral Vibe

Config location: `~/.vibe/config.toml`. Add the MCP server entry (replace the Python path with
your own from Step 1):

```toml
[[mcp_servers]]
name = "saltmdb"
transport = "stdio"
command = "/home/you/.venv/bin/python"
args = ["-m", "saltmdb"]
startup_timeout_sec = 90

[mcp_servers.env]
SALTMDB_AGENT_ID = "vibe"
# Trace capture requires SALTMDB_TRACE_CAPTURE_ENABLED on BOTH this MCP entry and the hook command.
# SALTMDB_TRACE_CAPTURE_ENABLED = "true"
```

Global instructions live at `~/.vibe/AGENTS.md`. Hooks are configured in `~/.vibe/hooks.toml`;
see [`hooks/vibe-hooks-example.toml`](hooks/vibe-hooks-example.toml) for the six `[[hooks]]`
entries that invoke [`hooks/saltmdb-vibe-hook.py`](hooks/saltmdb-vibe-hook.py). Trace capture
needs `SALTMDB_TRACE_CAPTURE_ENABLED` set on **both** the MCP server entry and the hook command
environment (otherwise either no adapter identity file is published or the adapter skips capture).
Limits: a Vibe session with no SALTMDB tool call is not traced (the MCP server starts lazily on
the first call, so no adapter identity file exists), and subagents inherit the parent's search
state for the pre-tool gate but are not traced.

---

## 5. Running the Database Viewer

As of the Track B backend-daemon rework, the web dashboard is no longer something you separately start — it runs as an in-process thread inside the single backend daemon, and comes up automatically as soon as any MCP client causes the daemon to spawn (gated by `SALTMDB_VIEWER_ENABLED`, default on). `saltmdb-viewer` is now a read-only status check, not a launcher: it reports whether a daemon is running for the resolved DB path and whether its viewer thread is up, or a clear "no daemon running" message if not (it does **not** spawn one itself, and takes no `--port` or other flags):

```bash
# If installed via pip install -e .:
saltmdb-viewer
# Or directly:
python -m saltmdb.viewer.server
```

The daemon reads `SALTMDB_VIEWER_PORT` (default `8080`) when it starts the viewer thread — set it before the daemon first spawns, not per `saltmdb-viewer` invocation.

Once a daemon is running with the viewer enabled, open your browser and navigate to:
👉 **[http://localhost:8080](http://localhost:8080)**

The viewer is read-only and loopback-only. The current view, filters, page and selection are kept in the URL, so a refresh or a copied link restores them. With trace capture enabled (`SALTMDB_TRACE_CAPTURE_ENABLED`), **Agent Sessions** shows a trace count per session and lists that session's conversation traces, and a memory's detail lists the traces that wrote it; **View trace** shows the full prompt, any mid-turn messages and the final reply. After upgrading SALTMDB, hard-refresh any tab you left open — a stale cached `viewer.js` can hide newer views and fields. Details and the manual acceptance checklist: [`docs/architecture.md`](docs/architecture.md) §10 and [`tests/manual_viewer_smoke.md`](tests/manual_viewer_smoke.md).

---

## 6. Verification & Tests

To verify the database schemas, triggers, lock rules, and all repository quality gates, run:

```bash
./verify
```
This runs `ruff check`, `ruff format --check`, `mypy`, `bandit`, `pip-audit`, `deptry`, and
`pytest tests/ hooks/tests/`.

When upgrading an existing database, take and verify a physical SQLite backup before reconnecting
any client. Review the latest migration entry in [`MIGRATION.md`](MIGRATION.md) for the exact
schema/configuration actions required by the installed version. After reconnecting, confirm the
Viewer's **Schema version** metric and the daemon log before leaving the deployment unattended.

---

## 7. Troubleshooting & Logs

Since MCP servers run over standard I/O, error output is consumed by the client host. Check the client log files directly to debug connection and python runtime issues:

* **Claude Desktop Log Paths:**
  * **Windows:** `%APPDATA%\Claude\logs\mcp.log` and `%APPDATA%\Claude\logs\mcp-server-saltmdb.log`
  * **macOS/Linux:** `~/Library/Logs/Claude/mcp.log` and `~/Library/Logs/Claude/mcp-server-saltmdb.log`
* **Google Antigravity CLI Logs:**
  * View task logs inside the conversation folder: `~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/tasks/`

---

## 8. Setting Up Lifecycle Hooks for Agent Automation

To maximize reliability, SALTMDB supports automated lifecycle hooks for **Claude Code**, **Google Antigravity CLI (`agy`)**, **GitHub Copilot CLI**, and **Mistral Vibe**.

Lifecycle hooks automate:
1. **Context Bootstrap:** Automatically inject core rules and project memory digests into your session on start.
2. **Pre-Action Enforcement:** Require memory searches (`search_memory`) before executing code edits or shell commands.
3. **Pre-Compaction Memory Sweeps:** Preserve unpersisted architectural decisions and bug fixes before conversation truncation.
4. **Post-Turn Quality Self-Critique:** Mandatory reflection on confidence and unknown risks before finishing complex turns.

### Quick Setup Summary

- **Claude Code:** Add hook definitions to `~/.claude/settings.json` pointing to scripts in `~/.claude/hooks/`.
- **Google Antigravity CLI (`agy`):** Configure `PreInvocation` and `PreToolUse` hooks in `~/.gemini/antigravity-cli/settings.json`.
- **GitHub Copilot CLI:** Add `.github/hooks/saltmdb.json` or `~/.copilot/hooks/saltmdb.json` using the `preToolUse` permission JSON protocol (`{"permissionDecision": "allow" | "deny"}`).
- **Mistral Vibe:** Add the entries from [`hooks/vibe-hooks-example.toml`](hooks/vibe-hooks-example.toml) to `~/.vibe/hooks.toml` pointing to `saltmdb-vibe-hook.py`.

👉 **For complete script source listings and JSON configurations, check the [`hooks/`](hooks/) directory**, including its own `README.md`.
