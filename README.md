# SALTMDB: Local-First MCP Memory Server

[![CI (master)](https://img.shields.io/github/actions/workflow/status/zbalint/SALTMDB/python-tests.yml?branch=master&label=CI%20(master))](https://github.com/zbalint/SALTMDB/actions/workflows/python-tests.yml)
[![CI (develop)](https://img.shields.io/github/actions/workflow/status/zbalint/SALTMDB/python-tests.yml?branch=develop&label=CI%20(develop))](https://github.com/zbalint/SALTMDB/actions/workflows/python-tests.yml)
[![Quality gate (develop)](https://sonarcloud.io/api/project_badges/measure?project=zbalint_SALTMDB&branch=develop&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=zbalint_SALTMDB&branch=develop)
[![Coverage (develop)](https://sonarcloud.io/api/project_badges/measure?project=zbalint_SALTMDB&branch=develop&metric=coverage)](https://sonarcloud.io/summary/new_code?id=zbalint_SALTMDB&branch=develop)
[![Security rating (develop)](https://sonarcloud.io/api/project_badges/measure?project=zbalint_SALTMDB&branch=develop&metric=security_rating)](https://sonarcloud.io/summary/new_code?id=zbalint_SALTMDB&branch=develop)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue?logo=python)](https://github.com/zbalint/SALTMDB/blob/develop/pyproject.toml)
[![License AGPL-3.0-only](https://img.shields.io/badge/license-AGPL--3.0--only-blue)](https://spdx.org/licenses/AGPL-3.0-only.html)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/zbalint/SALTMDB/badge)](https://securityscorecards.dev/viewer/?uri=github.com/zbalint/SALTMDB)

**SALTMDB** (Short And Long-Term Memory DataBase) is a centralized, local-first memory framework designed for AI CLI tools and agents (such as Antigravity, Copilot, and Claude Code). It acts as a shared memory layer, allowing multiple concurrent agents to read, write, and consolidate contextual facts using a lightweight Python package with SQLite and ONNX-based vector embeddings.

> [!TIP]
> * **Installation:** To install and register the MCP server, see the **[Installation Guide](INSTALL.md)**.
> * **Architecture:** For the full technical design — storage engine, daemon model, search pipeline, quality gate, and core-memory governance — see **[docs/architecture.md](docs/architecture.md)**.
> * **Usage:** No separate agent guide is needed — every MCP tool's own description documents when and how to use it, by design.

---

## 🚀 Core Features

* **Hybrid FTS5 + Vector Search:** Parallel BM25 keyword search and `BAAI/bge-small-en-v1.5` dense vector search, fused via weighted Reciprocal Rank Fusion, with an optional ONNX cross-encoder final-reranker stage.
* **Mechanical Text Quality Gate & Duplicate Handling:** Sub-millisecond multi-stage pre-embedding quality evaluation plus SHA-256 exact-hash and cross-encoder near-duplicate detection on every write.
* **Secrets Redaction:** Built-in regex scrubbing pipeline automatically redacts API keys, tokens, and private paths before any write. Custom patterns can be added via `.saltmdb_redact` in the working directory.
* **Folksonomy & Canonical Tags:** Flexible tagging with alias resolution, canonical redirects, and write-time normalization to prevent fragmentation.
* **Immutable Identity & Lineage:** Every memory's `memory_id` is permanent — a genuine content change (`revise_memory`/`supersede_memory`) always creates a new entity linked back to its predecessor (`revises`/`supersedes`), never mutated in place.
* **Lossless Consolidation & Bi-Temporal Relations:** Synthesis soft-archives sources and never hard-deletes; relation edges carry independent system-time and event-time axes.
* **Single-Owner Backend Daemon (memory-core rework, Track B):** Exactly one background daemon process opens SQLite for a given DB path; every MCP client and CLI entrypoint connects as a thin RPC adapter, with the Librarian and web viewer running in-process inside it.
* **Automated Session Lifecycle Hooks:** Native integration with Claude Code, Google Antigravity CLI, GitHub Copilot CLI, and Mistral Vibe session hooks — context-digest injection at startup, a pre-action memory search gate, pre-compaction memory sweeps, and a stop-time self-critique gate.
* **Core-Memory Bootstrap Governance:** A scarce, capacity-capped (`≤5` active, `≤2,500` chars each) bootstrap-delivery mechanism for urgent cross-session hazards, distinct from ordinary searchable memory.

* **Conversation-Trace Provenance (opt-in):** With `SALTMDB_TRACE_CAPTURE_ENABLED=true` and the capture hooks registered, each conversation turn's verbatim user prompt, any messages sent mid-turn, and final assistant message are stored, linked to the memories written in that turn, readable by any agent (`search_traces` / `get_trace`) and browsable in the viewer. The next session's bootstrap can carry a last-session handover built from these traces. Off by default; see [`SECURITY.md`](SECURITY.md) for what this stores.

The server exposes **25 MCP tools** over stdio. Per this project's own design principle, SALTMDB is meant to be usable from those tool descriptions alone — read them directly from your MCP client rather than a hand-maintained duplicate here (source of truth: `src/saltmdb/mcp/tools.py`).

See **[docs/architecture.md](docs/architecture.md)** for the full technical detail behind every feature above, including the database schema, the daemon's process model, and the quality-gate/core-governance rules in full.

---

## ⚙️ Configuration & Installation

See the **[Installation Guide](INSTALL.md)** for prerequisites, environment variables, MCP client registration, the database dashboard viewer, and running tests.

---

## 📄 License & Community

* **License:** Distributed under the **[GNU Affero General Public License v3 (AGPLv3)](LICENSE)**.
* **Contributing:** Read the **[Contributing Guidelines](CONTRIBUTING.md)** for details on testing and branch setups.
* **Conduct:** We adhere to the **[Contributor Covenant Code of Conduct](CODE_OF_CONDUCT.md)**.
