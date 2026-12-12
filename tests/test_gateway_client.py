from __future__ import annotations

import asyncio
import hashlib
import json
import ssl
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import trustme

from tfr.config import (
    GatewayReconnectConfig,
    MainConfig,
    PluginsConfig,
    UiConfiguration,
    UpdateConfig,
)
from tfr.configuration_values import ConfigurationValues
from tfr.core import EventBus
from tfr.core_settings import core_configuration_registry
from tfr.diagnostics import DiagnosticBuffer
from tfr.events import Actor, ActorType, CommandRequest, Direction, Event, EventKind
from tfr.gateway import EventHistory, GatewayServer
from tfr.gateway_client import (
    _RESTART_GATEWAY_ID,
    _RESTART_WORLD,
    GatewayClient,
    GatewayDisconnectedError,
    GatewayUiRuntime,
    RemoteWorldSession,
    _adopt_verified_local_connection,
    _adopt_verified_remote_connection,
    _local_configuration_needs_migration,
    _profile_schema,
    _recover_local_plugin_bootstrap,
    _retire_local_migration_sources,
    _submit_initial_migration,
    remote_speaker_effects_warning,
    run_gateway_ui,
)
from tfr.gateway_configuration import GatewayConfigurationStore
from tfr.gateway_profiles import redeem_ui_pairing
from tfr.gateway_protocol import GatewayProtocolError, event_message, read_message, write_message
from tfr.gateway_transport import (
    GatewayTLSCertificate,
    create_gateway_client_tls_context,
    create_gateway_server_tls_context,
)
from tfr.gateway_uis import UiRegistration, UiStore
from tfr.managed_updates import StagedManagedUpdate
from tfr.plugin_sources import PluginSourceFailure, PluginSourceNotice
from tfr.plugins import EffectDemo, EffectDemoSample, PluginLifecycleEvent, PluginManager
from tfr.updates import ReleaseArtifact, ReleaseManifest, UpdateResult, current_build


def make_event(sequence: int) -> Event:
    return Event(
        session_id=UUID("63f755aa-e407-4f78-ae05-f9d62c23f765"),
        world="alpha",
        connection_generation=1,
        sequence=sequence,
        direction=Direction.INBOUND,
        kind=EventKind.RAW_OUTPUT,
        canonical_text=f"line {sequence}",
        display_text=f"line {sequence}",
    )


async def test_request_consumes_pending_exception_when_socket_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = object.__new__(GatewayClient)
    client._pump = SimpleNamespace(done=lambda: False)
    client._pending = {}
    client._write_lock = asyncio.Lock()
    client.writer = object()  # type: ignore[assignment]
    loop = asyncio.get_running_loop()
    observed: list[asyncio.Future[dict[str, object] | None]] = []

    class ObservedFuture(asyncio.Future[dict[str, object] | None]):
        exception_calls = 0

        def exception(self) -> BaseException | None:
            self.exception_calls += 1
            return super().exception()

    def create_future() -> ObservedFuture:
        future = ObservedFuture()
        observed.append(future)
        return future

    error = GatewayProtocolError("Gateway update in progress; retry shortly")

    async def fail_write(*_args: object, **_kwargs: object) -> None:
        client._fail_pending(error)
        raise ConnectionResetError("Connection lost")

    monkeypatch.setattr(loop, "create_future", create_future)
    monkeypatch.setattr("tfr.gateway_client.write_message", fail_write)

    with pytest.raises(ConnectionResetError, match="Connection lost"):
        await client._request({"type": "ping"}, uuid4())

    assert len(observed) == 1
    assert observed[0].done()
    assert observed[0].exception_calls == 1  # type: ignore[attr-defined]
    assert client._pending == {}


async def test_configuration_import_can_defer_gateway_restart_to_setup() -> None:
    client = object.__new__(GatewayClient)
    client._request = AsyncMock(return_value={"applied": True})  # type: ignore[method-assign]

    await client.config_import_apply(
        {},
        expected_revision=0,
        expected_digest="a" * 64,
        confirm=True,
        defer_restart=True,
    )

    request = client._request.await_args.args[0]
    assert request["defer_restart"] is True


async def test_client_queries_and_reports_compatibility() -> None:
    client = object.__new__(GatewayClient)
    client.gateway_capabilities = ("compatibility-status-v1",)
    client._request = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            {"ready_for_cleanup": True},
            {"report": {"report_version": 1}},
        ]
    )

    assert (await client.compatibility_status())["ready_for_cleanup"] is True
    await client.report_ui_compatibility({"report_version": 1})

    assert client._request.await_args_list[0].args[0]["type"] == "compatibility_status"
    assert client._request.await_args_list[1].args[0]["type"] == "ui_compatibility_report"


async def test_live_configuration_migration_refreshes_compatibility() -> None:
    client = object.__new__(GatewayClient)
    client.gateway_capabilities = ("compatibility-status-v1",)
    client.migration_source_files = ()
    report = {"report_version": 1, "legacy_configuration_detected": False}
    client.local_compatibility_report_factory = Mock(return_value=report)
    client._request = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            {"applied": True, "revision": 2, "restarting": False},
            {"report": report},
        ]
    )

    result = await client.config_migration_apply(
        expected_revision=1,
        choices={},
        confirm=True,
    )

    assert result["applied"] is True
    assert client._request.await_args_list[0].args[0]["type"] == "config_migration_apply"
    assert client._request.await_args_list[1].args[0]["type"] == "ui_compatibility_report"
    assert client._request.await_args_list[1].args[0]["report"] == report


async def test_detected_legacy_configuration_is_submitted_automatically() -> None:
    client = SimpleNamespace(
        migration_values={"ui.theme": "high-contrast"},
        migration_source_files=("config.jsonc",),
        config_migrate=AsyncMock(return_value={"accepted": [], "conflicts": []}),
    )

    await _submit_initial_migration(client)

    client.config_migrate.assert_awaited_once_with(
        {"ui.theme": "high-contrast"},
        ("config.jsonc",),
    )
    assert client.initial_migration_preview == {"accepted": [], "conflicts": []}
    assert client.initial_migration_error is None


def test_verified_remote_connection_is_adopted_without_changing_ui_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    ui_id = UUID("ead86f89-0ca6-4247-b08a-25ef09c2703b")

    profiles = _adopt_verified_remote_connection(
        host="192.168.1.7",
        port=7347,
        tls_server_name="phrasing.tail2beeb4.ts.net",
        tls_ca=None,
        token="a" * 64,
        ui_id=ui_id,
        ui_name="phrasing · Terminal",
    )

    assert profiles is not None
    assert profiles.active is not None
    assert profiles.active.ui_id == ui_id
    assert profiles.credentials.load(profiles.active.credential_reference) == "a" * 64
    assert _profile_schema() == 1
    deployment = json.loads((tmp_path / "state/tfr/deployment.json").read_text(encoding="utf-8"))
    assert deployment == {"schema_version": 2, "profile": "remote-ui"}


def test_verified_local_connection_initializes_canonical_empty_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    socket_path = tmp_path / "gateway.sock"

    profiles = _adopt_verified_local_connection(socket_path)

    assert profiles is not None
    assert profiles.profiles() == ()
    assert _profile_schema() == 1
    deployment = json.loads((tmp_path / "state/tfr/deployment.json").read_text())
    assert deployment == {
        "schema_version": 2,
        "profile": "local-split",
        "gateway_socket": str(socket_path),
    }


def test_verified_connection_does_not_overwrite_conflicting_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    deployment = tmp_path / "state/tfr/deployment.json"
    deployment.parent.mkdir(parents=True)
    content = '{"schema_version":2,"profile":"gateway","gateway_socket":"/gateway.sock"}\n'
    deployment.write_text(content, encoding="utf-8")

    assert (
        _adopt_verified_remote_connection(
            host="192.168.1.7",
            port=7347,
            tls_server_name="gateway.example",
            tls_ca=None,
            token="a" * 64,
            ui_id=uuid4(),
            ui_name="quill · Terminal",
        )
        is None
    )
    assert deployment.read_text(encoding="utf-8") == content
    assert not (tmp_path / "state/tfr/connections/profiles.json").exists()


def test_verified_remote_connection_does_not_write_deployment_when_profile_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tfr.gateway_profiles import GatewayConnectionProfile, GatewayProfileStore

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    profiles = GatewayProfileStore()
    profiles.add(
        GatewayConnectionProfile(
            name="existing",
            host="old.example",
            port=7347,
            tls_server_name="old.example",
            tls_ca=None,
            credential_reference="credential:pending",
            ui_id=uuid4(),
            ui_name="Existing UI",
        ),
        "b" * 64,
    )

    assert (
        _adopt_verified_remote_connection(
            host="new.example",
            port=7347,
            tls_server_name="new.example",
            tls_ca=None,
            token="a" * 64,
            ui_id=uuid4(),
            ui_name="quill · Terminal",
        )
        is None
    )
    assert not (tmp_path / "state/tfr/deployment.json").exists()
    assert profiles.active is not None
    assert profiles.active.host == "old.example"


async def test_remote_ui_pairing_issues_a_persistent_client_credential(tmp_path: Path) -> None:
    ca = trustme.CA()
    certificate = ca.issue_cert("localhost")
    ca_path = tmp_path / "ca.pem"
    certificate_path = tmp_path / "gateway.pem"
    key_path = tmp_path / "gateway.key"
    ca.cert_pem.write_to_path(ca_path)
    certificate.cert_chain_pems[0].write_to_path(certificate_path)
    certificate.private_key_pem.write_to_path(key_path)
    key_path.chmod(0o600)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    ui_store = UiStore(tmp_path / "uis")
    code, _expires_at = ui_store.create_pairing_code()
    socket_path = Path("/tmp") / f"tfr-ui-pairing-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        runtime,  # type: ignore[arg-type]
        socket_path,
        tcp_host="127.0.0.1",
        tcp_port=0,
        tcp_auth_token="a" * 64,
        tcp_ssl_context=create_gateway_server_tls_context(certificate_path, key_path),
        ui_store=ui_store,
    )
    await server.start()
    port = int(server.tcp_addresses[0][1])
    ui_id = UUID("11111111-1111-4111-8111-111111111111")
    try:
        token = await asyncio.wait_for(
            redeem_ui_pairing(
                "127.0.0.1",
                port,
                code,
                ui_id,
                tls_server_name="localhost",
                tls_ca=ca_path,
            ),
            timeout=2,
        )
        client = await asyncio.wait_for(
            GatewayClient.connect_tcp(
                "127.0.0.1",
                port,
                auth_token=token,
                tls_context=create_gateway_client_tls_context(ca_path),
                server_hostname="localhost",
                client_id=ui_id,
                ui_registration=UiRegistration(
                    client_type="terminal",
                    platform="fresh-install",
                    versions={},
                    capabilities=(),
                ),
            ),
            timeout=2,
        )
        assert [session.world for session in client.sessions] == ["alpha"]
        await asyncio.wait_for(client.stop(), timeout=2)
        await client.event_bus.close()
    finally:
        await asyncio.wait_for(server.stop(), timeout=2)
        await asyncio.wait_for(history.stop(), timeout=2)


async def test_only_explicit_local_admin_client_accepts_empty_bootstrap(tmp_path: Path) -> None:
    history = EventHistory(EventBus(), {})
    history.start()
    runtime = FakeRuntime(history)
    runtime.world_descriptors = lambda: []  # type: ignore[method-assign]
    runtime.agent_descriptors = lambda: []  # type: ignore[method-assign]
    socket_path = Path("/tmp") / f"tfr-empty-bootstrap-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    try:
        with pytest.raises(GatewayProtocolError, match="contains no worlds"):
            await GatewayClient.connect(socket_path)

        client = await GatewayClient.connect(socket_path, allow_empty_worlds=True)
        assert client.sessions == []
        await client.stop()
        await client.event_bus.close()
    finally:
        await server.stop()
        await history.stop()


def test_retire_local_migration_sources_backs_up_and_rewrites_config(tmp_path: Path) -> None:
    main = tmp_path / "config.jsonc"
    auxiliary = tmp_path / "worlds.jsonc"
    main.write_text('{"plugins":{"enabled":["speaker_effects"]}}\n', encoding="utf-8")
    auxiliary.write_text('{"worlds":{}}\n', encoding="utf-8")

    backup = _retire_local_migration_sources((str(main), str(auxiliary)), 12)

    assert backup is not None and backup.is_dir()
    assert json.loads(main.read_text(encoding="utf-8")) == {"schema_version": 1}
    assert main.stat().st_mode & 0o777 == 0o600
    assert not auxiliary.exists()
    marker = json.loads(main.with_name("config.jsonc.tfr-migrated").read_text(encoding="utf-8"))
    assert marker["revision"] == 12
    assert len(marker["backups"]) == 2


def test_plugin_only_local_bootstrap_never_prompts_for_migration(tmp_path: Path) -> None:
    main = tmp_path / "config.jsonc"
    marker = tmp_path / "config.jsonc.tfr-migrated"
    main.write_text(
        '{"schema_version":1,"plugins":{"sources":[{"repo":"owner/plugins"}]}}\n',
        encoding="utf-8",
    )

    assert _local_configuration_needs_migration(main, marker) is False

    main.write_text('{"schema_version":1,"ui":{"mouse_mode":"terminal"}}\n', encoding="utf-8")
    assert _local_configuration_needs_migration(main, marker) is True

    marker.write_text("{}\n", encoding="utf-8")
    assert _local_configuration_needs_migration(main, marker) is False


def test_recover_local_plugin_sources_from_verified_migration_backup(tmp_path: Path) -> None:
    main = tmp_path / "config.jsonc"
    main.write_text('{"schema_version":1}\n', encoding="utf-8")
    backup = tmp_path / "backup.jsonc"
    backup.write_text(
        '{"plugins":{"sources":[{"repo":"owner/ui-effects"}],"state_directory":"./plugins"}}\n',
        encoding="utf-8",
    )
    marker = tmp_path / "config.jsonc.tfr-migrated"
    marker.write_text(
        json.dumps(
            {
                "revision": 12,
                "backups": [
                    {
                        "source": str(main),
                        "backup": str(backup),
                        "sha256": hashlib.sha256(backup.read_bytes()).hexdigest(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert _recover_local_plugin_bootstrap(main, marker) is True

    recovered = json.loads(main.read_text(encoding="utf-8"))
    assert recovered["plugins"] == {
        "sources": [{"repo": "owner/ui-effects"}],
        "state_directory": "./plugins",
    }


def test_recover_local_plugin_sources_from_legacy_marker_and_private_backup(
    tmp_path: Path,
) -> None:
    main = tmp_path / "config.jsonc"
    main.write_text('{"schema_version":1}\n', encoding="utf-8")
    backup_directory = tmp_path / ".tfr-migration-backups" / "20261031T000000Z-test"
    backup_directory.mkdir(parents=True)
    backup = backup_directory / "000-config.jsonc"
    backup.write_text(
        '{"plugins":{"sources":[{"repo":"owner/ui-effects"}]}}\n',
        encoding="utf-8",
    )
    marker = tmp_path / "config.jsonc.tfr-migrated"
    marker.write_text("revision 12\n", encoding="utf-8")

    assert _recover_local_plugin_bootstrap(main, marker) is True
    assert json.loads(main.read_text(encoding="utf-8"))["plugins"]["sources"] == [
        {"repo": "owner/ui-effects"}
    ]


async def test_missing_gateway_socket_reports_the_path() -> None:
    socket_path = Path("/tmp") / f"tfr-missing-{uuid4().hex[:8]}.sock"

    with pytest.raises(GatewayDisconnectedError, match=r"missing-.*\.sock.*start `tfr gateway`"):
        await GatewayClient.connect(socket_path)


async def test_client_accepts_compatible_hello_without_additive_ui_settings() -> None:
    socket_path = Path("/tmp") / f"tfr-compat-{uuid4().hex[:8]}" / "gateway.sock"
    socket_path.parent.mkdir()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await read_message(reader)
        await write_message(
            writer,
            {
                "type": "hello",
                "gateway_id": str(uuid4()),
                "client_id": str(uuid4()),
                "connection_id": str(uuid4()),
                "cursor": 0,
                "oldest_cursor": 1,
                "snapshot_count": 0,
                "history_truncated": False,
                "history_reset": False,
                "worlds": [
                    {
                        "world": "alpha",
                        "session_id": "63f755aa-e407-4f78-ae05-f9d62c23f765",
                        "state": "connected",
                        "connection_generation": 1,
                        "server": "bare",
                        "encoding": "utf-8",
                        "character": None,
                        "capabilities": {"unicode": False},
                        "aliases": [],
                        "agent": False,
                        "scrollback_lines": 100,
                        "show_nospoof_prefix": False,
                    }
                ],
                "agents": [],
                "build": current_build().as_dict(),
            },
        )
        await reader.read()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=socket_path)
    async with server:
        client = await GatewayClient.connect(socket_path)
        try:
            assert client.spellcheck_enabled is False
            assert client.speaking_streaks_enabled is True
        finally:
            await client.stop()
    socket_path.unlink()
    socket_path.parent.rmdir()


def speaker_effect_plugins(*speakers: str) -> PluginManager:
    manager = PluginManager(
        event_bus=EventBus(),
        command_bus=Mock(),
        targets={},
        scope="ui",
    )
    manager.requested_plugins = ("speaker_effects",)
    manager.config = {
        "speaker_effects": {
            "rules": [
                {"speaker": speaker, "effect": "shimmer", "color": "#ffffff"}
                for speaker in speakers
            ]
        }
    }
    return manager


def test_remote_speaker_effects_warning_lists_missing_and_configured_rules() -> None:
    warning = remote_speaker_effects_warning(
        speaker_effect_plugins("Dan", "Alice"),
        gateway_loaded=True,
        gateway_speakers=("alice",),
    )

    assert warning is not None
    assert "this remote UI's local config.jsonc" in warning
    assert "Gateway's config.jsonc" in warning
    assert "plugins.config.speaker_effects.rules[0]: Dan" in warning
    assert "The copies in this remote UI's config.jsonc are ignored." in warning
    assert "Already configured in the Gateway's config.jsonc:\n  • Alice" in warning
    assert (
        "Remove the local configuration for these speakers from this remote UI's "
        "config.jsonc; it is ignored in remote mode."
    ) in warning


def test_remote_speaker_effects_warning_says_complete_local_config_is_ignored() -> None:
    warning = remote_speaker_effects_warning(
        speaker_effect_plugins("Dan", "Alice"),
        gateway_loaded=True,
        gateway_speakers=("Alice", "Dan"),
    )

    assert warning is not None
    assert "The Gateway's config.jsonc reports effects for Dan, Alice." in warning
    assert (
        "Remove the local speaker_effects configuration from this remote UI's config.jsonc; "
        "it is ignored in remote mode."
    ) in warning


def test_remote_speaker_effects_warning_handles_gateway_without_summary() -> None:
    warning = remote_speaker_effects_warning(
        speaker_effect_plugins("Dan"),
        gateway_loaded=None,
        gateway_speakers=(),
    )

    assert warning is not None
    assert "cannot report the speaker effects configured in its config.jsonc" in warning
    assert (
        "speaker_effects configuration in this remote UI's local config.jsonc is ignored" in warning
    )


def test_client_validates_projected_effect_demos_and_speaker_summary() -> None:
    demos = GatewayClient._effect_demos(
        [
            {
                "id": "speaker:dan",
                "label": "Dan",
                "category": "speaker",
                "samples": [event_message(1, make_event(1))],
                "worlds": ["alpha"],
            }
        ]
    )

    assert demos[0].label == "Dan"
    assert demos[0].samples[0].display_text == "line 1"
    assert GatewayClient._speaker_effects({"loaded": True, "speakers": ["Dan", "Dan"]}) == (
        True,
        ("Dan",),
    )


class FakeRuntime:
    def __init__(self, history: EventHistory) -> None:
        self.gateway_id = UUID("92716400-4bb9-43d2-845f-b8a0e51c9994")
        self.history = history
        self.commands: list[CommandRequest] = []
        self.agent_controls: list[tuple[str, str]] = []
        self.aliases = ["a"]
        self.gag_revision = 0
        self.gag_patterns: list[str] = []
        self.shared_settings = {
            "spellcheck": False,
            "speaking_streaks": True,
        }
        self.native_focus: dict[str, tuple[UUID, bool]] = {}

    def report_native_ui_focus(self, connection_id: str, ui_id: UUID, focused: bool) -> None:
        self.native_focus[connection_id] = (ui_id, focused)

    def clear_native_ui_focus(self, connection_id: str) -> None:
        self.native_focus.pop(connection_id, None)

    def native_ui_focused(self) -> bool:
        return any(focused for _ui_id, focused in self.native_focus.values())

    def world_descriptors(self) -> list[dict[str, object]]:
        return [
            {
                "world": "alpha",
                "session_id": "63f755aa-e407-4f78-ae05-f9d62c23f765",
                "state": "connected",
                "connection_generation": 1,
                "server": "bare",
                "encoding": "utf-8",
                "character": "Hamilton",
                "capabilities": {"unicode": True},
                "aliases": self.aliases,
                "agent": False,
            }
        ]

    def agent_descriptors(self) -> list[dict[str, object]]:
        return [
            {
                "name": "bot",
                "world": "alpha",
                "state": "idle",
                "paused": False,
                "provider": "local",
                "endpoint": "http://localhost:11434/v1",
                "model": "example",
            }
        ]

    def session_for(self, world: str) -> SimpleNamespace:
        if world != "alpha":
            raise KeyError(world)
        return SimpleNamespace(
            session_id=UUID("63f755aa-e407-4f78-ae05-f9d62c23f765"),
            connection_generation=1,
        )

    async def manage_gag(
        self,
        world: str,
        operation: str,
        *,
        pattern: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, object]:
        if world != "alpha":
            raise ValueError("unknown world")
        if operation == "list":
            return {
                "revision": self.gag_revision,
                "patterns": list(self.gag_patterns),
                "changed": False,
            }
        if expected_revision != self.gag_revision:
            raise ValueError("stale revision")
        if operation == "add" and pattern is not None:
            self.gag_patterns.append(pattern)
        elif operation == "remove" and pattern is not None:
            self.gag_patterns.remove(pattern)
        elif operation == "reset":
            self.gag_patterns.clear()
        else:
            raise ValueError("invalid operation")
        self.gag_revision += 1
        return {
            "revision": self.gag_revision,
            "patterns": list(self.gag_patterns),
            "changed": True,
            "restart_required": False,
        }

    def shared_ui_settings(self) -> dict[str, bool]:
        return {
            "spellcheck_enabled": self.shared_settings["spellcheck"],
            "speaking_streaks_enabled": self.shared_settings["speaking_streaks"],
        }

    async def manage_shared_ui_setting(
        self,
        setting: str,
        operation: str,
        *,
        enabled: bool | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, object]:
        if operation == "set":
            if expected_revision != self.gag_revision or enabled is None:
                raise ValueError("stale revision")
            self.shared_settings[setting] = enabled
            self.gag_revision += 1
        return {
            "revision": self.gag_revision,
            "enabled": self.shared_settings[setting],
            "changed": operation == "set",
        }

    async def submit_command(
        self,
        *,
        world: str,
        text: str,
        client_id: str,
        request_id: UUID,
        sensitive: bool = False,
        actor: Actor | None = None,
        correlation_id: UUID | None = None,
        causation_id: UUID | None = None,
        expected_connection_generation: int | None = None,
        metadata: object = None,
        **_details: object,
    ) -> None:
        self.commands.append(
            CommandRequest(
                session_id=UUID("63f755aa-e407-4f78-ae05-f9d62c23f765"),
                world=world,
                actor=actor or Actor(ActorType.HUMAN, client_id),
                request_id=request_id,
                text=text,
                sensitive=sensitive,
                correlation_id=correlation_id,
                causation_id=causation_id,
                expected_connection_generation=expected_connection_generation,
                metadata=metadata if isinstance(metadata, dict) else {},
            )
        )

    async def control(self, *, world: str, action: str) -> None:
        pass

    async def agent_control(self, *, name: str, action: str) -> None:
        self.agent_controls.append((name, action))


def update_manifest() -> ReleaseManifest:
    build = current_build()
    return ReleaseManifest(
        version="1.2.3",
        tag="v1.2.3",
        commit="a" * 40,
        protocol_minimum=build.protocol,
        protocol_maximum=build.protocol,
        release_url="https://example.invalid/tfr/v1.2.3",
        artifact=ReleaseArtifact(
            url="https://example.invalid/tfr/v1.2.3/tfr.whl",
            size=1,
            sha256="b" * 64,
        ),
    )


async def test_gateway_handshake_supplies_authoritative_effect_demos_and_summary() -> None:
    class SpeakerEffects:
        def register(self, registrar: object, _config: object) -> None:
            registrar.register_effect_demo(  # type: ignore[attr-defined]
                EffectDemo(
                    id="speaker:dan",
                    label="Dan",
                    category="speaker",
                    samples=(EffectDemoSample(EventKind.SAY, 'Dan says, "Gateway preview."'),),
                )
            )

    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    runtime.plugins = await PluginManager.load(
        enabled=("speaker_effects",),
        config={
            "speaker_effects": {
                "rules": [{"speaker": "Dan", "effect": "shimmer", "color": "#ffffff"}]
            }
        },
        event_bus=bus,
        command_bus=Mock(),
        targets={},
        discovered=(SimpleNamespace(name="speaker_effects", load=lambda: SpeakerEffects()),),
        scope="gateway",
    )
    socket_path = Path("/tmp") / f"tfr-effects-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    try:
        assert client.gateway_speaker_effects_loaded is True
        assert client.gateway_speaker_effects == ("Dan",)
        assert client.effect_demos[0].label == "Dan"
        assert client.effect_demos[0].samples[0].display_text == 'Dan says, "Gateway preview."'
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
        socket_path.parent.rmdir()


async def test_native_ui_registration_reuses_gateway_record(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    runtime.configuration_values = ConfigurationValues(core_configuration_registry())
    ui_store = UiStore(tmp_path / "gateway-state")
    socket_path = Path("/tmp") / f"tfr-ui-registration-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path, ui_store=ui_store)  # type: ignore[arg-type]
    await server.start()
    with pytest.raises(GatewayProtocolError, match="invalid UI registration"):
        await GatewayClient.connect(
            socket_path,
            client_id=UUID("33333333-3333-4333-8333-333333333333"),
            ui_registration=UiRegistration(
                client_type="browser",
                platform="hostile-client",
                versions=(),
                capabilities=(),
            ),
        )
    assert ui_store.records() == ()
    ui_id = UUID("11111111-1111-4111-8111-111111111111")
    registration = UiRegistration(
        client_type="terminal",
        platform="office-mac",
        versions=(("protocol", "2"), ("tfr", "0.1.67")),
        capabilities=("color", "timeline"),
    )
    first = await GatewayClient.connect(
        socket_path,
        client_id=ui_id,
        ui_registration=registration,
    )
    first.start()
    try:
        assert first.ui_record is not None
        assert first.ui_record.display_name == "office-mac · Terminal"
        summary = await first.config_summary()
        assert summary["setting_count"] > 50  # type: ignore[operator]
        assert "values" not in summary
        secrets = await first.config_list("secret")
        assert secrets
        assert all(setting["scope"] == "secret" for setting in secrets)
        assert all("default" not in setting for setting in secrets)
        with pytest.raises(ValueError, match="unknown configuration category or scope"):
            await first.config_list("missing")
        shown_setting = await first.config_show("ui.mouse_mode", ui="OFFICE-MAC · TERMINAL")
        assert shown_setting["value"] == "tfr"
        assert shown_setting["source"] == "default"
        assert shown_setting["ui"] == {
            "id": str(ui_id),
            "name": "office-mac · Terminal",
        }
        shown_current = await first.config_show("ui.mouse_mode")
        assert shown_current["ui"] == shown_setting["ui"]
        secret_setting = await first.config_show("worlds.alpha.login.password")
        assert secret_setting["value"] is None
        assert secret_setting["sensitive"] is True
        assert "default" not in secret_setting
        with pytest.raises(ValueError, match="unknown UI"):
            await first.config_show("ui.mouse_mode", ui="missing")
        with pytest.raises(
            ValueError,
            match=r"Did you mean: ui\.mouse_mode.*Use /config list ui",
        ):
            await first.config_show("ui.mouse_mod")
        listed = await first.list_uis()
        assert len(listed) == 1
        assert listed[0]["ui_id"] == str(ui_id)
        assert listed[0]["display_name"] == "office-mac · Terminal"
        assert listed[0]["client_type"] == "terminal"
        shown = await first.show_ui("OFFICE-MAC · TERMINAL")
        assert shown["ui_id"] == str(ui_id)
        assert shown["versions"] == {"protocol": "2", "tfr": "0.1.67"}
        assert shown["capabilities"] == ["color", "timeline"]
        with pytest.raises(ValueError, match="unknown UI"):
            await first.show_ui("missing · Terminal")
        renamed = await first.rename_ui("Writing desk")
        assert renamed["display_name"] == "Writing desk"
        assert first.ui_record is not None
        assert first.ui_record.display_name == "Writing desk"
        assert ui_store.get(ui_id) == first.ui_record
        pwa = await ui_store.register(
            ui_id=UUID("22222222-2222-4222-8222-222222222222"),
            client_type="pwa",
            platform="Chris iPhone",
            versions={"web_protocol": "1"},
            capabilities=[],
        )
        admin_renamed = await first.rename_other_ui(pwa.display_name, "Chris phone")
        assert admin_renamed["ui_id"] == str(pwa.ui_id)
        assert admin_renamed["display_name"] == "Chris phone"
        assert first.ui_record.display_name == "Writing desk"
        with pytest.raises(ValueError, match="explicit confirmation"):
            await first.forget_ui("Chris phone", confirm=False)
        forgotten = await first.forget_ui("Chris phone", confirm=True)
        assert forgotten["ui_id"] == str(pwa.ui_id)
        assert ui_store.get(pwa.ui_id) is None
    finally:
        await first.stop()

    unregistered = await GatewayClient.connect(socket_path)
    unregistered.start()
    try:
        with pytest.raises(ValueError, match="current UI identity is unavailable"):
            await unregistered.rename_ui("Not allowed")
    finally:
        await unregistered.stop()

    second = await GatewayClient.connect(
        socket_path,
        client_id=ui_id,
        ui_registration=UiRegistration(
            client_type="terminal",
            platform="renamed-host",
            versions=(("protocol", "2"), ("tfr", "0.1.68")),
            capabilities=("color",),
        ),
    )
    try:
        assert second.ui_record is not None
        assert second.ui_record.ui_id == ui_id
        assert second.ui_record.display_name == "Writing desk"
        assert second.ui_record.platform == "renamed-host"
        assert UiStore(tmp_path / "gateway-state").get(ui_id) == second.ui_record
    finally:
        await second.stop()
        await server.stop()
        await history.stop()
        await bus.close()
        socket_path.parent.rmdir()


async def test_coordinated_update_prepares_and_commits_every_connected_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    manifest = update_manifest()
    runtime.update_checker = SimpleNamespace(
        config=UpdateConfig(),
        check=AsyncMock(return_value=UpdateResult(checked_at=None, manifest=manifest)),
    )
    staged = StagedManagedUpdate(
        release_id=f"1.2.3+stable.{'a' * 40}",
        version=manifest.version,
        commit=manifest.commit,
        release_url=manifest.release_url,
        manifest=manifest,
    )
    monkeypatch.setattr("tfr.gateway_client.managed_restart_command", lambda _args: ["tfr"])
    stage = AsyncMock(return_value=staged)
    activate = Mock()
    monkeypatch.setattr("tfr.gateway.stage_managed_update", stage)
    monkeypatch.setattr("tfr.gateway.activate_managed_update", activate)
    socket_path = Path("/tmp") / f"tfr-update-{uuid4().hex[:8]}" / "gateway.sock"
    notices: list[str] = []

    async def notice(message: str) -> None:
        notices.append(message)

    server = GatewayServer(  # type: ignore[arg-type]
        runtime,
        socket_path,
        ui_store=UiStore(tmp_path / "gateway-state"),
        update_notice=notice,
    )
    await server.start()
    clients = [
        await GatewayClient.connect(
            socket_path,
            client_id=UUID("11111111-1111-4111-8111-111111111111"),
            ui_registration=UiRegistration(
                client_type="terminal",
                platform="office-one",
                versions=(("tfr", "0.1.67"),),
                capabilities=(),
            ),
        ),
        await GatewayClient.connect(
            socket_path,
            client_id=UUID("22222222-2222-4222-8222-222222222222"),
            ui_registration=UiRegistration(
                client_type="terminal",
                platform="office-two",
                versions=(("tfr", "0.1.67"),),
                capabilities=(),
            ),
        ),
    ]
    events: list[tuple[int, str]] = []
    for index, client in enumerate(clients):

        async def prepare(
            _manifest: object,
            _force: bool,
            client_index: int = index,
        ) -> dict[str, object]:
            events.append((client_index, "prepare"))
            return {"version": manifest.version, "commit": manifest.commit}

        async def commit(_release_id: str, client_index: int = index) -> None:
            events.append((client_index, "commit"))

        client.update_prepare_handler = prepare
        client.update_commit_handler = commit
        client.start()
    try:
        result = await clients[0].update()
        await asyncio.wait_for(server.wait_update_restart(), timeout=1)
        assert result == {
            "updated": True,
            "version": manifest.version,
            "commit": manifest.commit,
            "release_url": manifest.release_url,
            "restart_required": True,
        }
        assert events.count((0, "prepare")) == 1
        assert events.count((1, "prepare")) == 1
        assert events.count((0, "commit")) == 1
        assert events.count((1, "commit")) == 1
        assert max(events.index((0, "prepare")), events.index((1, "prepare"))) < min(
            events.index((0, "commit")), events.index((1, "commit"))
        )
        assert any(
            "office-one · Terminal" in message and "office-two · Terminal" in message
            for message in notices
        )
        stage.assert_awaited_once()
        activate.assert_called_once_with(staged.release_id)
    finally:
        await asyncio.gather(*(client.stop() for client in clients))
        await server.stop()
        await history.stop()
        await bus.close()


async def test_configuration_status_reports_named_ui_convergence(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    runtime.configuration_values = ConfigurationValues(core_configuration_registry())
    runtime.managed_settings = SimpleNamespace(revision=4)
    ui_store = UiStore(tmp_path / "gateway-state")
    for ui_id, platform, revision in (
        ("11111111-1111-4111-8111-111111111111", "current", 4),
        ("22222222-2222-4222-8222-222222222222", "behind", 2),
        ("33333333-3333-4333-8333-333333333333", "ahead", 5),
        ("44444444-4444-4444-8444-444444444444", "unknown", None),
    ):
        await ui_store.register(
            ui_id=UUID(ui_id),
            client_type="terminal",
            platform=platform,
            versions={},
            capabilities=[],
            applied_config_revision=revision,
        )
    socket_path = Path("/tmp") / f"tfr-config-status-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(  # type: ignore[arg-type]
        runtime,
        socket_path,
        ui_store=ui_store,
    )
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        status = await client.config_status()

        assert status["revision"] == 4
        assert status["counts"] == {
            "current": 1,
            "behind": 1,
            "ahead": 1,
            "unreported": 1,
        }
        assert [item["convergence"] for item in status["uis"]] == [
            "ahead",
            "behind",
            "current",
            "unreported",
        ]
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
        socket_path.parent.rmdir()


async def test_gateway_configuration_mutation_preview_history_and_undo(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    registry = core_configuration_registry()
    runtime.configuration_values = ConfigurationValues(registry)
    runtime.gateway_configuration = GatewayConfigurationStore(tmp_path / "gateway-state", registry)
    runtime.plugins = SimpleNamespace(
        diagnostics=DiagnosticBuffer(),
        validate_speaker_effects=AsyncMock(),
        reconfigure_speaker_effects=AsyncMock(),
    )
    ui_store = UiStore(tmp_path / "ui-state")
    ui_id = UUID("11111111-1111-4111-8111-111111111111")
    socket_path = Path("/tmp") / f"tfr-config-mutation-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path, ui_store=ui_store)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(
        socket_path,
        client_id=ui_id,
        ui_registration=UiRegistration(
            client_type="terminal",
            platform="office",
            versions={},
            capabilities=(),
        ),
    )
    client.start()
    try:
        preview = await client.config_mutate(
            "set",
            "ui.spellcheck.enabled",
            value=True,
            scope="shared",
            target=None,
            expected_revision=0,
            confirm=False,
        )
        assert preview["requires_confirmation"] is True
        assert preview["restart"] == "live"
        assert runtime.gateway_configuration.revision == 0

        committed = await client.config_mutate(
            "set",
            "ui.spellcheck.enabled",
            value=True,
            scope="shared",
            target=None,
            expected_revision=0,
            confirm=True,
        )
        assert committed["revision"] == 1
        assert (await client.config_show("ui.spellcheck.enabled"))["value"] is True
        runtime.plugins.validate_speaker_effects.side_effect = ValueError("invalid fixture rules")
        with pytest.raises(ValueError, match="invalid fixture rules"):
            await client.config_mutate(
                "set",
                "plugins.config.speaker_effects.rules",
                value=[{"speaker": "Alice", "effect": "shimmer", "color": "#5f87ff"}],
                scope="plugin",
                target="speaker_effects",
                expected_revision=1,
                confirm=True,
            )
        assert runtime.gateway_configuration.revision == 1
        runtime.plugins.validate_speaker_effects.side_effect = None
        with pytest.raises(ValueError, match="revision is 1, not 0"):
            await client.config_mutate(
                "set",
                "ui.speaking_streaks.enabled",
                value=False,
                scope="shared",
                target=None,
                expected_revision=0,
                confirm=True,
            )
        diagnostic = runtime.plugins.diagnostics.entries()[-1]
        assert diagnostic.component == "configuration"
        assert diagnostic.code == "request_failed"
        assert diagnostic.operation == "config_set"
        assert diagnostic.event_id is not None
        assert "revision 1->1" in diagnostic.message
        assert "committed=False" in diagnostic.message

        changes = await client.config_changes()
        assert changes["changes"][0]["actor_ui_name"] == "office · Terminal"
        undo_preview = await client.config_undo(expected_revision=1, confirm=False)
        assert undo_preview["requires_confirmation"] is True
        undone = await client.config_undo(expected_revision=1, confirm=True)
        assert undone["revision"] == 2
        shown = await client.config_show("ui.spellcheck.enabled")
        assert shown["value"] is False
        assert shown["source"] == "default"

        batch_changes = [
            {
                "operation": "set",
                "key": "ui.spellcheck.enabled",
                "value": True,
                "scope": "shared",
                "target": None,
            },
            {
                "operation": "set",
                "key": "ui.show_nospoof_prefix",
                "value": True,
                "scope": "shared",
                "target": None,
            },
        ]
        batch_preview = await client.config_batch(batch_changes, expected_revision=2, confirm=False)
        assert batch_preview["requires_confirmation"] is True
        assert len(batch_preview["changes"]) == 2
        batch = await client.config_batch(batch_changes, expected_revision=2, confirm=True)
        assert batch["revision"] == 3
        assert (await client.config_show("ui.spellcheck.enabled"))["value"] is True
        assert (await client.config_show("ui.show_nospoof_prefix"))["value"] is True
        batch_undo = await client.config_undo(expected_revision=3, confirm=True)
        assert batch_undo["key"] == "batch"
        assert (await client.config_show("ui.spellcheck.enabled"))["value"] is False
        assert (await client.config_show("ui.show_nospoof_prefix"))["value"] is False

        recall = await client.config_mutate(
            "set",
            "recall.enabled",
            value=True,
            scope="gateway",
            target=None,
            expected_revision=4,
            confirm=True,
        )
        assert recall["restart"] == "gateway-restart"
        assert recall["restarting"] is True
        assert "no worlds permit recall" in str(recall["warning"])
        await asyncio.wait_for(server.wait_application_restart(), timeout=1)
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
        socket_path.parent.rmdir()


async def test_candidate_force_update_stages_every_host_from_local_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    manifest = replace(
        update_manifest(),
        tag="v1.2.3-candidate.1",
        channel="candidate",
    )
    runtime.build = type(current_build())(
        manifest.version, manifest.commit, manifest.protocol_minimum
    )
    runtime.update_checker = SimpleNamespace(
        config=UpdateConfig(channel="candidate"),
        check=AsyncMock(return_value=UpdateResult(checked_at=None, manifest=manifest)),
    )
    staged = StagedManagedUpdate(
        release_id=f"1.2.3+stable.{manifest.commit}",
        version=manifest.version,
        commit=manifest.commit,
        release_url=manifest.release_url,
        manifest=manifest,
    )
    stage = AsyncMock(return_value=staged)
    monkeypatch.setattr("tfr.gateway.stage_managed_update", stage)
    monkeypatch.setattr("tfr.gateway.activate_managed_update", Mock())
    monkeypatch.setattr("tfr.gateway_client.managed_restart_command", lambda _args: ["tfr"])
    socket_path = Path("/tmp") / f"tfr-force-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    prepared: list[tuple[object, bool]] = []

    async def prepare(value: object, force: bool) -> dict[str, object]:
        prepared.append((value, force))
        return {"version": manifest.version, "commit": manifest.commit}

    client.update_prepare_handler = prepare
    client.update_commit_handler = AsyncMock()
    client.start()
    try:
        result = await client.update(force=True)
        await asyncio.wait_for(server.wait_update_restart(), timeout=1)

        assert result["updated"] is True
        assert prepared == [(None, True)]
        stage.assert_awaited_once_with(
            runtime.update_checker.config,
            expected_manifest=None,
        )
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()


async def test_gateway_rejects_force_update_on_stable_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    runtime.update_checker = SimpleNamespace(
        config=UpdateConfig(),
        check=AsyncMock(return_value=UpdateResult(checked_at=None, manifest=update_manifest())),
    )
    stage = AsyncMock()
    monkeypatch.setattr("tfr.gateway.stage_managed_update", stage)
    socket_path = Path("/tmp") / f"tfr-force-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        with pytest.raises(ValueError, match="candidate channel"):
            await client.update(force=True)
        stage.assert_not_awaited()
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()


async def test_coordinated_update_rejects_an_unmanaged_connected_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    runtime.update_checker = SimpleNamespace(
        config=UpdateConfig(),
        check=AsyncMock(return_value=UpdateResult(checked_at=None, manifest=update_manifest())),
    )
    socket_path = Path("/tmp") / f"tfr-update-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    unmanaged = await GatewayClient.connect(socket_path)
    monkeypatch.setattr("tfr.gateway_client.managed_restart_command", lambda _args: ["tfr"])
    managed = await GatewayClient.connect(socket_path)
    stage = AsyncMock()
    monkeypatch.setattr("tfr.gateway.stage_managed_update", stage)
    unmanaged.start()
    managed.start()
    try:
        with pytest.raises(ValueError, match="all connected native UIs must support"):
            await managed.update()
        stage.assert_not_awaited()
    finally:
        await managed.stop()
        await unmanaged.stop()
        await server.stop()
        await history.stop()
        await bus.close()


async def test_client_receives_snapshot_live_events_and_command_acks() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    await bus.publish(make_event(0))
    await history.flush()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    queue = client.event_bus.subscribe()
    client.start()
    try:
        assert [event.canonical_text for event in client.initial_events] == ["line 0"]
        assert client.gateway_build is not None
        assert client.gateway_build.version == current_build().version
        assert client.gateway_build.protocol == 2
        assert client.sessions[0].config.aliases == ("a",)
        await bus.publish(make_event(1))
        received = await asyncio.wait_for(queue.get(), timeout=1)
        assert received.canonical_text == "line 1"

        request = CommandRequest(
            session_id=client.sessions[0].session_id,
            world="alpha",
            actor=Actor(ActorType.HUMAN, "operator"),
            text="look",
        )
        await asyncio.wait_for(client.command_bus.submit(request), timeout=1)
        assert runtime.commands[0].text == "look"
        assert runtime.commands[0].request_id == request.request_id

        correlation_id = uuid4()
        causation_id = uuid4()
        plugin_request = CommandRequest(
            session_id=client.sessions[0].session_id,
            world="alpha",
            actor=Actor(ActorType.PLUGIN, "cat"),
            text="@emit test",
            sensitive=True,
            correlation_id=correlation_id,
            causation_id=causation_id,
            metadata={"line": 1},
        )
        await asyncio.wait_for(client.command_bus.submit(plugin_request), timeout=1)
        restored = runtime.commands[1]
        assert restored.actor == plugin_request.actor
        assert restored.sensitive is True
        assert restored.correlation_id == correlation_id
        assert restored.causation_id == causation_id
        assert restored.metadata["line"] == 1

        assert client.agents is not None
        assert client.agents.for_world("alpha") is not None
        assert await client.agents.pause("bot") is True
        assert runtime.agent_controls == [("bot", "pause")]
        assert client.agents.controllers["bot"].paused is True
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()


async def test_client_accepts_intentional_projection_cursor_gaps() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10}, projection_filter=lambda event: event.sequence != 1)
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-gap-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    queue = client.event_bus.subscribe()
    client.start()
    try:
        await bus.publish(make_event(0))
        first = await asyncio.wait_for(queue.get(), timeout=1)
        assert first.canonical_text == "line 0"
        await bus.publish(make_event(1))
        await bus.publish(make_event(2))
        shown = await asyncio.wait_for(queue.get(), timeout=1)
        assert shown.canonical_text == "line 2"
        assert client.cursor == 3
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_native_client_manages_gateway_gag_settings() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-gag-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        listed = await client.manage_gag("alpha", "list")
        assert listed == {"revision": 0, "patterns": [], "changed": False}
        added = await client.manage_gag("alpha", "add", pattern="^bing", expected_revision=0)
        assert added["patterns"] == ["^bing"]
        assert added["revision"] == 1
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_native_client_receives_and_manages_shared_ui_settings() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-ui-settings-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    observer = await GatewayClient.connect(socket_path)
    client.start()
    observer.start()
    updates: list[tuple[bool, bool]] = []
    observer.ui_settings_handler = lambda spellcheck, streaks: updates.append((spellcheck, streaks))
    try:
        assert client.spellcheck_enabled is False
        assert client.speaking_streaks_enabled is True
        current = await client.manage_shared_ui_setting("spellcheck", "get")
        changed = await client.manage_shared_ui_setting(
            "spellcheck",
            "set",
            enabled=True,
            expected_revision=current["revision"],
        )
        assert changed == {"revision": 1, "enabled": True, "changed": True}
        await asyncio.sleep(0)
        assert updates == [(True, True)]
        assert observer.spellcheck_enabled is True
    finally:
        await observer.stop()
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_new_ui_can_rebuild_display_from_retained_gateway_history() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    await bus.publish(make_event(0))
    await bus.publish(make_event(1))
    await history.flush()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()

    client = await GatewayClient.connect(socket_path, after_cursor=None)
    try:
        assert [event.canonical_text for event in client.initial_events] == ["line 0", "line 1"]
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_gateway_rejects_update_gated_client_during_handshake() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-update-gate-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    server._accepting_update_participants = False

    try:
        with pytest.raises(GatewayProtocolError, match="Gateway update in progress"):
            await GatewayClient.connect(socket_path)
        assert server._update_participants == {}
    finally:
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_coordinated_update_does_nothing_when_everything_is_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    build = current_build()
    manifest = ReleaseManifest(
        version=build.version,
        tag=f"v{build.version}",
        commit=build.commit or "a" * 40,
        protocol_minimum=build.protocol,
        protocol_maximum=build.protocol,
        release_url=f"https://example.invalid/tfr/v{build.version}",
        artifact=ReleaseArtifact(
            url=f"https://example.invalid/tfr/v{build.version}/tfr.whl",
            size=1,
            sha256="b" * 64,
        ),
    )
    runtime.build = build
    runtime.update_checker = SimpleNamespace(
        config=UpdateConfig(),
        check=AsyncMock(return_value=UpdateResult(checked_at=None, manifest=manifest)),
    )
    runtime.plugin_update_checker = SimpleNamespace(
        stable_auto_update_available=AsyncMock(return_value=False)
    )
    stage = AsyncMock()
    activate = Mock()
    monkeypatch.setattr("tfr.gateway.stage_managed_update", stage)
    monkeypatch.setattr("tfr.gateway.activate_managed_update", activate)
    monkeypatch.setattr("tfr.gateway_client.managed_restart_command", lambda _args: ["tfr"])
    socket_path = Path("/tmp") / f"tfr-update-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    check = AsyncMock(return_value={"available": False})
    client.update_check_handler = check
    client.start()
    try:
        assert await client.update() == {"updated": False}
        check.assert_awaited_once_with()
        stage.assert_not_awaited()
        activate.assert_not_called()
        assert not server._update_restart.is_set()
        assert server._accepting_update_participants is True
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()


async def test_reconnected_outdated_ui_updates_without_restarting_current_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    manifest = update_manifest()
    current = current_build()
    runtime.build = type(current)(manifest.version, manifest.commit, current.protocol)
    runtime.update_checker = SimpleNamespace(
        config=UpdateConfig(),
        check=AsyncMock(return_value=UpdateResult(checked_at=None, manifest=manifest)),
    )
    runtime.plugin_update_checker = SimpleNamespace(
        stable_auto_update_available=AsyncMock(return_value=False)
    )
    staged = StagedManagedUpdate(
        release_id=f"{manifest.version}+stable.{manifest.commit}",
        version=manifest.version,
        commit=manifest.commit,
        release_url=manifest.release_url,
        manifest=manifest,
    )
    stage = AsyncMock(return_value=staged)
    activate = Mock()
    monkeypatch.setattr("tfr.gateway.stage_managed_update", stage)
    monkeypatch.setattr("tfr.gateway.activate_managed_update", activate)
    monkeypatch.setattr("tfr.gateway_client.managed_restart_command", lambda _args: ["tfr"])
    socket_path = Path("/tmp") / f"tfr-update-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()

    builds = iter(
        (
            runtime.build,
            type(current)("1.2.2", "c" * 40, current.protocol),
            type(current)("1.2.2", "c" * 40, current.protocol),
        )
    )
    monkeypatch.setattr("tfr.gateway_client.current_build", lambda: next(builds))
    current_client = await GatewayClient.connect(socket_path)
    outdated_client = await GatewayClient.connect(socket_path)
    current_prepare = AsyncMock()
    current_commit = AsyncMock()
    outdated_prepare = AsyncMock(
        return_value={"version": manifest.version, "commit": manifest.commit}
    )
    committed = asyncio.Event()

    async def commit_outdated(_release_id: str) -> None:
        committed.set()

    current_client.update_check_handler = AsyncMock(return_value={"available": False})
    current_client.update_prepare_handler = current_prepare
    current_client.update_commit_handler = current_commit
    outdated_client.update_prepare_handler = outdated_prepare
    outdated_client.update_commit_handler = commit_outdated
    current_client.start()
    outdated_client.start()
    try:
        await outdated_client.stop()
        await _wait_until(lambda: len(server._update_participants) == 1)

        assert await current_client.update() == {"updated": False}
        outdated_prepare.assert_not_awaited()
        stage.assert_not_awaited()
        activate.assert_not_called()

        await outdated_client.reconnect()
        await _wait_until(lambda: len(server._update_participants) == 2)
        result = await outdated_client.update()
        await asyncio.wait_for(committed.wait(), timeout=1)
        await _wait_until(lambda: server._accepting_update_participants)

        assert result["updated"] is True
        assert result["restart_required"] is True
        current_prepare.assert_not_awaited()
        current_commit.assert_not_awaited()
        outdated_prepare.assert_awaited_once()
        activate.assert_not_called()
        assert not server._update_restart.is_set()
    finally:
        await current_client.stop()
        await outdated_client.stop()
        await server.stop()
        await history.stop()
        await bus.close()


async def test_gateway_only_update_does_not_restart_current_ui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    manifest = update_manifest()
    current = current_build()
    runtime.build = current
    runtime.update_checker = SimpleNamespace(
        config=UpdateConfig(),
        check=AsyncMock(return_value=UpdateResult(checked_at=None, manifest=manifest)),
    )
    runtime.plugin_update_checker = SimpleNamespace(
        stable_auto_update_available=AsyncMock(return_value=False)
    )
    staged = StagedManagedUpdate(
        release_id=f"{manifest.version}+stable.{manifest.commit}",
        version=manifest.version,
        commit=manifest.commit,
        release_url=manifest.release_url,
        manifest=manifest,
    )
    stage = AsyncMock(return_value=staged)
    activate = Mock()
    monkeypatch.setattr("tfr.gateway.stage_managed_update", stage)
    monkeypatch.setattr("tfr.gateway.activate_managed_update", activate)
    monkeypatch.setattr(
        "tfr.gateway_client.current_build",
        lambda: type(current)(manifest.version, manifest.commit, current.protocol),
    )
    socket_path = Path("/tmp") / f"tfr-update-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    prepare = AsyncMock()
    commit = AsyncMock()
    client.update_check_handler = AsyncMock(return_value={"available": False})
    client.update_prepare_handler = prepare
    client.update_commit_handler = commit
    client.start()
    try:
        result = await client.update()
        await asyncio.wait_for(server.wait_update_restart(), timeout=1)

        assert result["updated"] is True
        assert result["restart_required"] is False
        prepare.assert_not_awaited()
        commit.assert_not_awaited()
        stage.assert_awaited_once()
        activate.assert_called_once_with(staged.release_id)
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()


async def test_coordinated_update_runs_for_a_stable_auto_plugin_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    build = current_build()
    manifest = ReleaseManifest(
        version=build.version,
        tag=f"v{build.version}",
        commit=build.commit or "a" * 40,
        protocol_minimum=build.protocol,
        protocol_maximum=build.protocol,
        release_url=f"https://example.invalid/tfr/v{build.version}",
        artifact=ReleaseArtifact(
            url=f"https://example.invalid/tfr/v{build.version}/tfr.whl",
            size=1,
            sha256="b" * 64,
        ),
    )
    runtime.build = build
    runtime.update_checker = SimpleNamespace(
        config=UpdateConfig(),
        check=AsyncMock(return_value=UpdateResult(checked_at=None, manifest=manifest)),
    )
    runtime.plugin_update_checker = SimpleNamespace(
        stable_auto_update_available=AsyncMock(return_value=False)
    )
    staged = StagedManagedUpdate(
        release_id=f"{build.version}+stable.{manifest.commit}",
        version=manifest.version,
        commit=manifest.commit,
        release_url=manifest.release_url,
        manifest=manifest,
    )
    stage = AsyncMock(return_value=staged)
    activate = Mock()
    monkeypatch.setattr("tfr.gateway.stage_managed_update", stage)
    monkeypatch.setattr("tfr.gateway.activate_managed_update", activate)
    monkeypatch.setattr("tfr.gateway_client.managed_restart_command", lambda _args: ["tfr"])
    socket_path = Path("/tmp") / f"tfr-update-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.update_check_handler = AsyncMock(return_value={"available": True})
    client.update_prepare_handler = AsyncMock(
        return_value={"version": manifest.version, "commit": manifest.commit}
    )
    client.update_commit_handler = AsyncMock()
    client.start()
    try:
        result = await client.update()
        await _wait_until(lambda: client.update_commit_handler.await_count == 1)
        await _wait_until(lambda: server._accepting_update_participants)
        assert result["updated"] is True
        assert result["restart_required"] is True
        stage.assert_awaited_once_with(
            runtime.update_checker.config,
            expected_manifest=manifest,
        )
        activate.assert_not_called()
        assert not server._update_restart.is_set()
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()


def test_remote_world_session_defaults_new_fields_for_older_gateways() -> None:
    descriptor = FakeRuntime(SimpleNamespace()).world_descriptors()[0]  # type: ignore[arg-type]
    descriptor.pop("aliases")
    descriptor.pop("capabilities")
    descriptor.pop("character")

    session = RemoteWorldSession(
        SimpleNamespace(),  # type: ignore[arg-type]
        descriptor,
        show_nospoof_prefix=False,
    )

    assert session.config.aliases == ()
    assert session.config.capabilities.unicode is False
    assert session.character_name is None


def test_remote_world_session_retains_non_secret_character_name() -> None:
    descriptor = FakeRuntime(SimpleNamespace()).world_descriptors()[0]  # type: ignore[arg-type]

    session = RemoteWorldSession(
        SimpleNamespace(),  # type: ignore[arg-type]
        descriptor,
        show_nospoof_prefix=False,
    )

    assert session.character_name == "Hamilton"
    assert "password" not in descriptor


def test_remote_world_session_rejects_invalid_character_name() -> None:
    descriptor = FakeRuntime(SimpleNamespace()).world_descriptors()[0]  # type: ignore[arg-type]
    descriptor["character"] = ""

    with pytest.raises(ValueError, match="character must be a non-empty string or null"):
        RemoteWorldSession(
            SimpleNamespace(),  # type: ignore[arg-type]
            descriptor,
            show_nospoof_prefix=False,
        )


def test_remote_world_session_rejects_invalid_capabilities() -> None:
    descriptor = FakeRuntime(SimpleNamespace()).world_descriptors()[0]  # type: ignore[arg-type]
    descriptor["capabilities"] = {"unicode": "yes"}

    with pytest.raises(ValueError, match="capabilities.unicode must be a boolean"):
        RemoteWorldSession(
            SimpleNamespace(),  # type: ignore[arg-type]
            descriptor,
            show_nospoof_prefix=False,
        )


async def test_client_reconnects_and_restores_only_missed_events() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    await bus.publish(make_event(0))
    await history.flush()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    queue = client.event_bus.subscribe()
    client.start()
    try:
        await client.stop()
        await bus.publish(make_event(1))
        await history.flush()

        restored = await client.reconnect()

        assert restored == 1
        assert (await asyncio.wait_for(queue.get(), timeout=1)).canonical_text == "line 1"
        await bus.publish(make_event(2))
        assert (await asyncio.wait_for(queue.get(), timeout=1)).canonical_text == "line 2"
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_client_reconnect_requires_reload_after_gateway_restart() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        await client.stop()
        runtime.gateway_id = uuid4()

        with pytest.raises(GatewayDisconnectedError, match=r"use /reload"):
            await client.reconnect()
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_client_reconnect_accepts_compatible_gateway_generation_reset() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    replacement_gateway = uuid4()
    try:
        await client.stop()
        runtime.gateway_id = replacement_gateway

        restored = await client.reconnect(allow_generation_reset=True)

        assert restored >= 0
        assert client.gateway_id == replacement_gateway
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_client_reconnect_requires_reload_when_world_aliases_change() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        await client.stop()
        runtime.aliases = ["changed"]

        with pytest.raises(GatewayDisconnectedError, match=r"use /reload"):
            await client.reconnect()
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_owner_client_can_request_gateway_application_restart() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-restart-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        assert await client.restart_gateway() == {"restarting": True}
        await asyncio.wait_for(server.wait_application_restart(), timeout=1)
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()


async def test_owner_restart_hands_off_to_connector_supervisor() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    handoff = AsyncMock()
    socket_path = Path("/tmp") / f"tfr-restart-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        runtime,
        socket_path,
        application_restart_factory=handoff,  # type: ignore[arg-type]
    )
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        assert await client.restart_gateway() == {"restarting": True}
        handoff.assert_awaited_once_with()
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()


async def test_ping_and_verify_connection_confirm_a_live_gateway() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        await asyncio.wait_for(client.ping(), timeout=1)
        assert await client.verify_connection(timeout=1) is True
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_registered_native_ui_reports_focus_and_disconnect_clears_it(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-focus-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        runtime,
        socket_path,
        ui_store=UiStore(tmp_path / "gateway-state"),  # type: ignore[arg-type]
    )
    await server.start()
    client = await GatewayClient.connect(
        socket_path,
        client_id=UUID("11111111-1111-4111-8111-111111111111"),
        ui_registration=UiRegistration(
            client_type="terminal",
            platform="office-mac",
            versions=(("protocol", "2"),),
            capabilities=(),
        ),
    )
    client.start()
    try:
        await client.report_focus(True)
        assert runtime.native_ui_focused() is True
        await client.report_focus(False)
        assert runtime.native_ui_focused() is False
        await client.report_focus(True)
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    assert runtime.native_ui_focused() is False
    socket_path.parent.rmdir()


async def test_verify_connection_returns_false_once_the_client_is_stopped() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        await client.stop()
        assert await client.verify_connection(timeout=1) is False
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def make_plugin_manager(client: GatewayClient) -> PluginManager:
    return await PluginManager.load(
        enabled=(),
        config={},
        event_bus=client.event_bus,
        command_bus=client.command_bus,  # type: ignore[arg-type]
        targets={session.world: session.session_id for session in client.sessions},
        scope="ui",
    )


async def test_gateway_ui_runtime_clears_update_transaction_without_local_restart() -> None:
    client = SimpleNamespace(
        update=AsyncMock(return_value={"updated": True, "restart_required": False}),
        event_bus=SimpleNamespace(add_processor=lambda _processor: None),
    )
    runtime = GatewayUiRuntime(
        client,  # type: ignore[arg-type]
        SimpleNamespace(process_event=Mock()),  # type: ignore[arg-type]
    )

    result = await runtime.request_update()

    assert result == {"updated": True, "restart_required": False}
    assert runtime._update_transaction_active is False


async def test_gateway_ui_runtime_accepts_candidate_update_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = update_manifest()
    candidate = replace(
        candidate,
        tag=f"v{candidate.version}-candidate.1",
        channel="candidate",
    )
    staged = StagedManagedUpdate(
        release_id=f"{candidate.version}+stable.{candidate.commit}",
        version=candidate.version,
        commit=candidate.commit,
        release_url=candidate.release_url,
        manifest=candidate,
    )
    stage = AsyncMock(return_value=staged)
    monkeypatch.setattr("tfr.gateway_client.stage_managed_update", stage)
    client = SimpleNamespace(
        event_bus=SimpleNamespace(add_processor=lambda _processor: None),
    )
    runtime = GatewayUiRuntime(
        client,  # type: ignore[arg-type]
        SimpleNamespace(process_event=Mock()),  # type: ignore[arg-type]
        update_config=UpdateConfig(channel="candidate"),
    )

    result = await runtime._prepare_update(candidate.as_dict())

    assert result["version"] == candidate.version
    stage.assert_awaited_once()


async def test_gateway_ui_runtime_publishes_gateway_world_and_activity_events() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    plugins = await make_plugin_manager(client)
    captured: list[PluginLifecycleEvent] = []
    plugins.registry.lifecycle_handlers["capture"] = ("fixture", captured.append)
    ui_runtime = GatewayUiRuntime(
        client,
        plugins,
        reconnect_config=GatewayReconnectConfig(enabled=False),
    )
    try:
        await ui_runtime.start()
        assert [event.kind for event in captured[:4]] == [
            "application_start",
            "gateway_connected",
            "session_state",
            "world_connected",
        ]

        await bus.publish(make_event(1))
        await asyncio.wait_for(
            _wait_until(lambda: any(event.kind == "world_activity" for event in captured)),
            timeout=1,
        )
        activity = next(event for event in captured if event.kind == "world_activity")
        assert activity.world == "alpha"
        assert activity.source == "world"
        assert "line 1" not in repr(activity.metadata)

        await client.stop()
        await asyncio.wait_for(
            _wait_until(lambda: any(event.kind == "gateway_disconnected" for event in captured)),
            timeout=1,
        )
        assert [event.kind for event in captured].count("gateway_disconnected") == 1
    finally:
        await ui_runtime.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_gateway_ui_runtime_orders_reconnect_before_world_reconciliation() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    plugins = await make_plugin_manager(client)
    captured: list[PluginLifecycleEvent] = []
    plugins.registry.lifecycle_handlers["capture"] = ("fixture", captured.append)
    ui_runtime = GatewayUiRuntime(
        client,
        plugins,
        reconnect_config=GatewayReconnectConfig(enabled=False),
    )
    try:
        await ui_runtime.start()
        captured.clear()

        await ui_runtime.reconnect()

        kinds = [event.kind for event in captured]
        assert kinds[:2] == ["gateway_disconnected", "gateway_connected"]
        assert kinds.index("gateway_connected") < kinds.index("session_state")
        assert captured[0].metadata["intentional"] is True
    finally:
        await ui_runtime.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_manual_reconnect_accepts_replacement_gateway_and_retargets_plugins() -> None:
    old_gateway = uuid4()
    new_gateway = uuid4()
    old_session = uuid4()
    new_session = uuid4()
    session = SimpleNamespace(
        world="alpha", session_id=old_session, state=SimpleNamespace(value="connected")
    )
    event_bus = EventBus()
    client = SimpleNamespace(
        gateway_id=old_gateway,
        sessions=[session],
        event_bus=event_bus,
        history_truncated=False,
        reconnect=AsyncMock(),
    )

    async def reconnect(*, allow_generation_reset: bool = False) -> int:
        assert allow_generation_reset is True
        client.gateway_id = new_gateway
        session.session_id = new_session
        return 2

    client.reconnect.side_effect = reconnect
    plugins = SimpleNamespace(
        lifecycle=AsyncMock(),
        publish_session_state=AsyncMock(),
        retarget=Mock(),
        process_event=AsyncMock(),
    )
    runtime = GatewayUiRuntime(client, plugins)
    runtime._gateway_connected = False

    message = await runtime.reconnect()

    assert message == (
        "Reconnected to replacement Gateway after restart or reboot; restored 2 missed events"
    )
    plugins.retarget.assert_called_once_with({"alpha": new_session})
    assert runtime.diagnostic_status()["restart_phase"] == "reconnected"
    await event_bus.close()


async def test_gateway_ui_runtime_supervisor_leaves_a_healthy_connection_alone() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    notices: list[str] = []
    ui_runtime = GatewayUiRuntime(
        client,
        await make_plugin_manager(client),
        reconnect_config=GatewayReconnectConfig(
            heartbeat_seconds=0.02,
            ping_timeout_seconds=1,
            max_attempts=3,
            retry_interval_seconds=0.01,
        ),
        notify=notices.append,
    )
    try:
        await ui_runtime.start()
        await asyncio.sleep(0.15)
        assert notices == []
    finally:
        await ui_runtime.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_gateway_ui_runtime_supervisor_recovers_from_a_dropped_connection() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    notices: list[str] = []
    ui_runtime = GatewayUiRuntime(
        client,
        await make_plugin_manager(client),
        reconnect_config=GatewayReconnectConfig(
            heartbeat_seconds=0.02,
            ping_timeout_seconds=1,
            max_attempts=3,
            retry_interval_seconds=0.01,
        ),
        notify=notices.append,
    )
    try:
        await ui_runtime.start()
        # Simulate a dropped connection the way a dead socket would surface:
        # the pump ends without the runtime having asked for it.
        await client.stop()

        await asyncio.wait_for(
            _wait_until(lambda: any("Reconnected to Gateway" in text for text in notices)),
            timeout=2,
        )
        assert any("reconnecting (attempt 1/3)" in text for text in notices)
    finally:
        await ui_runtime.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_gateway_ui_runtime_recover_connection_gives_up_after_max_attempts() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    notices: list[str] = []
    ui_runtime = GatewayUiRuntime(
        client,
        await make_plugin_manager(client),
        reconnect_config=GatewayReconnectConfig(
            heartbeat_seconds=10,
            ping_timeout_seconds=1,
            max_attempts=3,
            retry_interval_seconds=0.01,
        ),
        notify=notices.append,
    )
    await client.stop()
    await server.stop()
    try:
        await asyncio.wait_for(ui_runtime._recover_connection(), timeout=2)
    finally:
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()

    attempts = [text for text in notices if "reconnecting (attempt" in text]
    assert len(attempts) == 3
    assert attempts[-1].endswith("(attempt 3/3)...")
    assert any("failed after 3 attempts" in text for text in notices)
    assert "Automatic recovery will continue" in notices[-1]
    assert ui_runtime.diagnostic_status()["restart_phase"] == "waiting"


async def test_automatic_recovery_accepts_replacement_gateway() -> None:
    old_gateway = uuid4()
    new_gateway = uuid4()
    session = SimpleNamespace(
        world="alpha", session_id=uuid4(), state=SimpleNamespace(value="connected")
    )
    event_bus = EventBus()
    client = SimpleNamespace(
        gateway_id=old_gateway,
        sessions=[session],
        event_bus=event_bus,
        history_truncated=False,
        reconnect=AsyncMock(),
    )

    async def reconnect(*, allow_generation_reset: bool = False) -> int:
        assert allow_generation_reset is True
        client.gateway_id = new_gateway
        session.session_id = uuid4()
        return 1

    client.reconnect.side_effect = reconnect
    plugins = SimpleNamespace(
        lifecycle=AsyncMock(),
        publish_session_state=AsyncMock(),
        retarget=Mock(),
        process_event=AsyncMock(),
    )
    notices: list[str] = []
    runtime = GatewayUiRuntime(
        client,
        plugins,
        reconnect_config=GatewayReconnectConfig(max_attempts=1, retry_interval_seconds=0.01),
        notify=notices.append,
    )
    runtime._gateway_connected = False

    await runtime._recover_connection()

    assert any("replacement Gateway after restart or reboot" in text for text in notices)
    plugins.retarget.assert_called_once()
    assert runtime.diagnostic_status()["restart_phase"] == "reconnected"
    await event_bus.close()


async def test_expected_gateway_restart_recovers_immediately_and_retargets_plugins() -> None:
    old_gateway = uuid4()
    new_gateway = uuid4()
    session = SimpleNamespace(
        world="alpha", session_id=uuid4(), state=SimpleNamespace(value="connected")
    )
    event_bus = EventBus()
    client = SimpleNamespace(
        gateway_id=old_gateway,
        sessions=[session],
        event_bus=event_bus,
        reconnect=AsyncMock(),
    )

    async def reconnect(*, allow_generation_reset: bool = False) -> int:
        assert allow_generation_reset is True
        client.gateway_id = new_gateway
        session.session_id = uuid4()
        return 2

    client.reconnect.side_effect = reconnect
    plugins = SimpleNamespace(
        process_event=AsyncMock(),
        lifecycle=AsyncMock(),
        publish_session_state=AsyncMock(),
        retarget=Mock(),
    )
    notices: list[str] = []
    runtime = GatewayUiRuntime(
        client,
        plugins,
        reconnect_config=GatewayReconnectConfig(max_attempts=3, retry_interval_seconds=0.01),
        notify=notices.append,
    )
    runtime._gateway_connected = True
    runtime._arm_restart("gateway_restart")

    await runtime._recover_after_restart()

    client.reconnect.assert_awaited_once_with(allow_generation_reset=True)
    plugins.retarget.assert_called_once_with({"alpha": session.session_id})
    assert runtime.diagnostic_status()["restart_phase"] == "reconnected"
    assert any("restored 2 events" in notice for notice in notices)
    assert runtime.connection_diagnostics.entries()[-1].code == "restart_completed"
    await event_bus.close()


async def test_confirmed_configuration_mutation_arms_restart_recovery() -> None:
    client = SimpleNamespace(
        gateway_id=uuid4(),
        sessions=[],
        event_bus=EventBus(),
        config_mutate=AsyncMock(
            return_value={
                "revision": 1,
                "restart": "gateway-restart",
                "restarting": True,
            }
        ),
    )
    runtime = GatewayUiRuntime(client, SimpleNamespace(process_event=AsyncMock()))
    runtime._start_restart_watchdog = Mock()

    result = await runtime.config_mutate(
        "set",
        "recall.enabled",
        value=True,
        scope="gateway",
        target=None,
        expected_revision=0,
        confirm=True,
    )

    assert result["restarting"] is True
    assert runtime._restart_expected is True
    assert runtime._restart_phase == "acknowledged"
    runtime._start_restart_watchdog.assert_called_once_with()
    assert runtime.connection_diagnostics.entries()[-1].code == "restart_acknowledged"
    await client.event_bus.close()


async def test_expected_gateway_restart_reports_stalled_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = SimpleNamespace(gateway_id=uuid4(), sessions=[], event_bus=EventBus())
    plugins = SimpleNamespace(process_event=AsyncMock())
    notices: list[str] = []
    runtime = GatewayUiRuntime(client, plugins, notify=notices.append)
    runtime._arm_restart("gateway_restart")
    runtime._restart_phase = "acknowledged"
    monkeypatch.setattr("tfr.gateway_client.asyncio.sleep", AsyncMock())

    await runtime._watch_restart_acknowledgement()

    assert runtime._restart_phase == "stalled"
    assert "did not disconnect" in notices[-1]
    assert runtime.connection_diagnostics.entries()[-1].code == "restart_stalled"
    await client.event_bus.close()


async def test_gateway_ui_runtime_stop_cancels_the_supervisor_promptly() -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-test-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    notices: list[str] = []
    ui_runtime = GatewayUiRuntime(
        client,
        await make_plugin_manager(client),
        reconnect_config=GatewayReconnectConfig(heartbeat_seconds=10),
        notify=notices.append,
    )
    try:
        await ui_runtime.start()
        await asyncio.wait_for(ui_runtime.stop(), timeout=1)
        assert ui_runtime._supervisor_task is None
        assert notices == []
    finally:
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def _wait_until(predicate: Callable[[], bool], *, interval: float = 0.01) -> None:
    while not predicate():
        await asyncio.sleep(interval)


async def test_client_connects_to_authenticated_tls_gateway(tmp_path: Path) -> None:
    ca = trustme.CA()
    certificate = ca.issue_cert("localhost")
    ca_path = tmp_path / "ca.pem"
    certificate_path = tmp_path / "gateway.pem"
    key_path = tmp_path / "gateway.key"
    ca.cert_pem.write_to_path(ca_path)
    certificate.cert_chain_pems[0].write_to_path(certificate_path)
    certificate.private_key_pem.write_to_path(key_path)
    key_path.chmod(0o600)

    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    await bus.publish(make_event(0))
    await history.flush()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-tcp-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        runtime,  # type: ignore[arg-type]
        socket_path,
        tcp_host="127.0.0.1",
        tcp_port=0,
        tcp_auth_token="a" * 64,
        tcp_ssl_context=create_gateway_server_tls_context(certificate_path, key_path),
    )
    await server.start()
    port = int(server.tcp_addresses[0][1])
    client = await GatewayClient.connect_tcp(
        "127.0.0.1",
        port,
        auth_token="a" * 64,
        tls_context=create_gateway_client_tls_context(ca_path),
        server_hostname="localhost",
    )
    try:
        assert [event.canonical_text for event in client.initial_events] == ["line 0"]
        assert client.sessions[0].world == "alpha"
    finally:
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_gateway_tls_reload_preserves_connections_and_rejects_bad_replacements(
    tmp_path: Path,
) -> None:
    ca = trustme.CA()
    ca_path = tmp_path / "ca.pem"
    cert_path = tmp_path / "gateway.pem"
    key_path = tmp_path / "gateway.key"
    ca.cert_pem.write_to_path(ca_path)

    def write_pair(certificate: trustme.LeafCert) -> None:
        certificate.cert_chain_pems[0].write_to_path(cert_path)
        certificate.private_key_pem.write_to_path(key_path)
        key_path.chmod(0o600)

    now = datetime.now(UTC)
    expired = ca.issue_cert("localhost", not_after=now - timedelta(days=1))
    write_pair(expired)
    certificate = GatewayTLSCertificate(cert_path, key_path)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    socket_path = Path("/tmp") / f"tfr-tls-reload-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        FakeRuntime(history),  # type: ignore[arg-type]
        socket_path,
        tcp_host="127.0.0.1",
        tcp_port=0,
        tcp_auth_token="a" * 64,
        tcp_ssl_context=certificate.context,
        tls_reload_factory=certificate.reload,
    )
    clients = []
    await server.start()
    port = int(server.tcp_addresses[0][1])

    async def connect_tcp() -> GatewayClient:
        client = await GatewayClient.connect_tcp(
            "127.0.0.1",
            port,
            auth_token="a" * 64,
            tls_context=create_gateway_client_tls_context(ca_path),
            server_hostname="localhost",
        )
        clients.append(client)
        client.start()
        return client

    def peer(client: GatewayClient) -> bytes:
        return client.writer.get_extra_info("ssl_object").getpeercert(binary_form=True)

    try:
        admin = await GatewayClient.connect(socket_path)
        clients.append(admin)
        admin.start()
        with pytest.raises(GatewayDisconnectedError, match="Gateway certificate expired"):
            await connect_tcp()

        write_pair(ca.issue_cert("localhost"))
        await admin.reload_gateway_tls()
        first = await connect_tcp()
        old_peer = peer(first)
        with pytest.raises(ValueError, match="requires the local Gateway socket"):
            await first.reload_gateway_tls()

        write_pair(ca.issue_cert("localhost"))
        await admin.reload_gateway_tls()
        second = await connect_tcp()
        assert peer(second) != old_peer
        assert peer(first) == old_peer
        assert not first.writer.is_closing()

        write_pair(expired)
        with pytest.raises(ValueError, match="certificate expired"):
            await admin.reload_gateway_tls()
        cert_path.write_text("invalid certificate", encoding="utf-8")
        with pytest.raises(ValueError, match="cannot load gateway TLS"):
            await admin.reload_gateway_tls()
        assert peer(await connect_tcp()) == peer(second)
    finally:
        for client in clients:
            await client.stop()
            await client.event_bus.close()
        await server.stop()
        await history.stop()
        await bus.close()
        socket_path.parent.rmdir()


async def test_authenticated_native_ui_can_administer_gateway_configuration(
    tmp_path: Path,
) -> None:
    ca = trustme.CA()
    certificate = ca.issue_cert("localhost")
    ca_path = tmp_path / "ca.pem"
    certificate_path = tmp_path / "gateway.pem"
    key_path = tmp_path / "gateway.key"
    ca.cert_pem.write_to_path(ca_path)
    certificate.cert_chain_pems[0].write_to_path(certificate_path)
    certificate.private_key_pem.write_to_path(key_path)
    key_path.chmod(0o600)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    registry = core_configuration_registry()
    runtime.configuration_values = ConfigurationValues(registry)
    runtime.gateway_configuration = GatewayConfigurationStore(tmp_path / "settings", registry)
    ui_store = UiStore(tmp_path / "uis")
    socket_path = Path("/tmp") / f"tfr-config-permission-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        runtime,  # type: ignore[arg-type]
        socket_path,
        tcp_host="127.0.0.1",
        tcp_port=0,
        tcp_auth_token="a" * 64,
        tcp_ssl_context=create_gateway_server_tls_context(certificate_path, key_path),
        ui_store=ui_store,
    )
    await server.start()
    port = int(server.tcp_addresses[0][1])
    ui_id = UUID("11111111-1111-4111-8111-111111111111")
    client = await GatewayClient.connect_tcp(
        "127.0.0.1",
        port,
        auth_token="a" * 64,
        tls_context=create_gateway_client_tls_context(ca_path),
        server_hostname="localhost",
        client_id=ui_id,
        ui_registration=UiRegistration(
            client_type="terminal",
            platform="remote",
            versions={},
            capabilities=(),
        ),
    )
    client.start()
    try:
        own = await client.config_mutate(
            "set",
            "ui.mouse_mode",
            value="terminal",
            scope="ui",
            target=None,
            expected_revision=0,
            confirm=True,
        )
        assert own["revision"] == 1
        assert runtime.gateway_configuration.get(
            "ui.mouse_mode", scope="ui", target=str(ui_id)
        ) == (True, "terminal")
        shown = await client.config_show("ui.mouse_mode", ui="remote · Terminal")
        assert shown["value"] == "terminal"
        assert shown["source"] == "managed"
        shared = await client.config_mutate(
            "set",
            "ui.spellcheck.enabled",
            value=True,
            scope="shared",
            target=None,
            expected_revision=1,
            confirm=True,
        )
        assert shared["revision"] == 2
        assert (await client.config_changes())["changes"][-1]["key"] == ("ui.spellcheck.enabled")
    finally:
        await client.stop()
        await server.stop()
        await history.stop()


async def test_gateway_client_queries_recall_database(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    runtime.recall_query = AsyncMock(
        return_value={
            "matches": 1,
            "events": [
                {
                    "world": "alpha",
                    "timestamp": "2026-11-11T12:00:00Z",
                    "text": "dragon",
                    "matched": True,
                }
            ],
            "truncated": False,
        }
    )
    runtime.recall_status = AsyncMock(return_value={"enabled": True, "worlds": []})
    runtime.statistics = AsyncMock(return_value={"view": "summary", "summary": {"lines": 3}})
    runtime.release_status = AsyncMock(
        return_value={"managed": True, "installed_count": 5, "releases": []}
    )
    socket_path = Path("/tmp") / f"tfr-recall-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(runtime, socket_path)  # type: ignore[arg-type]
    await server.start()
    client = await GatewayClient.connect(socket_path)
    client.start()
    try:
        result = await client.recall_query({"speaker": "Alice", "words": "dragon"})
        assert result["matches"] == 1
        assert (await client.recall_status())["enabled"] is True
        assert (await client.statistics({"view": "summary"}))["summary"]["lines"] == 3
        assert (await client.release_status())["installed_count"] == 5
        runtime.recall_query.assert_awaited_once_with({"speaker": "Alice", "words": "dragon"})
    finally:
        await client.stop()
        await client.event_bus.close()
        await server.stop()
        await history.stop()
        await bus.close()
        socket_path.parent.rmdir()


async def test_tls_gateway_rejects_wrong_token_before_hello(tmp_path: Path) -> None:
    ca = trustme.CA()
    certificate = ca.issue_cert("localhost")
    ca_path = tmp_path / "ca.pem"
    certificate_path = tmp_path / "gateway.pem"
    key_path = tmp_path / "gateway.key"
    ca.cert_pem.write_to_path(ca_path)
    certificate.cert_chain_pems[0].write_to_path(certificate_path)
    certificate.private_key_pem.write_to_path(key_path)
    key_path.chmod(0o600)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-tcp-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        runtime,  # type: ignore[arg-type]
        socket_path,
        tcp_host="127.0.0.1",
        tcp_port=0,
        tcp_auth_token="a" * 64,
        tcp_ssl_context=create_gateway_server_tls_context(certificate_path, key_path),
    )
    await server.start()
    try:
        with pytest.raises(GatewayProtocolError, match="authentication failed"):
            await GatewayClient.connect_tcp(
                "127.0.0.1",
                int(server.tcp_addresses[0][1]),
                auth_token="b" * 64,
                tls_context=create_gateway_client_tls_context(ca_path),
                server_hostname="localhost",
            )
    finally:
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_tls_gateway_does_not_disable_hostname_verification(tmp_path: Path) -> None:
    ca = trustme.CA()
    certificate = ca.issue_cert("localhost")
    ca_path = tmp_path / "ca.pem"
    certificate_path = tmp_path / "gateway.pem"
    key_path = tmp_path / "gateway.key"
    ca.cert_pem.write_to_path(ca_path)
    certificate.cert_chain_pems[0].write_to_path(certificate_path)
    certificate.private_key_pem.write_to_path(key_path)
    key_path.chmod(0o600)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-tcp-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        runtime,  # type: ignore[arg-type]
        socket_path,
        tcp_host="127.0.0.1",
        tcp_port=0,
        tcp_auth_token="a" * 64,
        tcp_ssl_context=create_gateway_server_tls_context(certificate_path, key_path),
    )
    await server.start()
    try:
        with pytest.raises(GatewayDisconnectedError, match="Hostname mismatch"):
            await GatewayClient.connect_tcp(
                "127.0.0.1",
                int(server.tcp_addresses[0][1]),
                auth_token="a" * 64,
                tls_context=create_gateway_client_tls_context(ca_path),
                server_hostname="wrong.example",
            )
    finally:
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_tcp_connection_api_rejects_unverified_tls_context() -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE

    with pytest.raises(ValueError, match="verify certificates and hostnames"):
        await GatewayClient.connect_tcp(
            "127.0.0.1",
            7347,
            auth_token="a" * 64,
            tls_context=context,
        )


async def test_unauthenticated_tcp_client_does_not_consume_unix_capacity(
    tmp_path: Path,
) -> None:
    ca = trustme.CA()
    certificate = ca.issue_cert("localhost")
    ca_path = tmp_path / "ca.pem"
    certificate_path = tmp_path / "gateway.pem"
    key_path = tmp_path / "gateway.key"
    ca.cert_pem.write_to_path(ca_path)
    certificate.cert_chain_pems[0].write_to_path(certificate_path)
    certificate.private_key_pem.write_to_path(key_path)
    key_path.chmod(0o600)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-tcp-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        runtime,  # type: ignore[arg-type]
        socket_path,
        maximum_clients=1,
        maximum_tcp_clients=1,
        tcp_host="127.0.0.1",
        tcp_port=0,
        tcp_auth_token="a" * 64,
        tcp_ssl_context=create_gateway_server_tls_context(certificate_path, key_path),
    )
    await server.start()
    _tcp_reader, tcp_writer = await asyncio.open_connection(
        "127.0.0.1",
        int(server.tcp_addresses[0][1]),
        ssl=create_gateway_client_tls_context(ca_path),
        server_hostname="localhost",
    )
    await asyncio.sleep(0)
    client = await GatewayClient.connect(socket_path)
    try:
        assert client.sessions[0].world == "alpha"
    finally:
        tcp_writer.close()
        await tcp_writer.wait_closed()
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_unauthenticated_tcp_client_does_not_consume_authenticated_capacity(
    tmp_path: Path,
) -> None:
    ca = trustme.CA()
    certificate = ca.issue_cert("localhost")
    ca_path = tmp_path / "ca.pem"
    certificate_path = tmp_path / "gateway.pem"
    key_path = tmp_path / "gateway.key"
    ca.cert_pem.write_to_path(ca_path)
    certificate.cert_chain_pems[0].write_to_path(certificate_path)
    certificate.private_key_pem.write_to_path(key_path)
    key_path.chmod(0o600)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    socket_path = Path("/tmp") / f"tfr-tcp-{uuid4().hex[:8]}" / "gateway.sock"
    server = GatewayServer(
        runtime,  # type: ignore[arg-type]
        socket_path,
        maximum_tcp_clients=1,
        tcp_host="127.0.0.1",
        tcp_port=0,
        tcp_auth_token="a" * 64,
        tcp_ssl_context=create_gateway_server_tls_context(certificate_path, key_path),
    )
    await server.start()
    port = int(server.tcp_addresses[0][1])
    _pending_reader, pending_writer = await asyncio.open_connection(
        "127.0.0.1",
        port,
        ssl=create_gateway_client_tls_context(ca_path),
        server_hostname="localhost",
    )
    await asyncio.sleep(0)
    client = await GatewayClient.connect_tcp(
        "127.0.0.1",
        port,
        auth_token="a" * 64,
        tls_context=create_gateway_client_tls_context(ca_path),
        server_hostname="localhost",
    )
    try:
        assert client.sessions[0].world == "alpha"
    finally:
        pending_writer.close()
        await pending_writer.wait_closed()
        await client.stop()
        await server.stop()
        await history.stop()
        await bus.close()
    socket_path.parent.rmdir()


async def test_gateway_ui_closes_connected_client_when_plugin_configuration_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_bus = SimpleNamespace(close=AsyncMock())
    client = SimpleNamespace(
        sessions=(),
        event_bus=event_bus,
        command_bus=object(),
        stop=AsyncMock(),
    )

    async def connect(*_args: object, **_kwargs: object) -> object:
        return client

    monkeypatch.setattr(GatewayClient, "connect", connect)
    configuration = UiConfiguration(
        main_path=Path("config.jsonc"),
        main=MainConfig(plugins=PluginsConfig(config={"tfr.boss": []})),
    )

    with pytest.raises(ValueError, match="plugins.config.tfr.boss must be an object"):
        await run_gateway_ui(configuration)

    client.stop.assert_awaited_once()
    event_bus.close.assert_awaited_once()


async def test_gateway_ui_queues_plugin_source_messages_for_resumed_world(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_bus = EventBus()
    client = SimpleNamespace(
        sessions=(),
        event_bus=event_bus,
        command_bus=object(),
        agent_worlds=frozenset(),
        agents={},
        gateway_build=current_build(),
        initial_events=(),
        history_reset=False,
        history_truncated=False,
        gateway_id=uuid4(),
        stop=AsyncMock(),
    )

    async def connect(*_args: object, **_kwargs: object) -> object:
        return client

    async def load_sources(*_args: object, **_kwargs: object) -> tuple[object, ...]:
        return (
            (),
            (PluginSourceFailure(repo="broken/plugins", error="checkout is invalid"),),
            (
                PluginSourceNotice(
                    repo="owner/plugins",
                    message="stable plugin release 0.1.2 is available (current 0.1.1)",
                    available_version="0.1.2",
                ),
            ),
        )

    plugins = SimpleNamespace(
        initialize_boss_selection=lambda *_args: None,
        process_event=AsyncMock(),
    )
    notices: list[tuple[str, str]] = []
    tui_options: dict[str, object] = {}

    class FakeTui:
        def __init__(self, **kwargs: object) -> None:
            tui_options.update(kwargs)
            self.active_alias = "alpha"
            self.views = {"alpha": object(), "beta": object()}
            self.restart_requested = False

        def add_notice(self, _alias: str, _message: str) -> None:
            raise AssertionError("startup notices must be queued until history is loaded")

        def queue_startup_notice(self, alias: str, message: str) -> None:
            notices.append((alias, message))

        def switch_world(self, alias: str) -> None:
            self.active_alias = alias

        async def run(self) -> int:
            return 0

    monkeypatch.setattr(GatewayClient, "connect", connect)
    monkeypatch.setattr("tfr.gateway_client.load_plugin_sources", load_sources)
    monkeypatch.setattr(PluginManager, "load", AsyncMock(return_value=plugins))
    monkeypatch.setattr("tfr.tui.TfrTui", FakeTui)
    monkeypatch.setenv(_RESTART_GATEWAY_ID, str(client.gateway_id))
    monkeypatch.setenv(_RESTART_WORLD, "beta")
    configuration = UiConfiguration(main_path=Path("config.jsonc"), main=MainConfig())

    assert await run_gateway_ui(configuration) == 0
    assert tui_options["spellcheck"] == configuration.main.ui.spellcheck
    assert notices == [
        ("beta", "Plugin source broken/plugins: checkout is invalid"),
        (
            "beta",
            "Plugin source owner/plugins: stable plugin release 0.1.2 is available (current 0.1.1)",
        ),
    ]
