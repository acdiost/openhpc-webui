import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")

import openhpc_webui.application as main
from openhpc_webui.config import env_bool
from openhpc_webui.services import auth_manager
from openhpc_webui.services.auth_manager import AuthenticationServiceError, AuthManager
from ldap3.core.exceptions import LDAPInvalidCredentialsResult
from fastapi import HTTPException
from fastapi.testclient import TestClient

from openhpc_webui.services.node_config import NodeConfigManager
from openhpc_webui.services.partition_config import PartitionConfigManager
from openhpc_webui.services.slurm_manager import SlurmManager


PROJECT_ROOT = Path(__file__).parents[1]


class BooleanEnvironmentTests(unittest.TestCase):
    def test_missing_value_uses_the_configured_default(self):
        with patch.dict(os.environ, {}, clear=False):
            previous = os.environ.pop("TEST_BOOLEAN_SETTING", None)
            try:
                self.assertTrue(env_bool("TEST_BOOLEAN_SETTING", True))
                self.assertFalse(env_bool("TEST_BOOLEAN_SETTING", False))
            finally:
                if previous is not None:
                    os.environ["TEST_BOOLEAN_SETTING"] = previous

    def test_explicit_true_and_false_values_are_accepted(self):
        expected_values = {
            "true": True,
            "1": True,
            "yes": True,
            "on": True,
            "false": False,
            "0": False,
            "no": False,
            "off": False,
        }

        for value, expected in expected_values.items():
            with self.subTest(value=value), patch.dict(
                os.environ, {"TEST_BOOLEAN_SETTING": value.upper()}
            ):
                self.assertIs(env_bool("TEST_BOOLEAN_SETTING", not expected), expected)

    def test_invalid_value_is_rejected_instead_of_disabling_authentication(self):
        for value in ("treu", "enabled", "", "2"):
            with self.subTest(value=value), patch.dict(
                os.environ, {"AUTHORIZED": value}
            ):
                with self.assertRaisesRegex(ValueError, "AUTHORIZED"):
                    env_bool("AUTHORIZED", True)

    def test_application_startup_rejects_invalid_authorized_value(self):
        environment = dict(os.environ)
        environment["AUTHORIZED"] = "treu"
        environment.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")

        result = subprocess.run(
            [sys.executable, "-c", "import openhpc_webui.application"],
            cwd=PROJECT_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AUTHORIZED must be one of", result.stderr)


class SessionSecurityTests(unittest.TestCase):
    def test_disabled_shell_variants_are_recognized(self):
        for shell in ("/sbin/nologin", "/usr/sbin/nologin", "/bin/false"):
            with self.subTest(shell=shell):
                self.assertTrue(main._is_disabled_login_shell(shell))

        self.assertFalse(main._is_disabled_login_shell("/bin/bash"))

    def test_ldap_authentication_returns_login_shell(self):
        entry = SimpleNamespace(
            uid="alice",
            cn="Alice",
            mail="alice@example.test",
            uidNumber="1001",
            gidNumber="1001",
            loginShell=SimpleNamespace(value="/sbin/nologin"),
        )
        connection = Mock(bound=True, entries=[entry])
        with patch.object(auth_manager, "Server"), patch.object(
            auth_manager, "Connection", return_value=connection
        ):
            result = AuthManager().authenticate_user("alice", "secret")

        self.assertEqual(result["shell"], "/sbin/nologin")
        connection.unbind.assert_called_once()

    def test_invalid_ldap_credentials_are_not_treated_as_service_failure(self):
        with patch.object(auth_manager, "Server"), patch.object(
            auth_manager,
            "Connection",
            side_effect=LDAPInvalidCredentialsResult(),
        ):
            result = AuthManager().authenticate_user("alice", "wrong")

        self.assertIsNone(result)

    def test_ldap_connection_error_is_reported_as_service_failure(self):
        with patch.object(auth_manager, "Server"), patch.object(
            auth_manager, "Connection", side_effect=OSError("LDAP unavailable")
        ):
            with self.assertRaises(AuthenticationServiceError):
                AuthManager().authenticate_user("alice", "secret")

    def test_ldap_account_state_distinguishes_absence_from_lookup_failure(self):
        connection = Mock()
        connection.search.return_value = False
        connection.entries = []
        connection.result = {"result": 32}
        with patch.object(main.ldap_mgr, "connect", return_value=connection):
            self.assertIsNone(main.ldap_mgr.get_user_auth_state("deleted"))
        connection.result = {"result": 50}
        with patch.object(main.ldap_mgr, "connect", return_value=connection):
            with self.assertRaises(main.LDAPServiceUnavailable):
                main.ldap_mgr.get_user_auth_state("alice")


        connection.search.side_effect = OSError("connection reset")
        with patch.object(main.ldap_mgr, "connect", return_value=connection):
            with self.assertRaises(main.LDAPServiceUnavailable):
                main.ldap_mgr.get_user_auth_state("alice")

        connection.search.side_effect = None
        connection.search.return_value = True
        connection.entries = [SimpleNamespace(
            entryUUID=SimpleNamespace(value="uuid-alice"),
            loginShell=SimpleNamespace(value="/bin/bash"),
        )]
        with patch.object(main.ldap_mgr, "connect", return_value=connection):
            self.assertEqual(
                main.ldap_mgr.get_user_auth_state("alice"),
                ("/bin/bash", "uuid-alice"),
            )

    def test_authenticated_mode_rejects_short_secret(self):
        with patch.object(main, "AUTH_ENABLED", True), patch.dict(
            os.environ, {"SECRET_KEY": "too-short"}
        ):
            with self.assertRaises(RuntimeError):
                main._get_session_secret()

    def test_http_session_cookie_is_the_default(self):
        session_middleware = next(
            middleware
            for middleware in main.app.user_middleware
            if middleware.cls.__name__ == "SessionMiddleware"
        )

        self.assertFalse(session_middleware.kwargs["https_only"])

    def test_login_session_is_available_after_http_navigation(self):
        with patch.object(
            main.auth_mgr,
            "authenticate_user",
            return_value={"username": "alice", "cn": "Alice"},
        ), patch.object(
            main.ldap_mgr, "get_user_auth_state", return_value=("/bin/bash", "uuid-alice")
        ), patch.object(main.admin_mgr, "is_admin", return_value=True):
            client = TestClient(main.app, base_url="http://testserver")
            response = client.post(
                "/api/auth/login",
                json={"username": "alice", "password": "secret"},
            )
            dashboard = client.get("/", follow_redirects=False)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("secure", response.headers["set-cookie"].lower())
        self.assertEqual(dashboard.status_code, 200)

    def test_login_rejects_user_with_nologin_shell(self):
        request = Mock()
        request.session = {}
        with patch.object(
            main.auth_mgr,
            "authenticate_user",
            return_value={
                "username": "alice",
                "cn": "Alice",
                "shell": "/sbin/nologin",
            },
        ):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    main.login(
                        request,
                        main.LoginRequest(username="alice", password="secret"),
                    )
                )

        self.assertEqual(context.exception.status_code, 401)
        self.assertEqual(request.session, {})

    def test_existing_session_is_cleared_after_user_is_disabled(self):
        request = Mock()
        request.session = {"user": {"username": "alice", "_entry_uuid": "uuid-alice"}}
        with patch.object(main, "AUTH_ENABLED", True), patch.object(
            main.ldap_mgr,
            "get_user_auth_state",
            return_value=("/usr/sbin/nologin", "uuid-alice"),
        ):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.get_current_user(request))

        self.assertEqual(context.exception.status_code, 401)
        self.assertEqual(request.session, {})

    def test_deleted_or_recreated_account_invalidates_existing_session(self):
        for auth_state in (None, ("/bin/bash", "uuid-recreated")):
            with self.subTest(auth_state=auth_state):
                request = Mock()
                request.session = {
                    "user": {"username": "alice", "_entry_uuid": "uuid-original"}
                }
                with patch.object(main, "AUTH_ENABLED", True), patch.object(
                    main.ldap_mgr, "get_user_auth_state", return_value=auth_state
                ):
                    with self.assertRaises(HTTPException) as context:
                        asyncio.run(main.get_current_user(request))
                self.assertEqual(context.exception.status_code, 401)
                self.assertEqual(request.session, {})

    def test_optional_session_rejects_old_identity_without_admin_access(self):
        request = Mock()
        request.session = {"user": {"username": "alice", "_entry_uuid": "uuid-old"}}
        with patch.object(main, "AUTH_ENABLED", True), patch.object(
            main.ldap_mgr, "get_user_auth_state",
            return_value=("/bin/bash", "uuid-new"),
        ), patch.object(main.admin_mgr, "is_admin") as is_admin:
            self.assertIsNone(asyncio.run(main.get_current_user_optional(request)))
        self.assertEqual(request.session, {})
        is_admin.assert_not_called()

    def test_login_binds_session_to_ldap_entry_identity(self):
        request = Mock()
        request.session = {}
        request.client.host = "192.0.2.15"
        with patch.object(main.auth_mgr, "authenticate_user", return_value={
            "username": "alice", "shell": "/bin/bash"
        }), patch.object(
            main.ldap_mgr, "get_user_auth_state",
            return_value=("/bin/bash", "uuid-original"),
        ), patch.object(main.admin_mgr, "is_admin", return_value=False):
            response = asyncio.run(main.login(
                request, main.LoginRequest(username="alice", password="secret")
            ))
        self.assertEqual(request.session["user"]["_entry_uuid"], "uuid-original")
        self.assertNotIn("_entry_uuid", response["user"])

    def test_terminal_websocket_rejects_recreated_identity_before_open(self):
        websocket = Mock()
        websocket.scope = {"session": {"user": {
            "username": "alice", "_entry_uuid": "uuid-old"
        }}}
        websocket.session = websocket.scope["session"]
        websocket.close = AsyncMock()
        with patch.object(main, "AUTH_ENABLED", True), patch.object(
            main, "settings", SimpleNamespace(terminal_enabled=True)
        ), patch.object(
            main, "_websocket_origin_is_valid", return_value=True
        ), patch.object(
            main.ldap_mgr, "get_user_auth_state",
            return_value=("/bin/bash", "uuid-new"),
        ), patch.object(main.terminal_mgr, "open") as open_terminal:
            asyncio.run(main.terminal_websocket(websocket))
        websocket.close.assert_awaited_once_with(code=4403, reason="账户已失效")
        open_terminal.assert_not_called()


class JobOutputSecurityTests(unittest.TestCase):
    def setUp(self):
        self.manager = SlurmManager()

    def test_rejects_output_outside_allowed_root(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            allowed = base / "home"
            allowed.mkdir()
            secret = base / "secret"
            secret.write_text("sensitive\n", encoding="utf-8")

            result = self.manager.read_job_output(
                "123",
                "stdout",
                allowed_roots=[str(allowed)],
                job_detail={"StdOut": str(secret)},
            )

        self.assertFalse(result["success"])
        self.assertTrue(result["forbidden"])

    def test_rejects_symlink_that_escapes_allowed_root(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            allowed = base / "home"
            allowed.mkdir()
            secret = base / "secret"
            secret.write_text("sensitive\n", encoding="utf-8")
            link = allowed / "job.out"
            link.symlink_to(secret)

            result = self.manager.read_job_output(
                "123",
                "stdout",
                allowed_roots=[str(allowed)],
                job_detail={"StdOut": str(link)},
            )

        self.assertFalse(result["success"])
        self.assertTrue(result["forbidden"])

    def test_reads_output_inside_allowed_root(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            allowed = Path(temp_dir)
            output = allowed / "job.out"
            output.write_text("line 1\nline 2\n", encoding="utf-8")

            result = self.manager.read_job_output(
                "123",
                "stdout",
                allowed_roots=[str(allowed)],
                job_detail={"StdOut": str(output)},
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["content"], "line 1\nline 2\n")

    def test_route_rejects_another_users_job(self):
        with patch.object(
            main.slurm_mgr,
            "get_job_detail",
            return_value={"UserId": "alice(1001)", "StdOut": "/home/alice/job.out"},
        ), patch.object(main.slurm_mgr, "read_job_output") as read_output:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    main.get_job_output(
                        "123",
                        "stdout",
                        {"username": "bob", "is_admin": False},
                    )
                )

        self.assertEqual(context.exception.status_code, 403)
        read_output.assert_not_called()


class ConfigPreservationTests(unittest.TestCase):
    def test_config_managers_use_slurm_config_dir(self):
        with patch.dict(os.environ, {"SLURM_CONFIG_DIR": "/srv/slurm"}):
            self.assertEqual(NodeConfigManager().config_file, "/srv/slurm/node.conf")
            self.assertEqual(
                PartitionConfigManager().config_file, "/srv/slurm/partition.conf"
            )

    def test_config_managers_default_to_etc_slurm(self):
        with patch.dict(os.environ, {}, clear=False):
            previous = os.environ.pop("SLURM_CONFIG_DIR", None)
            try:
                self.assertEqual(NodeConfigManager().config_file, "/etc/slurm/node.conf")
                self.assertEqual(
                    PartitionConfigManager().config_file, "/etc/slurm/partition.conf"
                )
            finally:
                if previous is not None:
                    os.environ["SLURM_CONFIG_DIR"] = previous

    def test_partition_update_preserves_comments_and_unknown_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "partition.conf"
            original = (
                "# managed with local policy\n"
                "# example PartitionName=cpu State=INACTIVE\n"
                "PartitionName=cpu Nodes=n[01-04] Default=NO State=UP "
                "PriorityTier=20 OverSubscribe=NO\n"
                "PartitionName=gpu Nodes=g[01-02] Default=YES State=UP\n"
            )
            config_path.write_text(original, encoding="utf-8")
            manager = PartitionConfigManager(str(config_path))
            manager._reconfigure_slurm = Mock(return_value=True)

            success = manager.update_partition("cpu", state="DOWN", max_time="2:00:00")
            updated = config_path.read_text(encoding="utf-8")

        self.assertTrue(success)
        self.assertIn("# managed with local policy\n", updated)
        self.assertIn("# example PartitionName=cpu State=INACTIVE\n", updated)
        self.assertIn("PriorityTier=20 OverSubscribe=NO", updated)
        self.assertIn("State=DOWN", updated)
        self.assertIn("MaxTime=2:00:00", updated)
        self.assertIn("PartitionName=gpu Nodes=g[01-02] Default=YES State=UP\n", updated)

    def test_node_update_preserves_comments_and_unknown_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "node.conf"
            original = (
                "# keep this comment\n"
                "NodeName=n01 CPUs=32 RealMemory=64000 Feature=avx512 Weight=5\n"
                "NodeName=n02 CPUs=32 RealMemory=64000\n"
            )
            config_path.write_text(original, encoding="utf-8")
            manager = NodeConfigManager(str(config_path))
            manager._reconfigure_slurm = Mock(return_value=True)

            success = manager.update_node("n01", cpus=64)
            updated = config_path.read_text(encoding="utf-8")

        self.assertTrue(success)
        self.assertIn("# keep this comment\n", updated)
        self.assertIn("CPUs=64", updated)
        self.assertIn("Feature=avx512 Weight=5", updated)
        self.assertIn("NodeName=n02 CPUs=32 RealMemory=64000\n", updated)

    def test_partition_add_rolls_back_when_reconfigure_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "partition.conf"
            original = "PartitionName=cpu Nodes=n01 Default=YES State=UP\n"
            config_path.write_text(original, encoding="utf-8")
            manager = PartitionConfigManager(str(config_path))
            manager._reconfigure_slurm = Mock(return_value=False)

            success = manager.add_partition("gpu", "g01")

            self.assertFalse(success)
            self.assertEqual(config_path.read_text(encoding="utf-8"), original)

    def test_node_add_rolls_back_when_reconfigure_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "node.conf"
            original = "NodeName=n01 CPUs=32\n"
            config_path.write_text(original, encoding="utf-8")
            manager = NodeConfigManager(str(config_path))
            manager._reconfigure_slurm = Mock(return_value=False)

            success = manager.add_node("n02", 64)

            self.assertFalse(success)
            self.assertEqual(config_path.read_text(encoding="utf-8"), original)

    def test_node_add_preserves_line_boundary_when_original_has_no_newline(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "node.conf"
            config_path.write_text("NodeName=n01 CPUs=32", encoding="utf-8")
            manager = NodeConfigManager(str(config_path))
            manager._reconfigure_slurm = Mock(return_value=True)

            success = manager.add_node("n02", 64)

            self.assertTrue(success)
            self.assertEqual(
                config_path.read_text(encoding="utf-8"),
                "NodeName=n01 CPUs=32\nNodeName=n02 CPUs=64\n",
            )

    def test_partition_add_removes_new_file_when_reconfigure_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "partition.conf"
            manager = PartitionConfigManager(str(config_path))
            manager._reconfigure_slurm = Mock(return_value=False)

            success = manager.add_partition("cpu", "n01")

            self.assertFalse(success)
            self.assertFalse(config_path.exists())


class SlurmJobRouteValidationTests(unittest.TestCase):
    def test_regular_user_cannot_read_another_users_job_detail(self):
        job = {"JobId": "123", "UserId": "alice(1001)", "Command": "secret"}
        with patch.object(main.slurm_mgr, "get_job_detail", return_value=job):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.get_job_detail(
                    "123", {"username": "bob", "is_admin": False}
                ))

        self.assertEqual(context.exception.status_code, 403)
        self.assertNotIn("alice", context.exception.detail)

    def test_owner_and_admin_can_read_job_detail(self):
        job = {"JobId": "123", "UserId": "alice(1001)", "Command": "srun app"}
        with patch.object(main.slurm_mgr, "get_job_detail", return_value=job):
            owner_result = asyncio.run(main.get_job_detail(
                "123", {"username": "alice", "is_admin": False}
            ))
            admin_result = asyncio.run(main.get_job_detail(
                "123", {"username": "admin", "is_admin": True}
            ))

        self.assertEqual(owner_result, job)
        self.assertEqual(admin_result, job)

    def test_regular_user_cannot_monitor_another_users_job(self):
        job = {"JobId": "123", "UserId": "alice(1001)"}
        with patch.object(
            main.slurm_mgr, "get_job_detail", return_value=job
        ), patch.object(main.slurm_mgr, "get_job_resource_usage") as usage:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(main.get_job_resource_usage(
                    "123", {"username": "bob", "is_admin": False}
                ))

        self.assertEqual(context.exception.status_code, 403)
        usage.assert_not_called()

    def test_owner_monitor_reuses_the_authorized_job_detail(self):
        job = {"JobId": "123", "UserId": "alice(1001)"}
        resource_usage = {"job_id": "123", "available": True}
        with patch.object(
            main.slurm_mgr, "get_job_detail", return_value=job
        ), patch.object(
            main.slurm_mgr, "get_job_resource_usage", return_value=resource_usage
        ) as usage:
            result = asyncio.run(main.get_job_resource_usage(
                "123", {"username": "alice", "is_admin": False}
            ))

        self.assertEqual(result, resource_usage)
        usage.assert_called_once_with("123", job_detail=job)

    def test_admin_cancel_rejects_option_shaped_job_id(self):
        with patch.object(main.slurm_mgr, "cancel_job") as cancel:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    main.cancel_job(
                        "--user=alice",
                        {"username": "admin", "is_admin": True},
                    )
                )

        self.assertEqual(context.exception.status_code, 400)
        cancel.assert_not_called()


class UserUpdateValidationTests(unittest.TestCase):
    def test_self_admin_revocation_is_rejected_before_ldap_write(self):
        payload = main.UserUpdate(sn="Changed", is_admin=False)
        with patch.object(main.ldap_mgr, "get_user", return_value={"username": "admin"}), patch.object(
            main.ldap_mgr, "update_user"
        ) as update_user:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    main.update_user(
                        "admin",
                        payload,
                        {"username": "admin", "is_admin": True},
                    )
                )

        self.assertEqual(context.exception.status_code, 400)
        update_user.assert_not_called()

    def test_profile_update_ignores_quota_and_succeeds_when_quota_is_disabled(self):
        payload = main.UserUpdate(sn="张三", storage_quota_gb=0)
        with patch.object(
            main.ldap_mgr,
            "get_user",
            return_value={"username": "zhangsan"},
        ), patch.object(
            main.ldap_mgr, "update_user", return_value=True
        ), patch.object(
            main.quota_mgr, "is_enabled", return_value=False
        ) as quota_enabled:
            result = asyncio.run(
                main.update_user(
                    "zhangsan",
                    payload,
                    {"username": "admin", "is_admin": True},
                )
            )

        self.assertEqual(result["message"], "用户 zhangsan 更新成功")
        quota_enabled.assert_not_called()

    def test_edit_user_form_does_not_include_quota_controls(self):
        template = (PROJECT_ROOT / "templates/users.html").read_text(encoding="utf-8")
        edit_modal = template.split('id="editUserModal"', 1)[1].split(
            "<!-- 修改磁盘配额弹窗 -->", 1
        )[0]

        self.assertNotIn('id="edit_quota"', edit_modal)
        self.assertNotIn('id="edit_quota_unlimited"', edit_modal)
        self.assertNotIn("editQuota", template)

    def test_quota_controls_enforce_mutually_exclusive_selection(self):
        template = (PROJECT_ROOT / "templates/users.html").read_text(encoding="utf-8")
        quota_logic = template.split("function setupQuotaToggle", 1)[1].split(
            'document.addEventListener("DOMContentLoaded"', 1
        )[0]

        self.assertIn("checkbox.onchange = applyUnlimitedState", quota_logic)
        self.assertIn('if (checkbox.checked) input.value = ""', quota_logic)
        self.assertIn("input.disabled = checkbox.checked", quota_logic)
        self.assertIn("input.required = !checkbox.checked", quota_logic)
        self.assertIn("配额数值与不限制不能同时设置", quota_logic)
        self.assertEqual(quota_logic.count('? "quota_unlimited"'), 2)
        self.assertNotIn('`${prefix}_quota_unlimited`);', quota_logic)

    def test_quota_forms_share_validated_selection_parser(self):
        template = (PROJECT_ROOT / "templates/users.html").read_text(encoding="utf-8")

        self.assertEqual(template.count('readQuotaSelection("create")'), 1)
        self.assertEqual(template.count('readQuotaSelection("quota")'), 1)
        self.assertIn("Number.isFinite(quotaGb)", template)


class UserDisableTests(unittest.TestCase):
    def test_disable_user_sets_nologin_shell(self):
        with patch.object(
            main.ldap_mgr,
            "get_user",
            return_value={"username": "alice", "shell": "/bin/bash"},
        ), patch.object(main.ldap_mgr, "update_user", return_value=True) as update_user:
            result = asyncio.run(
                main.disable_user(
                    "alice",
                    {"username": "admin", "is_admin": True},
                )
            )

        update_user.assert_called_once_with(
            username="alice", shell="/sbin/nologin"
        )
        self.assertEqual(result["message"], "用户 alice 已禁用")

    def test_disable_missing_user_returns_not_found_without_ldap_write(self):
        with patch.object(main.ldap_mgr, "get_user", return_value=None), patch.object(
            main.ldap_mgr, "update_user"
        ) as update_user:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    main.disable_user(
                        "missing",
                        {"username": "admin", "is_admin": True},
                    )
                )

        self.assertEqual(context.exception.status_code, 404)
        update_user.assert_not_called()

    def test_disable_user_requires_admin(self):
        with patch.object(main.ldap_mgr, "get_user") as get_user:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    main.disable_user(
                        "alice",
                        {"username": "bob", "is_admin": False},
                    )
                )

        self.assertEqual(context.exception.status_code, 403)
        get_user.assert_not_called()

    def test_disable_user_rejects_invalid_username_before_ldap_query(self):
        with patch.object(main.ldap_mgr, "get_user") as get_user:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    main.disable_user(
                        "alice)(uid=*)",
                        {"username": "admin", "is_admin": True},
                    )
                )

        self.assertEqual(context.exception.status_code, 400)
        get_user.assert_not_called()

    def test_disable_user_reports_ldap_failure(self):
        with patch.object(
            main.ldap_mgr, "get_user", return_value={"username": "alice"}
        ), patch.object(main.ldap_mgr, "update_user", return_value=False):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    main.disable_user(
                        "alice",
                        {"username": "admin", "is_admin": True},
                    )
                )

        self.assertEqual(context.exception.status_code, 500)


class UserEnableTests(unittest.TestCase):
    def test_enable_user_restores_default_login_shell(self):
        with patch.object(
            main.ldap_mgr,
            "get_user",
            return_value={"username": "alice", "shell": "/sbin/nologin"},
        ), patch.object(main.ldap_mgr, "update_user", return_value=True) as update_user:
            result = asyncio.run(
                main.enable_user(
                    "alice",
                    {"username": "admin", "is_admin": True},
                )
            )

        update_user.assert_called_once_with(username="alice", shell="/bin/bash")
        self.assertEqual(result["message"], "用户 alice 已启用")

    def test_enable_missing_user_returns_not_found_without_ldap_write(self):
        with patch.object(main.ldap_mgr, "get_user", return_value=None), patch.object(
            main.ldap_mgr, "update_user"
        ) as update_user:
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    main.enable_user(
                        "missing",
                        {"username": "admin", "is_admin": True},
                    )
                )

        self.assertEqual(context.exception.status_code, 404)
        update_user.assert_not_called()


class UserDisableFrontendTests(unittest.TestCase):
    def test_users_page_groups_secondary_and_dangerous_actions_in_more_menu(self):
        template = (
            Path(__file__).parents[1] / "templates" / "users.html"
        ).read_text(encoding="utf-8")
        script = (
            Path(__file__).parents[1] / "static" / "main.js"
        ).read_text(encoding="utf-8")

        self.assertIn('aria-label="更多操作"', template)
        self.assertIn("function openUserActionsMenu(", template)
        self.assertIn('"user-action-menu-item danger"', template)
        self.assertNotIn('onclick="deleteUser(\'${user.username}\')"', template)
        self.assertIn("isDisabledShell(user.shell)", template)
        self.assertIn("async function disableUserAPI(username)", script)
        self.assertIn("/disable`", script)
        self.assertIn('appendUserAction(menu, "启用用户"', template)
        self.assertIn("async function enableUserAPI(username)", script)
        self.assertIn("/enable`", script)

    def test_create_user_modal_hides_scrollbar_without_disabling_scroll(self):
        template = (
            Path(__file__).parents[1] / "templates" / "users.html"
        ).read_text(encoding="utf-8")

        self.assertIn("#createUserModal .modal-content", template)
        self.assertIn("scrollbar-width: none", template)
        self.assertIn("#createUserModal .modal-content::-webkit-scrollbar", template)

    def test_modal_headers_are_sticky_across_static_and_dynamic_dialogs(self):
        compat = (PROJECT_ROOT / "static" / "compat.css").read_text(encoding="utf-8")
        cloud_css = (PROJECT_ROOT / "static" / "cloud_console.css").read_text(
            encoding="utf-8"
        )
        base = (PROJECT_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
        main_script = (PROJECT_ROOT / "static" / "main.js").read_text(encoding="utf-8")
        nodes_script = (PROJECT_ROOT / "static" / "nodes.js").read_text(encoding="utf-8")
        partitions_script = (
            PROJECT_ROOT / "static" / "partitions.js"
        ).read_text(encoding="utf-8")

        self.assertIn(".modal-header { position: sticky; top: 0", compat)
        self.assertIn(".modal-scroll-header { position: sticky", compat)
        self.assertIn(".cc-dyn-header {", cloud_css)
        self.assertIn(".about-header {\n            position: sticky", base)
        self.assertIn('class="cc-dyn-header"', main_script)
        self.assertEqual(nodes_script.count('class="cc-dyn-header"'), 2)
        self.assertEqual(partitions_script.count('class="cc-dyn-header"'), 2)


class FrontendSecurityTests(unittest.TestCase):
    def test_job_rows_do_not_interpolate_slurm_values_into_inner_html(self):
        template = (
            Path(__file__).parents[1] / "templates" / "jobs.html"
        ).read_text(encoding="utf-8")

        self.assertNotIn("row.innerHTML", template)
        self.assertNotIn("${job.name}", template)
        self.assertNotIn("${job.user}", template)
        self.assertIn("appendTextCell(row, job.name)", template)
        self.assertIn("safe(job.Command)", template)
        self.assertIn('"监控",', template)
        self.assertIn('canAccess ? "monitor" : "disabled"', template)
        self.assertIn(".btn-monitor { background:#ff9830", template)
        self.assertIn("encodeURIComponent(jobId)", template)
        self.assertIn("JOB_MONITOR_RETENTION_MS", template)
        self.assertIn("localStorage.setItem(jobMonitorCacheKey(jobId)", template)
        self.assertIn('class="job-monitor-chart"', template)

    def test_sidebar_includes_about_dialog_and_source_link(self):
        project_root = Path(__file__).parents[1]
        base_template = (project_root / "templates" / "base.html").read_text(
            encoding="utf-8"
        )
        topbar_template = (
            project_root / "templates" / "components" / "topbar.html"
        ).read_text(encoding="utf-8")

        self.assertIn('id="aboutModal"', base_template)
        self.assertIn("function openAboutModal()", base_template)
        self.assertIn(
            "https://github.com/acdiost/openhpc-webui", base_template
        )
        self.assertIn('onclick="openAboutModal()"', topbar_template)
        self.assertIn('id="ccUserPopover"', topbar_template)

    def test_sidebar_navigation_hides_scrollbar_without_disabling_scroll(self):
        project_root = Path(__file__).parents[1]
        compat = (project_root / "static" / "compat.css").read_text(
            encoding="utf-8"
        )
        base_template = (project_root / "templates" / "base.html").read_text(
            encoding="utf-8"
        )

        for stylesheet in (compat, base_template):
            self.assertIn("overflow-y: auto", stylesheet)
            self.assertIn("scrollbar-width: none", stylesheet)
            self.assertIn(".sidebar-nav::-webkit-scrollbar", stylesheet)


if __name__ == "__main__":
    unittest.main()
