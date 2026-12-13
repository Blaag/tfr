from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509

from tfr.gateway_transport import GatewayTLSCertificate, gateway_certificate_validity

RENEWAL_WINDOW = timedelta(days=30)
CHECK_INTERVAL = timedelta(days=1)


def _certificate_names(path: Path) -> list[str]:
    certificate = x509.load_pem_x509_certificate(path.read_bytes())
    try:
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return []
    return names.value.get_values_for_type(x509.DNSName)


async def _tailscale(executable: str, *args: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        executable,
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=90)
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode:
        detail = stderr.decode(errors="replace").strip()[-500:]
        raise ValueError(f"tailscale {args[0]} failed: {detail or process.returncode}")
    return stdout


def _tailscale_certificate_hostname(certificate: Path | str) -> str | None:
    names = _certificate_names(Path(certificate).expanduser())
    if len(names) == 1 and names[0].lower().endswith(".ts.net"):
        return names[0].lower()
    return None


def load_cached_gateway_tls(manager: GatewayTLSCertificate, cache: Path) -> None:
    if not cache.exists():
        return
    try:
        hostname = _tailscale_certificate_hostname(manager.certificate)
        if hostname and _tailscale_certificate_hostname(cache) == hostname:
            _, cached_expiry = gateway_certificate_validity(cache)
            if cached_expiry > max(datetime.now(UTC), manager.expires_at):
                manager.load_replacement(cache, cache)
    except (OSError, ValueError) as exc:
        print(f"warning: skipping cached Gateway TLS certificate: {exc}", file=sys.stderr)


async def _renew(manager: GatewayTLSCertificate, cache: Path, *, required: bool) -> None:
    hostname = _tailscale_certificate_hostname(manager.certificate)
    if hostname is None:
        if required:
            raise ValueError("the configured Gateway certificate is not for a Tailscale hostname")
        return
    executable = shutil.which("tailscale")
    if executable is None:
        raise ValueError("the tailscale executable was not found")
    status = json.loads(await _tailscale(executable, "status", "--json"))
    if not isinstance(status, dict) or status.get("BackendState") != "Running":
        raise ValueError("Tailscale is not running or logged in")
    node = status.get("Self")
    dns_name = node.get("DNSName") if isinstance(node, dict) else None
    if not isinstance(dns_name, str) or dns_name.rstrip(".").lower() != hostname:
        raise ValueError("the Gateway certificate does not match this machine's Tailscale hostname")

    if manager.expires_at - datetime.now(UTC) >= RENEWAL_WINDOW:
        return

    with tempfile.TemporaryDirectory(prefix="tls-renew-", dir=cache.parent) as directory:
        cert = Path(directory) / "cert.pem"
        key = Path(directory) / "key.pem"
        await _tailscale(
            executable,
            "cert",
            "--min-validity",
            "720h",
            "--cert-file",
            str(cert),
            "--key-file",
            str(key),
            hostname,
        )
        if _tailscale_certificate_hostname(cert) != hostname:
            raise ValueError("Tailscale returned a certificate for the wrong hostname")
        _, new_expiry = gateway_certificate_validity(cert)
        if new_expiry <= manager.expires_at:
            raise ValueError("Tailscale did not return a newer Gateway certificate")
        pair = Path(directory) / "pair.pem"
        pair.touch(mode=0o600)
        pair.write_bytes(cert.read_bytes().rstrip() + b"\n" + key.read_bytes())
        expires = manager.load_replacement(pair, pair, persist_to=cache)
        print(f"Gateway TLS certificate renewed; expires {expires.isoformat()}.", flush=True)


async def maintain_gateway_tls(
    manager: GatewayTLSCertificate, cache: Path, *, required: bool
) -> None:
    while True:
        try:
            await _renew(manager, cache, required=required)
        except (OSError, ValueError, TimeoutError) as exc:
            print(f"warning: Gateway TLS renewal failed: {exc}", file=sys.stderr, flush=True)
        await asyncio.sleep(CHECK_INTERVAL.total_seconds())
