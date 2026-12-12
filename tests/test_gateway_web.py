from __future__ import annotations

import asyncio
import base64
import json
import re
import ssl
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from aiohttp import WSMsgType
from aiohttp.client_exceptions import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

import tfr.gateway_web as gateway_web
from tfr.adapters import TinyMushAdapter
from tfr.combo import Combo
from tfr.core import CommandBus, EventBus, UnknownSessionError
from tfr.events import (
    Actor,
    ActorType,
    Confidence,
    Direction,
    Event,
    EventKind,
    Provenance,
    SpoofAssessment,
    SpoofReason,
    SpoofStatus,
)
from tfr.gateway import EventHistory
from tfr.gateway_devices import PushPreferences
from tfr.gateway_uis import UiStore
from tfr.gateway_web import (
    SESSION_COOKIE,
    WebGatewayManager,
    WebGatewayServer,
    _initial_web_visibility,
    _push_event_matches,
    _serve_root_proxy,
    _tailscale_origin,
    browser_event,
    portable_screen_clear_config,
)
from tfr.plugins import PluginManager
from tfr.presentation import color_pulse
from tfr.themes import _PALETTES
from tfr.updates import BuildIdentity
from tfr.web_push import PushResult

ORIGIN = "https://gateway.example.ts.net"
P256DH = base64.urlsafe_b64encode(b"\x04" + b"p" * 64).rstrip(b"=").decode()
PUSH_AUTH = base64.urlsafe_b64encode(b"a" * 16).rstrip(b"=").decode()
PUBLIC_HEADERS = {
    "Host": "gateway.example.ts.net",
    "Origin": ORIGIN,
    "Tailscale-User-Login": "black@example.com",
}
NAVIGATION_HEADERS = {
    "Host": "gateway.example.ts.net",
    "Tailscale-User-Login": "black@example.com",
}


def test_tailscale_origin_requires_running_magicdns_identity() -> None:
    assert (
        _tailscale_origin(
            {"BackendState": "Running", "Self": {"DNSName": "gateway.example.ts.net."}}
        )
        == ORIGIN
    )

    with pytest.raises(ValueError, match="not running or logged in"):
        _tailscale_origin({"BackendState": "Stopped"})
    with pytest.raises(ValueError, match="MagicDNS"):
        _tailscale_origin({"BackendState": "Running", "Self": {}})


def test_serve_root_detection_preserves_paths_and_reports_conflicts() -> None:
    status = {
        "Web": {
            "gateway.example.ts.net:443": {
                "Handlers": {
                    "/admin": {"Proxy": "http://127.0.0.1:9000"},
                }
            }
        }
    }
    assert _serve_root_proxy(status, ORIGIN) is None

    status["Web"]["gateway.example.ts.net:443"]["Handlers"]["/"] = {
        "Proxy": "http://127.0.0.1:7348"
    }
    assert _serve_root_proxy(status, ORIGIN) == "http://127.0.0.1:7348"

    status["Web"]["gateway.example.ts.net:443"]["Handlers"]["/"] = {"Text": "occupied"}
    assert _serve_root_proxy(status, ORIGIN) == "<non-proxy handler>"


def test_browser_event_serializes_bounded_semantic_combo_cue() -> None:
    event = make_event(text='Alice says, "hello"', kind=EventKind.SAY)
    combo = Combo(3, "Alice", 13, 18)

    message = browser_event(1, event, combo=combo)

    assert message is not None
    assert message["event"]["combo"] == {
        "count": 3,
        "speaker": "Alice",
        "body_start": 13,
        "body_end": 18,
        "notice": "> Speaking Spree! <",
        "color": "#ffffff",
    }


def test_all_pwa_assets_are_in_the_python_package() -> None:
    asset_directory = files("tfr").joinpath("web")
    assert {
        "index.html",
        "app.mjs",
        "bootstrap.mjs",
        "command.mjs",
        "connection-lifecycle.mjs",
        "event-details.mjs",
        "history-notice.mjs",
        "linkify.mjs",
        "motion.mjs",
        "pairing.mjs",
        "paste.mjs",
        "presentation.mjs",
        "push.mjs",
        "repair.css",
        "repair.html",
        "repair.mjs",
        "swipe.mjs",
        "text-runs.mjs",
        "styles.css",
        "manifest.webmanifest",
        "sw.js",
        "icon.svg",
        "icon-512.png",
        "apple-touch-icon.png",
    } <= {asset.name for asset in asset_directory.iterdir()}
    assert asset_directory.joinpath("fonts", "JetBrainsMono-Variable.ttf").is_file()
    assert asset_directory.joinpath("fonts", "JetBrainsMono-OFL.txt").is_file()


def test_service_worker_uses_current_atomic_shell_cache() -> None:
    worker = files("tfr").joinpath("web", "sw.js").read_text(encoding="utf-8")

    assert 'const CACHE_NAME = "tfr-shell-web1-v79";' in worker
    assert "const NETWORK_TIMEOUT_MS = 5000;" in worker
    assert (
        'self.registration.showNotification(world ? `TFR · ${world}` : "New activity", {' in worker
    )
    assert 'body: "TFR has activity"' not in worker
    assert 'url.pathname.startsWith("/api/") || url.pathname === "/ws"' in worker
    assert "if (url.search) return;" in worker
    assert "if (!SHELL.includes(url.pathname)) return;" in worker


def test_pwa_notification_controls_are_bound_to_persisted_preferences() -> None:
    asset_directory = files("tfr").joinpath("web")
    page = asset_directory.joinpath("index.html").read_text(encoding="utf-8")
    application = asset_directory.joinpath("app.mjs").read_text(encoding="utf-8")

    assert 'id="push-mentions"' in page
    assert 'id="push-preview"' in page
    assert "mentions: elements.pushMentions.checked" in application
    assert 'preview: elements.pushPreview.value === "details"' in application
    assert 'elements.pushMentions.addEventListener("change", savePushPreferences)' in application
    assert 'elements.pushPreview.addEventListener("change", savePushPreferences)' in application


def test_every_application_module_is_routable_and_in_the_atomic_shell() -> None:
    asset_directory = files("tfr").joinpath("web")
    application_modules = {
        asset.name for asset in asset_directory.iterdir() if asset.name.endswith(".mjs")
    } - {"repair.mjs"}
    worker = asset_directory.joinpath("sw.js").read_text(encoding="utf-8")
    shell_modules = set(re.findall(r'"/([^"/]+\.mjs)"', worker))

    assert application_modules <= {name.removeprefix("/") for name in gateway_web._ASSETS}
    assert application_modules == shell_modules


def test_pwa_named_theme_palettes_match_terminal_definitions() -> None:
    source = files("tfr").joinpath("web", "themes.mjs").read_text(encoding="utf-8")
    encoded = source.split("Object.freeze(", 1)[1].split(");\n\n", 1)[0]
    browser = json.loads(encoded)

    for name, palette in _PALETTES.items():
        if name == "default":
            continue
        assert browser[name] == {
            field: getattr(palette, field) for field in palette.__dataclass_fields__
        }


async def test_all_declared_pwa_assets_are_routable(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 20}))
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=20,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    try:
        for path in gateway_web._ASSETS:
            response = await client.get(path, headers=NAVIGATION_HEADERS)
            assert response.status == 200, path
    finally:
        await client.close()


async def test_pairing_registers_stable_pwa_identity_separate_from_credential(
    tmp_path: Path,
) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 20}))
    ui_store = UiStore(tmp_path / "managed")
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=20,
        ui_store=ui_store,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    code = parse_qs(urlsplit(gateway.create_pairing_url("Black's iPhone")).fragment)["pair"][0]
    try:
        paired = await client.post(
            "/api/pair",
            json={"code": code},
            headers=PUBLIC_HEADERS,
        )
        paired_value = await paired.json()
        credential = gateway.devices.device_descriptors()[0]
        status_descriptor = gateway.device_descriptors()[0]
        record = ui_store.records()[0]

        assert paired.status == 200
        assert credential["ui_id"] == str(record.ui_id)
        assert credential["device_id"] != credential["ui_id"]
        assert status_descriptor["ui_name"] == "Black's iPhone · PWA"
        assert paired_value["ui"] == {
            "id": str(record.ui_id),
            "name": "Black's iPhone · PWA",
        }
        assert record.client_type == "pwa"
        assert record.platform == "Black's iPhone"
        assert dict(record.versions) == {"web_protocol": "1"}
    finally:
        await client.close()


def test_pwa_hidden_state_overrides_layout_display() -> None:
    styles = files("tfr").joinpath("web", "styles.css").read_text(encoding="utf-8")
    assert "[hidden]" in styles
    assert "display: none !important" in styles


def test_pwa_shell_uses_explicit_grid_rows() -> None:
    styles = files("tfr").joinpath("web", "styles.css").read_text(encoding="utf-8")
    for selector, row in (
        (".topbar", 1),
        (".history-notice", 2),
        (".transcript", 3),
        (".composer", 4),
    ):
        start = styles.index(f"{selector} {{")
        end = styles.index("}", start)
        assert f"grid-row: {row};" in styles[start:end]


def test_pwa_header_uses_one_shared_font_size() -> None:
    styles = files("tfr").joinpath("web", "styles.css").read_text(encoding="utf-8")

    topbar_start = styles.index(".topbar {")
    topbar_end = styles.index("}", topbar_start)
    assert "font-size: 0.82rem;" in styles[topbar_start:topbar_end]
    for selector in (".settings-button {", ".active-world strong {"):
        start = styles.index(selector)
        end = styles.index("}", start)
        assert "font-size: inherit;" in styles[start:end]
    connection_start = styles.index(".connection-state {")
    connection_end = styles.index("}", connection_start)
    assert "font-size: inherit;" in styles[connection_start:connection_end]


def test_transcript_rows_use_compact_terminal_spacing() -> None:
    styles = files("tfr").joinpath("web", "styles.css").read_text(encoding="utf-8")

    event_start = styles.index(".event {")
    event_end = styles.index("}", event_start)
    text_start = styles.index(".event-text {")
    text_end = styles.index("}", text_start)
    assert "padding: 0.06rem 0.9rem 0.08rem 0.7rem;" in styles[event_start:event_end]
    assert "line-height: 1.25;" in styles[text_start:text_end]


def test_pwa_line_wrap_setting_allows_horizontal_transcript_panning() -> None:
    asset_directory = files("tfr").joinpath("web")
    page = asset_directory.joinpath("index.html").read_text(encoding="utf-8")
    styles = asset_directory.joinpath("styles.css").read_text(encoding="utf-8")
    application = asset_directory.joinpath("app.mjs").read_text(encoding="utf-8")

    assert 'id="line-wrap" type="checkbox" role="switch" checked' in page
    assert ':root[data-line-wrap="off"] .event-text' in styles
    assert "overflow-wrap: normal;" in styles
    assert "white-space: pre;" in styles
    assert 'safeStore("tfr.lineWrap", "off")' in application
    assert "direction && lineWrapPreference()" in application


def test_pointer_opened_event_details_do_not_retain_transcript_focus() -> None:
    asset_directory = files("tfr").joinpath("web")
    application = asset_directory.joinpath("app.mjs").read_text(encoding="utf-8")
    styles = asset_directory.joinpath("styles.css").read_text(encoding="utf-8")

    assert "if (pointerActivated) item.blur();" in application
    assert 'setInputModality("pointer")' in application
    assert ':root[data-input-modality="keyboard"] .event:focus-visible' in styles
    assert "a:focus-visible,\n.event:focus-visible" not in styles


def test_history_notices_auto_dismiss() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")

    assert (
        '"The Gateway restarted. Showing a fresh retained history.",\n        6000,' in application
    )
    assert "showHistoryNotice(decision.message, 10000)" in application
    assert "if (connection.ready) recordLiveHistoryEvent(world, event);" in application
    assert "event.world === state.selectedWorld && !state.historyReset" in application
    assert "if (evicted) updateHistoryNotice();" in application
    assert 'available_count: "0"' in application


def test_unpair_cleanup_clears_transcript_and_reconnect_state() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")
    start = application.index("async function clearLocalData() {")
    end = application.index("\nasync function unpairDevice", start)
    cleanup = application[start:end]

    assert "connection.stop()?.close();" in cleanup
    assert "resetGatewayState();" in cleanup
    assert "state.worlds = [];" in cleanup
    assert "state.drafts = new Map();" in cleanup
    assert "state.commandHistory = new Map();" in cleanup


def test_pwa_bounds_gateway_connection_attempts() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")

    assert "const CONNECTION_TIMEOUT_MS = 8000;" in application
    assert (
        'setConnection(navigator.onLine ? "Gateway unavailable" : "Offline", "error")'
        in application
    )
    assert "signal: controller.signal" in application
    assert "const connection = createConnectionLifecycle" in application
    assert "const probeGeneration = connection.beginProbe();" in application
    assert "if (!connection.probeIsCurrent(probeGeneration)) return;" in application


def test_command_history_uses_a_touch_friendly_restore_sheet() -> None:
    asset_directory = files("tfr").joinpath("web")
    page = asset_directory.joinpath("index.html").read_text(encoding="utf-8")
    styles = asset_directory.joinpath("styles.css").read_text(encoding="utf-8")
    application = asset_directory.joinpath("app.mjs").read_text(encoding="utf-8")

    assert 'id="history-button" class="history-button"' in page
    assert 'id="history-dialog" class="history-dialog"' in page
    assert 'id="history-older"' not in page
    assert 'id="history-newer"' not in page
    assert "[...history].reverse().map" in application
    assert "elements.commandInput.value = text;" in application
    assert "elements.historyDialog.close();" in application
    history_button_start = styles.index("\n.history-button {")
    history_button_end = styles.index("}", history_button_start)
    assert "min-width: 4rem;" in styles[history_button_start:history_button_end]
    assert "min-height: 2.25rem;" in styles[history_button_start:history_button_end]
    history_row_start = styles.index(".history-list button {")
    history_row_end = styles.index("}", history_row_start)
    assert "min-height: 3.25rem;" in styles[history_row_start:history_row_end]


def test_mobile_composer_keeps_a_visible_send_button() -> None:
    asset_directory = files("tfr").joinpath("web")
    page = asset_directory.joinpath("index.html").read_text(encoding="utf-8")
    styles = asset_directory.joinpath("styles.css").read_text(encoding="utf-8")

    assert 'id="send-button" class="send-button"' in page
    assert ".send-button {" in styles


def test_world_composer_uses_native_spelling_but_secret_and_lab_inputs_do_not() -> None:
    page = files("tfr").joinpath("web", "index.html").read_text(encoding="utf-8")
    composer = page[page.index('id="command-input"') : page.index('id="send-button"')]
    pairing = page[page.index('id="pairing-link"') : page.index('type="submit"')]
    lab = page[
        page.index('id="effects-lab-command-input"') : page.index(
            'placeholder="/teststreak', page.index('id="effects-lab-command-input"')
        )
    ]

    assert 'spellcheck="true"' in composer and 'autocorrect="on"' in composer
    assert 'spellcheck="false"' in pairing and 'autocorrect="off"' in pairing
    assert 'spellcheck="false"' in lab and 'autocorrect="off"' in lab


def test_mobile_send_submits_before_ios_keyboard_layout_shift() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")
    start = application.index('elements.sendButton.addEventListener(\n  "touchstart"')
    end = application.index("\nelements.commandInput.addEventListener", start)
    touch_handler = application[start:end]

    assert "event.preventDefault();" in touch_handler
    assert "elements.composer.requestSubmit(elements.sendButton);" in touch_handler
    assert "{ passive: false }" in touch_handler


def test_mobile_keyboard_preserves_live_edge_without_moving_header() -> None:
    asset_directory = files("tfr").joinpath("web")
    application = asset_directory.joinpath("app.mjs").read_text(encoding="utf-8")
    styles = asset_directory.joinpath("styles.css").read_text(encoding="utf-8")

    assert "preserveLiveDuringViewportChange = readingState().atLive;" in application
    assert "elements.transcript.scrollTop = elements.transcript.scrollHeight;" in application
    assert 'toggleAttribute("data-input-focused", inputFocused)' in application
    assert ":root[data-input-focused] .composer" in styles
    assert "@media (orientation: landscape), (max-height: 500px)" in styles
    assert ":root[data-input-focused] .topbar" not in styles
    assert ":root[data-input-focused] .history-button" in styles
    assert "-webkit-text-size-adjust: 100%;" in styles


def test_compact_header_world_balls_and_help_are_accessible() -> None:
    asset_directory = files("tfr").joinpath("web")
    page = asset_directory.joinpath("index.html").read_text(encoding="utf-8")
    styles = asset_directory.joinpath("styles.css").read_text(encoding="utf-8")
    application = asset_directory.joinpath("app.mjs").read_text(encoding="utf-8")

    assert 'id="world-signal"' not in page
    assert 'id="world-activity"' in page
    assert 'id="help-button"' in page
    assert 'id="help-dialog"' in page
    assert "min-height: 3.25rem;" in styles
    assert ".world-activity-dot.connected::before" in styles
    assert ".world-activity-dot.unread::before" in styles
    assert ".world-activity-dot.active::before" in styles
    assert 'indicator = document.createElement("button")' in application
    assert 'indicator.addEventListener("click", () => selectWorld' in application
    assert 'indicator.setAttribute("aria-label"' in application
    assert 'safeStore("tfr.helpSeen", "yes")' in application


def test_settings_use_layered_full_height_navigation() -> None:
    asset_directory = files("tfr").joinpath("web")
    page = asset_directory.joinpath("index.html").read_text(encoding="utf-8")
    styles = asset_directory.joinpath("styles.css").read_text(encoding="utf-8")
    application = asset_directory.joinpath("app.mjs").read_text(encoding="utf-8")

    assert "Field console" not in page
    for name in (
        "home",
        "worlds",
        "appearance",
        "composer",
        "notifications",
        "updates",
        "tools",
        "statistics",
        "compatibility",
        "devices",
        "about",
    ):
        assert f'data-settings-page="{name}"' in page
    assert "#settings-dialog {" in styles
    assert "height: calc(var(--viewport-height) - var(--safe-top));" in styles
    assert 'showSettingsPage("home")' in application
    assert "elements.settingsPages.scrollTop = 0;" in application
    assert 'class="close-icon"' in page
    assert "min-width: 44px;" in styles
    assert "width: 18px;" in styles
    assert "env(safe-area-inset-right)" in styles
    assert 'storeSession("tfr.updateDrafts"' in application
    assert 'sessionStorage.removeItem("tfr.updateDrafts")' in application


def test_screen_clear_pull_has_short_visual_travel() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")

    assert "const SCREEN_CLEAR_PULL_DISTANCE = 64;" in application
    assert "Math.min(distance * 0.1, 6)" in application


def test_pwa_uses_accessible_viewport_and_prevents_ios_focus_zoom() -> None:
    asset_directory = files("tfr").joinpath("web")
    page = asset_directory.joinpath("index.html").read_text(encoding="utf-8")
    repair = asset_directory.joinpath("repair.html").read_text(encoding="utf-8")
    styles = asset_directory.joinpath("styles.css").read_text(encoding="utf-8")

    viewport = "width=device-width, initial-scale=1, viewport-fit=cover"
    assert f'content="{viewport}"' in page
    assert f'content="{viewport}"' in repair
    assert "maximum-scale" not in page
    assert "user-scalable" not in page
    assert 'input[type="text"]' in styles
    assert 'input[type="url"]' in styles
    assert "font-size: max(1rem, 16px);" in styles
    assert "touch-action: manipulation;" in styles
    assert 'id="text-larger"' in page


def test_pwa_records_only_opt_in_bounded_responsiveness_diagnostics() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")
    instrumentation = (
        files("tfr").joinpath("web", "performance-diagnostics.mjs").read_text(encoding="utf-8")
    )

    assert '"transcript_render_slow"' in application
    assert '"transcript_node_pressure"' in application
    assert 'component: "responsiveness"' in application
    assert 'const ENABLE_DURATION_MS = 24 * 60 * 60 * 1000;' in instrumentation
    assert "const MAX_SAMPLES = 256;" in instrumentation
    assert 'return { status: "disabled" };' in instrumentation


def test_mobile_multiline_paste_opens_a_deliberate_preview() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")

    start = application.index('elements.commandInput.addEventListener("paste"')
    end = application.index('\nelements.commandInput.addEventListener("focus"', start)
    paste_handler = application[start:end]
    assert 'event.clipboardData?.getData("text/plain")' in paste_handler
    assert "isMultilineWorldCommand(text)" in paste_handler
    assert "event.preventDefault();" in paste_handler
    assert "openPastePreview(text);" in paste_handler


def test_live_transcript_rendering_is_batched_and_bounded() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")

    assert "function flushLiveEvents()" in application
    assert "document.createDocumentFragment()" in application
    assert "MAX_ANIMATED_PRESENTATIONS" in application
    assert "requestAnimationFrame(flushLiveEvents)" in application
    assert "window.cancelAnimationFrame(liveRenderFrame)" in application
    assert "if (reading.atLive) elements.transcript.scrollTop" in application
    assert "cancelPresentationAnimations();" in application
    assert "activePresentationAnimations" in application


def test_command_submission_does_not_force_scrollback_to_live() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")
    send_start = application.index("function sendCommand(event) {")
    send_end = application.index("\nfunction moveHistory", send_start)
    send_command = application[send_start:send_end]

    assert "reading.atLive = true" not in send_command
    assert "renderTranscript({ scrollToLive: true })" not in send_command


def test_return_to_live_respects_the_resolved_motion_preference() -> None:
    application = files("tfr").joinpath("web", "app.mjs").read_text(encoding="utf-8")

    assert 'window.matchMedia("(prefers-reduced-motion: reduce)").matches' in application
    assert "motionAllowsAnimation(" in application
    assert '? "smooth"\n            : "auto"' in application
    assert "renderTranscript({ scrollToLive: true, smoothScroll: true });" in application


def make_event(
    *,
    kind: EventKind = EventKind.RAW_OUTPUT,
    text: str = "hello",
    world: str = "alpha",
    actor: Actor | None = None,
    generation: int = 1,
    parser_name: str = "unknown",
) -> Event:
    return Event(
        session_id=UUID("63f755aa-e407-4f78-ae05-f9d62c23f765"),
        world=world,
        connection_generation=generation,
        sequence=1,
        direction=Direction.INBOUND,
        kind=kind,
        canonical_text=text,
        actor=actor,
        parser_name=parser_name,
    )


class FakeRuntime:
    def __init__(self, history: EventHistory) -> None:
        self.gateway_id = UUID("92716400-4bb9-43d2-845f-b8a0e51c9994")
        self.build = BuildIdentity("1.2.3", "a" * 40)
        self.history = history
        self.commands: list[tuple[str, str, str, UUID]] = []
        self.agent_worlds = {"agent-world"}
        self.command_error: Exception | None = None
        self.connection_generation = 1
        self.world_state = "connected"
        self.server = "bare"
        self.encoding = "utf-8"
        self.command_details: list[dict[str, object]] = []
        self.native_focus = False
        self.plugins = PluginManager(
            event_bus=EventBus(),
            command_bus=CommandBus(),
            targets={},
            scope="gateway",
        )

    def native_ui_focused(self) -> bool:
        return self.native_focus

    def world_descriptors(self) -> list[dict[str, object]]:
        return [
            {
                "world": "alpha",
                "state": self.world_state,
                "aliases": ["a"],
                "connection_generation": self.connection_generation,
                "server": self.server,
                "encoding": self.encoding,
                "character": "Hamilton",
            },
            {
                "world": "agent-world",
                "state": "connected",
                "aliases": [],
                "connection_generation": 1,
                "server": "tinymux",
                "character": None,
            },
        ]

    def agent_descriptors(self) -> list[dict[str, object]]:
        return [{"name": f"bot-{world}", "world": world} for world in sorted(self.agent_worlds)]

    async def submit_command(
        self,
        *,
        world: str,
        text: str,
        client_id: str,
        request_id: UUID,
    ) -> None:
        if world != "alpha":
            raise ValueError(f"unknown world: {world}")
        if not text or any(character in text for character in "\r\n\0"):
            raise ValueError("invalid command")
        self.commands.append((world, text, client_id, request_id))

    def submit_command_nowait(
        self,
        *,
        world: str,
        text: str,
        client_id: str,
        request_id: UUID,
        **details: object,
    ) -> None:
        if self.command_error is not None:
            raise self.command_error
        if world != "alpha":
            raise ValueError(f"unknown world: {world}")
        if not text or any(character in text for character in "\r\n\0"):
            raise ValueError("invalid command")
        self.commands.append((world, text, client_id, request_id))
        self.command_details.append(details)


class StubManagedWebServer:
    def __init__(self, origin: str) -> None:
        self.origin = origin
        self.stopped = False

    def create_pairing_url(self, label: str) -> str:
        return f"{self.origin}/#pair={label}"

    async def stop(self) -> None:
        self.stopped = True


def test_portable_screen_clear_config_exposes_supported_loaded_effects() -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 10}))
    runtime.plugins._loaded_plugins.extend(["water_ripple", "unportable_effect"])
    runtime.plugins.config = {"water_ripple": {"duration_seconds": 4, "frames_per_second": 20}}
    runtime.screen_clear_mode = "locked"
    runtime.screen_clear_effect = "water_ripple"

    assert portable_screen_clear_config(runtime) == {
        "mode": "locked",
        "effect": "water_ripple",
        "effects": [{"name": "water_ripple", "duration_ms": 4000, "frames_per_second": 20.0}],
    }


def test_portable_screen_clear_config_exposes_allowlisted_effect_options() -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 10}))
    runtime.plugins._loaded_plugins.extend(
        ["acid_rain", "sandstorm", "spotlight", "water", "neon_melt", "wax_melt"]
    )
    runtime.plugins.config = {
        "acid_rain": {"density": 0.8, "streak_length": 7},
        "sandstorm": {"direction": "right-to-left", "gust_strength": 2},
        "spotlight": {"spotlight_count": 4, "edge_softness": 99},
        "water": {"color_mode": "dynamic", "slosh_strength": 0.4, "gravity": 50},
    }

    assert portable_screen_clear_config(runtime)["effects"] == [
        {
            "name": "acid_rain",
            "duration_ms": 3000,
            "frames_per_second": 24.0,
            "options": {"density": 0.8, "streak_length": 7},
        },
        {
            "name": "sandstorm",
            "duration_ms": 2800,
            "frames_per_second": 24.0,
            "options": {"direction": "right-to-left", "gust_strength": 2},
        },
        {
            "name": "spotlight",
            "duration_ms": 3600,
            "frames_per_second": 24.0,
            "options": {"spotlight_count": 4},
        },
        {
            "name": "water",
            "duration_ms": 5000,
            "frames_per_second": 30.0,
            "options": {"color_mode": "dynamic", "slosh_strength": 0.4},
        },
        {
            "name": "neon_melt",
            "duration_ms": 3000,
            "frames_per_second": 24.0,
        },
        {
            "name": "wax_melt",
            "duration_ms": 3800,
            "frames_per_second": 24.0,
        },
    ]


async def test_on_demand_manager_configures_only_an_unused_serve_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WebGatewayManager(
        object(),  # type: ignore[arg-type]
        configured_origin=None,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=100,
        speaking_streaks_enabled=True,
    )
    serve_status: dict[str, object] = {"Web": {}}
    calls: list[tuple[str, ...]] = []

    async def start_server(self: WebGatewayManager, origin: str) -> None:
        self._server = StubManagedWebServer(origin)  # type: ignore[assignment]

    async def tailscale(_self: WebGatewayManager, *arguments: str) -> str:
        calls.append(arguments)
        if arguments == ("status", "--json"):
            return json.dumps(
                {
                    "BackendState": "Running",
                    "Self": {"DNSName": "gateway.example.ts.net."},
                }
            )
        if arguments == ("serve", "status", "--json"):
            return json.dumps(serve_status)
        if arguments == (
            "serve",
            "--bg",
            "--yes",
            "http://127.0.0.1:7348",
        ):
            serve_status["Web"] = {
                "gateway.example.ts.net:443": {
                    "Handlers": {"/": {"Proxy": "http://127.0.0.1:7348"}}
                }
            }
            return ""
        raise AssertionError(arguments)

    monkeypatch.setattr(WebGatewayManager, "_start_server", start_server)
    monkeypatch.setattr(WebGatewayManager, "_tailscale", tailscale)

    result = await manager.pair_device("Phone")

    assert result["pairing_url"] == f"{ORIGIN}/#pair=Phone"
    assert result["setup"] == {"backend_started": True, "serve_configured": True}
    assert ("serve", "--bg", "--yes", "http://127.0.0.1:7348") in calls
    assert json.loads((tmp_path / "web" / "provisioning.json").read_text())["origin"] == ORIGIN


async def test_on_demand_manager_refuses_a_conflicting_serve_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WebGatewayManager(
        object(),  # type: ignore[arg-type]
        configured_origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=100,
        speaking_streaks_enabled=True,
    )

    async def start_server(self: WebGatewayManager, origin: str) -> None:
        self._server = StubManagedWebServer(origin)  # type: ignore[assignment]

    async def tailscale(_self: WebGatewayManager, *arguments: str) -> str:
        assert arguments == ("serve", "status", "--json")
        return json.dumps(
            {
                "Web": {
                    "gateway.example.ts.net:443": {
                        "Handlers": {"/": {"Proxy": "http://127.0.0.1:9000"}}
                    }
                }
            }
        )

    monkeypatch.setattr(WebGatewayManager, "_start_server", start_server)
    monkeypatch.setattr(WebGatewayManager, "_tailscale", tailscale)

    with pytest.raises(ValueError, match="already used.*did not replace"):
        await manager.pair_device("Phone")

    assert manager.active is False


def test_browser_projection_is_plain_and_excludes_agent_events() -> None:
    projected = browser_event(4, make_event(text="\x1b[31m<script>x</script>\x1b[0m\x07"))

    assert projected is not None
    assert projected["cursor"] == "4"
    assert projected["event"]["text"] == "<script>x</script>"
    assert "metadata" not in projected["event"]
    assert browser_event(5, make_event(kind=EventKind.AGENT_REQUEST)) is None
    assert (
        browser_event(
            6,
            make_event(
                kind=EventKind.COMMAND,
                actor=Actor(ActorType.AGENT, "bot"),
            ),
        )
        is None
    )


def test_browser_projection_bounds_large_event_text() -> None:
    projected = browser_event(1, make_event(text="é" * 10_000))

    assert projected is not None
    assert projected["event"]["text_truncated"] is True
    assert len(projected["event"]["text"].encode("utf-8")) < 8_200


def test_browser_projection_always_fits_wire_limit_after_optional_fields() -> None:
    text = "".join(f"\x1b[{31 + index % 2}m😀" for index in range(2_048))
    original = make_event(text=text)
    event = replace(
        original,
        provenance=Provenance(
            sender_name="😀" * 64,
            owner_name="😀" * 64,
            server_source="😀" * 64,
        ),
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert len(json.dumps(projected, ensure_ascii=True).encode("utf-8")) <= (
        gateway_web.MAX_WEB_MESSAGE_BYTES
    )


def test_browser_projection_emits_safe_exact_style_runs() -> None:
    projected = browser_event(
        1,
        make_event(text="plain \x1b[1;4;31;44mstyled\x1b[0m <script>雪</script>"),
    )

    assert projected is not None
    assert projected["event"]["text"] == "plain styled <script>雪</script>"
    assert (
        "".join(run["text"] for run in projected["event"]["text_runs"])
        == projected["event"]["text"]
    )
    styled = next(run for run in projected["event"]["text_runs"] if run["text"] == "styled")
    assert styled["style"] == {
        "foreground": "#aa0000",
        "background": "#0000aa",
        "bold": True,
        "underline": True,
    }


def test_browser_projection_emits_bounded_portable_presentation() -> None:
    manager = PluginManager(
        event_bus=EventBus(),
        command_bus=CommandBus(),
        targets={},
        scope="gateway",
    )
    manager._registrar("fixture").register_presentation_decorator(
        "pulse",
        lambda _event, _text: (
            color_pulse(
                0,
                5,
                base_color="#a9914a",
                accent_color="#fff08a",
                repeat_count=2,
            ),
        ),
    )

    projected = browser_event(1, make_event(text="Alice says hello"), manager)

    assert projected is not None
    assert projected["event"]["presentation"] == {
        "version": 1,
        "programs": [
            {
                "start": 0,
                "end": 5,
                "duration_ms": 1200,
                "repeat_ms": 6000,
                "repeat_count": 2,
                "frames_per_second": 20.0,
                "variants": [
                    {
                        "requires": ["foreground_color", "timeline"],
                        "style": {"foreground": "#a9914a"},
                        "foreground_keyframes": [
                            {"at": 0.0, "color": "#a9914a"},
                            {"at": 0.5, "color": "#fff08a"},
                            {"at": 1.0, "color": "#a9914a"},
                        ],
                    }
                ],
                "reduced_motion": {"foreground": "#fff08a", "bold": True},
                "fallback": {"foreground": "#a9914a"},
            }
        ],
    }


def test_browser_projection_infers_bare_speaker_for_who_presentation() -> None:
    manager = PluginManager(
        event_bus=EventBus(),
        command_bus=CommandBus(),
        targets={},
        scope="gateway",
    )

    def present(event: Event, _text: str):
        if (
            event.kind is EventKind.POSE
            and event.provenance is not None
            and event.provenance.sender_name == "Alice"
        ):
            return (color_pulse(0, 5, base_color="#a9914a", accent_color="#fff08a"),)
        return ()

    manager._registrar("fixture").register_presentation_decorator("speaker", present)

    projected = browser_event(
        1,
        make_event(text="Alice   00:12   3m   connected", parser_name="rhost"),
        manager,
    )

    assert projected is not None
    assert "presentation" in projected["event"]
    assert projected["event"]["kind"] == "raw_output"
    assert "provenance" not in projected["event"]


def test_browser_projection_omits_invalid_presentation_without_dropping_text() -> None:
    manager = PluginManager(
        event_bus=EventBus(),
        command_bus=CommandBus(),
        targets={},
        scope="gateway",
    )
    manager._registrar("fixture").register_presentation_decorator(
        "outside",
        lambda _event, _text: (color_pulse(0, 99, base_color="#a9914a", accent_color="#fff08a"),),
    )

    projected = browser_event(1, make_event(text="short"), manager)

    assert projected is not None
    assert projected["event"]["text"] == "short"
    assert "presentation" not in projected["event"]
    assert set(manager.registry.presentation_decorators) == {"outside"}
    diagnostic = manager.diagnostics.entries()[0]
    assert diagnostic.code == "program_rejected"
    assert diagnostic.message == "presentation target extends beyond visible text"


def test_browser_projection_discards_osc_cursor_and_malformed_controls() -> None:
    projected = browser_event(
        1,
        make_event(
            text=(
                "before\x1b]8;;https://evil.example\x07link\x1b]8;;\x07\x1b[2J\x01\x02after\x1b[31"
            )
        ),
    )

    assert projected is not None
    assert projected["event"]["text"] == "beforelinkafter"
    assert "text_runs" not in projected["event"]


def test_browser_projection_bounds_adversarial_style_runs() -> None:
    text = "".join(f"\x1b[{31 + index % 2}mX" for index in range(300))

    projected = browser_event(1, make_event(text=text))

    assert projected is not None
    assert projected["event"]["text"] == "X" * 300
    assert "text_runs" not in projected["event"]


def test_browser_projection_uses_full_ascii_source_budget_before_sanitizing() -> None:
    projected = browser_event(1, make_event(text="\x1b[31m" * 3_000 + "hello"))

    assert projected is not None
    assert projected["event"]["text"] == "hello"
    assert projected["event"]["text_truncated"] is False


def test_browser_projection_includes_world_transition_details() -> None:
    original = make_event(kind=EventKind.CONNECTION, text="")
    event = replace(
        original,
        direction=Direction.INTERNAL,
        metadata={
            "state": "reconnect_wait",
            "error": "remote closed",
            "delay_seconds": 5,
        },
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["connection_state"] == "reconnect_wait"
    assert projected["event"]["connection_error"] == "remote closed"
    assert projected["event"]["reconnect_delay_seconds"] == 5


def test_browser_projection_bounds_and_sanitizes_provenance() -> None:
    event = make_event()
    event = Event(
        session_id=event.session_id,
        world=event.world,
        connection_generation=event.connection_generation,
        sequence=event.sequence,
        direction=event.direction,
        kind=event.kind,
        canonical_text=event.canonical_text,
        provenance=Provenance(sender_name="\x1b[31m" + "é" * 1_000),
    )

    projected = browser_event(1, event)

    assert projected is not None
    sender = projected["event"]["provenance"]["sender_name"]
    assert "\x1b" not in sender
    assert len(sender.encode("utf-8")) < 264


def test_browser_source_accounting_uses_the_projected_message_text() -> None:
    original = make_event(text="short")
    event = Event(
        session_id=original.session_id,
        world=original.world,
        connection_generation=original.connection_generation,
        sequence=original.sequence,
        direction=original.direction,
        kind=original.kind,
        canonical_text=original.canonical_text,
        provenance=Provenance(sender_name="sender"),
        spoof=SpoofAssessment(
            status=SpoofStatus.SPOOFED,
            speaker="Sender",
            speaker_span=(0, 6),
            suspected_sender="x" * 300,
            attribution_confidence=Confidence.HIGH,
        ),
        metadata={"message_text": "m" * 500},
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["text"] == "m" * 500
    assert gateway_web._browser_source_bytes(event) == 806


def test_browser_projection_preserves_message_ansi_while_hiding_nospoof_prefix() -> None:
    original = make_event(kind=EventKind.SAY, text="unused")
    event = Event(
        session_id=original.session_id,
        world=original.world,
        connection_generation=original.connection_generation,
        sequence=original.sequence,
        direction=original.direction,
        kind=original.kind,
        canonical_text="\x1b[36m[Widget(#1),saypose]\x1b[0m \x1b[31mWidget says hi\x1b[0m",
        plain_text="[Widget(#1),saypose] Widget says hi",
        display_text="\x1b[31mWidget says hi\x1b[0m",
        provenance=Provenance(sender_name="Widget", server_source="saypose"),
        metadata={"message_text": "Widget says hi"},
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["text"] == "Widget says hi"
    assert projected["event"]["text_runs"] == [
        {"text": "Widget says hi", "style": {"foreground": "#aa0000"}}
    ]


def test_browser_projection_reconstructs_ansi_message_when_display_includes_prefix() -> None:
    original = make_event(kind=EventKind.SAY, text="unused")
    canonical = "\x1b[36m[Widget(#1),saypose]\x1b[0m \x1b[31mWidget says hi\x1b[0m"
    event = Event(
        session_id=original.session_id,
        world=original.world,
        connection_generation=original.connection_generation,
        sequence=original.sequence,
        direction=original.direction,
        kind=original.kind,
        canonical_text=canonical,
        plain_text="[Widget(#1),saypose] Widget says hi",
        display_text=canonical,
        provenance=Provenance(sender_name="Widget", server_source="saypose"),
        metadata={"message_text": "Widget says hi"},
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["text"] == "Widget says hi"
    assert projected["event"]["text_runs"] == [
        {"text": "Widget says hi", "style": {"foreground": "#aa0000"}}
    ]


def test_browser_projection_extracts_ansi_message_with_trailing_framing() -> None:
    original = make_event(kind=EventKind.SAY, text="unused")
    event = Event(
        session_id=original.session_id,
        world=original.world,
        connection_generation=original.connection_generation,
        sequence=original.sequence,
        direction=original.direction,
        kind=original.kind,
        canonical_text="[Widget(#1),saypose] \x1b[31mWidget says hi\x1b[0m\r\n",
        plain_text="[Widget(#1),saypose] Widget says hi\r\n",
        display_text="\x1b[31mWidget says hi\x1b[0m\r\n",
        provenance=Provenance(sender_name="Widget", server_source="saypose"),
        metadata={"message_text": "Widget says hi"},
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["text"] == "Widget says hi"
    assert projected["event"]["text_runs"] == [
        {"text": "Widget says hi", "style": {"foreground": "#aa0000"}}
    ]


def test_tinymush_bold_red_output_reaches_browser_as_colored_text_run() -> None:
    raw = "[Widget(#1)] \x1b[1;31mhi\x1b[0m\r\n"
    parsed = TinyMushAdapter().parse(raw)
    original = make_event(kind=parsed.kind, text=raw)
    event = Event(
        session_id=original.session_id,
        world=original.world,
        connection_generation=original.connection_generation,
        sequence=original.sequence,
        direction=original.direction,
        kind=parsed.kind,
        canonical_text=parsed.canonical_text,
        plain_text=parsed.plain_text,
        display_text=parsed.display_text,
        provenance=parsed.provenance,
        parser_name=parsed.parser_name,
        parser_version=parsed.parser_version,
        confidence=parsed.confidence,
        metadata={"message_text": parsed.message_text},
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["text"] == "hi\r\n"
    assert projected["event"]["text_runs"] == [
        {
            "text": "hi",
            "style": {"foreground": "#aa0000", "bold": True},
        },
        {"text": "\r\n", "style": {}},
    ]


def test_browser_projection_reports_verified_nospoof_source() -> None:
    original = make_event(kind=EventKind.SAY, text='You say, "Hello"')
    event = Event(
        session_id=original.session_id,
        world=original.world,
        connection_generation=original.connection_generation,
        sequence=original.sequence,
        direction=original.direction,
        kind=original.kind,
        canonical_text=original.canonical_text,
        provenance=Provenance(
            sender_name="Black2",
            server_source="saypose",
            confidence=Confidence.HIGH,
        ),
        spoof=SpoofAssessment(
            status=SpoofStatus.NOT_SPOOFED,
            speaker="You",
            speaker_span=(0, 3),
        ),
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["spoof_status"] == "not_spoofed"
    assert projected["event"]["text_runs"] == [
        {"text": "You", "style": {}, "role": "speaker"},
        {"text": ' say, "Hello"', "style": {}},
    ]


def test_browser_projection_promotes_tinymux_terse_pose_for_display() -> None:
    original = make_event(kind=EventKind.RAW_OUTPUT, text="Blood waves.")
    event = replace(
        original,
        provenance=Provenance(
            sender_dbref=42,
            adapter="tinymux",
            confidence=Confidence.HIGH,
        ),
        parser_name="tinymux",
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["kind"] == "pose"
    assert projected["event"]["provenance"]["sender_name"] == "Blood"
    assert projected["event"]["provenance"]["confidence"] == "inferred"


def test_browser_projection_reports_mismatched_say_speaker_as_spoofed() -> None:
    original = make_event(kind=EventKind.SAY, text='Alice says, "Hello"')
    event = Event(
        session_id=original.session_id,
        world=original.world,
        connection_generation=original.connection_generation,
        sequence=original.sequence,
        direction=original.direction,
        kind=original.kind,
        canonical_text=original.canonical_text,
        provenance=Provenance(sender_name="Widget", confidence=Confidence.HIGH),
        spoof=SpoofAssessment(
            status=SpoofStatus.SPOOFED,
            speaker="Alice",
            speaker_span=(0, 5),
        ),
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["spoof_status"] == "spoofed"
    assert projected["event"]["text_runs"][0] == {
        "text": "Alice",
        "style": {},
        "role": "speaker",
    }


def test_browser_projection_reports_inferred_multiline_spoof_sender() -> None:
    original = make_event(kind=EventKind.SAY, text='Bob says, "Hello"')
    event = Event(
        session_id=original.session_id,
        world=original.world,
        connection_generation=original.connection_generation,
        sequence=original.sequence,
        direction=original.direction,
        kind=original.kind,
        canonical_text=original.canonical_text,
        spoof=SpoofAssessment(
            status=SpoofStatus.SPOOFED,
            speaker="Bob",
            speaker_span=(0, 3),
            reason=SpoofReason.MISSING_NOSPOOF_PREFIX,
            suspected_sender="Black2",
            attribution_confidence=Confidence.INFERRED,
        ),
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert projected["event"]["spoof_reason"] == "missing_nospoof_prefix"
    assert projected["event"]["spoof_sender"] == "Black2"
    assert projected["event"]["spoof_sender_confidence"] == "inferred"


def test_browser_projection_does_not_infer_spoof_status_without_source() -> None:
    original = make_event()
    event = Event(
        session_id=original.session_id,
        world=original.world,
        connection_generation=original.connection_generation,
        sequence=original.sequence,
        direction=original.direction,
        kind=original.kind,
        canonical_text=original.canonical_text,
        provenance=Provenance(sender_name="Widget", confidence=Confidence.HIGH),
    )

    projected = browser_event(1, event)

    assert projected is not None
    assert "spoof_status" not in projected["event"]


async def paired_client(
    tmp_path: Path,
    runtime: FakeRuntime,
    *,
    snapshot_events: int = 20,
    speaking_streaks_enabled: bool = True,
    update_request_factory: object | None = None,
    compatibility_status_factory: object | None = None,
) -> tuple[WebGatewayServer, TestClient, str]:
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=snapshot_events,
        speaking_streaks_enabled=speaking_streaks_enabled,
        ui_store=UiStore(tmp_path / "managed"),
        update_request_factory=update_request_factory,
        compatibility_status_factory=compatibility_status_factory,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    url = gateway.create_pairing_url("Test iPhone")
    code = parse_qs(urlsplit(url).fragment)["pair"][0]
    response = await client.post(
        "/api/pair",
        json={"code": code},
        headers=PUBLIC_HEADERS,
    )
    assert response.status == 200
    cookie = SimpleCookie()
    cookie.load(response.headers["Set-Cookie"])
    morsel = cookie[SESSION_COOKIE]
    assert morsel["secure"]
    assert morsel["httponly"]
    assert morsel["samesite"] == "Strict"
    assert 0 < int(morsel["max-age"]) <= 180 * 24 * 60 * 60
    assert parsedate_to_datetime(morsel["expires"]).timestamp() > time.time()
    return gateway, client, morsel.value


async def test_authenticated_pwa_reads_redacted_compatibility_status(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    report = {
        "report_version": 1,
        "compatibility_floor": "0.1.122",
        "ready_for_cleanup": True,
        "clients": [],
        "blockers": [],
        "warnings": [],
    }
    _gateway, client, token = await paired_client(
        tmp_path,
        runtime,
        compatibility_status_factory=lambda: report,
    )
    headers = {**NAVIGATION_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        response = await client.get("/api/compatibility", headers=headers)
        assert response.status == 200
        assert await response.json() == report
    finally:
        await client.close()


async def test_authenticated_device_manages_private_push_subscription(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    subscription = {
        "endpoint": "https://web.push.apple.com/device-token",
        "keys": {"p256dh": P256DH, "auth": PUSH_AUTH},
    }
    preferences = {
        "any_activity": False,
        "worlds": [],
        "mentions": False,
        "pages": True,
        "preview": "details",
    }
    try:
        initial = await client.get("/api/push", headers=headers)
        assert initial.status == 200
        initial_value = await initial.json()
        assert initial_value["subscribed"] is False
        assert isinstance(initial_value["public_key"], str)

        registered = await client.put(
            "/api/push",
            headers=headers,
            json={"subscription": subscription, "preferences": preferences},
        )
        assert registered.status == 200
        assert (await registered.json())["subscribed"] is True
        assert gateway.devices.device_descriptors()[0]["push_enabled"] is True
        stored = gateway.devices.authenticate(token)
        assert stored is not None and stored.push is not None
        assert stored.push.preferences.preview == "details"
        assert stored.push.preferences.mentions is False

        removed = await client.delete("/api/push", headers=headers)
        assert removed.status == 200
        assert (await removed.json()) == {"subscribed": False}
        assert gateway.devices.device_descriptors()[0]["push_enabled"] is False
    finally:
        await client.close()


async def test_authenticated_pwa_creates_remote_ui_pairing_code(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        response = await client.post("/api/ui-pairing", headers=headers)
        assert response.status == 200
        value = await response.json()
        assert value["code"].startswith("tfr-pair-v1:")
        assert value["expires_at"].endswith("Z")
    finally:
        await client.close()


async def test_authenticated_pwa_queries_structured_statistics(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    queries: list[dict[str, object]] = []

    async def statistics(query: dict[str, object]) -> dict[str, object]:
        queries.append(query)
        return {
            "view": "summary",
            "world": "alpha",
            "summary": {"lines": 12, "speakers": 3},
            "scanned_lines": 12,
        }

    runtime.statistics = statistics  # type: ignore[attr-defined]
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        response = await client.post(
            "/api/statistics",
            headers=headers,
            json={"view": "summary", "world": "alpha", "top": 10},
        )
        assert response.status == 200
        assert (await response.json())["summary"]["lines"] == 12
        assert queries == [{"view": "summary", "world": "alpha", "top": 10}]

        forbidden = await client.post(
            "/api/statistics",
            headers=headers,
            json={"view": "summary", "world": "agent-world"},
        )
        assert forbidden.status == 403

        async def failing_statistics(_query: dict[str, object]) -> dict[str, object]:
            raise RuntimeError("private path /Users/operator/recall.db")

        runtime.statistics = failing_statistics  # type: ignore[attr-defined]
        failed = await client.post(
            "/api/statistics",
            headers=headers,
            json={"view": "summary", "world": "alpha"},
        )
        assert failed.status == 400
        assert await failed.text() == "Statistics are unavailable for this request"
    finally:
        await client.close()


async def test_authenticated_pwa_lists_and_revokes_other_web_devices(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    gateway, client, token = await paired_client(tmp_path, runtime)
    pairing_url = gateway.create_pairing_url("Other phone")
    code = parse_qs(urlsplit(pairing_url).fragment)["pair"][0]
    other, _other_token = await gateway.devices.redeem(code, "black@example.com")
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        listed = await client.get("/api/devices", headers=headers)
        assert listed.status == 200
        devices = (await listed.json())["devices"]
        assert len(devices) == 2
        assert sum(device["current"] for device in devices) == 1
        assert all("token" not in key for device in devices for key in device)

        revoked = await client.delete(f"/api/devices/{other.device_id}", headers=headers)
        assert revoked.status == 200
        assert gateway.devices.authenticate_by_id(other.device_id) is None

        current_id = next(device["device_id"] for device in devices if device["current"])
        current = await client.delete(f"/api/devices/{current_id}", headers=headers)
        assert current.status == 400
    finally:
        await client.close()


async def test_pwa_update_status_is_bounded_when_updates_are_unavailable(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        response = await client.get("/api/updates", headers=headers)
        assert response.status == 200
        assert await response.json() == {
            "managed": False,
            "channel": None,
            "installed": {"version": "1.2.3", "commit": "a" * 40, "protocol": 2},
            "checked_at": None,
            "available": False,
            "available_version": None,
            "release_url": None,
            "error": "Update checks are unavailable",
        }
    finally:
        await client.close()


async def test_authenticated_pwa_can_initiate_managed_gateway_update(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    calls = 0

    async def update() -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"updated": True, "version": "1.2.4", "release_url": "https://example.com"}

    gateway, client, token = await paired_client(
        tmp_path,
        runtime,
        update_request_factory=update,
    )
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        response = await client.post("/api/updates/apply", headers=headers)
        assert response.status == 202
        assert (await response.json())["version"] == "1.2.4"
        assert calls == 1

        async def failing_update() -> dict[str, object]:
            raise RuntimeError("secret token and /private/release/path")

        gateway.update_request_factory = failing_update
        failed = await client.post("/api/updates/apply", headers=headers)
        assert failed.status == 400
        assert await failed.text() == "Gateway update could not be started"
    finally:
        await client.close()


def test_push_policy_is_private_inbound_and_trigger_bounded() -> None:
    page = make_event(text="Alice pages: hello", kind=EventKind.PAGE)
    mention = replace(
        make_event(text='Alice says, "Barnaby, hello"', kind=EventKind.SAY),
        provenance=Provenance(sender_name="Alice", confidence=Confidence.HIGH),
    )
    ordinary = make_event(text='Alice says, "hello"', kind=EventKind.SAY)
    pose_mention = replace(
        make_event(text="Alice mentions Barnaby", kind=EventKind.POSE),
        provenance=Provenance(sender_name="Alice", confidence=Confidence.HIGH),
    )
    defaults = PushPreferences(worlds=("alpha",))

    assert _push_event_matches(page, defaults, character_name="Barnaby") is True
    assert _push_event_matches(mention, defaults, character_name="Barnaby") is True
    assert (
        _push_event_matches(
            mention,
            PushPreferences(worlds=("alpha",), mentions=False),
            character_name="Barnaby",
        )
        is False
    )
    assert _push_event_matches(ordinary, defaults, character_name="Barnaby") is False
    assert _push_event_matches(pose_mention, defaults, character_name="Barnaby") is False
    assert (
        _push_event_matches(
            replace(mention, direction=Direction.OUTBOUND), defaults, character_name="Barnaby"
        )
        is False
    )
    assert (
        _push_event_matches(replace(mention, redacted=True), defaults, character_name="Barnaby")
        is False
    )
    assert (
        _push_event_matches(replace(page, world="beta"), defaults, character_name="Barnaby")
        is False
    )


def test_connector_diagnostics_include_current_bounded_backoff_status(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    runtime.world_descriptors = lambda: [
        {
            "world": "alpha",
            "state": "reconnect_wait",
            "reconnect": {
                "attempt": 8,
                "delay_seconds": 120.0,
                "retry_elapsed_seconds": 240.0,
                "retry_remaining_seconds": 6960.0,
            },
        }
    ]
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=5,
    )

    entries = gateway.diagnostic_entries("connector")

    assert entries[-1]["code"] == "current_status"
    assert entries[-1]["message"] == (
        "World alpha state=reconnect_wait; attempt=8, delay_seconds=120.0, "
        "retry_elapsed_seconds=240.0, retry_remaining_seconds=6960.0"
    )


def test_websocket_reconnect_resets_push_latch_only_when_initially_visible() -> None:
    assert _initial_web_visibility(None) is False
    assert _initial_web_visibility("hidden") is False
    assert _initial_web_visibility("visible") is True
    with pytest.raises(ValueError, match="visibility"):
        _initial_web_visibility("unknown")


async def test_successful_push_latches_device_until_visibility_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    gateway, client, token = await paired_client(tmp_path, runtime)
    device = gateway.devices.authenticate(token)
    assert device is not None
    device = await gateway.devices.set_push_subscription(
        device.device_id,
        endpoint="https://web.push.apple.com/device-token",
        p256dh=P256DH,
        auth=PUSH_AUTH,
        preferences=PushPreferences(worlds=("alpha",), pages=True),
    )
    calls = 0

    async def send(
        _endpoint: str,
        _p256dh: str,
        _auth: str,
        *,
        world: str | None = None,
        reason: str | None = None,
    ) -> PushResult:
        nonlocal calls
        calls += 1
        assert world is None
        assert reason is None
        return PushResult(delivered=True, status=201)

    monkeypatch.setattr(gateway.push_sender, "send", send)
    try:
        visible_socket = object()
        gateway._active_sockets[device.device_id].add(visible_socket)  # type: ignore[arg-type]
        gateway._visible_sockets.add(visible_socket)  # type: ignore[arg-type]
        await gateway._push_for_device(
            device,
            make_event(text="Alice pages: visible", kind=EventKind.PAGE),
            "Barnaby",
        )
        assert calls == 0
        gateway._visible_sockets.clear()
        runtime.native_focus = True
        await gateway._push_for_device(
            device,
            make_event(text="Alice pages: native UI focused", kind=EventKind.PAGE),
            "Barnaby",
        )
        assert calls == 0
        runtime.native_focus = False
        await gateway._push_for_device(
            device,
            make_event(text="Alice pages: hello", kind=EventKind.PAGE),
            "Barnaby",
        )
        latched = gateway.devices.authenticate(token)
        assert latched is not None and latched.push is not None and latched.push.latched is True
        await gateway._push_for_device(
            latched,
            make_event(text="Alice pages: again", kind=EventKind.PAGE),
            "Barnaby",
        )
        assert calls == 1
        assert gateway._push_last_result[device.device_id]["reason"] == "page"
        assert gateway._push_last_result[device.device_id]["event_kind"] == "page"
    finally:
        await client.close()


async def test_pwa_reports_bounded_authenticated_diagnostics(tmp_path: Path) -> None:
    bus = EventBus()
    runtime = FakeRuntime(EventHistory(bus, {"alpha": 5}))
    gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {
        **PUBLIC_HEADERS,
        "Cookie": f"{SESSION_COOKIE}={token}",
        "Content-Type": "application/json",
    }
    try:
        response = await client.post(
            "/api/diagnostics",
            headers=headers,
            json={
                "severity": "warning",
                "component": "presentation",
                "code": "palette_front_rejected",
                "operation": "speaker:wedge",
            },
        )
        assert response.status == 200
        entries = gateway.diagnostic_entries("presentations")
        assert entries[0]["code"] == "palette_front_rejected"
        assert entries[0]["client"] == "pwa"
        assert entries[0]["ui_name"] == "Test iPhone · PWA"
        assert "device_id_suffix" in entries[0]

        hostile = await client.post(
            "/api/diagnostics",
            headers=headers,
            json={
                "component": "web",
                "code": "bad",
                "message": "secret\ncommand",
            },
        )
        assert hostile.status == 400
    finally:
        await client.close()
        await bus.close()


async def test_pwa_credential_cannot_rename_or_forget_ui_records(tmp_path: Path) -> None:
    bus = EventBus()
    runtime = FakeRuntime(EventHistory(bus, {"alpha": 5}))
    gateway, client, token = await paired_client(tmp_path, runtime)
    assert gateway.ui_store is not None
    original = gateway.ui_store.records()[0]
    headers = {
        **PUBLIC_HEADERS,
        "Cookie": f"{SESSION_COOKIE}={token}",
        "Content-Type": "application/json",
    }
    try:
        renamed = await client.post(
            "/api/ui/rename",
            headers=headers,
            json={"target": original.display_name, "name": "Compromised"},
        )
        forgotten = await client.post(
            "/api/ui/forget",
            headers=headers,
            json={"target": original.display_name, "confirm": True},
        )

        assert renamed.status == 404
        assert forgotten.status == 404
        assert gateway.ui_store.get(original.ui_id) == original
    finally:
        await client.close()
        await bus.close()


async def test_authenticated_session_slides_device_and_cookie_expiration_daily(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    runtime = FakeRuntime(EventHistory(bus, {"alpha": 5}))
    gateway, client, token = await paired_client(tmp_path, runtime)
    device = gateway.devices.authenticate(token)
    assert device is not None
    old = replace(
        device,
        last_used_at=datetime.now(UTC) - timedelta(days=2),
        expires_at=datetime.now(UTC) + timedelta(days=178),
    )
    gateway.devices._devices[device.token_digest] = old
    gateway.devices._save()
    try:
        response = await client.get(
            "/api/session",
            headers={**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"},
        )
        assert response.status == 200
        refreshed = gateway.devices.authenticate(token)
        assert refreshed is not None
        assert refreshed.last_used_at > old.last_used_at
        assert refreshed.expires_at - refreshed.last_used_at == timedelta(days=180)
        cookie = SimpleCookie()
        cookie.load(response.headers["Set-Cookie"])
        assert int(cookie[SESSION_COOKIE]["max-age"]) >= 180 * 24 * 60 * 60 - 5
    finally:
        await client.close()
        await bus.close()


async def test_pairing_requires_exact_origin_and_host(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=5,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    try:
        response = await client.post(
            "/api/pair",
            json={"code": "invalid"},
            headers={
                "Host": "gateway.example.ts.net",
                "Origin": "https://evil.test",
                "Tailscale-User-Login": "black@example.com",
            },
        )
        assert response.status == 403
        response = await client.post(
            "/pair",
            data={"code": "invalid"},
            headers={
                "Host": "gateway.example.ts.net",
                "Origin": "https://evil.test",
                "Tailscale-User-Login": "black@example.com",
            },
            allow_redirects=False,
        )
        assert response.status == 403
        response = await client.get(
            "/api/session",
            headers={
                "Host": "gateway.example.ts.net.evil.test",
                "Tailscale-User-Login": "black@example.com",
            },
        )
        assert response.status == 403
        response = await client.get(
            "/",
            headers={"Host": "gateway.example.ts.net"},
        )
        assert response.status == 403
    finally:
        await client.close()
        await bus.close()


async def test_pairing_retry_returns_the_same_device_cookie(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=5,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    code = parse_qs(urlsplit(gateway.create_pairing_url("Test iPhone")).fragment)["pair"][0]
    try:
        payload = {"code": code, "retry_id": "browser-a"}
        first = await client.post("/api/pair", json=payload, headers=PUBLIC_HEADERS)
        retry = await client.post("/api/pair", json=payload, headers=PUBLIC_HEADERS)
        other_browser = await client.post(
            "/api/pair",
            json={"code": code, "retry_id": "browser-b"},
            headers=PUBLIC_HEADERS,
        )
        wrong_identity = await client.post(
            "/api/pair",
            json=payload,
            headers={**PUBLIC_HEADERS, "Tailscale-User-Login": "other@example.com"},
        )

        assert first.status == retry.status == 200
        assert other_browser.status == 200
        cookies = []
        for response in (first, retry, other_browser):
            cookie = SimpleCookie()
            cookie.load(response.headers["Set-Cookie"])
            cookies.append(cookie[SESSION_COOKIE])
        assert {morsel.value for morsel in cookies} == {cookies[0].value}
        assert {morsel["expires"] for morsel in cookies} == {cookies[0]["expires"]}
        assert all(morsel["secure"] and morsel["httponly"] for morsel in cookies)
        assert all(morsel["samesite"] == "Strict" for morsel in cookies)
        assert all(int(morsel["max-age"]) <= int(cookies[0]["max-age"]) for morsel in cookies)
        assert wrong_identity.status == 401
        assert len(gateway.device_descriptors()) == 1
    finally:
        await client.close()
        await bus.close()


async def test_navigation_pairing_sets_cookie_and_redirects(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=5,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    code = parse_qs(urlsplit(gateway.create_pairing_url("Test iPhone")).fragment)["pair"][0]
    try:
        response = await client.post(
            "/pair",
            data={"code": code},
            headers=NAVIGATION_HEADERS,
            allow_redirects=False,
        )

        assert response.status == 303
        assert response.headers["Location"] == "/?pairing=complete"
        cookie = SimpleCookie()
        cookie.load(response.headers["Set-Cookie"])
        morsel = cookie[SESSION_COOKIE]
        token = morsel.value
        assert 0 < int(morsel["max-age"]) <= 180 * 24 * 60 * 60
        assert parsedate_to_datetime(morsel["expires"]).timestamp() > time.time()
        session = await client.get(
            "/api/session",
            headers={**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"},
        )
        assert (await session.json())["paired"] is True
    finally:
        await client.close()
        await bus.close()


async def test_get_pair_redirects_to_the_application_root(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=5,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    try:
        response = await client.get(
            "/pair",
            headers=NAVIGATION_HEADERS,
            allow_redirects=False,
        )

        assert response.status == 303
        assert response.headers["Location"] == "/"
        assert response.headers["Cache-Control"] == "no-store"

        wrong_host = await client.get(
            "/pair",
            headers={**NAVIGATION_HEADERS, "Host": "gateway.example.ts.net.evil.test"},
            allow_redirects=False,
        )
        missing_identity = await client.get(
            "/pair",
            headers={"Host": "gateway.example.ts.net"},
            allow_redirects=False,
        )

        assert wrong_host.status == 403
        assert missing_identity.status == 403
    finally:
        await client.close()
        await bus.close()


async def test_navigation_pairing_accepts_opaque_ios_origin(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=5,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    code = parse_qs(urlsplit(gateway.create_pairing_url("Test iPhone")).fragment)["pair"][0]
    try:
        response = await client.post(
            "/pair",
            data={"code": code},
            headers={**NAVIGATION_HEADERS, "Origin": "null"},
            allow_redirects=False,
        )

        assert response.status == 303
        assert response.headers["Location"] == "/?pairing=complete"
        assert "Set-Cookie" in response.headers
    finally:
        await client.close()
        await bus.close()


async def test_navigation_pairing_rejects_invalid_and_malformed_forms(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=5,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    try:
        invalid = await client.post(
            "/pair",
            data={"code": "invalid"},
            headers=PUBLIC_HEADERS,
            allow_redirects=False,
        )
        malformed = await client.post(
            "/pair",
            data=b"code=invalid",
            headers={
                **PUBLIC_HEADERS,
                "Content-Type": "application/x-www-form-urlencoded; charset=not-a-charset",
            },
            allow_redirects=False,
        )

        assert invalid.status == 303
        assert invalid.headers["Location"] == "/?pairing=invalid"
        assert "Set-Cookie" not in invalid.headers
        assert malformed.status == 400
    finally:
        await client.close()
        await bus.close()


async def test_pairing_rate_limit_is_isolated_by_tailscale_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_web, "MAX_PAIRING_ATTEMPTS_PER_MINUTE", 1)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=5,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    try:
        first = await client.post("/api/pair", json={"code": "invalid"}, headers=PUBLIC_HEADERS)
        limited = await client.post("/api/pair", json={"code": "invalid"}, headers=PUBLIC_HEADERS)
        other_identity = await client.post(
            "/api/pair",
            json={"code": "invalid"},
            headers={**PUBLIC_HEADERS, "Tailscale-User-Login": "other@example.com"},
        )
        monkeypatch.setattr(gateway_web, "MAX_GLOBAL_PAIRING_ATTEMPTS_PER_MINUTE", 2)
        globally_limited = await client.post(
            "/api/pair",
            json={"code": "invalid"},
            headers={**PUBLIC_HEADERS, "Tailscale-User-Login": "third@example.com"},
        )
        form_limited = await client.post(
            "/pair",
            data={"code": "invalid"},
            headers={**PUBLIC_HEADERS, "Tailscale-User-Login": "fourth@example.com"},
            allow_redirects=False,
        )

        assert first.status == 401
        assert limited.status == 429
        assert other_identity.status == 401
        assert globally_limited.status == 429
        assert form_limited.status == 303
        assert form_limited.headers["Location"] == "/?pairing=retry"
        assert "third@example.com" not in gateway._pairing_attempts
        assert "fourth@example.com" not in gateway._pairing_attempts
    finally:
        await client.close()
        await bus.close()


async def test_websocket_snapshot_commands_and_idempotency(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    await bus.publish(make_event(text="retained \x1b[32mmessage\x1b[0m"))
    await bus.publish(make_event(text="private agent output", world="agent-world"))
    await history.flush()
    runtime = FakeRuntime(history)
    gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {
        **PUBLIC_HEADERS,
        "Cookie": f"{SESSION_COOKIE}={token}",
    }
    try:
        wrong_identity = await client.get(
            "/api/session",
            headers={
                **headers,
                "Tailscale-User-Login": "someone-else@example.com",
            },
        )
        assert (await wrong_identity.json())["paired"] is False
        socket = await client.ws_connect("/ws", headers=headers)
        hello = await socket.receive_json()
        snapshot = await socket.receive_json()
        ready = await socket.receive_json()
        assert hello["type"] == "hello"
        assert hello["speaking_streaks_enabled"] is True
        assert hello["build"] == {
            "version": "1.2.3",
            "commit": "a" * 40,
            "protocol": 2,
        }
        assert hello["worlds"] == [
            {
                "world": "alpha",
                "state": "connected",
                "aliases": ["a"],
                "server": "bare",
                "character": "Hamilton",
                "connection_generation": "1",
                "history": {
                    "connection_generation": "1",
                    "available_count": "1",
                    "snapshot_count": 1,
                    "snapshot_gap": False,
                },
            }
        ]
        assert "password" not in hello["worlds"][0]
        assert snapshot["event"]["text"] == "retained message"
        assert snapshot["event"]["connection_generation"] == "1"
        assert ready["type"] == "ready"

        request_id = str(uuid4())
        command = {
            "type": "command",
            "request_id": request_id,
            "world": "alpha",
            "text": "look",
        }
        await socket.send_json(command)
        assert (await socket.receive_json())["ok"] is True
        await socket.send_json(command)
        assert (await socket.receive_json())["ok"] is True
        assert len(runtime.commands) == 1

        await socket.send_json({**command, "text": "say changed"})
        changed = await socket.receive_json()
        assert changed["ok"] is False
        assert "already used" in changed["error"]

        await socket.send_json({**command, "request_id": str(uuid4()), "text": ""})
        empty = await socket.receive_json()
        assert empty["ok"] is False
        assert "non-empty single line" in empty["error"]

        await socket.send_json({**command, "request_id": str(uuid4()), "sensitive": True})
        forbidden = await socket.receive_json()
        assert forbidden["ok"] is False
        assert "invalid fields" in forbidden["error"]

        leaked_session_id = uuid4()
        runtime.command_error = UnknownSessionError(
            f"session {leaked_session_id} is not registered"
        )
        await socket.send_json({**command, "request_id": str(uuid4())})
        stopped = await socket.receive_json()
        assert stopped["ok"] is False
        assert stopped["error"] == "World session is not accepting commands"
        assert str(leaked_session_id) not in stopped["error"]
        runtime.command_error = None

        await socket.send_json(
            {
                **command,
                "request_id": str(uuid4()),
                "world": "agent-world",
            }
        )
        unauthorized = await socket.receive_json()
        assert unauthorized["ok"] is False
        assert "not authorized" in unauthorized["error"]
        await socket.close()
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_paste_escapes_paces_and_reports_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_web, "WEB_PASTE_DELAY_SECONDS", 0)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    runtime.server = "tinymux"
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    socket = await client.ws_connect("/ws", headers=headers)
    try:
        assert (await socket.receive_json())["type"] == "hello"
        assert (await socket.receive_json())["type"] == "ready"
        request_id = str(uuid4())
        source = "first line\r\n hostile;[x]{y}\\%#,(z)\t☃\n"
        await socket.send_json(
            {"type": "paste", "request_id": request_id, "world": "alpha", "text": source}
        )
        messages = [await socket.receive_json() for _ in range(4)]

        assert [message["type"] for message in messages] == [
            "paste_started",
            "paste_progress",
            "paste_progress",
            "paste_complete",
        ]
        assert [message.get("sent_lines") for message in messages] == [None, 1, 2, 2]
        assert [command[1] for command in runtime.commands] == [
            "@emit first%bline",
            "@emit %bhostile\\;\\[x\\]\\{y\\}\\\\\\%\\#\\,\\(z\\)%t☃",
        ]
        assert runtime.command_details[0]["expected_connection_generation"] == 1
        assert runtime.command_details[0]["ui_name"] == "Test iPhone · PWA"
        assert "ui_id" in runtime.command_details[0]
        assert runtime.command_details[1]["metadata"] == {
            "paste_request_id": request_id,
            "paste_line": 2,
            "paste_total_lines": 2,
        }
        await socket.send_json(
            {"type": "command", "request_id": request_id, "world": "alpha", "text": "look"}
        )
        reused = await socket.receive_json()
        assert reused["ok"] is False
        assert "paste transfer" in reused["error"]
    finally:
        await socket.close()
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_paste_cancels_and_rejects_concurrent_transfer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_web, "WEB_PASTE_DELAY_SECONDS", 10)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    socket = await client.ws_connect("/ws", headers=headers)
    try:
        assert (await socket.receive_json())["type"] == "hello"
        assert (await socket.receive_json())["type"] == "ready"
        request_id = str(uuid4())
        await socket.send_json(
            {"type": "paste", "request_id": request_id, "world": "alpha", "text": "one\ntwo"}
        )
        assert (await socket.receive_json())["type"] == "paste_started"
        assert (await socket.receive_json())["sent_lines"] == 1

        other_id = str(uuid4())
        await socket.send_json(
            {"type": "paste", "request_id": other_id, "world": "alpha", "text": "other\nlines"}
        )
        rejected = await socket.receive_json()
        assert rejected["request_id"] == other_id
        assert rejected["ok"] is False
        assert "already active" in rejected["error"]

        await socket.send_json({"type": "cancel_paste", "request_id": request_id})
        cancelled = await socket.receive_json()
        assert cancelled == {
            "type": "paste_cancelled",
            "protocol": 1,
            "request_id": request_id,
            "sent_lines": 1,
            "total_lines": 2,
            "reason": "user",
        }
        assert len(runtime.commands) == 1
    finally:
        await socket.close()
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_disables_speaking_streaks_from_gateway_config(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    history.start()
    runtime = FakeRuntime(history)
    gateway, client, token = await paired_client(
        tmp_path,
        runtime,
        speaking_streaks_enabled=False,
    )
    socket = await client.ws_connect(
        "/ws",
        headers={**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"},
    )
    try:
        hello = await socket.receive_json()
        assert hello["speaking_streaks_enabled"] is False
    finally:
        await socket.close()
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_delivers_rapid_event_burst_in_order(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5_000})
    history.start()
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        assert (await socket.receive_json())["type"] == "hello"
        assert (await socket.receive_json())["type"] == "ready"

        for sequence in range(5_000):
            await bus.publish(make_event(text=f"stress {sequence:03d}"))
        await history.flush()
        received = [await asyncio.wait_for(socket.receive_json(), timeout=5) for _ in range(5_000)]

        assert [message["event"]["text"] for message in received] == [
            f"stress {sequence:03d}" for sequence in range(5_000)
        ]
        assert [int(message["cursor"]) for message in received] == list(range(1, 5_001))
        await socket.close()
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_large_history_returns_newest_ordered_snapshot(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 2_000})
    history.start()
    for sequence in range(2_000):
        await bus.publish(make_event(text=f"history {sequence:04d}"))
    await history.flush()
    runtime = FakeRuntime(history)
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=500,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    url = gateway.create_pairing_url("History iPhone")
    code = parse_qs(urlsplit(url).fragment)["pair"][0]
    response = await client.post("/api/pair", json={"code": code}, headers=PUBLIC_HEADERS)
    cookie = SimpleCookie()
    cookie.load(response.headers["Set-Cookie"])
    token = cookie[SESSION_COOKIE].value
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        hello = await socket.receive_json()
        assert hello["history_truncated"] is True
        assert hello["snapshot_count"] == 500
        assert hello["worlds"][0]["history"] == {
            "connection_generation": "1",
            "available_count": "2000",
            "snapshot_count": 500,
            "snapshot_gap": False,
        }
        received = [await socket.receive_json() for _ in range(500)]
        assert [message["event"]["text"] for message in received] == [
            f"history {sequence:04d}" for sequence in range(1_500, 2_000)
        ]
        assert (await socket.receive_json())["type"] == "ready"
        await socket.close()
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_snapshot_filters_before_limit_and_scopes_counts_to_generation(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 20})
    history.start()
    await bus.publish(make_event(text="old generation", generation=0))
    await bus.publish(make_event(kind=EventKind.AGENT_REQUEST, text="hidden one"))
    await bus.publish(make_event(kind=EventKind.AGENT_RESPONSE, text="hidden two"))
    for sequence in range(3):
        await bus.publish(make_event(text=f"visible {sequence}"))
    await history.flush()
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(
        tmp_path,
        runtime,
        snapshot_events=2,
    )
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        hello = await socket.receive_json()
        events = [await socket.receive_json(), await socket.receive_json()]

        assert [message["event"]["text"] for message in events] == ["visible 1", "visible 2"]
        assert hello["worlds"][0]["history"] == {
            "connection_generation": "1",
            "available_count": "3",
            "snapshot_count": 2,
            "snapshot_gap": False,
        }
        assert (await socket.receive_json())["type"] == "ready"
        await socket.close()
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_reports_omitted_current_generation_retention(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 2})
    history.start()
    for sequence in range(5):
        await bus.publish(make_event(text=f"retained {sequence}"))
    await history.flush()
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        hello = await socket.receive_json()

        assert hello["worlds"][0]["history"] == {
            "connection_generation": "1",
            "available_count": "5",
            "snapshot_count": 2,
            "snapshot_gap": False,
        }
        assert [(await socket.receive_json())["event"]["text"] for _ in range(2)] == [
            "retained 3",
            "retained 4",
        ]
        assert (await socket.receive_json())["type"] == "ready"
        await socket.close()
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_background_websocket_reconnect_does_not_reset_push_latch(
    tmp_path: Path,
) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    gateway, client, token = await paired_client(tmp_path, runtime)
    device = gateway.devices.authenticate(token)
    assert device is not None
    await gateway.devices.set_push_subscription(
        device.device_id,
        endpoint="https://web.push.apple.com/device-token",
        p256dh=P256DH,
        auth=PUSH_AUTH,
        preferences=PushPreferences(worlds=("alpha",), any_activity=True),
    )
    await gateway.devices.set_push_latched(device.device_id, True)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        hidden = await client.ws_connect("/ws?visibility=hidden", headers=headers)
        assert (await hidden.receive_json())["type"] == "hello"
        assert (await hidden.receive_json())["type"] == "ready"
        hidden_device = gateway.devices.authenticate(token)
        assert hidden_device is not None and hidden_device.push is not None
        assert hidden_device.push.latched is True
        assert gateway._device_is_visible(device.device_id) is False
        await hidden.close()

        visible = await client.ws_connect("/ws?visibility=visible", headers=headers)
        assert (await visible.receive_json())["type"] == "hello"
        assert (await visible.receive_json())["type"] == "ready"
        visible_device = gateway.devices.authenticate(token)
        assert visible_device is not None and visible_device.push is not None
        assert visible_device.push.latched is False
        assert gateway._device_is_visible(device.device_id) is True
        await visible.close()
    finally:
        await client.close()


async def test_websocket_resume_reports_total_generation_and_backfill_counts(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    for sequence in range(5):
        await bus.publish(make_event(text=f"message {sequence}"))
    await history.flush()
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect(
            f"/ws?gateway_id={runtime.gateway_id}&after_cursor=3",
            headers=headers,
        )
        hello = await socket.receive_json()

        assert hello["worlds"][0]["history"] == {
            "connection_generation": "1",
            "available_count": "5",
            "snapshot_count": 2,
            "snapshot_gap": False,
        }
        assert [(await socket.receive_json())["event"]["text"] for _ in range(2)] == [
            "message 3",
            "message 4",
        ]
        assert (await socket.receive_json())["type"] == "ready"
        await socket.close()
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_resume_marks_a_retention_gap(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 2})
    history.start()
    for sequence in range(5):
        await bus.publish(make_event(text=f"message {sequence}"))
    await history.flush()
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect(
            f"/ws?gateway_id={runtime.gateway_id}&after_cursor=1",
            headers=headers,
        )
        hello = await socket.receive_json()

        assert hello["worlds"][0]["history"]["snapshot_gap"] is True
        await socket.close()
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_existing_device_cannot_access_world_after_it_becomes_agent_only(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    gateway, client, token = await paired_client(tmp_path, runtime)
    runtime.agent_worlds.add("alpha")
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        hello = await socket.receive_json()
        assert hello["type"] == "hello"
        assert hello["worlds"] == []
        assert (await socket.receive_json())["type"] == "ready"

        await socket.send_json(
            {
                "type": "command",
                "request_id": str(uuid4()),
                "world": "alpha",
                "text": "look",
            }
        )
        denied = await socket.receive_json()
        assert denied["ok"] is False
        assert "not authorized" in denied["error"]
        assert runtime.commands == []
        await socket.close()

        assert gateway.device_descriptors()[0]["allowed_worlds"] == ["alpha"]
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_connected_device_is_disconnected_if_world_becomes_agent_only(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        assert (await socket.receive_json())["type"] == "hello"
        assert (await socket.receive_json())["type"] == "ready"

        runtime.agent_worlds.add("alpha")
        await bus.publish(make_event(text="agent-only output"))
        await history.flush()
        assert (await socket.receive()).type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_bounds_aggregate_snapshot_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_web, "MAX_WEB_SNAPSHOT_BYTES", 1_500)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    for sequence in range(4):
        await bus.publish(make_event(text=f"{sequence}:" + "x" * 500))
    await history.flush()
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        hello = await socket.receive_json()
        assert hello["history_truncated"] is True
        assert 0 < hello["snapshot_count"] < 4
        assert hello["worlds"][0]["history"] == {
            "connection_generation": "1",
            "available_count": "4",
            "snapshot_count": hello["snapshot_count"],
            "snapshot_gap": False,
        }
        for _ in range(hello["snapshot_count"]):
            assert (await socket.receive_json())["type"] == "event"
        assert (await socket.receive_json())["type"] == "ready"
        await socket.close()
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_bounds_snapshot_source_processing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_web, "MAX_WEB_SNAPSHOT_SOURCE_BYTES", 600)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 10})
    history.start()
    await bus.publish(make_event(text="a" * 500))
    await bus.publish(make_event(text="b" * 500))
    await history.flush()
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        hello = await socket.receive_json()
        assert hello["history_truncated"] is True
        assert hello["snapshot_count"] == 1
        assert hello["worlds"][0]["history"] == {
            "connection_generation": "1",
            "available_count": "2",
            "snapshot_count": 1,
            "snapshot_gap": False,
        }
        assert (await socket.receive_json())["type"] == "event"
        assert (await socket.receive_json())["type"] == "ready"
        await socket.close()
    finally:
        await client.close()
        await history.stop()
        await bus.close()


async def test_websocket_rate_limits_frames_and_connection_attempts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_web, "MAX_WEB_FRAMES_PER_MINUTE", 1)
    monkeypatch.setattr(gateway_web, "MAX_WEB_CONNECTIONS_PER_MINUTE", 2)
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        assert (await socket.receive_json())["type"] == "hello"
        assert (await socket.receive_json())["type"] == "ready"
        await socket.send_json({"type": "ping", "request_id": str(uuid4())})
        assert (await socket.receive_json())["ok"] is True
        await socket.send_json({"type": "ping", "request_id": str(uuid4())})
        assert (await socket.receive()).type in {WSMsgType.CLOSE, WSMsgType.CLOSED}

        second = await client.ws_connect("/ws", headers=headers)
        assert (await second.receive_json())["type"] == "hello"
        assert (await second.receive_json())["type"] == "ready"
        await second.close()
        with pytest.raises(WSServerHandshakeError, match="429"):
            await client.ws_connect("/ws", headers=headers)
    finally:
        await client.close()
        await bus.close()


async def test_command_backpressure_is_rejected_without_blocking_revocation(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    runtime.command_error = RuntimeError("command queue is full")
    gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        assert (await socket.receive_json())["type"] == "hello"
        assert (await socket.receive_json())["type"] == "ready"
        await socket.send_json(
            {
                "type": "command",
                "request_id": str(uuid4()),
                "world": "alpha",
                "text": "look",
            }
        )
        rejected = await socket.receive_json()
        assert rejected["ok"] is False
        assert "queue is full" in rejected["error"]
        device_id = UUID(gateway.device_descriptors()[0]["device_id"])

        assert await asyncio.wait_for(gateway.revoke_device(device_id), timeout=1) is True
        assert runtime.commands == []
    finally:
        await client.close()
        await bus.close()


async def test_websocket_rejects_unpaired_client(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=ORIGIN,
        host="127.0.0.1",
        port=7348,
        state_directory=tmp_path / "web",
        snapshot_events=5,
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    try:
        response = await client.get("/ws", headers=PUBLIC_HEADERS)
        assert response.status == 401
    finally:
        await client.close()
        await bus.close()


async def test_websocket_does_not_expose_history_cursor_exceptions(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        response = await client.get(
            f"/ws?gateway_id={runtime.gateway_id}&after_cursor=999",
            headers=headers,
        )

        assert response.status == 400
        assert await response.text() == "History cursor is invalid or unavailable"
        assert gateway._connection_counts == {}
    finally:
        await client.close()
        await bus.close()


async def test_revocation_closes_active_socket_and_invalidates_cookie(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        assert (await socket.receive_json())["type"] == "hello"
        assert (await socket.receive_json())["type"] == "ready"
        device_id = UUID(gateway.device_descriptors()[0]["device_id"])

        assert await gateway.revoke_device(device_id) is True

        frame = await socket.receive()
        assert frame.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
        response = await client.get("/api/session", headers=headers)
        assert (await response.json())["paired"] is False
    finally:
        await client.close()
        await bus.close()


async def test_expired_active_session_closes_on_next_request(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    try:
        socket = await client.ws_connect("/ws", headers=headers)
        assert (await socket.receive_json())["type"] == "hello"
        assert (await socket.receive_json())["type"] == "ready"
        digest, device = next(iter(gateway.devices._devices.items()))
        gateway.devices._devices[digest] = replace(
            device,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )

        await socket.send_json({"type": "ping", "request_id": str(uuid4())})

        frame = await socket.receive()
        assert frame.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
        assert socket.close_code == 1008
        response = await client.get("/api/session", headers=headers)
        assert (await response.json()) == {"paired": False, "device": None}
    finally:
        await client.close()
        await bus.close()


async def test_websocket_enforces_per_device_connection_limit(tmp_path: Path) -> None:
    bus = EventBus()
    history = EventHistory(bus, {"alpha": 5})
    runtime = FakeRuntime(history)
    _gateway, client, token = await paired_client(tmp_path, runtime)
    headers = {**PUBLIC_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
    sockets = []
    try:
        for _ in range(2):
            socket = await client.ws_connect("/ws", headers=headers)
            assert (await socket.receive_json())["type"] == "hello"
            assert (await socket.receive_json())["type"] == "ready"
            sockets.append(socket)

        with pytest.raises(WSServerHandshakeError, match="503"):
            await client.ws_connect("/ws", headers=headers)
    finally:
        for socket in sockets:
            await socket.close()
        await client.close()
        await bus.close()


# --- Direct transport (no Tailscale) -----------------------------------------

DIRECT_ORIGIN = "https://bsd.shutdown.com:27047"
DIRECT_PUBLIC_HEADERS = {
    "Host": "bsd.shutdown.com:27047",
    "Origin": DIRECT_ORIGIN,
}
DIRECT_NAVIGATION_HEADERS = {"Host": "bsd.shutdown.com:27047"}


def _dummy_server_tls_context() -> ssl.SSLContext:
    return ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)


def test_direct_server_requires_tls_context(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    with pytest.raises(ValueError, match="direct transport requires a TLS context"):
        WebGatewayServer(
            runtime,  # type: ignore[arg-type]
            origin=DIRECT_ORIGIN,
            host="172.30.1.74",
            port=27047,
            state_directory=tmp_path / "web",
            snapshot_events=5,
            transport="direct",
        )


def test_direct_server_allows_wildcard_bind_with_tls(tmp_path: Path) -> None:
    # The direct PWA relies on the firewall as its boundary, so a wildcard bind
    # is permitted (unlike the native TFR-protocol TCP listener).
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=DIRECT_ORIGIN,
        host="0.0.0.0",
        port=27047,
        state_directory=tmp_path / "web",
        snapshot_events=5,
        transport="direct",
        ssl_context=_dummy_server_tls_context(),
    )
    assert gateway.transport == "direct"
    assert gateway.host == "0.0.0.0"


def test_direct_server_allows_private_interface_bind_with_tls(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=DIRECT_ORIGIN,
        host="172.30.1.74",
        port=27047,
        state_directory=tmp_path / "web",
        snapshot_events=5,
        transport="direct",
        ssl_context=_dummy_server_tls_context(),
    )
    assert gateway.transport == "direct"
    # Origin advertises the public host; the socket binds the private interface.
    assert gateway.origin == DIRECT_ORIGIN
    assert gateway.host == "172.30.1.74"


def test_tailscale_server_rejects_ssl_context(tmp_path: Path) -> None:
    runtime = FakeRuntime(EventHistory(EventBus(), {"alpha": 5}))
    with pytest.raises(ValueError, match="Tailscale Serve"):
        WebGatewayServer(
            runtime,  # type: ignore[arg-type]
            origin=ORIGIN,
            host="127.0.0.1",
            port=7348,
            state_directory=tmp_path / "web",
            snapshot_events=5,
            transport="tailscale",
            ssl_context=_dummy_server_tls_context(),
        )


async def _direct_paired_client(
    tmp_path: Path,
    runtime: FakeRuntime,
) -> tuple[WebGatewayServer, TestClient, str]:
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=DIRECT_ORIGIN,
        host="172.30.1.74",
        port=27047,
        state_directory=tmp_path / "web",
        snapshot_events=20,
        transport="direct",
        ssl_context=_dummy_server_tls_context(),
    )
    # The aiohttp application logic is exercised over a plain TestServer; TLS is
    # terminated at the socket layer in production and is not needed to verify
    # the identity and pairing behavior.
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    url = gateway.create_pairing_url("Direct iPhone")
    assert url.startswith(DIRECT_ORIGIN + "/#pair=")
    code = parse_qs(urlsplit(url).fragment)["pair"][0]
    response = await client.post("/api/pair", json={"code": code}, headers=DIRECT_PUBLIC_HEADERS)
    assert response.status == 200
    cookie = SimpleCookie()
    cookie.load(response.headers["Set-Cookie"])
    return gateway, client, cookie[SESSION_COOKIE].value


async def test_direct_pairing_needs_no_identity_header_and_binds_sentinel(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    runtime = FakeRuntime(EventHistory(bus, {"alpha": 5}))
    gateway, client, token = await _direct_paired_client(tmp_path, runtime)
    try:
        # No Tailscale-User-Login header is present, yet the session is valid.
        headers = {**DIRECT_NAVIGATION_HEADERS, "Cookie": f"{SESSION_COOKIE}={token}"}
        response = await client.get("/api/session", headers=headers)
        assert response.status == 200
        assert (await response.json())["paired"] is True
        # The credential is bound to the direct sentinel identity.
        device = next(iter(gateway.devices._devices.values()))
        assert device.tailscale_login == gateway_web.DIRECT_IDENTITY
    finally:
        await client.close()
        await bus.close()


async def test_direct_pairing_rate_limit_keys_on_client_ip(tmp_path: Path) -> None:
    bus = EventBus()
    runtime = FakeRuntime(EventHistory(bus, {"alpha": 5}))
    gateway = WebGatewayServer(
        runtime,  # type: ignore[arg-type]
        origin=DIRECT_ORIGIN,
        host="172.30.1.74",
        port=27047,
        state_directory=tmp_path / "web",
        snapshot_events=5,
        transport="direct",
        ssl_context=_dummy_server_tls_context(),
    )
    client = TestClient(TestServer(gateway.application()))
    await client.start_server()
    try:
        # Exhaust the per-key budget; in direct mode the key is the client IP,
        # so these invalid attempts share one bucket and eventually 429.
        statuses = set()
        for _ in range(gateway_web.MAX_PAIRING_ATTEMPTS_PER_MINUTE + 1):
            response = await client.post(
                "/api/pair", json={"code": "nope"}, headers=DIRECT_PUBLIC_HEADERS
            )
            statuses.add(response.status)
        assert 429 in statuses
    finally:
        await client.close()
        await bus.close()


async def test_direct_manager_pairs_without_tailscale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    async def start_server(self: WebGatewayManager, origin: str) -> None:
        captured["origin"] = origin
        captured["transport"] = self.transport
        self._server = StubManagedWebServer(origin)  # type: ignore[assignment]

    async def tailscale(_self: WebGatewayManager, *arguments: str) -> str:
        raise AssertionError(f"direct mode must not call tailscale: {arguments}")

    manager = WebGatewayManager(
        object(),  # type: ignore[arg-type]
        configured_origin=DIRECT_ORIGIN,
        host="172.30.1.74",
        port=27047,
        state_directory=tmp_path / "web",
        snapshot_events=20,
        speaking_streaks_enabled=True,
        transport="direct",
        ssl_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER),
    )
    monkeypatch.setattr(WebGatewayManager, "_start_server", start_server)
    monkeypatch.setattr(WebGatewayManager, "_tailscale", tailscale)
    result = await manager.pair_device("Phone")

    assert result["pairing_url"] == f"{DIRECT_ORIGIN}/#pair=Phone"
    assert result["origin"] == DIRECT_ORIGIN
    assert result["setup"] == {"backend_started": True, "serve_configured": False}
    assert captured == {"origin": DIRECT_ORIGIN, "transport": "direct"}
    assert manager.transport == "direct"


def test_direct_manager_requires_origin_and_tls() -> None:
    with pytest.raises(ValueError, match="requires a configured origin"):
        WebGatewayManager(
            object(),  # type: ignore[arg-type]
            configured_origin=None,
            host="172.30.1.74",
            port=27047,
            state_directory="/tmp/does-not-matter",
            snapshot_events=20,
            speaking_streaks_enabled=True,
            transport="direct",
            ssl_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER),
        )
    with pytest.raises(ValueError, match="requires a TLS context"):
        WebGatewayManager(
            object(),  # type: ignore[arg-type]
            configured_origin=DIRECT_ORIGIN,
            host="172.30.1.74",
            port=27047,
            state_directory="/tmp/does-not-matter",
            snapshot_events=20,
            speaking_streaks_enabled=True,
            transport="direct",
            ssl_context=None,
        )
