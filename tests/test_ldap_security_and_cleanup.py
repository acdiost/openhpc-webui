"""Tests for LDAP SSL/TLS enforcement and memberUid cleanup on user deletion."""

import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from ldap3 import Connection, MOCK_SYNC, OFFLINE_SLAPD_2_4, Server

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")

from openhpc_webui.services.auth_manager import AuthManager
from openhpc_webui.services.ldap_connection import (
    build_ldap_server,
    resolve_ldap_endpoint,
)
from openhpc_webui.services.ldap_manager import LDAPManager


class LDAPSSLAndTLSConfigTests(unittest.TestCase):
    def test_ldap_uri_with_use_ssl_enforces_ldaps_for_both_managers(self):
        env = {
            "IDENTITY_BACKEND": "ldap",
            "LDAP_URI": "ldap://ldap.example.com:389",
            "LDAP_USE_SSL": "True",
            "LDAP_PORT": "389",
            "LDAP_BASE_DN": "dc=example,dc=com",
            "LDAP_CA_CERT_FILE": "",
            "LDAP_CA_CERT_PATH": "",
        }
        with patch.dict(os.environ, env, clear=False):
            ldap_mgr = LDAPManager()
            auth_mgr = AuthManager()
            auth_server = auth_mgr._build_server()

        for server in (ldap_mgr.server, auth_server):
            self.assertTrue(server.ssl)
            self.assertEqual(server.host, "ldap.example.com")
            self.assertEqual(server.port, 636)
            self.assertIsNotNone(server.tls)
            self.assertEqual(server.tls.validate, ssl.CERT_REQUIRED)
            self.assertEqual(server.tls.valid_names, ["ldap.example.com"])
            self.assertEqual(server.tls.sni, "ldap.example.com")

    def test_custom_port_and_ca_cert_are_respected_consistently(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ca_file = Path(tmpdir) / "custom-ca.pem"
            ca_file.write_text("dummy-ca", encoding="utf-8")
            env = {
                "IDENTITY_BACKEND": "ldap",
                "LDAP_URI": "ldap://ldap.example.com",
                "LDAP_USE_SSL": "True",
                "LDAP_PORT": "1636",
                "LDAP_CA_CERT_FILE": str(ca_file),
                "LDAP_CA_CERT_PATH": tmpdir,
            }
            with patch.dict(os.environ, env, clear=False):
                ldap_mgr = LDAPManager()
                auth_mgr = AuthManager()
                auth_server = auth_mgr._build_server()

            for server in (ldap_mgr.server, auth_server):
                self.assertTrue(server.ssl)
                self.assertEqual(server.port, 1636)
                self.assertEqual(server.tls.validate, ssl.CERT_REQUIRED)
                self.assertEqual(server.tls.ca_certs_file, str(ca_file))
                self.assertEqual(server.tls.ca_certs_path, tmpdir)

    def test_ldaps_scheme_enables_tls_even_when_flag_is_false(self):
        endpoint = resolve_ldap_endpoint(
            "ldaps://192.0.2.10:1636", use_ssl=False, port=389
        )
        self.assertTrue(endpoint.use_ssl)
        self.assertEqual(endpoint.port, 1636)
        server = build_ldap_server(
            "ldaps://192.0.2.10:1636", use_ssl=False, port=389
        )
        self.assertTrue(server.ssl)
        self.assertEqual(server.tls.validate, ssl.CERT_REQUIRED)
        self.assertIsNone(server.tls.sni)


class LDAPDeleteUserCleanupTests(unittest.TestCase):
    def _build_mock_directory(self):
        base_dn = "dc=example,dc=com"
        server = Server("mock-ldap", get_info=OFFLINE_SLAPD_2_4)
        admin_dn = f"cn=admin,{base_dn}"
        conn = Connection(
            server,
            user=admin_dn,
            password="secret",
            client_strategy=MOCK_SYNC,
        )
        conn.strategy.add_entry(
            admin_dn,
            {
                "objectClass": ["simpleSecurityObject", "organizationalRole"],
                "cn": "admin",
                "userPassword": "secret",
            },
        )
        conn.strategy.add_entry(
            f"ou=People,{base_dn}",
            {"objectClass": ["organizationalUnit"], "ou": "People"},
        )
        conn.strategy.add_entry(
            f"ou=Groups,{base_dn}",
            {"objectClass": ["organizationalUnit"], "ou": "Groups"},
        )
        conn.strategy.add_entry(
            f"uid=alice,ou=People,{base_dn}",
            {
                "objectClass": ["top", "posixAccount", "inetOrgPerson"],
                "uid": "alice",
                "cn": "alice",
                "sn": "Alice",
                "uidNumber": 1001,
                "gidNumber": 1001,
                "homeDirectory": "/home/alice",
                "loginShell": "/bin/bash",
            },
        )
        conn.strategy.add_entry(
            f"cn=gpu,ou=Groups,{base_dn}",
            {
                "objectClass": ["top", "posixGroup"],
                "cn": "gpu",
                "gidNumber": 2001,
                "memberUid": ["alice", "bob"],
            },
        )
        conn.strategy.add_entry(
            f"cn=research,ou=Groups,{base_dn}",
            {
                "objectClass": ["top", "posixGroup"],
                "cn": "research",
                "gidNumber": 2002,
                "memberUid": ["alice"],
            },
        )
        conn.bind()
        return server, conn, base_dn

    def test_delete_user_removes_entry_and_all_supplementary_member_uids(self):
        server, conn, base_dn = self._build_mock_directory()
        with patch.dict(
            os.environ,
            {
                "LDAP_URI": "ldap://localhost:389",
                "LDAP_BASE_DN": base_dn,
                "LDAP_USE_SSL": "False",
            },
            clear=False,
        ):
            manager = LDAPManager()

        with patch.object(manager, "connect", return_value=conn):
            self.assertTrue(manager.delete_user("alice"))

        # Verify using a fresh connection to the same mock server
        verify = Connection(
            server,
            user=f"cn=admin,{base_dn}",
            password="secret",
            client_strategy=MOCK_SYNC,
        )
        verify.strategy.entries = conn.strategy.entries
        verify.bind()
        verify.search(f"ou=People,{base_dn}", "(uid=alice)")
        self.assertEqual(len(verify.entries), 0)

        verify.search(f"ou=Groups,{base_dn}", "(cn=gpu)", attributes=["memberUid"])
        self.assertEqual([str(v) for v in verify.entries[0].memberUid.values], ["bob"])

        verify.search(f"ou=Groups,{base_dn}", "(cn=research)", attributes=["memberUid"])
        self.assertEqual(list(verify.entries[0].memberUid.values), [])

    def test_delete_user_rolls_back_member_uid_removals_when_user_delete_fails(self):
        _, conn, base_dn = self._build_mock_directory()
        with patch.dict(
            os.environ,
            {
                "LDAP_URI": "ldap://localhost:389",
                "LDAP_BASE_DN": base_dn,
                "LDAP_USE_SSL": "False",
            },
            clear=False,
        ):
            manager = LDAPManager()

        def fail_delete(dn):
            conn.result = {"result": 50, "description": "insufficientAccessRights"}
            return False

        with patch.object(manager, "connect", return_value=conn), patch.object(
            conn, "delete", side_effect=fail_delete
        ):
            self.assertFalse(manager.delete_user("alice"))

        # Ensure alice was restored to both groups
        gpu_entry = conn.strategy.entries[f"cn=gpu,ou=Groups,{base_dn}"]
        research_entry = conn.strategy.entries[f"cn=research,ou=Groups,{base_dn}"]
        self.assertIn(b"alice", gpu_entry["memberUid"])
        self.assertIn(b"bob", gpu_entry["memberUid"])
        self.assertIn(b"alice", research_entry["memberUid"])

    def test_delete_user_rolls_back_partial_group_cleanup_failure(self):
        fake_conn = MagicMock()
        entry1 = MagicMock(entry_dn="cn=gpu,ou=Groups,dc=example,dc=com")
        entry2 = MagicMock(entry_dn="cn=research,ou=Groups,dc=example,dc=com")
        fake_conn.search.return_value = True
        fake_conn.entries = [entry1, entry2]

        modify_results = [
            {"result": 0},   # remove from gpu succeeds
            {"result": 50},  # remove from research fails
            {"result": 0},   # rollback add to gpu succeeds
        ]

        def fake_modify(dn, changes):
            fake_conn.result = modify_results.pop(0)
            return fake_conn.result["result"] == 0

        fake_conn.modify.side_effect = fake_modify

        with patch.dict(
            os.environ,
            {
                "LDAP_URI": "ldap://localhost:389",
                "LDAP_BASE_DN": "dc=example,dc=com",
                "LDAP_USE_SSL": "False",
            },
            clear=False,
        ):
            manager = LDAPManager()

        with patch.object(manager, "connect", return_value=fake_conn):
            self.assertFalse(manager.delete_user("alice"))

        fake_conn.delete.assert_not_called()
        self.assertEqual(fake_conn.modify.call_count, 3)


if __name__ == "__main__":
    unittest.main()
