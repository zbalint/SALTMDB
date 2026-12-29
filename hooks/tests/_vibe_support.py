"""Shared test helpers for the Mistral Vibe SALTMDB hook adapter test suite."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import struct
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

HOOKS_DIR = Path(__file__).resolve().parents[1]
ADAPTER = HOOKS_DIR / "saltmdb-vibe-hook.py"

if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))


def load_adapter() -> Any:
    spec = importlib.util.spec_from_file_location("saltmdb_vibe_hook", ADAPTER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_hook(
    payload: dict[str, Any] | None,
    home: Path,
    env: dict[str, str] | None = None,
    raw_stdin: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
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


def _recv_exact(conn: socket.socket, n: int) -> bytes | None:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _handle_fake_conn(conn: socket.socket, handler: Any, calls: list[tuple[str, Any]]) -> None:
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


def make_fake_daemon(home: Path, db_path: Path, handler: Any) -> tuple[list[tuple[str, Any]], Any]:
    key = hashlib.sha256(os.path.realpath(db_path).encode("utf-8")).hexdigest()[:16]
    saltmdb_dir = home / ".saltmdb"
    saltmdb_dir.mkdir(parents=True, exist_ok=True)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(16)
    stop_event = threading.Event()
    calls: list[tuple[str, Any]] = []

    def _serve() -> None:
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

    def _cleanup() -> None:
        stop_event.set()
        srv.close()
        thread.join(timeout=2)

    return calls, _cleanup


def write_identity(
    home: Path,
    pid: int,
    db_path: Path,
    overrides: dict[str, Any] | None = None,
) -> Path:
    saltmdb_dir = home / ".saltmdb"
    saltmdb_dir.mkdir(parents=True, exist_ok=True)
    path = saltmdb_dir / f"copilot_adapter_{pid}.json"
    data: dict[str, Any] = {
        "agent_id": "vibe",
        "agent_session_id": "as-1",
        "db_path": str(db_path),
        "adapter_pid": os.getpid(),
    }
    if overrides:
        data.update(overrides)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path
