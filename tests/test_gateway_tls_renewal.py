from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import trustme

from tfr import gateway_tls_renewal
from tfr.gateway_transport import GatewayTLSCertificate, gateway_certificate_validity


@pytest.mark.parametrize("active_hostname", ["gateway.example.ts.net", "different.example.ts.net"])
async def test_automatic_renewal_requires_matching_active_tailscale_hostname(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active_hostname: str
) -> None:
    hostname = "gateway.example.ts.net"
    ca = trustme.CA()
    old = ca.issue_cert(hostname, not_after=datetime.now(UTC) - timedelta(days=1))
    new = ca.issue_cert(hostname)
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    old.cert_chain_pems[0].write_to_path(cert)
    old.private_key_pem.write_to_path(key)
    key.chmod(0o600)
    manager = GatewayTLSCertificate(cert, key)
    cache = tmp_path / "cached.pem"
    monkeypatch.setattr(gateway_tls_renewal.shutil, "which", lambda _: "/usr/bin/tailscale")

    async def tailscale(_exe: str, command: str, *args: str) -> bytes:
        if command == "status":
            return (
                f'{{"BackendState":"Running","Self":{{"DNSName":"{active_hostname}."}}}}'
            ).encode()
        assert command == "cert"
        assert args[-1] == hostname
        new.cert_chain_pems[0].write_to_path(Path(args[args.index("--cert-file") + 1]))
        new.private_key_pem.write_to_path(Path(args[args.index("--key-file") + 1]))
        return b""

    command = AsyncMock(side_effect=tailscale)
    monkeypatch.setattr(gateway_tls_renewal, "_tailscale", command)
    if active_hostname != hostname:
        with pytest.raises(ValueError, match="does not match"):
            await gateway_tls_renewal._renew(manager, cache, required=False)
        assert not cache.exists()
        command.assert_awaited_once()
        return

    await gateway_tls_renewal._renew(manager, cache, required=False)
    assert cache.stat().st_mode & 0o777 == 0o600
    assert gateway_certificate_validity(cache)[1] > datetime.now(UTC) + timedelta(days=30)
    assert command.await_count == 2

    restarted = GatewayTLSCertificate(cert, key)
    gateway_tls_renewal.load_cached_gateway_tls(restarted, cache)
    command.reset_mock()
    await gateway_tls_renewal._renew(restarted, cache, required=False)
    command.assert_awaited_once()  # The persisted certificate is reused; no new export.
