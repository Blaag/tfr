from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from tfr.core_settings import core_configuration_registry
from tfr.gateway import GatewayServer
from tfr.gateway_configuration import GatewayConfigurationStore
from tfr.gateway_protocol import PROTOCOL_VERSION


@pytest.mark.parametrize(
    "request_type", ["config_set", "config_batch", "plugin_enable", "plugin_disable"]
)
async def test_plugin_enablement_requests_gateway_restart_after_acknowledgement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_type: str
) -> None:
    store = GatewayConfigurationStore(tmp_path / "settings", core_configuration_registry())
    names = ["neon_melt", "wax_melt"]
    enabled = names if request_type == "plugin_disable" else []
    store.set(
        "plugins.enabled",
        enabled,
        scope="shared",
        target=None,
        expected_revision=store.revision,
        actor_ui_id="test",
        actor_ui_name="Test",
    )
    runtime = SimpleNamespace(
        gateway_configuration=store,
        configuration_values=SimpleNamespace(record=Mock()),
        plugins=SimpleNamespace(
            requested_plugins=tuple(enabled),
            catalog=lambda: [{"name": name, "available": True} for name in names],
        ),
    )
    actions = []

    async def write_message(_writer, message, **_kwargs):
        actions.append(("ack", message))

    async def restart():
        actions.append(("restart", None))

    monkeypatch.setattr("tfr.gateway.write_message", write_message)
    server = GatewayServer(runtime, tmp_path / "gateway.sock", application_restart_factory=restart)
    server._broadcast_configuration = AsyncMock()
    message = {
        "type": request_type,
        "protocol": PROTOCOL_VERSION,
        "request_id": str(uuid4()),
        "expected_revision": store.revision,
        "confirm": False,
    }
    change = {
        "key": "plugins.enabled",
        "value": names,
        "scope": "shared",
        "target": None,
    }
    if request_type == "config_set":
        message.update(change)
    elif request_type == "config_batch":
        message["changes"] = [{"operation": "set", **change}]
    else:
        message["name"] = "neon_melt"

    async def send():
        await server._handle_request(
            message,
            "test",
            None,
            asyncio.Lock(),
            allow_admin=True,
            ui_id=None,
            configuration_admin=True,
        )

    await send()
    assert len(actions) == 1
    assert actions[0][1]["ok"] is True
    assert actions[0][1]["result"]["restart"] == "gateway-restart"
    assert store.get("plugins.enabled", scope="shared")[1] == enabled

    actions.clear()
    message["confirm"] = True
    await send()
    assert [action for action, _ in actions] == ["ack", "restart"]
    assert actions[0][1]["ok"] is True
    assert actions[0][1]["result"]["restarting"] is True
    expected = (
        ["wax_melt"]
        if request_type == "plugin_disable"
        else (["neon_melt"] if request_type == "plugin_enable" else names)
    )
    reloaded = GatewayConfigurationStore(tmp_path / "settings", core_configuration_registry())
    assert reloaded.get("plugins.enabled", scope="shared")[1] == expected
