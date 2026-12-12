"""Regression tests for P2 issues (#6-#23)."""

import asyncio
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dotenv import dotenv_values

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")

import openhpc_webui.application as main
from openhpc_webui.services import (
    admin_manager,
    system_settings,
    terminal_announcement,
)
from openhpc_webui.services.auth_manager import AuthManager
from openhpc_webui.services.ldap_manager import LDAPManager
from openhpc_webui.services.nfs_quota_manager import NFSQuotaManager
from openhpc_webui.services.node_config import NodeConfigManager
from openhpc_webui.services.partition_config import PartitionConfigManager
from openhpc_webui.services.slurm_manager import SlurmManager


class EnvPersistenceAndConcurrencyTests(unittest.TestCase):
    def test_concurrent_env_writers_do_not_overwrite_each_other(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            env_path.write_text(
                'ADMIN_USERS=admin\nLOG_LEVEL="INFO"\n', encoding="utf-8"
            )
            errors = []

            def run_admin():
                try:
                    for _ in range(5):
                        admin_manager.add_admin("alice")
                        admin_manager.remove_admin("alice")
                    admin_manager.add_admin("bob")
                except Exception as exc:
                    errors.append(exc)

            def run_settings():
                try:
                    for level in ("DEBUG", "WARNING", "INFO", "ERROR"):
                        system_settings.save_config({"log_level": level})
                except Exception as exc:
                    errors.append(exc)

            def run_announcement():
                try:
                    terminal_announcement.save_config(
                        enabled=True,
                        message="维护通知",
                        text_color="#92400e",
                        background_color="#fef3c7",
                        bold=True,
                    )
                except Exception as exc:
                    errors.append(exc)

            with patch.object(system_settings, "ENV_FILE", env_path), patch.object(
                admin_manager, "ENV_FILE", env_path
            ), patch.object(
                terminal_announcement, "ENV_FILE", env_path
            ), patch.dict(
                os.environ, {"ADMIN_USERS": "admin", "LOG_LEVEL": "INFO"}, clear=False
            ):
                threads = [
                    threading.Thread(target=run_admin),
                    threading.Thread(target=run_settings),
                    threading.Thread(target=run_announcement),
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)

            self.assertEqual(errors, [])
            parsed = dotenv_values(env_path, interpolate=False)
            self.assertEqual(parsed.get("ADMIN_USERS"), "admin,bob")
            self.assertEqual(parsed.get("LOG_LEVEL"), "ERROR")
            self.assertEqual(parsed.get("TERMINAL_ANNOUNCEMENT_MESSAGE"), "维护通知")

    def test_dollar_brace_password_round_trips_without_interpolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            secret_value = "literal-${OPENHPC_REVIEW_UNSET}-suffix"
            with patch.object(system_settings, "ENV_FILE", env_path), patch.dict(
                os.environ, {}, clear=False
            ):
                system_settings.save_config({"ldap_bind_password": secret_value})

            reloaded = dotenv_values(env_path, interpolate=False)
            self.assertEqual(reloaded.get("LDAP_DEFAULT_AUTHTOK"), secret_value)

    def test_ldap_port_is_honored_consistently_with_and_without_ssl(self):
        for ssl_flag in ("False", "True"):
            with patch.dict(
                os.environ,
                {
                    "IDENTITY_BACKEND": "ldap",
                    "LDAP_URI": "ldap://ldap.example.com",
                    "LDAP_PORT": "1636",
                    "LDAP_USE_SSL": ssl_flag,
                },
                clear=False,
            ):
                ldap_mgr = LDAPManager()
                auth_server = AuthManager()._build_server()
            self.assertEqual(ldap_mgr.server.port, 1636)
            self.assertEqual(auth_server.port, 1636)


class SlurmConfigTransactionAndCommentTests(unittest.TestCase):
    def test_concurrent_partition_updates_preserve_both_changes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conf = Path(tmpdir) / "partition.conf"
            conf.write_text(
                "PartitionName=compute Nodes=n1 State=UP\n"
                "PartitionName=gpu Nodes=g1 State=UP\n",
                encoding="utf-8",
            )
            mgr1 = PartitionConfigManager(str(conf))
            mgr2 = PartitionConfigManager(str(conf))

            def slow_reconfigure():
                time.sleep(0.05)
                return True

            with patch.object(mgr1, "_reconfigure_slurm", side_effect=slow_reconfigure), patch.object(
                mgr2, "_reconfigure_slurm", side_effect=slow_reconfigure
            ):
                results = []
                t1 = threading.Thread(
                    target=lambda: results.append(
                        mgr1.update_partition("compute", max_time="02:00:00")
                    )
                )
                t2 = threading.Thread(
                    target=lambda: results.append(
                        mgr2.update_partition("gpu", max_time="04:00:00")
                    )
                )
                t1.start()
                t2.start()
                t1.join(timeout=5)
                t2.join(timeout=5)

            self.assertEqual(results, [True, True])
            parts = {p["name"]: p for p in mgr1.read_partitions()}
            self.assertEqual(parts["compute"]["max_time"], "02:00:00")
            self.assertEqual(parts["gpu"]["max_time"], "04:00:00")

    def test_concurrent_node_updates_preserve_both_changes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conf = Path(tmpdir) / "node.conf"
            conf.write_text(
                "NodeName=n1 CPUs=32\n"
                "NodeName=n2 CPUs=32\n",
                encoding="utf-8",
            )
            mgr1 = NodeConfigManager(str(conf))
            mgr2 = NodeConfigManager(str(conf))

            def slow_reconfigure():
                time.sleep(0.05)
                return True

            with patch.object(mgr1, "_reconfigure_slurm", side_effect=slow_reconfigure), patch.object(
                mgr2, "_reconfigure_slurm", side_effect=slow_reconfigure
            ):
                results = []
                t1 = threading.Thread(
                    target=lambda: results.append(mgr1.update_node("n1", cpus=64))
                )
                t2 = threading.Thread(
                    target=lambda: results.append(mgr2.update_node("n2", cpus=128))
                )
                t1.start()
                t2.start()
                t1.join(timeout=5)
                t2.join(timeout=5)

            self.assertEqual(results, [True, True])
            nodes = {n["name"]: n for n in mgr1.read_nodes()}
            self.assertEqual(nodes["n1"]["cpus"], 64)
            self.assertEqual(nodes["n2"]["cpus"], 128)

    def test_partition_update_and_parse_respect_inline_comments(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conf = Path(tmpdir) / "partition.conf"
            conf.write_text(
                "PartitionName=compute Nodes=n1 # production MaxTime=99:00:00\n",
                encoding="utf-8",
            )
            mgr = PartitionConfigManager(str(conf))
            before = mgr.get_partition("compute")
            self.assertEqual(before["max_time"], "")

            with patch.object(mgr, "_reconfigure_slurm", return_value=True):
                self.assertTrue(mgr.update_partition("compute", max_time="01:00:00"))

            line = conf.read_text(encoding="utf-8").strip()
            body, _, comment = line.partition("#")
            self.assertIn("MaxTime=01:00:00", body)
            self.assertIn("production MaxTime=99:00:00", comment)
            after = mgr.get_partition("compute")
            self.assertEqual(after["max_time"], "01:00:00")


class QuotaAndSlurmParsingTests(unittest.TestCase):
    def test_quota_over_limit_nonzero_exit_still_parses_valid_report(self):
        sample_stdout = (
            "Disk quotas for user alice (uid 1001):\n"
            "     Filesystem  blocks   quota   limit   grace   files   quota   limit   grace\n"
            "      /dev/sda1 12582912* 10485760 10485760   6days     120       0       0\n"
        )
        with patch.dict(os.environ, {"NFS_QUOTA_FS": "/home"}, clear=False):
            mgr = NFSQuotaManager()
        mgr._quota_ready = True
        with patch.object(
            mgr, "_quota_filesystem_identifiers", return_value={"/home", "/dev/sda1"}
        ), patch(
            "openhpc_webui.services.nfs_quota_manager.subprocess.run",
            return_value=SimpleNamespace(returncode=1, stdout=sample_stdout, stderr=""),
        ):
            quota = mgr.get_user_quota("alice")

        self.assertIsNotNone(quota)
        self.assertEqual(quota["used_gb"], 12.0)
        self.assertEqual(quota["limit_gb"], 10.0)

    def test_job_stats_counts_all_completed_jobs_beyond_20(self):
        mgr = SlurmManager()
        rows = [
            f"{1000 + i}|job{i}|alice|COMPLETED|4|00:10:00|2026-11-17T10:{i:02d}:00|0:0"
            for i in range(25)
        ] + [
            "2001|bad1|alice|FAILED|4|00:01:00|2026-11-17T09:00:00|1:0",
            "2002|bad2|alice|CANCELLED by 1001|4|00:01:00|2026-11-17T09:01:00|0:0",
        ]
        with patch.object(mgr, "list_jobs", return_value=[]), patch(
            "openhpc_webui.services.slurm_manager._run_slurm_command",
            return_value=SimpleNamespace(stdout="\n".join(rows)),
        ):
            stats = mgr.get_job_stats()

        self.assertEqual(stats["completed"], 25)
        self.assertEqual(stats["failed"], 2)

    def test_gpu_allocation_does_not_double_count_generic_and_typed_tres(self):
        mgr = SlurmManager()
        detail = {
            "JobId": "101",
            "JobState": "RUNNING",
            "NumCPUs": "8",
            "NumNodes": "1",
            "RunTime": "00:05:00",
            "AllocTRES": "billing=8,cpu=8,mem=32G,gres/gpu=2,gres/gpu:a100=2",
            "ReqTRES": "cpu=8,mem=32G,gres/gpu=2",
        }
        with patch(
            "openhpc_webui.services.slurm_manager._run_slurm_command",
            return_value=SimpleNamespace(returncode=1, stdout="", stderr=""),
        ):
            usage = mgr.get_job_resource_usage("101", job_detail=detail)
        self.assertEqual(usage["allocation"]["gpus"], 2)

        detail_typed_only = dict(detail, AllocTRES="cpu=8,mem=32G,gres/gpu:a100=2,gres/gpu:v100=1")
        with patch(
            "openhpc_webui.services.slurm_manager._run_slurm_command",
            return_value=SimpleNamespace(returncode=1, stdout="", stderr=""),
        ):
            usage_typed = mgr.get_job_resource_usage("101", job_detail=detail_typed_only)
        self.assertEqual(usage_typed["allocation"]["gpus"], 3)

    def test_job_detail_time_fields_capture_single_token_only(self):
        mgr = SlurmManager()
        scontrol_output = (
            "JobId=42 JobName=train UserId=alice(1001) GroupId=users(100)\n"
            "   Priority=100 QOS=normal JobState=RUNNING\n"
            "   RunTime=00:10:00 TimeLimit=01:00:00\n"
            "   SubmitTime=2026-11-17T09:50:00 EligibleTime=2026-11-17T09:50:01\n"
            "   StartTime=2026-11-17T10:00:00 EndTime=2026-11-17T11:00:00 Deadline=N/A\n"
            "   Partition=gpu NodeList=g1 NumNodes=1 NumCPUs=4\n"
        )
        with patch(
            "openhpc_webui.services.slurm_manager._run_slurm_command",
            return_value=SimpleNamespace(stdout=scontrol_output),
        ):
            detail = mgr.get_job_detail("42")

        self.assertEqual(detail["SubmitTime"], "2026-11-17T09:50:00")
        self.assertEqual(detail["StartTime"], "2026-11-17T10:00:00")
        self.assertEqual(detail["EndTime"], "2026-11-17T11:00:00")

    def test_my_dashboard_returns_untruncated_active_job_counts(self):
        jobs = [
            {"job_id": str(i), "user": "alice", "state": "RUNNING"}
            for i in range(25)
        ] + [
            {"job_id": str(100 + i), "user": "alice", "state": "PENDING"}
            for i in range(3)
        ]
        with patch.object(main.slurm_mgr, "list_jobs", return_value=jobs), patch.object(
            main.slurm_mgr,
            "get_user_job_report",
            return_value={"jobs": [], "totals": {}},
        ), patch.object(
            main.slurm_mgr, "get_users_tres_limits", return_value={}
        ), patch.object(
            main.slurm_mgr, "list_partitions", return_value=[]
        ):
            payload = asyncio.run(
                main.get_my_dashboard({"username": "alice", "is_admin": False})
            )

        self.assertEqual(len(payload["active_jobs"]), 20)
        self.assertEqual(
            payload["active_counts"],
            {"total": 28, "running": 25, "pending": 3},
        )


class FrontendP2GuardsTests(unittest.TestCase):
    def test_frontend_templates_and_scripts_include_p2_guards(self):
        root = Path(__file__).resolve().parent.parent

        partitions_js = (root / "static" / "partitions.js").read_text(encoding="utf-8")
        self.assertIn("'INACTIVE'", partitions_js)
        self.assertIn("max_time: rawMaxTime", partitions_js)
        self.assertIn("allow_groups: rawAllowGroups", partitions_js)

        index_html = (root / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('typeof data.total === "number"', index_html)

        admin_html = (root / "templates" / "admin.html").read_text(encoding="utf-8")
        self.assertIn("page <= totalPages", admin_html)

        user_dash = (root / "templates" / "user_dashboard.html").read_text(encoding="utf-8")
        self.assertIn("data.active_counts", user_dash)

        jobs_html = (root / "templates" / "jobs.html").read_text(encoding="utf-8")
        self.assertIn("jobOutputRequestSeq", jobs_html)
        self.assertIn("isStaleRequest()", jobs_html)

        files_html = (root / "templates" / "files.html").read_text(encoding="utf-8")
        self.assertIn("const targetPath = currentPath;", files_html)

        terminal_js = (root / "static" / "terminal.js").read_text(encoding="utf-8")
        self.assertIn("if (socket !== ws) return;", terminal_js)


if __name__ == "__main__":
    unittest.main()
