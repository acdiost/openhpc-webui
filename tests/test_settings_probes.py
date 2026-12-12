"""Tests for LDAP test connection and AI model list fetch features."""

import asyncio
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from ldap3.core.exceptions import LDAPInvalidCredentialsResult

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")

import openhpc_webui.application as main
from openhpc_webui.schemas import (
    LDAPTestConnectionRequest,
    TerminalAIFetchModelsRequest,
)
from openhpc_webui.services.ldap_connection import test_ldap_connection
from openhpc_webui.services.terminal_ai import (
    TerminalAIConfig,
    TerminalAIError,
    fetch_provider_models,
)


ADMIN = {"username": "admin", "is_admin": True}
USER = {"username": "alice", "is_admin": False}


class LDAPTestConnectionTests(unittest.TestCase):
    def test_successful_bind_and_base_dn_search_returns_ok(self):
        fake_conn = MagicMock()
        fake_conn.search.return_value = True
        fake_conn.entries = [MagicMock()]

        with patch.dict(
            os.environ,
            {"LDAP_DEFAULT_AUTHTOK": "saved-secret", "LDAP_DEFAULT_BIND_DN": "cn=admin,dc=example,dc=com"},
            clear=False,
        ):
            result = test_ldap_connection(
                ldap_uri="ldap://ldap.example.com",
                base_dn="dc=example,dc=com",
                port=1636,
                bind_dn="",
                bind_password=None,
                use_ssl=True,
                connection_cls=lambda server, **kwargs: (
                    self.assertTrue(server.ssl)
                    or self.assertEqual(server.port, 1636)
                    or self.assertEqual(kwargs["password"], "saved-secret")
                    or fake_conn
                ),
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["base_dn_verified"])
        self.assertEqual(result["endpoint"], "ldaps://ldap.example.com:1636")
        fake_conn.unbind.assert_called_once()

    def test_invalid_credentials_returns_ok_false_without_leaking_secret(self):
        def raise_invalid(server, **kwargs):
            raise LDAPInvalidCredentialsResult("invalidCredentials")

        result = test_ldap_connection(
            ldap_uri="ldap://ldap.example.com:389",
            base_dn="dc=example,dc=com",
            bind_dn="cn=admin,dc=example,dc=com",
            bind_password="super-secret-password",
            use_ssl=False,
            connection_cls=raise_invalid,
        )

        self.assertFalse(result["ok"])
        self.assertIn("认证失败", result["message"])
        self.assertNotIn("super-secret-password", result["message"])

    def test_missing_base_dn_reports_failure(self):
        fake_conn = MagicMock()
        fake_conn.search.return_value = False
        fake_conn.entries = []

        result = test_ldap_connection(
            ldap_uri="ldap://ldap.example.com:389",
            base_dn="dc=missing,dc=com",
            bind_dn="cn=admin,dc=example,dc=com",
            bind_password="secret",
            use_ssl=False,
            connection_cls=lambda server, **kwargs: fake_conn,
        )

        self.assertFalse(result["ok"])
        self.assertFalse(result["base_dn_verified"])
        self.assertIn("Base DN", result["message"])

    def test_invalid_uri_rejected_with_value_error(self):
        with self.assertRaises(ValueError):
            test_ldap_connection(ldap_uri="http://not-ldap.example.com")

    def test_ldap_test_endpoint_requires_admin(self):
        payload = LDAPTestConnectionRequest(ldap_uri="ldap://localhost:389")
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(main.test_system_ldap_settings(payload, USER))
        self.assertEqual(ctx.exception.status_code, 403)


class TerminalAIFetchModelsTests(unittest.TestCase):
    def _mock_async_client(self, responses):
        calls = []
        queue = list(responses)

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                calls.append((url, dict(headers or {})))
                return queue.pop(0)

        return FakeClient, calls

    def test_fetches_openai_models_and_falls_back_to_v1_models_on_404(self):
        resp_404 = MagicMock(status_code=404)
        resp_ok = MagicMock(status_code=200)
        resp_ok.json.return_value = {
            "data": [
                {"id": "deepseek-reasoner"},
                {"id": "deepseek-chat"},
                {"id": "deepseek-chat"},
            ]
        }
        fake_cls, calls = self._mock_async_client([resp_404, resp_ok])
        saved_cfg = TerminalAIConfig(
            enabled=True,
            provider="deepseek",
            base_url="https://api.deepseek.com",
            model="deepseek-chat",
            api_key="sk-saved",
            timeout_seconds=60,
        )
        with patch(
            "openhpc_webui.services.terminal_ai.get_config", return_value=saved_cfg
        ), patch(
            "openhpc_webui.services.terminal_ai.httpx.AsyncClient", fake_cls
        ):
            result = asyncio.run(
                fetch_provider_models(
                    provider="deepseek",
                    base_url="https://api.deepseek.com",
                    api_key=None,
                )
            )

        self.assertEqual(result["models"], ["deepseek-chat", "deepseek-reasoner"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(calls[0][0], "https://api.deepseek.com/models")
        self.assertEqual(calls[1][0], "https://api.deepseek.com/v1/models")
        self.assertEqual(calls[0][1].get("Authorization"), "Bearer sk-saved")

    def test_never_forwards_saved_key_to_different_base_url(self):
        resp_ok = MagicMock(status_code=200)
        resp_ok.json.return_value = {"data": [{"id": "qwen2.5-72b"}]}
        fake_cls, calls = self._mock_async_client([resp_ok])
        saved_cfg = TerminalAIConfig(
            enabled=True,
            provider="openai",
            base_url="https://api.openai.com/v1",
            model="gpt-5-mini",
            api_key="sk-secret-openai",
            timeout_seconds=60,
        )
        with patch(
            "openhpc_webui.services.terminal_ai.get_config", return_value=saved_cfg
        ), patch(
            "openhpc_webui.services.terminal_ai.httpx.AsyncClient", fake_cls
        ):
            result = asyncio.run(
                fetch_provider_models(
                    provider="openai-compatible",
                    base_url="http://127.0.0.1:8000/v1",
                    api_key=None,
                )
            )

        self.assertEqual(result["models"], ["qwen2.5-72b"])
        self.assertNotIn("Authorization", calls[0][1])

    def test_claude_provider_sends_anthropic_headers(self):
        resp_ok = MagicMock(status_code=200)
        resp_ok.json.return_value = {
            "data": [{"id": "claude-sonnet-4-5-20250929"}]
        }
        fake_cls, calls = self._mock_async_client([resp_ok])
        with patch(
            "openhpc_webui.services.terminal_ai.httpx.AsyncClient", fake_cls
        ):
            result = asyncio.run(
                fetch_provider_models(
                    provider="claude",
                    base_url="https://api.anthropic.com/v1",
                    api_key="sk-ant-test",
                )
            )

        self.assertEqual(result["models"], ["claude-sonnet-4-5-20250929"])
        self.assertEqual(calls[0][1].get("x-api-key"), "sk-ant-test")
        self.assertEqual(calls[0][1].get("anthropic-version"), "2023-06-01")

    def test_auth_failure_raises_safe_terminal_ai_error(self):
        resp_401 = MagicMock(status_code=401)
        fake_cls, _ = self._mock_async_client([resp_401])
        with patch(
            "openhpc_webui.services.terminal_ai.httpx.AsyncClient", fake_cls
        ):
            with self.assertRaisesRegex(TerminalAIError, "鉴权失败"):
                asyncio.run(
                    fetch_provider_models(
                        provider="openai",
                        base_url="https://api.openai.com/v1",
                        api_key="bad-key",
                    )
                )

    def test_fetch_models_endpoint_requires_admin(self):
        payload = TerminalAIFetchModelsRequest(
            provider="openai", base_url="https://api.openai.com/v1"
        )
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(main.fetch_terminal_ai_models(payload, USER))
        self.assertEqual(ctx.exception.status_code, 403)


class SettingsTemplateProbeControlsTests(unittest.TestCase):
    def test_settings_template_exposes_ldap_test_and_ai_fetch_controls(self):
        html = (
            Path(__file__).resolve().parent.parent / "templates" / "settings.html"
        ).read_text(encoding="utf-8")
        self.assertIn("testLdapConnection()", html)
        self.assertIn("/api/system/settings/ldap/test", html)
        self.assertIn("fetchTerminalAIModels()", html)
        self.assertIn("/api/terminal/ai/models/fetch", html)
        self.assertIn("terminalAIModelList", html)


if __name__ == "__main__":
    unittest.main()
