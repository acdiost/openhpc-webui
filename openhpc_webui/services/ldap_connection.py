"""Shared LDAP endpoint normalization and TLS server construction."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
import ssl
import time
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from ldap3 import ALL, BASE, Connection, Server, Tls
from ldap3.core.exceptions import (
    LDAPBindError,
    LDAPException,
    LDAPInvalidCredentialsResult,
    LDAPSocketOpenError,
)
from .integration_timeout import bounded_timeout_seconds

_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})


@dataclass(frozen=True)
class LDAPEndpoint:
    """Normalized LDAP connection target."""

    host: str
    port: int
    use_ssl: bool
    scheme: str

    @property
    def uri(self) -> str:
        host_part = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host_part}:{self.port}"


def _parse_port(raw_port: Optional[object]) -> Optional[int]:
    if raw_port is None:
        return None
    text = str(raw_port).strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError as exc:
        raise ValueError(f"Invalid LDAP port: {raw_port!r}") from exc
    if not 1 <= value <= 65535:
        raise ValueError(f"LDAP port out of range: {value}")
    return value


def resolve_ldap_endpoint(
    ldap_uri: Optional[str] = None,
    *,
    use_ssl: Optional[bool] = None,
    port: Optional[int] = None,
) -> LDAPEndpoint:
    """Normalize LDAP URI, protocol, host, and port consistently for all clients."""
    raw_uri = (
        ldap_uri
        if ldap_uri is not None
        else os.getenv("LDAP_URI", "ldap://localhost:389")
    ).strip() or "ldap://localhost:389"

    ssl_flag = (
        bool(use_ssl)
        if use_ssl is not None
        else os.getenv("LDAP_USE_SSL", "False").strip().lower() in _TRUE_VALUES
    )

    candidate_uri = raw_uri
    if "://" not in candidate_uri:
        candidate_uri = f"{'ldaps' if ssl_flag else 'ldap'}://{candidate_uri}"

    parsed = urlsplit(candidate_uri)
    raw_scheme = (parsed.scheme or "ldap").lower()
    if raw_scheme not in {"ldap", "ldaps"}:
        raise ValueError(f"Unsupported LDAP scheme: {raw_scheme!r}")

    host = parsed.hostname
    if not host:
        raise ValueError(f"Invalid LDAP URI without host: {raw_uri!r}")

    effective_ssl = ssl_flag or raw_scheme == "ldaps"
    scheme = "ldaps" if effective_ssl else "ldap"

    configured_port = (
        _parse_port(port)
        if port is not None
        else _parse_port(os.getenv("LDAP_PORT"))
    )

    uri_port = parsed.port
    if uri_port is not None:
        if effective_ssl and raw_scheme == "ldap" and uri_port == 389:
            resolved_port = (
                configured_port
                if configured_port is not None and configured_port != 389
                else 636
            )
        else:
            resolved_port = uri_port
    elif configured_port is not None:
        if effective_ssl and raw_scheme == "ldap" and configured_port == 389:
            resolved_port = 636
        else:
            resolved_port = configured_port
    else:
        resolved_port = 636 if effective_ssl else 389

    return LDAPEndpoint(
        host=host,
        port=resolved_port,
        use_ssl=effective_ssl,
        scheme=scheme,
    )


def build_ldap_tls(
    host: str,
    *,
    ca_certs_file: Optional[str] = None,
    ca_certs_path: Optional[str] = None,
) -> Tls:
    """Create a strict TLS configuration requiring trusted certificates and hostname match."""
    ca_file = (
        ca_certs_file
        if ca_certs_file is not None
        else os.getenv("LDAP_CA_CERT_FILE", "")
    ).strip() or None
    ca_path = (
        ca_certs_path
        if ca_certs_path is not None
        else os.getenv("LDAP_CA_CERT_PATH", "")
    ).strip() or None

    sni: Optional[str]
    try:
        ipaddress.ip_address(host)
        sni = None
    except ValueError:
        sni = host

    return Tls(
        validate=ssl.CERT_REQUIRED,
        ca_certs_file=ca_file,
        ca_certs_path=ca_path,
        valid_names=[host],
        sni=sni,
    )


def build_ldap_server(
    ldap_uri: Optional[str] = None,
    *,
    use_ssl: Optional[bool] = None,
    port: Optional[int] = None,
    connect_timeout: Optional[int] = None,
    ca_certs_file: Optional[str] = None,
    ca_certs_path: Optional[str] = None,
    get_info=ALL,
    server_cls=Server,
) -> Server:
    """Build a normalized ldap3 Server with verified TLS when LDAPS is active."""
    endpoint = resolve_ldap_endpoint(ldap_uri, use_ssl=use_ssl, port=port)
    tls = (
        build_ldap_tls(
            endpoint.host,
            ca_certs_file=ca_certs_file,
            ca_certs_path=ca_certs_path,
        )
        if endpoint.use_ssl
        else None
    )
    return server_cls(
        endpoint.host,
        port=endpoint.port,
        use_ssl=endpoint.use_ssl,
        tls=tls,
        get_info=get_info,
        connect_timeout=connect_timeout,
    )


def test_ldap_connection(
    *,
    ldap_uri: Optional[str] = None,
    base_dn: Optional[str] = None,
    port: Optional[int] = None,
    bind_dn: Optional[str] = None,
    bind_password: Optional[str] = None,
    use_ssl: Optional[bool] = None,
    server_cls=Server,
    connection_cls=Connection,
) -> Dict[str, Any]:
    """Test LDAP connectivity, bind credentials, and optional Base DN reachability."""
    raw_uri = (ldap_uri or "").strip() or os.getenv("LDAP_URI", "ldap://localhost:389").strip()
    parsed = urlsplit(raw_uri)
    if parsed.scheme.lower() not in {"ldap", "ldaps"} or not parsed.hostname:
        raise ValueError("LDAP 地址必须使用 ldap:// 或 ldaps:// 且包含有效主机名")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("LDAP 地址不能包含凭据、查询参数或片段")

    endpoint = resolve_ldap_endpoint(raw_uri, use_ssl=use_ssl, port=port)
    effective_bind_dn = (
        bind_dn.strip()
        if bind_dn is not None and bind_dn.strip()
        else os.getenv("LDAP_DEFAULT_BIND_DN", "").strip()
    )
    if bind_password is not None and bind_password != "":
        effective_password = bind_password
    else:
        effective_password = os.getenv("LDAP_DEFAULT_AUTHTOK", "")
    effective_base_dn = (
        base_dn.strip()
        if base_dn is not None and base_dn.strip()
        else os.getenv("LDAP_BASE_DN", "").strip()
    )

    connect_timeout = bounded_timeout_seconds("LDAP_CONNECT_TIMEOUT_SECONDS", 5)
    receive_timeout = bounded_timeout_seconds("LDAP_RECEIVE_TIMEOUT_SECONDS", 10)

    started = time.monotonic()
    conn = None
    try:
        server = build_ldap_server(
            endpoint.uri,
            use_ssl=endpoint.use_ssl,
            port=endpoint.port,
            connect_timeout=connect_timeout,
            get_info=ALL,
            server_cls=server_cls,
        )
        conn = connection_cls(
            server,
            user=effective_bind_dn or None,
            password=effective_password or None,
            auto_bind=True,
            raise_exceptions=True,
            receive_timeout=receive_timeout,
        )
        base_dn_verified = False
        if effective_base_dn:
            found = conn.search(
                search_base=effective_base_dn,
                search_filter="(objectClass=*)",
                search_scope=BASE,
                attributes=["dn"],
            )
            base_dn_verified = bool(found and conn.entries)
            if not base_dn_verified:
                latency_ms = int((time.monotonic() - started) * 1000)
                return {
                    "ok": False,
                    "message": f"已连接到 {endpoint.uri} 且 Bind 成功，但无法访问 Base DN（{effective_base_dn}）",
                    "endpoint": endpoint.uri,
                    "use_ssl": endpoint.use_ssl,
                    "base_dn_verified": False,
                    "latency_ms": latency_ms,
                }
        latency_ms = int((time.monotonic() - started) * 1000)
        suffix = "，Base DN 验证通过" if base_dn_verified else ""
        return {
            "ok": True,
            "message": f"LDAP 连接成功（{endpoint.uri}{suffix}，耗时 {latency_ms} ms）",
            "endpoint": endpoint.uri,
            "use_ssl": endpoint.use_ssl,
            "base_dn_verified": base_dn_verified,
            "latency_ms": latency_ms,
        }
    except LDAPInvalidCredentialsResult:
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "message": f"LDAP Bind 认证失败（{endpoint.uri}）：Bind DN 或密码不正确",
            "endpoint": endpoint.uri,
            "use_ssl": endpoint.use_ssl,
            "base_dn_verified": False,
            "latency_ms": latency_ms,
        }
    except LDAPBindError as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "message": f"LDAP Bind 失败（{endpoint.uri}）：{str(exc)[:200]}",
            "endpoint": endpoint.uri,
            "use_ssl": endpoint.use_ssl,
            "base_dn_verified": False,
            "latency_ms": latency_ms,
        }
    except LDAPSocketOpenError as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        detail = str(exc)
        hint = "（请检查服务端地址、端口或 CA 证书配置）" if endpoint.use_ssl else "（请检查服务端地址、端口与网络连通性）"
        return {
            "ok": False,
            "message": f"无法连接到 {endpoint.uri}{hint}：{detail[:200]}",
            "endpoint": endpoint.uri,
            "use_ssl": endpoint.use_ssl,
            "base_dn_verified": False,
            "latency_ms": latency_ms,
        }
    except (LDAPException, ssl.SSLError, OSError) as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "message": f"LDAP 连接失败（{endpoint.uri}）：{str(exc)[:200]}",
            "endpoint": endpoint.uri,
            "use_ssl": endpoint.use_ssl,
            "base_dn_verified": False,
            "latency_ms": latency_ms,
        }
    finally:
        if conn is not None:
            try:
                conn.unbind()
            except Exception:
                pass
