"""Pseudo-terminal sessions for the browser terminal."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import os
import pty
import pwd
import select
import signal
import struct
import termios
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


_DISABLED_SHELLS = {"/bin/false", "/sbin/nologin", "/usr/sbin/nologin"}
_DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin"


class TerminalError(RuntimeError):
    """A safe, user-facing terminal session failure."""


@dataclass(frozen=True)
class TerminalIdentity:
    username: str
    uid: int
    gid: int
    home: str
    shell: str


class TerminalSession:
    """One login shell attached to a PTY master."""

    def __init__(self, identity: TerminalIdentity, pid: int, master_fd: int):
        self.identity = identity
        self.pid = pid
        self.master_fd = master_fd
        self._closed = False
        self._close_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._async_write_lock: Optional[asyncio.Lock] = None
        self._async_write_loop: Optional[asyncio.AbstractEventLoop] = None
        try:
            os.set_blocking(master_fd, False)
        except OSError:
            pass

    def read(self, size: int = 65536) -> bytes:
        while not self._closed:
            try:
                return os.read(self.master_fd, size)
            except BlockingIOError:
                if self._closed:
                    return b""
                try:
                    select.select([self.master_fd], [], [], 0.25)
                except (OSError, ValueError):
                    return b""
            except OSError as exc:
                # Linux reports EIO when the PTY slave has closed.
                if exc.errno in {errno.EIO, errno.EBADF}:
                    return b""
                if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
                    continue
                raise
        return b""

    def write(self, data: bytes) -> None:
        if self._closed or not data:
            return
        with self._write_lock:
            view = memoryview(data)
            while view and not self._closed:
                try:
                    written = os.write(self.master_fd, view)
                except BlockingIOError:
                    if self._closed:
                        return
                    try:
                        select.select([], [self.master_fd], [], 0.1)
                    except (OSError, ValueError):
                        return
                    continue
                except OSError as exc:
                    if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
                        if self._closed:
                            return
                        try:
                            select.select([], [self.master_fd], [], 0.1)
                        except (OSError, ValueError):
                            return
                        continue
                    if self._closed or exc.errno in {errno.EIO, errno.EBADF}:
                        return
                    raise
                if written == 0:
                    try:
                        select.select([], [self.master_fd], [], 0.1)
                    except (OSError, ValueError):
                        return
                    continue
                view = view[written:]

    async def _wait_writable(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._closed:
            return
        future = loop.create_future()

        def _on_writable() -> None:
            if not future.done():
                future.set_result(None)

        try:
            loop.add_writer(self.master_fd, _on_writable)
        except (NotImplementedError, PermissionError):
            await asyncio.sleep(0.02)
            return
        except (OSError, ValueError):
            return

        try:
            await future
        finally:
            try:
                loop.remove_writer(self.master_fd)
            except (OSError, ValueError):
                pass

    def _get_async_write_lock(
        self, loop: asyncio.AbstractEventLoop
    ) -> asyncio.Lock:
        if self._async_write_lock is None or self._async_write_loop is not loop:
            self._async_write_lock = asyncio.Lock()
            self._async_write_loop = loop
        return self._async_write_lock

    async def write_async(self, data: bytes) -> None:
        """Write to the PTY without blocking the asyncio event loop."""
        if self._closed or not data:
            return
        loop = asyncio.get_running_loop()
        lock = self._get_async_write_lock(loop)
        async with lock:
            view = memoryview(data)
            while view and not self._closed:
                try:
                    written = os.write(self.master_fd, view)
                except BlockingIOError:
                    await self._wait_writable(loop)
                    continue
                except OSError as exc:
                    if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
                        await self._wait_writable(loop)
                        continue
                    if self._closed or exc.errno in {errno.EIO, errno.EBADF}:
                        return
                    raise
                if written == 0:
                    await self._wait_writable(loop)
                    continue
                view = view[written:]

    def resize(self, cols: int, rows: int) -> None:
        if self._closed:
            return
        dimensions = struct.pack("HHHH", rows, cols, 0, 0)
        fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, dimensions)

    def close(self) -> None:
        """Close the PTY, terminate its process group, and reap the child."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            try:
                os.close(self.master_fd)
            except OSError:
                pass

            try:
                os.killpg(self.pid, signal.SIGHUP)
            except (ProcessLookupError, PermissionError):
                pass

            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                try:
                    waited, _ = os.waitpid(self.pid, os.WNOHANG)
                except ChildProcessError:
                    return
                if waited == self.pid:
                    return
                time.sleep(0.02)

            try:
                os.killpg(self.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                os.waitpid(self.pid, 0)
            except ChildProcessError:
                pass


class TerminalManager:
    """Resolve system identities and enforce per-user session limits."""

    def __init__(self, max_sessions_per_user: int = 2):
        self.max_sessions_per_user = max_sessions_per_user
        self._active: Dict[str, int] = {}
        self._lock = threading.Lock()

    @staticmethod
    def resolve_identity(username: str) -> TerminalIdentity:
        if not username:
            raise TerminalError("用户信息缺失")
        try:
            record = pwd.getpwnam(username)
        except KeyError as exc:
            raise TerminalError("当前用户没有可用的系统账户") from exc

        try:
            canonical_record = pwd.getpwuid(record.pw_uid)
        except KeyError as exc:
            raise TerminalError("当前系统账户的 UID 无法解析") from exc
        if canonical_record.pw_name != username:
            raise TerminalError("当前系统账户的 UID 与其他用户冲突，请联系管理员")

        shell = record.pw_shell or "/bin/bash"
        if shell in _DISABLED_SHELLS:
            raise TerminalError("当前账户已禁用终端登录")
        if not Path(shell).is_absolute() or not os.access(shell, os.X_OK):
            raise TerminalError("当前账户未配置可执行的登录 Shell")
        if not record.pw_dir or not Path(record.pw_dir).is_dir():
            raise TerminalError("当前账户的 Home 目录不存在")

        process_uid = os.geteuid()
        if process_uid not in {0, record.pw_uid}:
            raise TerminalError("服务进程无权切换到当前系统账户")
        return TerminalIdentity(
            username=username,
            uid=record.pw_uid,
            gid=record.pw_gid,
            home=record.pw_dir,
            shell=shell,
        )

    def open(self, username: str, cols: int = 120, rows: int = 32) -> TerminalSession:
        identity = self.resolve_identity(username)
        with self._lock:
            active = self._active.get(username, 0)
            if active >= self.max_sessions_per_user:
                raise TerminalError("已达到当前用户的终端会话数量上限")
            self._active[username] = active + 1

        session: Optional[TerminalSession] = None
        try:
            session = self._spawn(identity)
            session.resize(cols, rows)
            return session
        except BaseException:
            if session is not None:
                session.close()
            self._release(username)
            raise

    @staticmethod
    def _spawn(identity: TerminalIdentity) -> TerminalSession:
        pid, master_fd = pty.fork()
        if pid:
            return TerminalSession(identity, pid, master_fd)

        try:
            if os.geteuid() == 0:
                os.initgroups(identity.username, identity.gid)
                os.setgid(identity.gid)
                os.setuid(identity.uid)
            os.chdir(identity.home)
            environment = {
                "COLORTERM": "truecolor",
                "HOME": identity.home,
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "LOGNAME": identity.username,
                "PATH": _DEFAULT_PATH,
                "SHELL": identity.shell,
                "TERM": "xterm-256color",
                "USER": identity.username,
            }
            executable_name = Path(identity.shell).name
            os.execve(identity.shell, [f"-{executable_name}"], environment)
        except BaseException:
            try:
                os.write(2, b"Unable to start the login shell.\r\n")
            finally:
                os._exit(126)

    def close(self, session: Optional[TerminalSession]) -> None:
        if session is None:
            return
        try:
            session.close()
        finally:
            self._release(session.identity.username)

    def _release(self, username: str) -> None:
        with self._lock:
            active = self._active.get(username, 0)
            if active <= 1:
                self._active.pop(username, None)
            else:
                self._active[username] = active - 1
