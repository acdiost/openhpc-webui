import asyncio
import os
import pty
import termios
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")

from openhpc_webui.services.terminal_manager import (
    TerminalError,
    TerminalIdentity,
    TerminalManager,
    TerminalSession,
)


class TerminalIdentityTests(unittest.TestCase):
    def test_uses_system_account_home_instead_of_admin_root_scope(self):
        record = SimpleNamespace(
            pw_name="alice",
            pw_uid=1001,
            pw_gid=1002,
            pw_dir="/home/alice",
            pw_shell="/bin/bash",
        )
        with patch(
            "openhpc_webui.services.terminal_manager.pwd.getpwnam",
            return_value=record,
        ), patch(
            "openhpc_webui.services.terminal_manager.pwd.getpwuid",
            return_value=record,
        ), patch(
            "openhpc_webui.services.terminal_manager.Path.is_dir",
            return_value=True,
        ), patch(
            "openhpc_webui.services.terminal_manager.os.access",
            return_value=True,
        ), patch(
            "openhpc_webui.services.terminal_manager.os.geteuid",
            return_value=0,
        ):
            identity = TerminalManager.resolve_identity("alice")

        self.assertEqual(identity.username, "alice")
        self.assertEqual(identity.uid, 1001)
        self.assertEqual(identity.gid, 1002)
        self.assertEqual(identity.home, "/home/alice")
        self.assertNotEqual(identity.home, "/root")

    def test_rejects_account_with_disabled_shell(self):
        record = SimpleNamespace(
            pw_name="alice",
            pw_uid=1001,
            pw_gid=1001,
            pw_dir="/home/alice",
            pw_shell="/sbin/nologin",
        )
        with patch(
            "openhpc_webui.services.terminal_manager.pwd.getpwnam",
            return_value=record,
        ), patch(
            "openhpc_webui.services.terminal_manager.pwd.getpwuid",
            return_value=record,
        ), patch(
            "openhpc_webui.services.terminal_manager.Path.is_dir",
            return_value=True,
        ):
            with self.assertRaisesRegex(TerminalError, "禁用"):
                TerminalManager.resolve_identity("alice")

    def test_rejects_service_that_cannot_switch_user(self):
        record = SimpleNamespace(
            pw_name="alice",
            pw_uid=1001,
            pw_gid=1001,
            pw_dir="/home/alice",
            pw_shell="/bin/bash",
        )
        with patch(
            "openhpc_webui.services.terminal_manager.pwd.getpwnam",
            return_value=record,
        ), patch(
            "openhpc_webui.services.terminal_manager.pwd.getpwuid",
            return_value=record,
        ), patch(
            "openhpc_webui.services.terminal_manager.Path.is_dir",
            return_value=True,
        ), patch(
            "openhpc_webui.services.terminal_manager.os.access",
            return_value=True,
        ), patch(
            "openhpc_webui.services.terminal_manager.os.geteuid",
            return_value=999,
        ):
            with self.assertRaisesRegex(TerminalError, "无权切换"):
                TerminalManager.resolve_identity("alice")

    def test_rejects_duplicate_uid_owned_by_another_username(self):
        record = SimpleNamespace(
            pw_name="alice",
            pw_uid=1001,
            pw_gid=1001,
            pw_dir="/home/alice",
            pw_shell="/bin/bash",
        )
        canonical = SimpleNamespace(pw_name="another-user")
        with patch(
            "openhpc_webui.services.terminal_manager.pwd.getpwnam",
            return_value=record,
        ), patch(
            "openhpc_webui.services.terminal_manager.pwd.getpwuid",
            return_value=canonical,
        ):
            with self.assertRaisesRegex(TerminalError, "UID 与其他用户冲突"):
                TerminalManager.resolve_identity("alice")


class TerminalLimitTests(unittest.TestCase):
    def test_enforces_and_releases_per_user_session_limit(self):
        identity = TerminalIdentity(
            "alice", 1001, 1001, "/home/alice", "/bin/bash"
        )
        first = Mock(identity=identity)
        second = Mock(identity=identity)
        manager = TerminalManager(max_sessions_per_user=2)

        with patch.object(manager, "resolve_identity", return_value=identity), patch.object(
            manager, "_spawn", side_effect=[first, second]
        ):
            manager.open("alice")
            manager.open("alice")
            with self.assertRaisesRegex(TerminalError, "数量上限"):
                manager.open("alice")
            manager.close(first)

        self.assertEqual(manager._active["alice"], 1)
        first.close.assert_called_once()


class TerminalAsyncWriteTests(unittest.TestCase):
    def _raw_pty_pair(self):
        master_fd, slave_fd = pty.openpty()
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] &= ~(termios.ICANON | termios.ECHO)
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
        return master_fd, slave_fd

    def test_full_pty_buffer_does_not_block_event_loop_and_delivers_all_bytes(self):
        master_fd, slave_fd = self._raw_pty_pair()
        identity = TerminalIdentity("alice", 1001, 1001, "/home/alice", "/bin/bash")
        session = TerminalSession(identity, pid=999999, master_fd=master_fd)
        payload = b"x" * 131_072
        received = bytearray()

        def drain_slave():
            time.sleep(0.35)
            os.set_blocking(slave_fd, False)
            deadline = time.monotonic() + 5.0
            while len(received) < len(payload) and time.monotonic() < deadline:
                try:
                    chunk = os.read(slave_fd, 65536)
                    if chunk:
                        received.extend(chunk)
                except BlockingIOError:
                    time.sleep(0.01)

        drainer = threading.Thread(target=drain_slave, daemon=True)

        async def run_scenario():
            started = time.monotonic()
            timer_elapsed = None

            async def timer():
                nonlocal timer_elapsed
                await asyncio.sleep(0.05)
                timer_elapsed = time.monotonic() - started

            drainer.start()
            write_task = asyncio.create_task(session.write_async(payload))
            timer_task = asyncio.create_task(timer())
            await timer_task
            await asyncio.wait_for(write_task, timeout=5.0)
            return timer_elapsed

        try:
            elapsed = asyncio.run(run_scenario())
            drainer.join(timeout=2.0)
        finally:
            session._closed = True
            os.close(master_fd)
            os.close(slave_fd)

        # Timer scheduled for 50ms must fire well before the 350ms drain starts.
        self.assertIsNotNone(elapsed)
        self.assertLess(elapsed, 0.25)
        self.assertEqual(bytes(received), payload)

    def test_blocked_async_write_can_be_cancelled_cleanly(self):
        master_fd, slave_fd = self._raw_pty_pair()
        identity = TerminalIdentity("alice", 1001, 1001, "/home/alice", "/bin/bash")
        session = TerminalSession(identity, pid=999999, master_fd=master_fd)
        payload = b"y" * 262_144

        async def run_scenario():
            task = asyncio.create_task(session.write_async(payload))
            await asyncio.sleep(0.05)
            self.assertFalse(task.done())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1.0)

        try:
            asyncio.run(run_scenario())
        finally:
            session._closed = True
            os.close(master_fd)
            os.close(slave_fd)


if __name__ == "__main__":
    unittest.main()
