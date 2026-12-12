import asyncio
import os
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")

import openhpc_webui.application as main
from openhpc_webui.schemas import UserCreate, UserUpdate


ADMIN = {"username": "admin", "is_admin": True}


def user_payload(**changes):
    values = {
        "username": "alice",
        "uid": 1001,
        "gid": 1001,
        "home": "/home/alice",
    }
    values.update(changes)
    return UserCreate(**values)


class UserCreationLifecycleTests(unittest.TestCase):
    def test_successful_creation_commits_every_requested_system(self):
        payload = user_payload(is_admin=True, storage_quota_gb=10)
        with patch.object(main.quota_mgr, "is_enabled", return_value=True), patch.object(
            main.ldap_mgr, "create_user", return_value=True
        ), patch.object(
            main.slurm_mgr, "add_user_account", return_value=True
        ), patch.object(main.admin_mgr, "add_admin", return_value=True), patch.object(
            main.quota_mgr, "set_user_quota", return_value=True
        ) as set_quota, patch.object(
            main.ldap_mgr, "delete_user"
        ) as rollback_ldap:
            result = asyncio.run(main.create_user(payload, ADMIN))

        self.assertEqual(result["is_admin"], True)
        set_quota.assert_called_once_with("alice", 10)
        rollback_ldap.assert_not_called()

    def test_quota_is_preflighted_before_any_user_is_created(self):
        payload = user_payload(storage_quota_gb=10)
        with patch.object(main.quota_mgr, "is_enabled", return_value=False), patch.object(
            main.ldap_mgr, "create_user"
        ) as create_ldap, patch.object(
            main.slurm_mgr, "add_user_account"
        ) as create_slurm:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.create_user(payload, ADMIN))

        self.assertEqual(context.exception.status_code, 503)
        create_ldap.assert_not_called()
        create_slurm.assert_not_called()

    def test_slurm_failure_rolls_back_the_ldap_user(self):
        payload = user_payload()
        with patch.object(main.ldap_mgr, "create_user", return_value=True), patch.object(
            main.slurm_mgr, "add_user_account", return_value=False
        ), patch.object(main.ldap_mgr, "delete_user", return_value=True) as rollback:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.create_user(payload, ADMIN))

        self.assertEqual(context.exception.status_code, 500)
        rollback.assert_called_once_with("alice")
        self.assertIn("已回滚", context.exception.detail)

    def test_admin_failure_rolls_back_slurm_and_ldap(self):
        payload = user_payload(is_admin=True)
        events = []

        with patch.object(main.ldap_mgr, "create_user", return_value=True), patch.object(
            main.slurm_mgr, "add_user_account", return_value=True
        ), patch.object(main.admin_mgr, "add_admin", return_value=False), patch.object(
            main.slurm_mgr,
            "remove_user_account",
            side_effect=lambda username: events.append(("slurm", username)) or True,
        ), patch.object(
            main.ldap_mgr,
            "delete_user",
            side_effect=lambda username: events.append(("ldap", username)) or True,
        ):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.create_user(payload, ADMIN))

        self.assertEqual(events, [("slurm", "alice"), ("ldap", "alice")])
        self.assertIn("已回滚", context.exception.detail)

    def test_quota_failure_rolls_back_admin_slurm_and_ldap(self):
        payload = user_payload(is_admin=True, storage_quota_gb=10)
        events = []

        with patch.object(main.quota_mgr, "is_enabled", return_value=True), patch.object(
            main.ldap_mgr, "create_user", return_value=True
        ), patch.object(
            main.slurm_mgr, "add_user_account", return_value=True
        ), patch.object(main.admin_mgr, "add_admin", return_value=True), patch.object(
            main.quota_mgr, "set_user_quota", return_value=False
        ), patch.object(
            main.admin_mgr,
            "remove_admin",
            side_effect=lambda username: events.append(("admin", username)) or True,
        ), patch.object(
            main.slurm_mgr,
            "remove_user_account",
            side_effect=lambda username: events.append(("slurm", username)) or True,
        ), patch.object(
            main.ldap_mgr,
            "delete_user",
            side_effect=lambda username: events.append(("ldap", username)) or True,
        ):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.create_user(payload, ADMIN))

        self.assertEqual(
            events,
            [("admin", "alice"), ("slurm", "alice"), ("ldap", "alice")],
        )
        self.assertIn("已回滚", context.exception.detail)

    def test_failed_creation_reports_incomplete_rollback(self):
        payload = user_payload()
        with patch.object(main.ldap_mgr, "create_user", return_value=True), patch.object(
            main.slurm_mgr, "add_user_account", return_value=False
        ), patch.object(main.ldap_mgr, "delete_user", return_value=False):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.create_user(payload, ADMIN))

        self.assertIn("人工处理", context.exception.detail)


class UserDeletionLifecycleTests(unittest.TestCase):
    SAMPLE_SNAPSHOT = {
        "username": "alice",
        "cluster": "cluster",
        "default_account": "research",
        "admin_level": None,
        "associations": [
            {
                "account": "research",
                "partition": "",
                "qos": "normal",
                "default_qos": "normal",
                "grp_tres_mins": "cpu=600",
                "share": "1",
                "comment": "",
            },
            {
                "account": "gpu",
                "partition": "gpu-a100",
                "qos": "gpu",
                "default_qos": "",
                "grp_tres_mins": "gres/gpu=120",
                "share": "1",
                "comment": "gpu grant",
            },
        ],
    }

    def setUp(self):
        lookup = patch.object(
            main.ldap_mgr, "get_user", return_value={"username": "alice"}
        )
        lookup.start()
        self.addCleanup(lookup.stop)
        snapshot = patch.object(
            main.slurm_mgr,
            "snapshot_user_associations",
            return_value=self.SAMPLE_SNAPSHOT,
        )
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def test_self_deletion_is_rejected_before_any_external_mutation(self):
        with patch.object(main.slurm_mgr, "remove_user_account") as remove_slurm, patch.object(
            main.admin_mgr, "remove_admin"
        ) as remove_admin, patch.object(main.ldap_mgr, "delete_user") as delete_ldap:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.delete_user("admin", ADMIN))
        self.assertEqual(context.exception.status_code, 400)
        remove_slurm.assert_not_called()
        remove_admin.assert_not_called()
        delete_ldap.assert_not_called()

    def test_missing_ldap_user_does_not_change_other_systems(self):
        with patch.object(main.ldap_mgr, "get_user", return_value=None), patch.object(
            main.slurm_mgr, "remove_user_account"
        ) as remove_slurm, patch.object(main.admin_mgr, "remove_admin") as remove_admin:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.delete_user("missing", ADMIN))

        self.assertEqual(context.exception.status_code, 404)
        remove_slurm.assert_not_called()
        remove_admin.assert_not_called()

    def test_successful_deletion_commits_in_recoverable_order(self):
        events = []
        with patch.object(main.admin_mgr, "is_admin", return_value=True), patch.object(
            main.slurm_mgr,
            "remove_user_account",
            side_effect=lambda username: events.append(("slurm", username)) or True,
        ), patch.object(
            main.admin_mgr,
            "remove_admin",
            side_effect=lambda username: events.append(("admin", username)) or True,
        ), patch.object(
            main.ldap_mgr,
            "delete_user",
            side_effect=lambda username: events.append(("ldap", username)) or True,
        ):
            result = asyncio.run(main.delete_user("alice", ADMIN))

        self.assertEqual(
            events,
            [("slurm", "alice"), ("admin", "alice"), ("ldap", "alice")],
        )
        self.assertEqual(result["message"], "用户 alice 已删除")

    def test_slurm_failure_keeps_ldap_and_admin_unchanged(self):
        with patch.object(main.admin_mgr, "is_admin", return_value=True), patch.object(
            main.slurm_mgr, "remove_user_account", return_value=False
        ), patch.object(main.admin_mgr, "remove_admin") as remove_admin, patch.object(
            main.ldap_mgr, "delete_user"
        ) as delete_ldap:
            with self.assertRaises(HTTPException):
                asyncio.run(main.delete_user("alice", ADMIN))

        remove_admin.assert_not_called()
        delete_ldap.assert_not_called()

    def test_snapshot_failure_aborts_before_removing_slurm(self):
        with patch.object(
            main.slurm_mgr, "snapshot_user_associations", return_value=None
        ), patch.object(
            main.slurm_mgr, "remove_user_account"
        ) as remove_slurm, patch.object(
            main.admin_mgr, "remove_admin"
        ) as remove_admin, patch.object(
            main.ldap_mgr, "delete_user"
        ) as delete_ldap:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.delete_user("alice", ADMIN))

        self.assertEqual(context.exception.status_code, 500)
        remove_slurm.assert_not_called()
        remove_admin.assert_not_called()
        delete_ldap.assert_not_called()

    def test_admin_failure_restores_slurm_before_stopping(self):
        with patch.object(main.admin_mgr, "is_admin", return_value=True), patch.object(
            main.slurm_mgr, "remove_user_account", return_value=True
        ), patch.object(main.admin_mgr, "remove_admin", return_value=False), patch.object(
            main.slurm_mgr, "restore_user_associations", return_value=True
        ) as restore_slurm, patch.object(main.ldap_mgr, "delete_user") as delete_ldap:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.delete_user("alice", ADMIN))

        restore_slurm.assert_called_once_with(self.SAMPLE_SNAPSHOT)
        delete_ldap.assert_not_called()
        self.assertIn("已回滚", context.exception.detail)

    def test_ldap_failure_restores_admin_and_slurm(self):
        events = []
        with patch.object(main.admin_mgr, "is_admin", return_value=True), patch.object(
            main.slurm_mgr, "remove_user_account", return_value=True
        ), patch.object(main.admin_mgr, "remove_admin", return_value=True), patch.object(
            main.ldap_mgr, "delete_user", return_value=False
        ), patch.object(
            main.admin_mgr,
            "add_admin",
            side_effect=lambda username: events.append(("admin", username)) or True,
        ), patch.object(
            main.slurm_mgr,
            "restore_user_associations",
            side_effect=lambda snap: events.append(("slurm", snap)) or True,
        ):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.delete_user("alice", ADMIN))

        self.assertEqual(
            events, [("admin", "alice"), ("slurm", self.SAMPLE_SNAPSHOT)]
        )
        self.assertIn("已回滚", context.exception.detail)

    def test_ldap_failure_reports_incomplete_restoration(self):
        with patch.object(main.admin_mgr, "is_admin", return_value=False), patch.object(
            main.slurm_mgr, "remove_user_account", return_value=True
        ), patch.object(main.ldap_mgr, "delete_user", return_value=False), patch.object(
            main.slurm_mgr, "restore_user_associations", return_value=False
        ):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.delete_user("alice", ADMIN))

        self.assertIn("人工处理", context.exception.detail)

    def test_delete_failure_preserves_multi_account_slurm_associations_end_to_end(self):
        commands = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            if cmd[:3] == ["sacctmgr", "show", "assoc"]:
                return SimpleNamespace(
                    stdout=(
                        "cluster|research|alice||normal|normal|cpu=600|1|\n"
                        "cluster|gpu|alice|gpu-a100|gpu||gres/gpu=120|2|gpu grant\n"
                    ),
                    stderr="",
                )
            if cmd[:3] == ["sacctmgr", "show", "user"]:
                return SimpleNamespace(stdout="alice|research|None\n", stderr="")
            return SimpleNamespace(stdout="", stderr="")

        with patch.dict(os.environ, {"SLURM_CLUSTER_NAME": "cluster"}, clear=False), patch.object(
            main.slurm_mgr,
            "snapshot_user_associations",
            wraps=main.slurm_mgr.snapshot_user_associations.__wrapped__
            if hasattr(main.slurm_mgr.snapshot_user_associations, "__wrapped__")
            else main.slurm_mgr.__class__.snapshot_user_associations.__get__(
                main.slurm_mgr, main.slurm_mgr.__class__
            ),
        ), patch(
            "openhpc_webui.services.slurm_manager._run_slurm_command",
            side_effect=fake_run,
        ), patch.object(main.admin_mgr, "is_admin", return_value=False), patch.object(
            main.ldap_mgr, "delete_user", return_value=False
        ):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.delete_user("alice", ADMIN))

        self.assertEqual(context.exception.status_code, 500)
        self.assertIn("已回滚", context.exception.detail)
        add_commands = [cmd for cmd in commands if cmd[:4] == ["sacctmgr", "-i", "add", "user"]]
        self.assertEqual(len(add_commands), 2)
        self.assertIn("account=research", add_commands[0])
        self.assertIn("defaultaccount=research", add_commands[0])
        self.assertIn("GrpTRESMins=cpu=600", add_commands[0])
        self.assertIn("account=gpu", add_commands[1])
        self.assertIn("partition=gpu-a100", add_commands[1])
        self.assertIn("GrpTRESMins=gres/gpu=120", add_commands[1])
        self.assertIn("comment=gpu grant", add_commands[1])

    def test_partial_slurm_restore_failure_reports_incomplete_rollback(self):
        add_count = 0

        def fake_run(cmd, **kwargs):
            nonlocal add_count
            if cmd[:3] == ["sacctmgr", "show", "assoc"]:
                return SimpleNamespace(
                    stdout=(
                        "cluster|research|alice||normal|normal||1|\n"
                        "cluster|gpu|alice|gpu-a100|gpu|||1|\n"
                    ),
                    stderr="",
                )
            if cmd[:3] == ["sacctmgr", "show", "user"]:
                return SimpleNamespace(stdout="alice|research|None\n", stderr="")
            if cmd[:4] == ["sacctmgr", "-i", "add", "user"]:
                add_count += 1
                if add_count == 2:
                    raise subprocess.CalledProcessError(1, cmd, stderr="db error")
            return SimpleNamespace(stdout="", stderr="")

        with patch.dict(os.environ, {"SLURM_CLUSTER_NAME": "cluster"}, clear=False), patch.object(
            main.slurm_mgr,
            "snapshot_user_associations",
            wraps=main.slurm_mgr.__class__.snapshot_user_associations.__get__(
                main.slurm_mgr, main.slurm_mgr.__class__
            ),
        ), patch(
            "openhpc_webui.services.slurm_manager._run_slurm_command",
            side_effect=fake_run,
        ), patch.object(main.admin_mgr, "is_admin", return_value=False), patch.object(
            main.ldap_mgr, "delete_user", return_value=False
        ):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.delete_user("alice", ADMIN))

        self.assertEqual(context.exception.status_code, 500)
        self.assertIn("人工处理", context.exception.detail)


class UserUpdateLifecycleTests(unittest.TestCase):
    def test_self_disable_and_disabled_shell_edit_are_rejected(self):
        with patch.object(main.ldap_mgr, "update_user") as update_ldap, patch.object(
            main.ldap_mgr, "get_user", return_value={"username": "admin"}
        ):
            with self.assertRaises(HTTPException) as disabled:
                asyncio.run(main.disable_user("admin", ADMIN))
            with self.assertRaises(HTTPException) as edited:
                asyncio.run(
                    main.update_user(
                        "admin", UserUpdate(shell="/usr/sbin/nologin"), ADMIN
                    )
                )
        self.assertEqual(disabled.exception.status_code, 400)
        self.assertEqual(edited.exception.status_code, 400)
        update_ldap.assert_not_called()

    def test_role_write_failure_reports_partial_ldap_update(self):
        with patch.object(
            main.ldap_mgr, "get_user", return_value={"username": "alice"}
        ), patch.object(main.ldap_mgr, "update_user", return_value=True) as ldap_edit, patch.object(
            main.admin_mgr, "add_admin", return_value=False
        ):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.update_user("alice", UserUpdate(is_admin=True), ADMIN))
        self.assertEqual(context.exception.status_code, 500)
        self.assertIn("LDAP 信息已更新", context.exception.detail)
        ldap_edit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
