"""Shared LDAP endpoint normalization and TLS server construction."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
import ssl
from typing import Optional
from urllib.parse import urlsplit

from ldap3 import ALL, Server, Tls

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
