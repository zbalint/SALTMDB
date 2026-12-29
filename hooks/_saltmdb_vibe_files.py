"""Symlink-safe file and directory helpers for the Mistral Vibe SALTMDB hook adapter.

Leaf module (standard library only): manages ``~/.saltmdb/hooks/vibe`` with explicit ``lstat``
checks, ``O_NOFOLLOW`` opens, regular-file verification, ``0700``/``0600`` modes, atomic writes,
error logging, and best-effort 7-day pruning.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

_SALTMDB_DIR = ".saltmdb"
PRUNE_MAX_AGE_SECS = 7 * 86400


def dir_ok_not_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _mkdir_checked(path: Path) -> bool:
    if not path.exists():
        path.mkdir(mode=0o700)
    return dir_ok_not_symlink(path)


def ensure_safe_dir(home: Path, create_vibe: bool = True) -> Path | None:
    saltmdb_dir = home / _SALTMDB_DIR
    hooks_dir = saltmdb_dir / "hooks"
    vibe_dir = hooks_dir / "vibe"
    if not dir_ok_not_symlink(hooks_dir) or not dir_ok_not_symlink(vibe_dir):
        return None
    try:
        saltmdb_dir.mkdir(parents=True, exist_ok=True)
        if not _mkdir_checked(hooks_dir):
            return None
        if not create_vibe:
            return hooks_dir
        if not _mkdir_checked(vibe_dir):
            return None
        os.chmod(vibe_dir, 0o700)
        return vibe_dir
    except OSError:
        return None


def _verify_regular_fd(fd: int, flags: int, mode: int) -> int | None:
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        if flags & (os.O_WRONLY | os.O_RDWR):
            os.fchmod(fd, mode)
        return fd
    except OSError:
        os.close(fd)
        return None


def open_regular(path: Path, flags: int, mode: int = 0o600) -> int | None:
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags | no_follow, mode)
    except OSError:
        return None
    return _verify_regular_fd(fd, flags, mode)


def log_error(home: Path, event: str, message: str) -> None:
    hooks_dir = ensure_safe_dir(home, create_vibe=False)
    if hooks_dir is None:
        return
    log_path = hooks_dir / "vibe-hook.log"
    fd = open_regular(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    if fd is None:
        return
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {event} {message}\n".encode("utf-8", "replace")
    try:
        with os.fdopen(fd, "ab") as handle:
            handle.write(line)
    except OSError:
        pass


def append_line(path: Path, record: dict[str, Any]) -> bool:
    fd = open_regular(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    if fd is None:
        return False
    encoded = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        return True
    except OSError:
        return False


def _existing_target_ok(path: Path) -> bool:
    if not path.exists():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _unlink_quietly(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def atomic_write_bytes(path: Path, data: bytes) -> bool:
    if not _existing_target_ok(path):
        return False
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        tmp_path = Path(tmp_name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
        tmp_path = None
        return True
    except OSError:
        return False
    finally:
        _unlink_quietly(tmp_path)


def read_regular_bytes(path: Path) -> bytes | None:
    fd = open_regular(path, os.O_RDONLY)
    if fd is None:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _prune_entry(entry: Path, cutoff: float) -> None:
    try:
        st = os.lstat(entry)
        if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
            entry.unlink()
    except OSError:
        pass


def prune_old_files(vibe_dir: Path) -> None:
    cutoff = time.time() - PRUNE_MAX_AGE_SECS
    try:
        entries = list(vibe_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        _prune_entry(entry, cutoff)
