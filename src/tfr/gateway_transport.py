from __future__ import annotations

import ipaddress
import os
import ssl
import stat
from datetime import UTC, datetime
from pathlib import Path

from cryptography import x509

MINIMUM_TOKEN_BYTES = 32
MAXIMUM_TOKEN_FILE_BYTES = 4_096
DEFAULT_GATEWAY_PORT = 7347


def validate_tcp_endpoint(
    host: str,
    port: int,
    *,
    allow_zero: bool = False,
) -> tuple[str, int]:
    host = host.strip()
    if not host:
        raise ValueError("gateway TCP host cannot be empty")
    minimum_port = 0 if allow_zero else 1
    if not minimum_port <= port <= 65_535:
        raise ValueError("gateway TCP port must be between 1 and 65535")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if address.is_unspecified:
            raise ValueError("gateway TCP host must not be a wildcard address")
    return host, port


def normalize_web_gateway_target(value: str) -> str | None:
    """Normalize a user-supplied ``HOST:PORT`` PWA address.

    Returns a canonical ``host:port`` string, or ``None`` when the value is not
    a bare DNS/IPv4 host and port (rejecting schemes, credentials, paths, IPv6
    literals, wildcard addresses, and out-of-range ports). Shared by the TUI
    ``/web pair`` command and the ``tfr pair`` CLI so both validate
    direct-transport addresses the same way.
    """
    value = value.strip()
    if "://" in value or "@" in value or "/" in value:
        return None
    host, separator, port_text = value.rpartition(":")
    if not separator or not host or not port_text.isdigit():
        return None
    if ":" in host:
        return None
    try:
        unspecified_ip = ipaddress.ip_address(host).is_unspecified
    except ValueError:
        unspecified_ip = False
    if host == "*" or unspecified_ip:
        return None
    try:
        port = int(port_text)
    except ValueError:
        return None
    if not 1 <= port <= 65_535:
        return None
    return f"{host}:{port}"


def _open_private_file(path: Path, label: str) -> int:
    flags = os.O_RDONLY
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"cannot open {label}: {path}") from exc
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode):
            raise ValueError(f"{label} must be a regular file: {path}")
        if os.name == "posix":
            if details.st_uid != os.geteuid():
                raise ValueError(f"{label} must be owned by this user: {path}")
            if stat.S_IMODE(details.st_mode) & 0o077:
                raise ValueError(f"{label} must not grant group or other permissions: {path}")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def load_gateway_token(path: Path | str) -> str:
    token_path = Path(path).expanduser()
    descriptor = _open_private_file(token_path, "gateway token file")
    with os.fdopen(descriptor, "rb") as token_file:
        data = token_file.read(MAXIMUM_TOKEN_FILE_BYTES + 1)
    if len(data) > MAXIMUM_TOKEN_FILE_BYTES:
        raise ValueError("gateway token file is too large")
    try:
        token = data.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise ValueError("gateway token must be UTF-8 text") from exc
    return validate_gateway_token(token)


def validate_gateway_token(token: str) -> str:
    if not isinstance(token, str) or not token.isascii():
        raise ValueError("gateway token must contain only ASCII characters")
    if len(token.encode("ascii")) < MINIMUM_TOKEN_BYTES:
        raise ValueError(f"gateway token must contain at least {MINIMUM_TOKEN_BYTES} bytes")
    if any(character.isspace() for character in token):
        raise ValueError("gateway token cannot contain whitespace")
    return token


def create_gateway_server_tls_context(
    certificate: Path | str,
    private_key: Path | str,
) -> ssl.SSLContext:
    certificate_path = Path(certificate).expanduser()
    key_path = Path(private_key).expanduser()
    descriptor = _open_private_file(key_path, "gateway TLS private key")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        stable_key_path = Path(f"/dev/fd/{descriptor}")
        context.load_cert_chain(
            certificate_path,
            stable_key_path if stable_key_path.exists() else key_path,
        )
    except (OSError, ssl.SSLError) as exc:
        raise ValueError("cannot load gateway TLS certificate and private key") from exc
    finally:
        os.close(descriptor)
    return context


def _read_gateway_certificate(certificate: Path | str) -> bytes:
    try:
        return Path(certificate).expanduser().read_bytes()
    except OSError as exc:
        raise ValueError("cannot read the Gateway TLS certificate") from exc


def _certificate_validity(pem: bytes) -> tuple[datetime, datetime]:
    try:
        leaf = x509.load_pem_x509_certificate(pem)
    except ValueError as exc:
        raise ValueError("cannot parse the Gateway TLS certificate") from exc
    return leaf.not_valid_before_utc, leaf.not_valid_after_utc


def gateway_certificate_validity(certificate: Path | str) -> tuple[datetime, datetime]:
    return _certificate_validity(_read_gateway_certificate(certificate))


class GatewayTLSCertificate:
    """Select the current certificate for each new TLS handshake."""

    def __init__(self, certificate: Path | str, private_key: Path | str) -> None:
        self.certificate = certificate
        self.private_key = private_key
        self._current = create_gateway_server_tls_context(certificate, private_key)
        self.valid_from, self.expires_at = gateway_certificate_validity(certificate)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.sni_callback = self._select_context

    def _select_context(
        self,
        connection: ssl.SSLObject | ssl.SSLSocket,
        _hostname: str | None,
        _context: ssl.SSLContext,
    ) -> None:
        connection.context = self._current

    def reload(self) -> datetime:
        return self.load_replacement(self.certificate, self.private_key)

    def load_replacement(
        self, certificate: Path | str, private_key: Path | str, *, persist_to: Path | None = None
    ) -> datetime:
        pem = _read_gateway_certificate(certificate)
        replacement = create_gateway_server_tls_context(certificate, private_key)
        if _read_gateway_certificate(certificate) != pem:
            raise ValueError("Gateway TLS certificate changed during reload; retry after renewal")
        not_before, expires = _certificate_validity(pem)
        now = datetime.now(UTC)
        if expires <= now:
            raise ValueError(
                f"replacement Gateway TLS certificate expired at {expires.isoformat()}"
            )
        if not_before > now:
            raise ValueError(
                f"replacement Gateway TLS certificate is not valid until {not_before.isoformat()}"
            )
        if persist_to is not None:
            os.replace(certificate, persist_to)
        self._current = replacement
        self.valid_from = not_before
        self.expires_at = expires
        return expires


def create_gateway_client_tls_context(ca_file: Path | str | None = None) -> ssl.SSLContext:
    try:
        context = ssl.create_default_context(
            cafile=str(Path(ca_file).expanduser()) if ca_file is not None else None
        )
    except (OSError, ssl.SSLError) as exc:
        raise ValueError("cannot load gateway TLS CA file") from exc
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def validate_gateway_client_tls_context(context: ssl.SSLContext) -> None:
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise ValueError("gateway TLS context must verify certificates and hostnames")
    if context.minimum_version < ssl.TLSVersion.TLSv1_2:
        raise ValueError("gateway TLS context must require TLS 1.2 or newer")
