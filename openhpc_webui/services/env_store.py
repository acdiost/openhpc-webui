"""Shared thread- and process-level file transaction locking and .env persistence."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Dict, Iterator, Optional, Set


_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.RLock] = {}
_PATH_DEPTH: Dict[str, int] = {}


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.expanduser().resolve())
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


@contextmanager
def file_transaction_lock(target_path: Path) -> Iterator[None]:
    """Serialize read-modify-write-rollback transactions across threads and processes."""
    resolved = target_path.expanduser().resolve()
    key = str(resolved)
    thread_lock = _thread_lock_for(resolved)
    with thread_lock:
        depth = _PATH_DEPTH.get(key, 0)
        _PATH_DEPTH[key] = depth + 1
        lock_file = None
        if depth == 0:
            try:
                resolved.parent.mkdir(parents=True, exist_ok=True)
                lock_path = resolved.parent / f".{resolved.name}.lock"
                lock_file = open(lock_path, "a+", encoding="utf-8")
                try:
                    os.chmod(lock_path, 0o600)
                except OSError:
                    pass
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            except OSError:
                if lock_file is not None:
                    try:
                        lock_file.close()
                    except OSError:
                        pass
                    lock_file = None
        try:
            yield
        finally:
            remaining = _PATH_DEPTH.get(key, 1) - 1
            if remaining <= 0:
                _PATH_DEPTH.pop(key, None)
            else:
                _PATH_DEPTH[key] = remaining
            if lock_file is not None:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    lock_file.close()
                except OSError:
                    pass


def _format_env_line(key: str, value: str, *, raw: bool = False) -> str:
    if raw:
        return f"{key}={value}"
    return f"{key}={json.dumps(value, ensure_ascii=False)}"


def update_env_file(
    env_path: Path,
    values: Dict[str, str],
    *,
    raw_keys: Optional[Set[str]] = None,
    preserve_mode: bool = False,
    temp_prefix: str = ".env.tmp-",
    publish_environ: bool = True,
) -> None:
    """Atomically merge key/value pairs into an env file under a shared transaction lock."""
    raw_set = raw_keys or set()
    target = Path(env_path)
    with file_transaction_lock(target):
        if target.exists():
            content = target.read_text(encoding="utf-8")
            mode = (
                os.stat(target).st_mode & 0o777
                if preserve_mode
                else 0o600
            )
        else:
            content = ""
            mode = 0o600

        remaining = dict(values)
        managed_keys = set(values)
        written = set()
        output = []
        for line in content.splitlines():
            match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
            key = match.group(1) if match else None
            if key in managed_keys:
                if key not in written:
                    output.append(
                        _format_env_line(
                            key, values[key], raw=(key in raw_set)
                        )
                    )
                    written.add(key)
                    remaining.pop(key, None)
                continue
            output.append(line)

        output.extend(
            _format_env_line(key, value, raw=(key in raw_set))
            for key, value in remaining.items()
        )
        rendered = "\n".join(output).rstrip("\n") + "\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_name = ""
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=str(target.parent),
                prefix=temp_prefix,
                delete=False,
            ) as handle:
                temp_name = handle.name
                os.chmod(temp_name, mode)
                handle.write(rendered)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, target)
            temp_name = ""
        finally:
            if temp_name:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass

        if publish_environ:
            os.environ.update(values)
