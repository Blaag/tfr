from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import time
import webbrowser
from collections import deque
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

import qrcode
from PIL import Image
from prompt_toolkit import Application
from prompt_toolkit.application import get_app, run_in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import Input
from prompt_toolkit.input.vt100_parser import ANSI_SEQUENCES
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_bindings import merge_key_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import BufferControl, DynamicContainer, FormattedTextControl, HSplit
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    Float,
    FloatContainer,
    VSplit,
    Window,
)
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.layout.processors import Processor, Transformation, TransformationInput
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import Output
from prompt_toolkit.styles import Style, merge_styles
from prompt_toolkit.styles.defaults import default_ui_style
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Button, CheckboxList, Dialog, Label, RadioList, TextArea

from tfr.agents import AgentRuntime
from tfr.ansi import ansi_visible_text, safe_ansi_formatted_text, terminal_plain_text
from tfr.borders import BorderEdge, border_cell
from tfr.clear_effects import ScreenClearContext
from tfr.combo import Combo, ComboTracker
from tfr.command_help import COMMAND_HELP, TOPIC_SUMMARIES, CommandHelp, command_usage, suggest_help
from tfr.compatibility import compatibility_text
from tfr.config import (
    ConfigurationBundle,
    NotificationConfig,
    PluginSource,
    SpellcheckConfig,
    ThemeConfig,
    TypingGlowConfig,
)
from tfr.configuration_cli import read_configuration_archive, write_configuration_archive
from tfr.core import CommandBus, EventBus, UnknownSessionError
from tfr.events import (
    Actor,
    ActorType,
    CommandRequest,
    Confidence,
    Direction,
    Event,
    EventKind,
    Provenance,
    SpoofStatus,
)
from tfr.image_art import (
    DEFAULT_IMAGE_WIDTH,
    MAXIMUM_IMAGE_WIDTH,
    ImageGlyphMode,
    RenderedImage,
    load_clipboard_image,
    load_image_file,
    render_image,
)
from tfr.managed_updates import activate_managed_update, stage_managed_update
from tfr.multiline import prepare_emit_lines, prepare_multiline_text
from tfr.notifications import (
    DISABLE_FOCUS_REPORTING,
    ENABLE_FOCUS_REPORTING,
    FOCUS_IN_SEQUENCE,
    FOCUS_OUT_SEQUENCE,
    NotificationPolicy,
    TerminalNotificationTransport,
)
from tfr.pager import (
    DisplayBuffer,
    FormattedRow,
    PagerMode,
    StaticStyleSpan,
    TransientStyleSpan,
    rows_to_formatted_text,
    wrap_ansi_text,
)
from tfr.plugin_sources import (
    PluginUpdateChecker,
    PluginUpdateResult,
    format_plugin_update_status,
)
from tfr.plugins import (
    EffectDemo,
    PluginLifecycleEvent,
    PluginManager,
    PluginWorldInfo,
    ProjectedEffectDemo,
)
from tfr.presentation import (
    ActiveEffectProgram,
    EffectProgram,
    PresentationStyle,
    character_sweep,
    effect_programs_from_dict,
)
from tfr.presentation_events import infer_presentation_speaker
from tfr.sessions import SessionManager, SessionState, WorldSession
from tfr.settings_ui import (
    SPEAKER_EFFECT_NAMES,
    editable_settings,
    normalize_speaker_rules,
    parse_setting_value,
    setting_category,
    setting_destination,
    setting_label,
    setting_value_text,
    speaker_rule_label,
    speaker_rules,
    validate_speaker_rule,
)
from tfr.spellcheck import Correction, LocalSpellChecker, speech_payload
from tfr.text_effects import TextDecoration, TextEffectKind, derive_bright_color, interpolate_color
from tfr.themes import ResolvedTheme, resolve_theme
from tfr.ui_settings import LocalUiSettingsStore
from tfr.updates import (
    BuildIdentity,
    UpdateChecker,
    UpdateResult,
    current_build,
    format_update_status,
)

_MULTILINE_PASTE_DELAY_SECONDS = 0.5
_MULTILINE_PASTE_MAXIMUM_BYTES = 1_048_576
_MULTILINE_PASTE_MAXIMUM_LINES = 10_000
_MULTILINE_PASTE_MAXIMUM_COMMAND_BYTES = 7_000
_EFFECTS_LAB_ALIAS = "effects-lab"
_FIREWORK_REFERENCE_AREA = 80 * 24
_FIREWORK_REFERENCE_PARTICLES_PER_BURST = 12
_MAXIMUM_FIREWORK_PARTICLES = 1_024
_CORE_CLIENT_COMMANDS = frozenset(
    {
        "agent",
        "animations",
        "clear",
        "connect",
        "config",
        "disconnect",
        "demoeffects",
        "diagnostics",
        "end",
        "effects",
        "exit",
        "gateway",
        "gag",
        "help",
        "image",
        "lowbw",
        "mouse",
        "n",
        "next",
        "nospoof",
        "p",
        "plugins",
        "prev",
        "previous",
        "quit",
        "recall",
        "reconnect",
        "reload",
        "restart",
        "releases",
        "settings",
        "sh",
        "spellcheck",
        "stats",
        "streaks",
        "testspeaker",
        "teststreak",
        "update",
        "ui",
        "version",
        "web",
        "world",
    }
)
_MAX_OBSERVED_SPEAKERS = 1_000
_MAX_OBSERVED_SPEAKER_LENGTH = 64
_MAX_PENDING_SPELLCHECK_ECHOES = 32
_SPELLCHECK_ECHO_TIMEOUT_SECONDS = 10.0
_OFFICIAL_PLUGIN_REPOSITORY = "Blaag/tfr-plugins-public"
_OFFICIAL_PLUGIN_MANIFEST = (
    "https://github.com/Blaag/tfr-plugins-public/releases/latest/download/plugin-manifest.json"
)
_SETTINGS_DIALOG_STYLE = merge_styles(
    [
        default_ui_style(),
        Style.from_dict(
            {
                # The selected row is the keyboard cursor; checked/current values retain
                # their (*)/[＊] marker independently. Reverse video remains visible in
                # limited-color SSH and mosh terminals.
                "radio-selected": "reverse bold",
                "checkbox-selected": "reverse bold",
            }
        ),
    ]
)


def _color_contrast(first: str, second: str) -> float:
    def luminance(color: str) -> float:
        channels = [int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [
            channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
            for channel in channels
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    light, dark = sorted((luminance(first), luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def _best_contrast(foreground: str, *backgrounds: str) -> str:
    return max(backgrounds, key=lambda background: _color_contrast(foreground, background))


def _themed_settings_dialog_style(theme: ResolvedTheme) -> Style:
    palette = theme.palette
    body_background = _best_contrast(
        palette.text, palette.surface, palette.background, palette.overlay
    )
    selected_background = _best_contrast(
        palette.selected_text, palette.selection, palette.accent, palette.overlay
    )
    return Style.from_dict(
        {
            "dialog": f"fg:{palette.text} bg:{palette.background}",
            "dialog.body": f"fg:{palette.text} bg:{body_background}",
            "dialog.body text-area": f"fg:{palette.text} bg:{palette.background}",
            "dialog.body text-area last-line": "nounderline",
            "dialog frame.label": f"fg:{palette.accent} bg:{body_background} bold",
            "dialog shadow": f"bg:{palette.overlay}",
            "dialog.body shadow": f"bg:{palette.overlay}",
            "button": f"fg:{palette.text} bg:{body_background}",
            "button.focused": (f"fg:{palette.selected_text} bg:{selected_background} bold"),
            "radio": f"fg:{palette.text} bg:{body_background}",
            "radio-checked": f"fg:{palette.accent} bold",
            "checkbox": f"fg:{palette.text} bg:{body_background}",
            "checkbox-checked": f"fg:{palette.accent} bold",
            "validation-toolbar": f"fg:{palette.selected_text} bg:{palette.error}",
            "scrollbar.background": f"bg:{body_background}",
            "scrollbar.button": f"bg:{palette.overlay}",
        }
    )


def _parse_web_pair_arguments(
    tokens: list[str],
) -> tuple[list[str], str | None, str | None]:
    """Split /web pair arguments into (label_tokens, gateway_target, error).

    Accepts an explicit ``--gateway HOST:PORT`` / ``--gateway=HOST:PORT`` option
    anywhere in the arguments, or a bare ``HOST:PORT`` as the final token (the
    ``/web pair "My iPhone" 52.53.4.93:27047`` form). ``gateway_target`` is a
    validated ``host:port`` string, or ``None`` when no address was given.
    """
    label_tokens: list[str] = []
    gateway_raw: str | None = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--gateway":
            if index + 1 >= len(tokens):
                return [], None, 'Usage: /web pair "Device name" --gateway HOST:PORT'
            gateway_raw = tokens[index + 1]
            index += 2
            continue
        if token.startswith("--gateway="):
            gateway_raw = token[len("--gateway=") :]
            index += 1
            continue
        label_tokens.append(token)
        index += 1
    # Fall back to a bare trailing HOST:PORT only when no explicit option was
    # given, so device names are never silently consumed.
    if gateway_raw is None and label_tokens:
        candidate = label_tokens[-1]
        if _WEB_GATEWAY_TARGET.match(candidate):
            gateway_raw = candidate
            label_tokens = label_tokens[:-1]
    if gateway_raw is None:
        return label_tokens, None, None
    from tfr.gateway_transport import normalize_web_gateway_target

    target = normalize_web_gateway_target(gateway_raw)
    if target is None:
        return (
            [],
            None,
            f"Invalid --gateway address {gateway_raw!r}; expected HOST:PORT "
            "(for example gateway.example.com:27047)",
        )
    return label_tokens, target, None


_WEB_GATEWAY_TARGET = re.compile(r"^[^\s/@]+:\d{1,5}$")

_FOCUS_IN_KEY = "\ue000"
_FOCUS_OUT_KEY = "\ue001"
ANSI_SEQUENCES.setdefault(FOCUS_IN_SEQUENCE, _FOCUS_IN_KEY)
ANSI_SEQUENCES.setdefault(FOCUS_OUT_SEQUENCE, _FOCUS_OUT_KEY)


def pairing_qr_code(value: str) -> str:
    code = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        border=2,
        box_size=1,
    )
    code.add_data(value)
    code.make(fit=True)
    matrix = code.get_matrix()
    if len(matrix) % 2:
        matrix.append([False] * len(matrix[0]))
    glyphs = {
        (False, False): " ",
        (True, False): "▀",
        (False, True): "▄",
        (True, True): "█",
    }
    return "\n".join(
        "".join(
            glyphs[(top, bottom)] for top, bottom in zip(matrix[row], matrix[row + 1], strict=False)
        )
        for row in range(0, len(matrix), 2)
    )


class ServiceRuntime(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def request_update(self, *, force: bool = False) -> dict[str, Any]: ...

    async def web_status(self) -> dict[str, Any]: ...

    async def config_summary(self) -> dict[str, object]: ...

    async def config_list(self, filter_value: str | None = None) -> list[dict[str, object]]: ...

    async def config_show(self, key: str, *, ui: str | None = None) -> dict[str, object]: ...

    async def config_status(self) -> dict[str, object]: ...

    async def config_mutate(
        self,
        operation: str,
        key: str,
        *,
        value: object = None,
        scope: str,
        target: str | None,
        expected_revision: int,
        confirm: bool,
    ) -> dict[str, object]: ...

    async def config_batch(
        self,
        changes: list[dict[str, object]],
        *,
        expected_revision: int,
        confirm: bool,
    ) -> dict[str, object]: ...

    async def config_changes(self, limit: int = 50) -> dict[str, object]: ...

    async def config_undo(self, *, expected_revision: int, confirm: bool) -> dict[str, object]: ...

    async def config_export(
        self, *, include_secrets: bool = False, confirm: bool = False
    ) -> dict[str, object]: ...

    async def config_import_preview(self, document: dict[str, object]) -> dict[str, object]: ...

    async def config_import_apply(
        self,
        document: dict[str, object],
        *,
        expected_revision: int,
        expected_digest: str,
        confirm: bool,
    ) -> dict[str, object]: ...

    async def config_import_status(self) -> dict[str, object]: ...

    async def config_import_rollback(
        self, *, expected_revision: int, confirm: bool
    ) -> dict[str, object]: ...

    async def config_ui_profiles(self) -> dict[str, object]: ...

    async def config_world_remove(
        self, world: str, *, expected_revision: int | None = None
    ) -> dict[str, object]: ...

    async def config_ui_profile_claim(
        self, profile_id: str, *, confirm: bool
    ) -> dict[str, object]: ...

    async def config_ui_profile_remove(
        self, profile_id: str, *, expected_revision: int, confirm: bool
    ) -> dict[str, object]: ...

    async def pair_web_device(self, label: str) -> str | dict[str, Any]: ...

    async def list_web_devices(self) -> list[dict[str, Any]]: ...

    async def list_uis(self) -> list[dict[str, object]]: ...

    async def create_ui_pairing(self) -> dict[str, str]: ...

    async def show_ui(self, name: str) -> dict[str, object]: ...

    async def rename_ui(self, name: str) -> dict[str, object]: ...

    async def rename_other_ui(self, target: str, name: str) -> dict[str, object]: ...

    async def forget_ui(self, target: str, *, confirm: bool) -> dict[str, object]: ...

    async def revoke_web_device(self, device_id: UUID) -> None: ...

    async def diagnostics(self, category: str | None = None) -> list[dict[str, Any]]: ...

    async def clear_diagnostics(self) -> None: ...

    async def recall_query(self, query: dict[str, Any]) -> dict[str, Any]: ...

    async def recall_status(self) -> dict[str, Any]: ...

    async def statistics(self, query: dict[str, Any]) -> dict[str, Any]: ...

    async def release_status(self) -> dict[str, Any]: ...

    async def report_focus(self, focused: bool) -> None: ...

    def record_notification_diagnostic(
        self, code: str, message: str, status: Mapping[str, object]
    ) -> None: ...

    def diagnostic_status(self) -> dict[str, object]: ...

    def current_ui_name(self) -> str: ...

    async def manage_gag(
        self,
        world: str,
        operation: str,
        *,
        pattern: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]: ...

    async def manage_shared_ui_setting(
        self,
        setting: str,
        operation: str,
        *,
        enabled: bool | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]: ...


@dataclass(slots=True)
class ImagePreview:
    alias: str
    image: Image.Image
    rendered: RenderedImage
    commands: tuple[str, ...]
    unicode_allowed: bool
    requested_width: int
    requested_mode: ImageGlyphMode
    requested_with_color: bool
    connection_generation: int
    server: str
    encoding: str
    rendering: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class PendingSpellcheckEcho:
    text: str
    corrections: tuple[Correction, ...]
    connection_generation: int
    queued_at: float


class RecentCommand(str):
    transient_style_spans: tuple[TransientStyleSpan, ...]

    def __new__(
        cls,
        text: str,
        transient_style_spans: tuple[TransientStyleSpan, ...] = (),
    ) -> RecentCommand:
        value = super().__new__(cls, text)
        value.transient_style_spans = transient_style_spans
        return value


@dataclass(frozen=True, slots=True)
class ComboNotice:
    text: str
    color: str
    started_at: float
    count: int = 0


@dataclass(frozen=True, slots=True)
class FireworkParticle:
    world: str
    started_at: float
    origin_x: float
    origin_y: float
    velocity_x: float
    velocity_y: float
    color: str
    glyph: str


class TypingGlowTracker:
    def __init__(self) -> None:
        self.text = ""
        self.timestamps: list[float | None] = []

    def sync(self, text: str) -> None:
        if text == self.text:
            return
        prefix = 0
        maximum_prefix = min(len(self.text), len(text))
        while prefix < maximum_prefix and self.text[prefix] == text[prefix]:
            prefix += 1
        suffix = 0
        maximum_suffix = min(len(self.text) - prefix, len(text) - prefix)
        while suffix < maximum_suffix and self.text[-1 - suffix] == text[-1 - suffix]:
            suffix += 1
        tail = self.timestamps[len(self.timestamps) - suffix :] if suffix else []
        self.timestamps = [
            *self.timestamps[:prefix],
            *([None] * (len(text) - prefix - suffix)),
            *tail,
        ]
        self.text = text

    def inserted(self, text: str, start: int, length: int, now: float) -> None:
        self.sync(text)
        end = min(len(self.timestamps), start + length)
        for index in range(max(0, start), end):
            self.timestamps[index] = now

    def frame_delay(self, now: float, duration_seconds: float) -> float | None:
        remaining = [
            timestamp + duration_seconds - now
            for timestamp in self.timestamps
            if timestamp is not None and timestamp + duration_seconds > now
        ]
        return min(1 / 30, min(remaining)) if remaining else None


class TypingGlowBuffer(Buffer):
    def __init__(
        self,
        *,
        tracker: TypingGlowTracker,
        enabled: Callable[[], bool],
        inserted_handler: Callable[[], None],
        **kwargs: Any,
    ) -> None:
        self._typing_glow_tracker = tracker
        self._typing_glow_enabled = enabled
        self._typing_glow_inserted_handler = inserted_handler
        super().__init__(**kwargs)

    def insert_text(
        self,
        data: str,
        overwrite: bool = False,
        move_cursor: bool = True,
        fire_event: bool = True,
    ) -> None:
        start = self.cursor_position
        super().insert_text(
            data,
            overwrite=overwrite,
            move_cursor=move_cursor,
            fire_event=fire_event,
        )
        if fire_event and data and self._typing_glow_enabled():
            self._typing_glow_tracker.inserted(self.text, start, len(data), time.monotonic())
            self._typing_glow_inserted_handler()


class TypingGlowProcessor(Processor):
    def __init__(
        self,
        *,
        tracker: TypingGlowTracker,
        enabled: Callable[[], bool],
        duration_seconds: float,
        start_color: str,
        end_color: str,
        bold: bool,
    ) -> None:
        self.tracker = tracker
        self.enabled = enabled
        self.duration_seconds = duration_seconds
        self.start_color = start_color
        self.end_color = end_color
        self.bold = bold

    def apply_transformation(self, transformation_input: TransformationInput) -> Transformation:
        fragments = transformation_input.fragments
        text = "".join(fragment[1] for fragment in fragments)
        self.tracker.sync(text)
        if not self.enabled():
            return Transformation(fragments)
        now = time.monotonic()
        output: StyleAndTextTuples = []
        offset = 0
        for fragment in fragments:
            style, value, *handler = fragment
            for character in value:
                timestamp = (
                    self.tracker.timestamps[offset]
                    if offset < len(self.tracker.timestamps)
                    else None
                )
                rendered_style = style
                if timestamp is not None:
                    elapsed = max(0.0, now - timestamp)
                    if elapsed < self.duration_seconds:
                        progress = elapsed / self.duration_seconds
                        color = interpolate_color(self.start_color, self.end_color, progress)
                        emphasis = " bold" if self.bold else ""
                        rendered_style = f"{style} fg:{color}{emphasis}".strip()
                output.append((rendered_style, character, *handler))
                offset += 1
        return Transformation(output)


def _row_text(row: FormattedRow) -> str:
    return "".join(text for _style, text in row)


def _transient_plain_text(
    text: str,
    *,
    base_style: str,
    spans: tuple[TransientStyleSpan, ...],
    now: float,
    animated: bool,
) -> StyleAndTextTuples:
    output: StyleAndTextTuples = []
    for index, character in enumerate(text):
        style = base_style
        for span in spans:
            if span.start <= index < span.end:
                effect = span.style_at(now, animated=animated)
                if effect:
                    style = f"{style} {effect}".strip()
        if output and len(output[-1]) == 2 and output[-1][0] == style:
            previous_style, previous_text = output[-1]
            output[-1] = (previous_style, previous_text + character)
        else:
            output.append((style, character))
    return output


def _osc52_sequence(text: str) -> str:
    payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"\x1b]52;c;{payload}\x07"


def _process_parent(pid: int) -> tuple[int, str] | None:
    proc = Path("/proc") / str(pid)
    try:
        name = (proc / "comm").read_text(encoding="utf-8").strip()
        status = (proc / "status").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        try:
            result = subprocess.run(
                ("ps", "-o", "ppid=", "-o", "comm=", "-p", str(pid)),
                check=True,
                capture_output=True,
                text=True,
                timeout=1,
            )
            parent, name = result.stdout.strip().split(maxsplit=1)
            return int(parent), Path(name).name
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
    parent_line = next((line for line in status.splitlines() if line.startswith("PPid:")), None)
    if parent_line is None:
        return None
    try:
        return int(parent_line.split()[1]), name
    except (IndexError, ValueError):
        return None


def _running_under_mosh(pid: int | None = None) -> bool:
    current = pid or os.getpid()
    seen: set[int] = set()
    while current > 1 and current not in seen and len(seen) < 64:
        seen.add(current)
        process = _process_parent(current)
        if process is None:
            return False
        parent, name = process
        if name == "mosh-server":
            return True
        current = parent
    return False


def _emit_commands(
    lines: Sequence[str],
    *,
    server: str,
    encoding: str,
    source: str,
) -> tuple[str, ...]:
    return prepare_emit_lines(
        lines,
        server=server,
        encoding=encoding,
        source=source,
        maximum_source_bytes=_MULTILINE_PASTE_MAXIMUM_BYTES,
        maximum_lines=_MULTILINE_PASTE_MAXIMUM_LINES,
        maximum_command_bytes=_MULTILINE_PASTE_MAXIMUM_COMMAND_BYTES,
    ).commands


def _multiline_paste_commands(text: str, *, server: str, encoding: str) -> tuple[str, ...]:
    return prepare_multiline_text(
        text,
        server=server,
        encoding=encoding,
        source="multiline paste",
        maximum_source_bytes=_MULTILINE_PASTE_MAXIMUM_BYTES,
        maximum_lines=_MULTILINE_PASTE_MAXIMUM_LINES,
        maximum_command_bytes=_MULTILINE_PASTE_MAXIMUM_COMMAND_BYTES,
    ).commands


def _format_elapsed(seconds: float) -> str:
    total_seconds = int(max(0.0, seconds))
    if total_seconds < 60:
        return f"{total_seconds}s"
    minutes = total_seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h"
    days = hours // 24
    return f"{days}d"


def _format_transition_timestamp(timestamp: datetime) -> str:
    local = timestamp.astimezone()
    local_zone = local.tzname() or "local"
    utc = timestamp.astimezone(UTC)
    return f"local {local:%Y-%m-%d %H:%M:%S} {local_zone}; UTC {utc:%Y-%m-%d %H:%M:%S} UTC"


def _selected_row(row: FormattedRow, start: int, end: int) -> FormattedRow:
    fragments: list[tuple[str, str]] = []
    offset = 0
    for style, text in row:
        local_start = min(len(text), max(0, start - offset))
        local_end = min(len(text), max(0, end - offset))
        if local_start:
            fragments.append((style, text[:local_start]))
        if local_start < local_end:
            selection_style = f"{style} class:selection".strip()
            fragments.append((selection_style, text[local_start:local_end]))
        if local_end < len(text):
            fragments.append((style, text[local_end:]))
        offset += len(text)
    return tuple(fragments)


class MouseSelectionControl(FormattedTextControl):
    def __init__(
        self,
        text: Callable[[], StyleAndTextTuples],
        mouse_handler: Callable[[MouseEvent], object],
    ) -> None:
        super().__init__(text=text, focusable=False, show_cursor=False)
        self._selection_mouse_handler = mouse_handler

    def mouse_handler(self, mouse_event: MouseEvent) -> object:
        return self._selection_mouse_handler(mouse_event)


class WorldView:
    def __init__(
        self,
        *,
        session: WorldSession,
        display: DisplayBuffer,
        is_agent: bool,
        recent_input_lines: int,
        accept_handler: Any,
        copy_handler: Callable[[str], None],
        invalidate_handler: Callable[[], None],
        typing_inserted_handler: Callable[[], None],
        animation_state: Callable[[], tuple[float, bool]],
        typing_glow: TypingGlowConfig,
        typing_glow_start_color: str,
        typing_glow_end_color: str,
        typing_glow_bold: bool,
        open_url_handler: Callable[[str], None],
        output_overlay: Callable[[str, tuple[FormattedRow, ...]], tuple[FormattedRow, ...]],
    ) -> None:
        self.session = session
        self.display = display
        self.is_agent = is_agent
        self.unread_events = 0
        self.last_inbound_at: float | None = None
        self.recent_input_lines = recent_input_lines
        self.recent_commands: deque[RecentCommand] = deque(maxlen=recent_input_lines)
        self._copy_handler = copy_handler
        self._invalidate_handler = invalidate_handler
        self._animation_state = animation_state
        self._open_url_handler = open_url_handler
        self._output_overlay = output_overlay
        self._selection_anchor: tuple[int, int] | None = None
        self._selection_head: tuple[int, int] | None = None
        self._selection_dragged = False
        self._selection_active = False
        self._selection_dragging = False
        self.typing_glow_tracker = TypingGlowTracker()
        self.typing_glow_processor = TypingGlowProcessor(
            tracker=self.typing_glow_tracker,
            enabled=lambda: typing_glow.enabled and self._animation_state()[1],
            duration_seconds=typing_glow.duration_seconds,
            start_color=typing_glow_start_color,
            end_color=typing_glow_end_color,
            bold=typing_glow_bold,
        )
        self.input_buffer = TypingGlowBuffer(
            tracker=self.typing_glow_tracker,
            enabled=lambda: typing_glow.enabled and self._animation_state()[1],
            inserted_handler=typing_inserted_handler,
            accept_handler=accept_handler,
            history=InMemoryHistory(),
            multiline=False,
        )
        self.output_control = MouseSelectionControl(
            text=self.output_text,
            mouse_handler=self.handle_output_mouse,
        )
        self.output_window = Window(
            content=self.output_control,
            wrap_lines=False,
            always_hide_cursor=True,
        )
        self.recent_input_window = Window(
            content=FormattedTextControl(self.recent_input_text),
            height=recent_input_lines,
            wrap_lines=False,
            always_hide_cursor=True,
        )
        self.input_window = VSplit(
            [
                Window(
                    content=FormattedTextControl(
                        lambda: [("class:input.prompt", f"[{self.session.world}]> ")]
                    ),
                    dont_extend_width=True,
                ),
                Window(
                    content=BufferControl(
                        buffer=self.input_buffer,
                        input_processors=[self.typing_glow_processor],
                    ),
                    height=1,
                ),
            ],
            height=1,
        )

    def recent_input_text(self) -> StyleAndTextTuples:
        commands = [RecentCommand("")] * (self.recent_input_lines - len(self.recent_commands))
        output: StyleAndTextTuples = []
        entries = [*commands, *self.recent_commands]
        now = time.monotonic()
        _elapsed, animated = self._animation_state()
        for line_number, entry in enumerate(entries):
            if line_number:
                output.append(("class:input.recent", "\n"))
            text = str(entry).replace("\r", "").replace("\n", " ")
            output.extend(
                _transient_plain_text(
                    text,
                    base_style="class:input.recent",
                    spans=getattr(entry, "transient_style_spans", ()),
                    now=now,
                    animated=animated,
                )
            )
        return output

    def transient_style_frame_delay(self, now: float, *, animated: bool) -> float | None:
        delays = [
            span.frame_delay(now, animated=animated)
            for command in self.recent_commands
            for span in getattr(command, "transient_style_spans", ())
        ]
        active = [delay for delay in delays if delay is not None]
        return min(active, default=None)

    def output_text(self) -> StyleAndTextTuples:
        elapsed_seconds, animations_enabled = self._animation_state()
        rows = self.display.padded_visible_rows(
            elapsed_seconds=elapsed_seconds,
            animations_enabled=animations_enabled,
            now_seconds=time.monotonic(),
        )
        rows = self._output_overlay(self.session.world, rows)
        # Selection anchor/head coordinates are content-relative (matching
        # _selection_point()), so the padding at the front of `rows` must be
        # skipped before checking the selection range against it.
        pad_count = len(rows) - len(self.display.visible_rows())
        selection = self.selection_range(rows[pad_count:])
        if selection is None:
            return rows_to_formatted_text(rows)
        (start_row, start_column), (end_row, end_column) = selection
        selected_rows = []
        for row_number, row in enumerate(rows):
            content_row_number = row_number - pad_count
            if start_row <= content_row_number <= end_row:
                row_start = start_column if content_row_number == start_row else 0
                row_end = end_column if content_row_number == end_row else len(_row_text(row))
                row = _selected_row(row, row_start, row_end)
            selected_rows.append(row)
        return rows_to_formatted_text(tuple(selected_rows))

    def selection_range(
        self,
        rows: tuple[FormattedRow, ...],
    ) -> tuple[tuple[int, int], tuple[int, int]] | None:
        if (
            not self._selection_active
            or not self._selection_dragged
            or self._selection_anchor is None
            or self._selection_head is None
            or not rows
        ):
            return None
        start, end = sorted((self._selection_anchor, self._selection_head))
        end_row, end_column = end
        end_column = min(len(_row_text(rows[end_row])), end_column + 1)
        return start, (end_row, end_column)

    def selected_text(self) -> str | None:
        rows = self.display.visible_rows()
        selection = self.selection_range(rows)
        if selection is None:
            return None
        (start_row, start_column), (end_row, end_column) = selection
        selected = []
        for row_number in range(start_row, end_row + 1):
            text = _row_text(rows[row_number])
            row_start = start_column if row_number == start_row else 0
            row_end = end_column if row_number == end_row else len(text)
            selected.append(text[row_start:row_end])
        return "\n".join(selected)

    def handle_output_mouse(self, mouse_event: MouseEvent) -> object:
        if mouse_event.event_type is MouseEventType.MOUSE_DOWN:
            if mouse_event.button is not MouseButton.LEFT:
                return NotImplemented
            point = self._selection_point(mouse_event)
            if point is None:
                return None
            self._selection_anchor = point
            self._selection_head = point
            self._selection_dragged = False
            self._selection_active = True
            self._selection_dragging = True
            self._invalidate_handler()
            return None
        if mouse_event.event_type is MouseEventType.MOUSE_MOVE and self._selection_dragging:
            point = self._selection_point(mouse_event)
            if point is not None:
                self._selection_head = point
                self._selection_dragged = self._selection_dragged or (
                    point != self._selection_anchor
                )
                self._invalidate_handler()
            return None
        if mouse_event.event_type is MouseEventType.MOUSE_UP and self._selection_dragging:
            point = self._selection_point(mouse_event)
            if point is not None:
                self._selection_head = point
                self._selection_dragged = self._selection_dragged or (
                    point != self._selection_anchor
                )
            self._selection_dragging = False
            selected = self.selected_text()
            if selected:
                self._copy_handler(selected)
            elif point is not None and not self._selection_dragged:
                url = self.display.url_at(*point)
                if url is not None:
                    self._open_url_handler(url)
            self._invalidate_handler()
            return None
        return NotImplemented

    def handle_border_mouse(
        self,
        mouse_event: MouseEvent,
        edge: BorderEdge,
        *,
        panel: str,
    ) -> object:
        if not self._selection_dragging or mouse_event.event_type not in {
            MouseEventType.MOUSE_MOVE,
            MouseEventType.MOUSE_UP,
        }:
            return NotImplemented
        rows = self.display.visible_rows()
        if not rows:
            return None
        pane_height = self.display.pager.height
        pad_count = max(0, pane_height - len(rows))
        width = max(1, self.display.width)
        if edge in {BorderEdge.TOP, BorderEdge.BOTTOM}:
            column = min(width - 1, max(0, mouse_event.position.x - 1))
        elif edge is BorderEdge.LEFT:
            column = 0
        else:
            column = width - 1
        # `row` is in the same pane-relative coordinates as a real output
        # mouse event's position.y (i.e. row 0 is the pane's top edge, not
        # necessarily the first buffered row), since handle_output_mouse
        # below feeds it straight into _selection_point.
        if panel == "input" or edge is BorderEdge.BOTTOM:
            row = pane_height - 1
        elif edge is BorderEdge.TOP:
            row = pad_count
        else:
            row = min(pane_height - 1, max(pad_count, mouse_event.position.y))
        return self.handle_output_mouse(
            MouseEvent(
                position=Point(x=column, y=row),
                event_type=mouse_event.event_type,
                button=mouse_event.button,
                modifiers=mouse_event.modifiers,
            )
        )

    def clear_selection(self) -> None:
        self._selection_anchor = None
        self._selection_head = None
        self._selection_dragged = False
        self._selection_active = False
        self._selection_dragging = False

    def _selection_point(self, mouse_event: MouseEvent) -> tuple[int, int] | None:
        rows = self.display.visible_rows()
        if not rows:
            return None
        pad_count = max(0, self.display.pager.height - len(rows))
        y = mouse_event.position.y - pad_count
        if y < 0:
            return None
        row = min(max(0, y), len(rows) - 1)
        column = min(max(0, mouse_event.position.x), len(_row_text(rows[row])))
        return row, column


class TfrTui:
    def __init__(
        self,
        *,
        sessions: Sequence[WorldSession],
        manager: SessionManager,
        event_bus: EventBus,
        command_bus: CommandBus,
        scrollback_lines: dict[str, int],
        agent_worlds: set[str],
        pager_enabled: bool,
        pager_overlap: int,
        recent_input_lines: int = 3,
        mouse_mode: str = "tfr",
        local_ui_settings: LocalUiSettingsStore | None = None,
        plugins: PluginManager | None = None,
        agents: AgentRuntime | None = None,
        service_runtime: ServiceRuntime | None = None,
        gateway_reconnect: Callable[[], Coroutine[Any, Any, str]] | None = None,
        gateway_profiles: object | None = None,
        gateway_effect_demos: Callable[[], Sequence[ProjectedEffectDemo]] | None = None,
        restart_supported: bool = False,
        update_checker: UpdateChecker | None = None,
        plugin_update_checker: PluginUpdateChecker | None = None,
        gateway_build: BuildIdentity | None = None,
        animations_enabled: bool = True,
        low_bandwidth: bool = False,
        output_color: str | None = None,
        theme: ThemeConfig | None = None,
        screen_clear_mode: str = "cycle",
        screen_clear_effect: str | None = None,
        boss_screen_mode: str = "cycle",
        boss_screen: str | None = None,
        initial_events: Sequence[Event] = (),
        initial_scroll_to_end: bool = True,
        replay_mode: bool = False,
        spellcheck: SpellcheckConfig | None = None,
        typing_glow: TypingGlowConfig | None = None,
        speaking_streaks_enabled: bool = True,
        notifications: NotificationConfig | None = None,
        input: Input | None = None,
        output: Output | None = None,
    ) -> None:
        if not sessions:
            raise ValueError("at least one world is required for the terminal UI")
        if screen_clear_mode not in {"cycle", "random", "locked"}:
            raise ValueError("screen-clear mode must be cycle, random, or locked")
        if screen_clear_mode == "locked" and screen_clear_effect is None:
            raise ValueError("locked screen-clear mode requires an effect")
        if boss_screen_mode not in {"cycle", "random", "locked"}:
            raise ValueError("boss-screen mode must be cycle, random, or locked")
        if boss_screen_mode == "locked" and boss_screen is None:
            raise ValueError("locked boss-screen mode requires a screen")
        if mouse_mode not in {"auto", "terminal", "tfr"}:
            raise ValueError("mouse mode must be auto, terminal, or tfr")
        self.manager = manager
        self.event_bus = event_bus
        self.command_bus = command_bus
        self.plugins = plugins or PluginManager(
            event_bus=event_bus,
            command_bus=command_bus,
            targets={session.world: session.session_id for session in sessions},
            worlds={
                session.world: PluginWorldInfo(
                    server=session.config.server,
                    encoding=session.encoding,
                )
                for session in sessions
            },
            scope="ui",
        )
        self.agents = agents
        self.service_runtime = service_runtime
        self.local_ui_settings = local_ui_settings
        self.gateway_reconnect = gateway_reconnect
        self.gateway_profiles = gateway_profiles
        self.gateway_effect_demos = gateway_effect_demos
        self.restart_supported = restart_supported
        self.update_checker = update_checker
        self.plugin_update_checker = plugin_update_checker
        self.gateway_build = gateway_build
        self.restart_requested = False
        self.update_restart_requested = False
        self.animations_enabled = animations_enabled
        self.low_bandwidth = low_bandwidth
        self.theme: ResolvedTheme = resolve_theme(theme, output_color=output_color)
        self.typing_glow = typing_glow or TypingGlowConfig()
        self.speaking_streaks_enabled = speaking_streaks_enabled
        self.notification_policy = NotificationPolicy(
            notifications or NotificationConfig(),
            characters={session.world: session.character_name for session in sessions},
        )
        self.notification_transport = TerminalNotificationTransport(
            self.notification_policy.config.transport,
            write_raw=self._write_terminal_control,
        )
        self._notifications_ready = False
        resolved_output_color = self.theme.output_color if theme is not None else output_color
        self._animation_epoch = time.monotonic()
        self._animation_paused_at = self._animation_epoch if low_bandwidth else None
        self._border_frame_elapsed = 0.0
        self._combo_tracker = ComboTracker()
        self._accept_combo_events = True
        self._combo_notices: dict[str, ComboNotice] = {}
        self._firework_particles: list[FireworkParticle] = []
        self.effects_lab_enabled = False
        self.effects_lab_open = False
        self.effects_lab_force_motion = False
        self.effects_display = DisplayBuffer(max_rows=2_000, width=80, height=20)
        self._effects_task: asyncio.Task[None] | None = None
        self._effects_notice: ComboNotice | None = None
        self._animation_task: asyncio.Task[None] | None = None
        self._animations_started = False
        self._activity_ticker_task: asyncio.Task[None] | None = None
        self._boss_refresh_task: asyncio.Task[None] | None = None
        self._boss_refresh_interval: float | None = None
        self.screen_clear_mode = screen_clear_mode
        self.screen_clear_effect = screen_clear_effect
        self._screen_clear_lines: tuple[str, ...] = ()
        self._screen_clear_styled_lines: tuple[FormattedRow, ...] = ()
        self._screen_clear_width = 0
        self._screen_clear_world: str | None = None
        self._screen_clear_plugin: str | None = None
        self._screen_clear_progress = 0.0
        self._screen_clear_elapsed_seconds = 0.0
        self._screen_clear_task: asyncio.Task[None] | None = None
        self._screen_clear_duration = 0.0
        self._screen_clear_frames_per_second = 0.0
        self._screen_clear_last_plugin: str | None = None
        self._screen_clear_seed = 0
        self.initial_events = tuple(initial_events)
        self.initial_scroll_to_end = initial_scroll_to_end
        self._startup_notices: list[tuple[str, str]] = []
        self.replay_mode = replay_mode
        spellcheck_config = spellcheck or SpellcheckConfig()
        self.spellcheck_enabled = spellcheck_config.enabled
        self._spellcheck_protected_words = frozenset(spellcheck_config.protected_words)
        self._spellcheck_world_words = {
            world: frozenset(words) for world, words in spellcheck_config.worlds.items()
        }
        self._spellchecker = LocalSpellChecker()
        self._spellcheck_pending: dict[UUID, tuple[str, tuple[Correction, ...]]] = {}
        self._spellcheck_echoes: dict[str, deque[PendingSpellcheckEcho]] = {
            session.world: deque(maxlen=_MAX_PENDING_SPELLCHECK_ECHOES) for session in sessions
        }
        self._spellcheck_undo: dict[str, str] = {}
        self._observed_speakers: dict[str, set[str]] = {
            session.world: set() for session in sessions
        }
        self.recent_input_lines = recent_input_lines
        self.mouse_mode = mouse_mode
        self._mosh_detected = _running_under_mosh() if mouse_mode == "auto" else False
        self.aliases = [session.world for session in sessions]
        self.world_switch_aliases: dict[str, str] = {}
        for session in sessions:
            for shortcut in session.config.aliases:
                previous = self.world_switch_aliases.get(shortcut)
                if previous is not None:
                    raise ValueError(
                        f"duplicate world-switch alias {shortcut!r} for worlds "
                        f"{previous!r} and {session.world!r}"
                    )
                self.world_switch_aliases[shortcut] = session.world
        self.active_index = 0
        self.inspector_agent: str | None = None
        self._event_queue: asyncio.Queue[Event] | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._settings_dialog: Dialog | None = None
        self._settings_dialog_result: asyncio.Future[object] | None = None
        self._active_multiline_pastes: set[str] = set()
        self._image_operation_active = False
        self._image_work_lock = asyncio.Lock()
        self.image_preview: ImagePreview | None = None
        self.views: dict[str, WorldView] = {}

        for session in sessions:
            alias = session.world

            def accept(buffer: Buffer, world: str = alias) -> bool:
                text = buffer.text
                if text:
                    self._spawn(self.submit_text(world, text))
                else:
                    view = self.views[world]
                    view.recent_commands.append(RecentCommand(""))
                    buffer.history_forward(count=1_000_000)
                    buffer.document = Document()
                    self.application.invalidate()
                    return True
                return False

            self.views[alias] = WorldView(
                session=session,
                display=DisplayBuffer(
                    max_rows=scrollback_lines[alias],
                    pager_enabled=pager_enabled,
                    pager_overlap=pager_overlap,
                    default_style=(
                        f"fg:{resolved_output_color}" if resolved_output_color is not None else ""
                    ),
                ),
                is_agent=alias in agent_worlds,
                recent_input_lines=recent_input_lines,
                accept_handler=accept,
                copy_handler=self._copy_selection,
                invalidate_handler=lambda: self.application.invalidate(),
                typing_inserted_handler=self._typing_glow_inserted,
                animation_state=lambda: (
                    self._border_frame_elapsed,
                    self.animations_enabled and not self.low_bandwidth,
                ),
                typing_glow=self.typing_glow,
                typing_glow_start_color=self.typing_glow.highlight_color,
                typing_glow_end_color=self.theme.palette.text,
                typing_glow_bold=self.typing_glow.bold,
                open_url_handler=self._open_url,
                output_overlay=self._overlay_firework_rows,
            )

        self.output_panels = {
            alias: self._bordered_panel(
                view,
                panel="output",
                content=DynamicContainer(
                    lambda view=view: (
                        self.screen_clear_window
                        if self._screen_clear_world == view.session.world
                        else (
                            self.inspector_window
                            if self.inspector_agent is not None and view is self.active_view
                            else view.output_window
                        )
                    )
                ),
                inner_height=None,
            )
            for alias, view in self.views.items()
        }
        self.input_panels = {
            alias: self._bordered_panel(
                view,
                panel="input",
                content=HSplit(
                    [view.recent_input_window, view.input_window],
                    height=recent_input_lines + 1,
                ),
                inner_height=recent_input_lines + 1,
            )
            for alias, view in self.views.items()
        }
        bindings = self._create_bindings()
        self.effects_input_buffer = Buffer(
            accept_handler=self._accept_effects_input,
            history=InMemoryHistory(),
            multiline=False,
        )
        self.effects_input_window = VSplit(
            [
                Window(
                    content=FormattedTextControl([("class:input.prompt", "[Effects Lab]> ")]),
                    dont_extend_width=True,
                ),
                Window(
                    content=BufferControl(buffer=self.effects_input_buffer),
                    height=1,
                ),
            ],
            height=1,
        )

        def effects_output_height() -> int:
            return self.effects_display.pager.height + 1

        self.effects_output_panel = HSplit(
            [
                Window(
                    content=FormattedTextControl(
                        lambda: self._effects_border_text(
                            "output", BorderEdge.TOP, effects_output_height()
                        )
                    ),
                    height=1,
                ),
                VSplit(
                    [
                        Window(
                            content=FormattedTextControl(
                                lambda: self._effects_border_text(
                                    "output", BorderEdge.LEFT, effects_output_height()
                                )
                            ),
                            width=1,
                            dont_extend_width=True,
                        ),
                        HSplit(
                            [
                                Window(
                                    content=FormattedTextControl(
                                        lambda: [
                                            (
                                                "class:notice.warning",
                                                " LOCAL EFFECTS LAB — NOTHING HERE IS SENT "
                                                "TO A WORLD ",
                                            )
                                        ]
                                    ),
                                    height=1,
                                ),
                                Window(
                                    content=FormattedTextControl(self._effects_lab_text),
                                    wrap_lines=False,
                                ),
                            ]
                        ),
                        Window(
                            content=FormattedTextControl(
                                lambda: self._effects_border_text(
                                    "output", BorderEdge.RIGHT, effects_output_height()
                                )
                            ),
                            width=1,
                            dont_extend_width=True,
                        ),
                    ]
                ),
                Window(
                    content=FormattedTextControl(
                        lambda: self._effects_border_text(
                            "output", BorderEdge.BOTTOM, effects_output_height()
                        )
                    ),
                    height=1,
                ),
            ]
        )
        effects_input_height = recent_input_lines + 1
        self.effects_input_panel = HSplit(
            [
                Window(
                    content=FormattedTextControl(
                        lambda: self._effects_border_text(
                            "input", BorderEdge.TOP, effects_input_height
                        )
                    ),
                    height=1,
                ),
                VSplit(
                    [
                        Window(
                            content=FormattedTextControl(
                                lambda: self._effects_border_text(
                                    "input", BorderEdge.LEFT, effects_input_height
                                )
                            ),
                            width=1,
                            dont_extend_width=True,
                        ),
                        HSplit(
                            [
                                Window(height=recent_input_lines),
                                self.effects_input_window,
                            ],
                            height=effects_input_height,
                        ),
                        Window(
                            content=FormattedTextControl(
                                lambda: self._effects_border_text(
                                    "input", BorderEdge.RIGHT, effects_input_height
                                )
                            ),
                            width=1,
                            dont_extend_width=True,
                        ),
                    ],
                    height=effects_input_height,
                ),
                Window(
                    content=FormattedTextControl(
                        lambda: self._effects_border_text(
                            "input", BorderEdge.BOTTOM, effects_input_height
                        )
                    ),
                    height=1,
                ),
            ],
            height=effects_input_height + 2,
        )
        self.inspector_window = Window(
            content=FormattedTextControl(self.agent_inspector_text),
            wrap_lines=True,
            always_hide_cursor=True,
        )
        self.screen_clear_window = Window(
            content=FormattedTextControl(self.screen_clear_text),
            wrap_lines=False,
            always_hide_cursor=True,
        )
        self.normal_root = HSplit(
            [
                Window(content=FormattedTextControl(self.world_bar), height=1),
                DynamicContainer(self._active_output_panel),
                DynamicContainer(lambda: self.input_panels[self.active_alias]),
                Window(content=FormattedTextControl(self.status_bar), height=1),
            ],
            style="class:application",
        )
        self.effects_lab_root = HSplit(
            [
                Window(content=FormattedTextControl(self.world_bar), height=1),
                self.effects_output_panel,
                self.effects_input_panel,
            ],
            style="class:application",
        )
        self.boss_control = FormattedTextControl(
            self.boss_text,
            focusable=True,
            key_bindings=self._create_boss_bindings(),
            show_cursor=False,
            modal=True,
        )
        self.boss_window = Window(
            content=self.boss_control,
            wrap_lines=False,
            always_hide_cursor=True,
            style="class:boss",
        )
        self.image_preview_control = FormattedTextControl(
            self.image_preview_text,
            focusable=True,
            key_bindings=self._create_image_preview_bindings(),
            show_cursor=False,
            modal=True,
        )
        self.image_preview_window = Window(
            content=self.image_preview_control,
            wrap_lines=False,
            always_hide_cursor=True,
            style="class:application",
        )
        normal_content = DynamicContainer(
            lambda: (
                self.image_preview_window
                if self.image_preview is not None
                else self.boss_window
                if self.boss_mode
                else self.effects_lab_root
                if self.effects_lab_open
                else self.normal_root
            )
        )
        self._firework_width = 1
        self._firework_height = 1
        settings_dialog = ConditionalContainer(
            content=DynamicContainer(
                lambda: self._settings_dialog if self._settings_dialog is not None else Window()
            ),
            filter=Condition(lambda: self._settings_dialog is not None),
        )
        root = FloatContainer(
            content=normal_content,
            floats=[Float(content=settings_dialog)],
        )
        self.application: Application[int] = Application(
            layout=Layout(root, focused_element=self.active_view.input_buffer),
            key_bindings=bindings,
            full_screen=True,
            mouse_support=Condition(lambda: self.effective_mouse_mode == "tfr"),
            style=merge_styles(
                [
                    Style.from_dict(dict(self.theme.styles)),
                    _SETTINGS_DIALOG_STYLE,
                    _themed_settings_dialog_style(self.theme),
                ]
            ),
            before_render=self._before_render,
            input=input,
            output=output,
        )
        self.plugins.initialize_boss_selection(boss_screen_mode, boss_screen)
        self.plugins.set_notice_handler(self.add_notice)
        self.plugins.set_boss_state_handler(self._boss_state_changed)
        shadowed = self._shadowed_world_aliases()
        if shadowed:
            details = ", ".join(f"/{name} ({reason})" for name, reason in shadowed.items())
            for world in self.aliases:
                self.queue_startup_notice(
                    world,
                    f"World-switch aliases shadowed by commands: {details}",
                )

    @property
    def active_alias(self) -> str:
        return self.aliases[self.active_index]

    @property
    def active_view(self) -> WorldView:
        return self.views[self.active_alias]

    @property
    def boss_mode(self) -> bool:
        return self.plugins.boss_active

    @property
    def effective_mouse_mode(self) -> str:
        if self.mouse_mode == "auto":
            return "terminal" if self._mosh_detected else "tfr"
        return self.mouse_mode

    def _create_bindings(self) -> KeyBindings:
        bindings = KeyBindings()
        settings_dialog_active = Condition(lambda: self._settings_dialog is not None)

        @bindings.add(_FOCUS_IN_KEY, is_global=True)
        def terminal_focus_in(_event: Any) -> None:
            self.notification_policy.focus_in()
            if self.service_runtime is not None:
                self._spawn(self.service_runtime.report_focus(True))
            self._record_notification_diagnostic("focus_in", "TFR terminal surface is focused")

        @bindings.add(_FOCUS_OUT_KEY, is_global=True)
        def terminal_focus_out(_event: Any) -> None:
            self.notification_policy.focus_out()
            if self.service_runtime is not None:
                self._spawn(self.service_runtime.report_focus(False))
            self._record_notification_diagnostic("focus_out", "TFR terminal surface is unfocused")

        @bindings.add("escape", filter=settings_dialog_active, is_global=True)
        def cancel_settings_dialog(_event: Any) -> None:
            self._finish_settings_dialog(None)

        @bindings.add("c-q")
        @bindings.add("c-c")
        def quit_application(event: Any) -> None:
            event.app.exit(result=130 if event.key_sequence[-1].key == "c-c" else 0)

        @bindings.add("escape", "right")
        @bindings.add("c-right")
        @bindings.add("f6")
        def next_world(_event: Any) -> None:
            if self.image_preview is None:
                self.switch_relative(1)

        @bindings.add("escape", "left")
        @bindings.add("c-left")
        @bindings.add("f5")
        def previous_world(_event: Any) -> None:
            if self.image_preview is None:
                self.switch_relative(-1)

        @bindings.add("pageup")
        def page_up(event: Any) -> None:
            self._end_screen_clear_for(self.active_alias)
            if self.inspector_agent is not None:
                self.inspector_window.vertical_scroll = max(
                    0,
                    self.inspector_window.vertical_scroll
                    - self.active_view.display.pager.page_size,
                )
                event.app.invalidate()
                return
            self.active_view.clear_selection()
            display = self.active_view.display
            display.restore_scrollback()
            display.pager.scroll_rows(-display.pager.page_size)
            self._sync_animation_task(restart=True)
            event.app.invalidate()

        @bindings.add("pagedown")
        def page_down(event: Any) -> None:
            self._end_screen_clear_for(self.active_alias)
            if self.inspector_agent is not None:
                self.inspector_window.vertical_scroll += self.active_view.display.pager.page_size
                event.app.invalidate()
                return
            self.active_view.clear_selection()
            display = self.active_view.display
            if display.pager.mode is PagerMode.PAUSED:
                display.pager.advance()
            else:
                display.pager.scroll_rows(display.pager.page_size)
            self._sync_animation_task(restart=True)
            event.app.invalidate()

        tab_pages_output = Condition(
            lambda: (
                self.inspector_agent is None
                and self.image_preview is None
                and not self.active_view.input_buffer.text
                and self.active_view.display.pager.more_rows > 0
            )
        )

        @bindings.add("tab", filter=tab_pages_output)
        def tab_page_down(event: Any) -> None:
            page_down(event)

        @bindings.add("end")
        def jump_to_end(event: Any) -> None:
            if self.inspector_agent is not None:
                self.inspector_window.vertical_scroll = 0
                event.app.invalidate()
                return
            self._jump_to_end(self.active_alias)

        @bindings.add("c-r")
        def reconnect(_event: Any) -> None:
            if self.active_alias in self._active_multiline_pastes:
                self.add_notice(
                    self.active_alias,
                    "Wait for the paced transfer before reconnecting",
                )
            else:
                self._spawn(self.reconnect_world(self.active_alias))

        @bindings.add(Keys.BracketedPaste)
        def bracketed_paste(event: Any) -> None:
            text = event.data.replace("\r\n", "\n").replace("\r", "\n")
            lines = text.split("\n")
            if lines and not lines[-1]:
                lines.pop()
            if len(lines) <= 1:
                event.current_buffer.insert_text(lines[0] if lines else "")
                return
            self._spawn(self.submit_multiline_paste(self.active_alias, text))

        @bindings.add("c-l")
        def clear_screen(_event: Any) -> None:
            self.clear_screen(self.active_alias)

        @bindings.add("f8")
        def toggle_agent_inspector(_event: Any) -> None:
            if self.inspector_agent is not None:
                self.inspector_agent = None
            elif self.agents is not None:
                controller = self.agents.for_world(self.active_alias)
                if controller is not None:
                    self.inspector_agent = controller.name
            self._sync_animation_task(restart=True)
            self.application.invalidate()

        if self.plugins is not None:
            for name, (binding, _handler) in self.plugins.registry.key_bindings.items():

                def invoke_plugin_key(_event: Any, binding_name: str = name) -> None:
                    assert self.plugins is not None
                    self._spawn(self.plugins.invoke_key(binding_name, self.active_alias))

                bindings.add(*binding.keys)(invoke_plugin_key)

        return bindings

    def _create_image_preview_bindings(self) -> KeyBindings:
        bindings = KeyBindings()

        @bindings.add("escape")
        def cancel(event: Any) -> None:
            self.image_preview = None
            event.app.layout.focus(self.active_view.input_buffer)
            event.app.invalidate()

        @bindings.add("enter")
        def confirm(event: Any) -> None:
            preview = self.image_preview
            if preview is None or preview.error is not None or preview.rendering:
                return
            view = self.views[preview.alias]
            if (
                view.session.state is not SessionState.CONNECTED
                or view.session.connection_generation != preview.connection_generation
                or view.session.config.server != preview.server
                or view.session.encoding != preview.encoding
            ):
                preview.error = "World connection changed; cancel and create a new image preview"
                event.app.invalidate()
                return
            if preview.alias in self._active_multiline_pastes:
                preview.error = f"A paced transfer is already active for {preview.alias}"
                event.app.invalidate()
                return
            self.image_preview = None
            self._active_multiline_pastes.add(preview.alias)
            event.app.layout.focus(self.active_view.input_buffer)
            self._spawn(
                self._submit_paced_commands(
                    preview.alias,
                    preview.commands,
                    source="image",
                    metadata={
                        "image_width": preview.rendered.width,
                        "image_height": preview.rendered.height,
                        "image_mode": preview.rendered.mode,
                    },
                    reserved=True,
                    expected_generation=preview.connection_generation,
                    expected_server=preview.server,
                    expected_encoding=preview.encoding,
                )
            )
            event.app.invalidate()

        @bindings.add("+")
        @bindings.add("=")
        def wider(_event: Any) -> None:
            self._resize_image_preview(1)

        @bindings.add("-")
        def narrower(_event: Any) -> None:
            self._resize_image_preview(-1)

        @bindings.add("a")
        def ascii_mode(_event: Any) -> None:
            self._set_image_preview_mode("ascii")

        @bindings.add("u")
        def unicode_mode(_event: Any) -> None:
            preview = self.image_preview
            if preview is not None and preview.unicode_allowed:
                self._set_image_preview_mode("braille")

        return bindings

    def _create_boss_bindings(self) -> KeyBindings:
        bindings = KeyBindings()

        @bindings.add("enter", eager=True)
        def dismiss(_event: Any) -> None:
            self.dismiss_boss()

        @bindings.add(Keys.Any, eager=True)
        def ignore(_event: Any) -> None:
            pass

        return bindings

    def image_preview_text(self) -> StyleAndTextTuples:
        preview = self.image_preview
        if preview is None:
            return []
        mode = (
            "Unicode Braille"
            if preview.rendered.mode == "braille"
            else "ASCII color"
            if preview.requested_with_color
            else "ASCII grayscale"
        )
        controls = (
            f"Image preview for {preview.alias}: {preview.rendered.width}x"
            f"{preview.rendered.height}, {mode}\n"
            "+/- width  A ASCII"
            + ("  U Unicode" if preview.unicode_allowed else "")
            + "  Enter send  Esc cancel\n\n"
        )
        output: StyleAndTextTuples = [("class:notice", controls)]
        if preview.error is not None:
            output.append(("class:notice", preview.error))
            return output
        if preview.rendering:
            output.append(("class:notice", "Updating preview...\n\n"))
        for index, line in enumerate(preview.rendered.lines):
            output.extend(safe_ansi_formatted_text(line))
            if index + 1 < len(preview.rendered.lines):
                output.append(("", "\n"))
        return output

    def _resize_image_preview(self, amount: int) -> None:
        preview = self.image_preview
        if preview is None:
            return
        width = min(MAXIMUM_IMAGE_WIDTH, max(1, preview.requested_width + amount))
        if width != preview.requested_width:
            preview.requested_width = width
            self._schedule_image_preview_render()

    def _set_image_preview_mode(self, mode: ImageGlyphMode) -> None:
        preview = self.image_preview
        if preview is None or preview.requested_mode == mode:
            return
        preview.requested_mode = mode
        self._schedule_image_preview_render()

    def _schedule_image_preview_render(self) -> None:
        preview = self.image_preview
        if preview is None or preview.rendering:
            return
        preview.rendering = True
        self._spawn(self._rerender_image_preview(preview))

    async def _rerender_image_preview(self, preview: ImagePreview) -> None:
        while self.image_preview is preview:
            selected_width = preview.requested_width
            selected_mode = preview.requested_mode
            try:
                async with self._image_work_lock:
                    rendered = await asyncio.to_thread(
                        render_image,
                        preview.image,
                        width=selected_width,
                        mode=selected_mode,
                        with_color=preview.requested_with_color,
                    )
                commands = self._image_commands(preview.alias, rendered)
            except ValueError as exc:
                preview.error = str(exc)
            else:
                preview.rendered = rendered
                preview.commands = commands
                preview.error = None
            if (
                selected_width == preview.requested_width
                and selected_mode == preview.requested_mode
            ):
                break
        preview.rendering = False
        self.application.invalidate()

    def _active_output_window(self) -> Window:
        if self.inspector_agent is not None:
            return self.inspector_window
        return self.active_view.output_window

    def _active_output_panel(self) -> Any:
        return self.output_panels[self.active_alias]

    def screen_clear_text(self) -> StyleAndTextTuples:
        if self.plugins is None or self._screen_clear_plugin is None:
            return []
        name = self._screen_clear_plugin
        frame = self.plugins.render_screen_clear(
            name,
            ScreenClearContext(
                lines=self._screen_clear_lines,
                width=self._screen_clear_width,
                progress=self._screen_clear_progress,
                world=self._screen_clear_world or "",
                seed=self._screen_clear_seed,
                styled_lines=self._screen_clear_styled_lines,
                elapsed_seconds=self._screen_clear_elapsed_seconds,
            ),
        )
        if name not in self.plugins.registry.screen_clear_effects:
            self._stop_screen_clear()
        return frame

    def _screen_clear_plugins(self) -> tuple[str, ...]:
        if self.plugins is None:
            return ()
        return tuple(self.plugins.registry.screen_clear_effects)

    def _select_screen_clear_plugin(self) -> str | None:
        available = self._screen_clear_plugins()
        if not available:
            return None
        if self.screen_clear_mode == "locked":
            selected = (self.screen_clear_effect or "").casefold()
            return next((name for name in available if name.casefold() == selected), None)
        if self.screen_clear_mode == "random":
            return secrets.choice(available)
        if self._screen_clear_last_plugin in available:
            index = available.index(self._screen_clear_last_plugin)
            selected = available[(index + 1) % len(available)]
        else:
            selected = available[0]
        self._screen_clear_last_plugin = selected
        return selected

    def _stop_screen_clear(self) -> None:
        task = self._screen_clear_task
        self._screen_clear_task = None
        if task is not None and not task.done():
            task.cancel()
        self._screen_clear_lines = ()
        self._screen_clear_styled_lines = ()
        self._screen_clear_world = None
        self._screen_clear_plugin = None
        self._screen_clear_elapsed_seconds = 0.0
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    def _end_screen_clear_for(self, alias: str) -> None:
        # Scrolling, paging, or jumping to the end of a world's output
        # while its screen-clear animation is still running would silently
        # change pager state underneath an overlay that's still covering
        # it -- the change wouldn't even be visible until the animation
        # finishes on its own. Ending the animation immediately makes the
        # requested action visible right away instead.
        if self._screen_clear_world == alias:
            self._stop_screen_clear()

    def _jump_to_end(self, alias: str) -> None:
        self._end_screen_clear_for(alias)
        self.views[alias].clear_selection()
        self.views[alias].display.pager.jump_to_end()
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    def clear_screen(self, alias: str) -> None:
        view = self.views[alias]
        self.inspector_agent = None
        view.recent_commands.clear()
        view.input_buffer.history_forward(count=1_000_000)
        view.input_buffer.document = Document()
        self.start_screen_clear(alias)

    def start_screen_clear(self, alias: str) -> None:
        view = self.views[alias]
        view.clear_selection()
        if self.low_bandwidth:
            view.display.clear_screen()
            self._stop_screen_clear()
            return
        elapsed_seconds = self._animation_elapsed_seconds()
        # Padded to the pane's true height (rather than however many rows
        # happen to be buffered) so the animation's floor always lands on
        # the pane's actual bottom edge, for example right after /recall
        # truncated the buffer down to just a few lines.
        styled_rows = view.display.padded_visible_rows(
            elapsed_seconds=elapsed_seconds,
            animations_enabled=self.animations_enabled,
        )
        rows = tuple(_row_text(row) for row in styled_rows)
        view.display.clear_screen()
        self._sync_animation_task(restart=True)
        if self._screen_clear_task is not None:
            self._screen_clear_task.cancel()
            self._screen_clear_task = None
        has_content = any(line.strip() for line in rows)
        selected = self._select_screen_clear_plugin() if has_content else None
        effect_unavailable = (
            has_content
            and self.screen_clear_mode == "locked"
            and self.screen_clear_effect is not None
            and selected is None
        )
        if selected is None:
            self._screen_clear_lines = ()
            self._screen_clear_styled_lines = ()
            self._screen_clear_world = None
            self._screen_clear_plugin = None
            if effect_unavailable:
                self.add_notice(
                    alias,
                    f"Screen-clear effect is unavailable: {self.screen_clear_effect}",
                )
            self.application.invalidate()
            return
        self._screen_clear_lines = rows
        self._screen_clear_styled_lines = styled_rows
        self._screen_clear_width = view.display.width
        self._screen_clear_world = alias
        self._screen_clear_plugin = selected
        self._screen_clear_progress = 0.0
        self._screen_clear_elapsed_seconds = 0.0
        self._screen_clear_seed += 1
        assert self.plugins is not None
        effect = self.plugins.registry.screen_clear_effects[selected]
        self._screen_clear_duration = effect.duration_seconds
        self._screen_clear_frames_per_second = effect.frames_per_second
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._screen_clear_lines = ()
            self._screen_clear_styled_lines = ()
            self._screen_clear_world = None
            self._screen_clear_plugin = None
        else:
            task = loop.create_task(self._animate_screen_clear(), name="tfr-screen-clear")
            self._screen_clear_task = task
            self._background_tasks.add(task)
            task.add_done_callback(self._screen_clear_task_done)
        self.application.invalidate()

    async def _animate_screen_clear(self) -> None:
        started = time.monotonic()
        while True:
            if (
                self.plugins is None
                or self._screen_clear_plugin not in self.plugins.registry.screen_clear_effects
            ):
                return
            self._screen_clear_elapsed_seconds = time.monotonic() - started
            self._screen_clear_progress = min(
                1.0,
                self._screen_clear_elapsed_seconds / self._screen_clear_duration,
            )
            self.application.invalidate()
            assert self.plugins is not None
            assert self._screen_clear_plugin is not None
            if self._screen_clear_progress >= 1.0 and self.plugins.screen_clear_is_complete(
                self._screen_clear_plugin,
                world=self._screen_clear_world or "",
            ):
                return
            if self._screen_clear_elapsed_seconds >= 300:
                return
            await asyncio.sleep(1 / self._screen_clear_frames_per_second)

    def _screen_clear_task_done(self, task: asyncio.Task[Any]) -> None:
        self._background_task_done(task)
        if self._screen_clear_task is task:
            self._screen_clear_task = None
            self._screen_clear_lines = ()
            self._screen_clear_styled_lines = ()
            self._screen_clear_world = None
            self._screen_clear_plugin = None
            self._screen_clear_elapsed_seconds = 0.0
            self._sync_animation_task(restart=True)
            self.application.invalidate()

    def _bordered_panel(
        self,
        view: WorldView,
        *,
        panel: str,
        content: Any,
        inner_height: int | None,
    ) -> HSplit:
        height = inner_height + 2 if inner_height is not None else None
        return HSplit(
            [
                Window(
                    content=self._border_control(
                        view,
                        panel,
                        BorderEdge.TOP,
                        inner_height,
                    ),
                    height=1,
                ),
                VSplit(
                    [
                        Window(
                            content=self._border_control(
                                view,
                                panel,
                                BorderEdge.LEFT,
                                inner_height,
                            ),
                            width=1,
                            dont_extend_width=True,
                        ),
                        content,
                        Window(
                            content=self._border_control(
                                view,
                                panel,
                                BorderEdge.RIGHT,
                                inner_height,
                            ),
                            width=1,
                            dont_extend_width=True,
                        ),
                    ],
                    height=inner_height,
                ),
                Window(
                    content=self._border_control(
                        view,
                        panel,
                        BorderEdge.BOTTOM,
                        inner_height,
                    ),
                    height=1,
                ),
            ],
            height=height,
        )

    def _border_control(
        self,
        view: WorldView,
        panel: str,
        edge: BorderEdge,
        inner_height: int | None,
    ) -> FormattedTextControl:
        return FormattedTextControl(
            lambda: self._border_text(
                view,
                panel,
                edge,
                inner_height or view.display.pager.height,
            )
        )

    def _border_text(
        self,
        view: WorldView,
        panel: str,
        edge: BorderEdge,
        inner_height: int,
        *,
        force_animation: bool = False,
    ) -> StyleAndTextTuples:
        width = max(1, view.display.width + 2)
        length = width if edge in {BorderEdge.TOP, BorderEdge.BOTTOM} else inner_height
        elapsed = self._border_frame_elapsed
        output: StyleAndTextTuples = []
        more = ""
        activity = ""
        more_start = 3
        activity_start = 13
        if panel == "output" and edge is BorderEdge.BOTTOM:
            if view.display.pager.more_rows and activity_start < length:
                more = f" More {min(9_999, view.display.pager.more_rows):>4}"
            activity_text = self._activity_border_text(max(0, length - activity_start - 2))
            if activity_text:
                activity = f" {activity_text}"
        notice = (
            self._combo_notices.get(view.session.world)
            if panel == "output" and edge is BorderEdge.BOTTOM
            else None
        )
        notice_start = -1
        notice_style = ""
        notice_text = notice.text if notice is not None else ""
        notice_age = 0.0
        if (
            panel == "output"
            and edge is BorderEdge.BOTTOM
            and notice is not None
            and ((self.animations_enabled and not self.low_bandwidth) or force_animation)
        ):
            notice_age = time.monotonic() - notice.started_at
            if notice_age >= 3.6:
                self._combo_notices.pop(view.session.world, None)
                notice = None
            else:
                if notice.count == 3 and notice_age < 0.5:
                    visible = max(1, round(len(notice.text) * notice_age / 0.5))
                    left = (len(notice.text) - visible) // 2
                    notice_text = " " * left + notice.text[left : left + visible]
                elif notice.count == 5 and notice_age < 0.6:
                    glyphs = "?#01*"
                    frame = int(notice_age * 20)
                    notice_text = "".join(
                        character
                        if character.isspace() or (index + frame) % 4 == 0
                        else glyphs[(index + frame) % len(glyphs)]
                        for index, character in enumerate(notice.text.upper())
                    )
                elif notice.count == 7:
                    notice_text = f"═══ {notice.text.strip('> <')} ═══"
                if len(notice_text) <= length - 2:
                    center = max(1, (length - len(notice_text)) // 2)
                    if notice.count == 6 and notice_age < 1.2:
                        travel = max(1, length - len(notice_text) - 1)
                        phase = notice_age / 1.2
                        notice_start = round(
                            travel * (phase * 2 if phase <= 0.5 else (1 - phase) * 2)
                        )
                    else:
                        notice_start = center
                    reversed_phase = notice_age >= 3.0 and int((notice_age - 3.0) / 0.1) % 2 == 0
                    impact = notice.count >= 6 and 1.2 <= notice_age < 1.5
                    notice_style = f"fg:{notice.color} bold" + (
                        " reverse" if reversed_phase or impact else ""
                    )

        def mouse_handler(event: MouseEvent) -> object:
            return view.handle_border_mouse(event, edge, panel=panel)

        for index in range(length):
            context, fragment = border_cell(
                panel=panel,
                world=view.session.world,
                edge=edge,
                edge_index=index,
                width=width,
                inner_height=inner_height,
                focused=view.session.world == self.active_alias,
                elapsed_seconds=elapsed,
            )
            if (
                (self.animations_enabled and not self.low_bandwidth) or force_animation
            ) and self.plugins is not None:
                fragment = self.plugins.transform_border(context, fragment)
            if more_start <= index < more_start + len(more):
                fragment = replace(
                    fragment,
                    character=more[index - more_start],
                    style="class:border.more",
                )
            elif activity_start <= index < activity_start + len(activity):
                fragment = replace(
                    fragment,
                    character=activity[index - activity_start],
                    style="class:border.activity",
                )
            if (
                notice is not None
                and notice_start >= 0
                and notice_start <= index < notice_start + len(notice_text)
            ):
                fragment = replace(
                    fragment,
                    character=notice_text[index - notice_start],
                    style=notice_style,
                )
            if notice is not None and notice_start >= 0 and notice.count >= 3:
                distance = min(
                    abs(index - notice_start),
                    abs(index - (notice_start + len(notice_text))),
                )
                wave = int(notice_age * 16) % max(1, length // 2)
                if abs(distance - wave) <= 1:
                    fragment = replace(fragment, style=f"fg:{notice.color} bold reverse")
            output.append((fragment.style, fragment.character, mouse_handler))
            if edge in {BorderEdge.LEFT, BorderEdge.RIGHT} and index + 1 < length:
                output.append(("", "\n"))
        return output

    def _activity_border_text(self, maximum: int) -> str:
        unread = [
            f"{''.join(character if get_cwidth(character) == 1 else '?' for character in alias)} "
            f"+{self.views[alias].unread_events}"
            for alias in self.aliases
            if self.views[alias].unread_events
        ]
        if not unread:
            return ""
        prefix = "Activity in world(s): "
        ellipsis = "... "
        if len(prefix) + len(ellipsis) > maximum:
            return ""
        complete = prefix + ", ".join(unread) + " "
        if len(complete) <= maximum:
            return complete
        included: list[str] = []
        for entry in unread:
            candidate = prefix + ", ".join((*included, entry)) + ", ... "
            if len(candidate) > maximum:
                break
            included.append(entry)
        return prefix + ", ".join(included) + (", ... " if included else "... ")

    def _before_render(self, app: Application[Any]) -> None:
        self._border_frame_elapsed = self._animation_elapsed_seconds()
        size = app.output.get_size()
        output_height = max(1, size.rows - 7 - self.recent_input_lines)
        output_width = max(1, size.columns - 2)
        self._position_firework_particles(output_width, output_height)
        self.effects_display.resize(width=output_width, height=output_height)
        layout_changed = False
        for view in self.views.values():
            if view.display.width != output_width or view.display.pager.height != output_height:
                layout_changed = True
            if view.display.width != output_width:
                view.clear_selection()
            view.display.resize(width=output_width, height=output_height)
        if layout_changed:
            self._sync_animation_task(restart=True)

    def _spawn(self, coroutine: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_task_done)

    def _typing_glow_inserted(self) -> None:
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    def _background_task_done(self, task: asyncio.Task[Any]) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        if exception := task.exception():
            self.add_notice(
                self.active_alias,
                f"Client operation failed: {type(exception).__name__}: {exception}",
            )

    def switch_relative(self, amount: int) -> None:
        destination_count = len(self.aliases) + int(self.effects_lab_enabled)
        position = len(self.aliases) if self.effects_lab_open else self.active_index
        destination = (position + amount) % destination_count
        if self.effects_lab_enabled and destination == len(self.aliases):
            self._open_effects_lab()
        else:
            self.switch_world(self.aliases[destination])

    def switch_world(self, alias: str) -> None:
        if self.image_preview is not None:
            return
        if alias.casefold() == _EFFECTS_LAB_ALIAS:
            if self.effects_lab_enabled:
                self._open_effects_lab()
            else:
                self.add_notice(self.active_alias, "Effects Lab is closed; use /effects")
            return
        if alias not in self.views:
            self.add_notice(self.active_alias, f"Unknown world: {alias}")
            return
        if alias != self.active_alias and self._screen_clear_world is not None:
            self._stop_screen_clear()
        self.active_index = self.aliases.index(alias)
        self.effects_lab_open = False
        self.inspector_agent = None
        self.active_view.unread_events = 0
        self.application.layout.focus(self.active_view.input_buffer)
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    def _accept_effects_input(self, buffer: Buffer) -> bool:
        text = buffer.text
        if text:
            self._spawn(self.submit_text(self.active_alias, text))
        else:
            buffer.history_forward(count=1_000_000)
            buffer.document = Document()
            self.application.invalidate()
            return True
        return False

    def _open_effects_lab(self) -> None:
        self.effects_lab_enabled = True
        self.effects_lab_open = True
        self.inspector_agent = None
        self.application.layout.focus(self.effects_input_buffer)
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    def _close_effects_lab(self) -> None:
        self.effects_lab_enabled = False
        self.effects_lab_open = False
        self.effects_lab_force_motion = False
        if self._effects_task is not None:
            self._effects_task.cancel()
            self._effects_task = None
        self._effects_notice = None
        self._firework_particles.clear()
        self.application.layout.focus(self.active_view.input_buffer)
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    async def activate_boss(self) -> None:
        await self.plugins.activate_selected_boss(self.active_alias)

    def _boss_state_changed(self, active: bool) -> None:
        self._sync_animation_task()
        self._sync_boss_refresh_task()
        self.application.layout.focus(
            self.boss_control if active else self.active_view.input_buffer
        )
        self.application.invalidate()

    def _sync_boss_refresh_task(self) -> None:
        interval = self.plugins.active_boss_refresh_interval
        should_run = self.boss_mode and interval is not None
        restart = should_run and self._boss_refresh_interval != interval
        if restart and self._boss_refresh_task is not None:
            self._boss_refresh_task.cancel()
            self._boss_refresh_task = None
        if should_run and (self._boss_refresh_task is None or self._boss_refresh_task.done()):
            self._boss_refresh_interval = interval
            self._boss_refresh_task = asyncio.create_task(
                self._refresh_boss_view(),
                name="tfr-boss-refresh",
            )
        elif not should_run and self._boss_refresh_task is not None:
            self._boss_refresh_task.cancel()
            self._boss_refresh_task = None
            self._boss_refresh_interval = None

    async def _refresh_boss_view(self) -> None:
        try:
            while self.boss_mode:
                interval = self.plugins.active_boss_refresh_interval
                if interval is None:
                    return
                await asyncio.sleep(interval)
                self.application.invalidate()
        finally:
            if asyncio.current_task() is self._boss_refresh_task:
                self._boss_refresh_task = None
                self._boss_refresh_interval = None

    def dismiss_boss(self) -> None:
        self.plugins.dismiss_boss()

    def boss_text(self) -> StyleAndTextTuples:
        size = self.application.output.get_size()
        return self.plugins.render_boss(width=size.columns, height=size.rows)

    def add_notice(self, alias: str, text: str) -> None:
        self.views[alias].clear_selection()
        self.views[alias].display.append(
            self.theme.ansi_text("warning", f"\n{text}"), recallable=False
        )
        self.application.invalidate()

    def add_help(self, alias: str, query: str | None, text: str) -> None:
        self.views[alias].clear_selection()
        request = "/help" if query is None else f"/help {query}"
        self.views[alias].display.append(
            self.theme.ansi_text("warning", f"\nHelp request: {request}\n\n{text}\n"),
            recallable=False,
        )
        self.application.invalidate()

    def add_command_report(self, alias: str, command: str, text: str) -> None:
        self.views[alias].clear_selection()
        self.views[alias].display.append(
            self.theme.ansi_text("warning", f"\nCommand result: {command}\n\n{text}\n"),
            recallable=False,
        )
        self.application.invalidate()

    def _gateway_presentation_programs(
        self,
        event: Event,
        text: str,
    ) -> tuple[tuple[str, tuple[EffectProgram, ...]], ...]:
        raw_groups = event.metadata.get("gateway_presentations")
        if (
            isinstance(raw_groups, (str, bytes))
            or not isinstance(raw_groups, Sequence)
            or len(raw_groups) > 16
        ):
            return ()
        source_text = event.metadata.get("gateway_presentation_text")
        if source_text is not None and source_text != text:
            self.plugins.diagnostics.record(
                severity="warning",
                component="presentation",
                code="gateway_projection_mismatch",
                message="Gateway presentation targets a different visible-text projection",
                operation="native-ui",
                event_id=str(event.event_id),
            )
            return ()
        groups: list[tuple[str, tuple[EffectProgram, ...]]] = []
        try:
            for raw_group in raw_groups:
                if not isinstance(raw_group, Mapping) or set(raw_group) != {
                    "source",
                    "presentation",
                }:
                    raise ValueError("presentation source envelope is invalid")
                source = raw_group["source"]
                if (
                    not isinstance(source, str)
                    or not source
                    or len(source) > 100
                    or any(
                        character not in "abcdefghijklmnopqrstuvwxyz0123456789_-"
                        for character in source
                    )
                ):
                    raise ValueError("presentation source is invalid")
                groups.append(
                    (
                        source,
                        effect_programs_from_dict(text, raw_group["presentation"]),
                    )
                )
        except (KeyError, TypeError, ValueError) as exc:
            self.plugins.diagnostics.record(
                severity="warning",
                component="presentation",
                code="gateway_program_rejected",
                message=str(exc)[:240],
                operation="native-ui",
                event_id=str(event.event_id),
            )
            return ()
        return tuple(groups)

    def queue_startup_notice(self, alias: str, text: str) -> None:
        self._startup_notices.append((alias, text))

    def _copy_selection(self, text: str) -> None:
        self.application.output.write_raw(_osc52_sequence(text))
        self.application.output.flush()
        if sys.platform == "darwin":
            self._spawn(self._copy_with_pbcopy(text))

    @staticmethod
    async def _copy_with_pbcopy(text: str) -> None:
        try:
            process = await asyncio.create_subprocess_exec(
                "pbcopy",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return
        await process.communicate(text.encode("utf-8"))

    def _open_url(self, url: str) -> None:
        self._spawn(self._open_url_in_browser(url))

    @staticmethod
    async def _open_url_in_browser(url: str) -> None:
        await asyncio.to_thread(webbrowser.open_new_tab, url)

    def _spellcheck_echo_start(
        self,
        event: Event,
        pending: PendingSpellcheckEcho,
        message: str,
    ) -> int | None:
        payload = speech_payload(pending.text)
        if payload is None:
            return None
        payload_start, candidate = payload
        candidate_start = message.find(candidate)
        if candidate_start < 0 or candidate_start != message.rfind(candidate):
            return None

        prefix = pending.text[:payload_start].casefold()
        echo_prefix = message[:candidate_start].casefold()
        echo_suffix = message[candidate_start + len(candidate) :].rstrip("\r\n")
        bare_raw = event.kind is EventKind.RAW_OUTPUT and event.parser_name in {"bare", "generic"}
        if bare_raw and message.rstrip("\r\n") == pending.text:
            return payload_start
        character = self.views[event.world].session.character_name
        character_name = character.casefold() if character is not None else None
        if prefix.startswith('"') or prefix.startswith("say "):
            if event.kind is not EventKind.SAY and not bare_raw:
                return None
            expected = {'you say, "', "you say, “"}
            if character_name is not None:
                expected.update(
                    {
                        f'{character_name} says, "',
                        f"{character_name} says, “",
                    }
                )
            if echo_prefix not in expected or echo_suffix not in {"", '"', "”"}:
                return None
        else:
            if (
                event.kind not in {EventKind.POSE, EventKind.SPEECH} and not bare_raw
            ) or character_name is None:
                return None
            expected = {
                character_name,
                f"{character_name} ",
                f"{character_name}'s ",
                f"{character_name}’s ",
            }
            if echo_prefix not in expected or echo_suffix:
                return None
        return payload_start

    def _spellcheck_echo_spans(
        self,
        event: Event,
        display_text: str,
    ) -> tuple[TransientStyleSpan, ...]:
        if event.kind not in {EventKind.SAY, EventKind.POSE, EventKind.SPEECH} and not (
            event.kind is EventKind.RAW_OUTPUT and event.parser_name in {"bare", "generic"}
        ):
            return ()
        message_text = event.metadata.get("message_text")
        if not isinstance(message_text, str):
            return ()

        now = time.monotonic()
        pending_echoes = self._spellcheck_echoes[event.world]
        retained: deque[PendingSpellcheckEcho] = deque(maxlen=_MAX_PENDING_SPELLCHECK_ECHOES)
        plain_message = terminal_plain_text(message_text)
        plain_display = terminal_plain_text(display_text)
        matched: PendingSpellcheckEcho | None = None
        payload_start = 0
        display_start = -1
        for pending in pending_echoes:
            if (
                pending.connection_generation != event.connection_generation
                or now - pending.queued_at > _SPELLCHECK_ECHO_TIMEOUT_SECONDS
            ):
                continue
            candidate_start = self._spellcheck_echo_start(event, pending, plain_message)
            if matched is None and candidate_start is not None:
                candidate = pending.text[candidate_start:]
                candidate_display_start = plain_display.find(candidate)
                if candidate_display_start < 0 or candidate_display_start != plain_display.rfind(
                    candidate
                ):
                    retained.append(pending)
                    continue
                matched = pending
                payload_start = candidate_start
                display_start = candidate_display_start
                continue
            retained.append(pending)
        self._spellcheck_echoes[event.world] = retained
        if matched is None:
            return ()

        highlight_color = derive_bright_color(self.theme.palette.warning)
        return tuple(
            TransientStyleSpan(
                start=display_start + correction.start - payload_start,
                end=display_start + correction.end - payload_start,
                style="bold underline",
                start_color=highlight_color,
                end_color=self.theme.output_color,
                started_at=now,
            )
            for correction in matched.corrections
        )

    def _combo_decoration(self, combo: Combo, elapsed_seconds: float) -> TextDecoration | None:
        if combo.count == 4:
            effect, duration, pulses = TextEffectKind.COMBO_PULSE, 1.0, 2
        elif combo.count == 5:
            effect, duration, pulses = TextEffectKind.COMBO_FLASH_UPPER, 2.0, 1
        elif combo.count == 6:
            effect, duration, pulses = TextEffectKind.COMBO_CYLON, 4.0, 1
        elif combo.count == 7:
            effect, duration, pulses = TextEffectKind.COMBO_GODLIKE, 2.0, 2
        else:
            return None
        return TextDecoration(
            start=combo.body_start,
            end=combo.body_end,
            effect=effect,
            base_color=self.theme.output_color,
            accent_color="#ffffff",
            interval_seconds=duration,
            repeat_seconds=duration + 1,
            phase_offset_seconds=-elapsed_seconds,
            frames_per_second=20,
            loop=False,
            effect_width=2,
            sparkle_count=pulses,
        )

    def _start_fireworks(self, event: Event) -> None:
        value = event.event_id.int & 0xFFFFFFFF

        def random_value() -> float:
            nonlocal value
            value = (1_664_525 * value + 1_013_904_223) & 0xFFFFFFFF
            return value / 2**32

        colors = ("#ff0000", "#ff8000", "#0070dd", "#ffff00", "#a335ee")
        glyphs = ("*", "+", "·")
        now = time.monotonic()
        bursts = 1 + int(random_value() * 3)
        viewport_area = self._firework_width * self._firework_height
        particles_per_burst = min(
            _MAXIMUM_FIREWORK_PARTICLES // bursts,
            max(
                _FIREWORK_REFERENCE_PARTICLES_PER_BURST,
                round(
                    _FIREWORK_REFERENCE_PARTICLES_PER_BURST
                    * viewport_area
                    / _FIREWORK_REFERENCE_AREA
                ),
            ),
        )
        for _burst in range(bursts):
            delay = random_value() * 2
            origin_x = 0.12 + random_value() * 0.76
            origin_y = 0.12 + random_value() * 0.45
            color = colors[int(random_value() * len(colors))]
            for _particle in range(particles_per_burst):
                self._firework_particles.append(
                    FireworkParticle(
                        world=event.world,
                        started_at=now + delay,
                        origin_x=origin_x,
                        origin_y=origin_y,
                        velocity_x=(random_value() - 0.5) * 0.34,
                        velocity_y=-(0.22 + random_value() * 0.34),
                        color=color,
                        glyph=glyphs[int(random_value() * len(glyphs))],
                    )
                )
        self._firework_particles = self._firework_particles[-_MAXIMUM_FIREWORK_PARTICLES:]

    def _firework_cells(self, world: str) -> dict[tuple[int, int], tuple[str, str]]:
        if not (self.animations_enabled and not self.low_bandwidth) and not (
            self.effects_lab_open and self.effects_lab_force_motion
        ):
            return {}
        now = time.monotonic()
        cells: dict[tuple[int, int], tuple[str, str]] = {}
        maximum_cells = max(1, int(self._firework_width * self._firework_height * 0.15))
        for particle in self._firework_particles:
            age = now - particle.started_at
            if particle.world != world or not 0 <= age < 2.2:
                continue
            x = particle.origin_x + particle.velocity_x * age
            y = particle.origin_y + particle.velocity_y * age + 0.28 * age * age
            if not 0 <= x < 1 or not 0 <= y < 1:
                continue
            column = int(x * self._firework_width)
            row = int(y * self._firework_height)
            cells.setdefault((row, column), (f"fg:{particle.color} bold", particle.glyph))
            if len(cells) >= maximum_cells:
                break
        return cells

    @staticmethod
    def _overlay_firework_cell(
        row: FormattedRow,
        column: int,
        particle: tuple[str, str],
    ) -> FormattedRow:
        output: list[tuple[str, str]] = []
        current_column = 0
        inserted = False
        for style, text in row:
            for character in text:
                width = max(0, get_cwidth(character))
                if not inserted and width == 1 and current_column == column:
                    output.append(particle)
                    inserted = True
                else:
                    output.append((style, character))
                current_column += width
        if not inserted and current_column <= column:
            if current_column < column:
                output.append(("", " " * (column - current_column)))
            output.append(particle)
        return tuple(output)

    def _overlay_firework_rows(
        self,
        world: str,
        rows: tuple[FormattedRow, ...],
    ) -> tuple[FormattedRow, ...]:
        cells = self._firework_cells(world)
        if not cells:
            return rows
        output = list(rows)
        for (row, column), particle in cells.items():
            if 0 <= row < len(output):
                output[row] = self._overlay_firework_cell(output[row], column, particle)
        return tuple(output)

    def _firework_layer_text(self) -> StyleAndTextTuples:
        rows: tuple[FormattedRow, ...] = ((),) * self._firework_height
        overlaid = self._overlay_firework_rows(self.active_alias, rows)
        output: StyleAndTextTuples = []
        for row, fragments in enumerate(overlaid):
            output.extend(fragments)
            if row + 1 < len(overlaid):
                output.append(("", "\n"))
        return output

    def _position_firework_particles(self, width: int, height: int) -> None:
        self._firework_width = max(1, width)
        self._firework_height = max(1, height)
        now = time.monotonic()
        self._firework_particles = [
            particle for particle in self._firework_particles if now - particle.started_at < 2.2
        ]

    def handle_event(self, event: Event) -> None:
        self.plugins.observe_ui_event(event)
        view = self.views.get(event.world)
        if view is None:
            return
        notification = (
            self.notification_policy.evaluate(event) if self._notifications_ready else None
        )
        if notification is not None:
            delivered = self.notification_transport.send(notification.message)
            if delivered:
                self.notification_policy.mark_delivered()
            self._record_notification_diagnostic(
                "handed_off" if delivered else "delivery_failed",
                (
                    f"notification {notification.reason} through "
                    f"{self.notification_transport.resolved}"
                ),
            )
        should_count = False
        if event.direction is Direction.INBOUND:
            view.last_inbound_at = time.monotonic()
            if event.provenance is not None and event.provenance.sender_name:
                observed = self._observed_speakers[event.world]
                sender_name = event.provenance.sender_name
                if (
                    len(observed) < _MAX_OBSERVED_SPEAKERS
                    and len(sender_name) <= _MAX_OBSERVED_SPEAKER_LENGTH
                ):
                    observed.add(sender_name)
            event_text = event.display_text
            if event.provenance is not None and event.provenance.prefix_span is not None:
                if view.session.show_nospoof_prefix:
                    event_text = event.canonical_text
                else:
                    message_text = event.metadata.get("message_text")
                    if isinstance(message_text, str):
                        event_text = next(
                            (
                                projected
                                for source in (event.display_text, event.canonical_text)
                                if source is not None
                                and (projected := ansi_visible_text(source, message_text))
                                is not None
                            ),
                            message_text,
                        )
            display_event = (
                event
                if event_text == event.display_text
                else replace(event, display_text=event_text)
            )
            spoof_span: tuple[int, int] | None = None
            if (
                event_text is not None
                and event.spoof is not None
                and event.spoof.status is SpoofStatus.SPOOFED
            ):
                plain_event_text = terminal_plain_text(event_text)
                message_text = event.metadata.get("message_text")
                plain_message = (
                    terminal_plain_text(message_text) if isinstance(message_text, str) else None
                )
                message_start = (
                    plain_event_text.find(plain_message) if plain_message is not None else -1
                )
                if message_start >= 0:
                    start, end = event.spoof.speaker_span
                    spoof_span = message_start + start, message_start + end
            display_text = (
                self.plugins.transform_display(display_event)
                if self.plugins is not None and self.gateway_reconnect is None
                else event_text
            )
            if display_text is not None:
                effect_event = infer_presentation_speaker(display_event, event_text)
                decorations = (
                    self.plugins.decorate_display(effect_event, display_text)
                    if self.plugins is not None and self.gateway_reconnect is None
                    else ()
                )
                plain_display_text = terminal_plain_text(display_text)
                selected_groups = (
                    self._gateway_presentation_programs(event, plain_display_text)
                    if self.gateway_reconnect is not None
                    else (
                        self.plugins.presentation_programs_by_plugin(
                            effect_event,
                            plain_display_text,
                        )
                        if self.plugins is not None
                        else ()
                    )
                )
                presentations = tuple(
                    program for _source, programs in selected_groups for program in programs
                )
                elapsed_seconds = self._animation_elapsed_seconds()
                combo = None
                if self._accept_combo_events and self.speaking_streaks_enabled:
                    combo = self._combo_tracker.observe(
                        effect_event,
                        display_text,
                        time.monotonic(),
                        character_name=view.session.character_name,
                    )
                combo_enabled = (
                    self.animations_enabled
                    and not self.low_bandwidth
                    and event.world == self.active_alias
                )
                combo_decoration = (
                    self._combo_decoration(combo, elapsed_seconds)
                    if combo is not None and combo_enabled
                    else None
                )
                if combo is not None and combo_enabled:
                    self._combo_notices[event.world] = ComboNotice(
                        combo.notice, combo.color, time.monotonic(), combo.count
                    )
                    if combo.count == 7:
                        self._start_fireworks(event)
                event_age_seconds = max(0.0, time.time() - event.timestamp.timestamp())
                decorations = tuple(
                    replace(
                        decoration,
                        phase_offset_seconds=(
                            event_age_seconds % decoration.repeat_seconds
                            if decoration.loop
                            else event_age_seconds
                        )
                        - elapsed_seconds,
                    )
                    for decoration in decorations
                )
                if combo_decoration is not None:
                    decorations = (*decorations, combo_decoration)
                presentations = tuple(
                    ActiveEffectProgram(
                        program,
                        phase_offset_seconds=event_age_seconds - elapsed_seconds,
                    )
                    for program in presentations
                )
                view.clear_selection()
                transient_style_spans = self._spellcheck_echo_spans(event, display_text)
                if combo is not None and combo_enabled and combo.count == 3:
                    transient_style_spans = (
                        *transient_style_spans,
                        TransientStyleSpan(
                            start=combo.body_start,
                            end=combo.body_end,
                            style="bold",
                            start_color=self.theme.output_color,
                            end_color=self.theme.output_color,
                            started_at=time.monotonic(),
                            duration_seconds=0.25,
                            purpose="combo",
                        ),
                    )
                style_spans: list[StaticStyleSpan] = []
                if spoof_span is not None and event.spoof is not None:
                    plain_display = terminal_plain_text(display_text)
                    start, end = spoof_span
                    if plain_display[start:end].casefold() == event.spoof.speaker.casefold():
                        style_spans.append(
                            StaticStyleSpan(
                                start=start,
                                end=end,
                                style="reverse",
                            )
                        )
                view.display.append(
                    display_text,
                    decorations=decorations,
                    presentations=presentations,
                    style_spans=tuple(style_spans),
                    transient_style_spans=transient_style_spans,
                )
                should_count = True
        elif (
            event.direction is Direction.OUTBOUND
            and event.kind is EventKind.COMMAND
            and event.actor is not None
            and event.actor.type is ActorType.HUMAN
            and event.display_text is not None
        ):
            pending = (
                self._spellcheck_pending.pop(event.correlation_id, None)
                if event.correlation_id is not None
                else None
            )
            if pending is None:
                view.recent_commands.append(RecentCommand(event.display_text))
            else:
                text, corrections = pending
                now = time.monotonic()
                self._spellcheck_echoes[event.world].append(
                    PendingSpellcheckEcho(
                        text=text,
                        corrections=corrections,
                        connection_generation=event.connection_generation,
                        queued_at=now,
                    )
                )
                highlight_color = derive_bright_color(self.theme.palette.warning)
                view.recent_commands.append(
                    RecentCommand(
                        event.display_text,
                        tuple(
                            TransientStyleSpan(
                                start=correction.start,
                                end=correction.end,
                                style="bold underline",
                                start_color=highlight_color,
                                end_color=self.theme.palette.muted,
                                started_at=now,
                            )
                            for correction in corrections
                        ),
                    )
                )
        elif event.kind is EventKind.PLUGIN and event.display_text is not None:
            view.clear_selection()
            view.display.append(self.theme.ansi_text("error", event.display_text))
            should_count = True
        elif event.kind is EventKind.CONNECTION:
            state = event.metadata.get("state")
            timestamp = _format_transition_timestamp(event.timestamp)
            if state == SessionState.CONNECTED.value:
                view.clear_selection()
                view.display.append(self.theme.ansi_text("success", f"Connected · [{timestamp}]"))
                should_count = True
            elif state == SessionState.DISCONNECTED.value:
                view.clear_selection()
                reason = event.metadata.get("error")
                suffix = f": {reason}" if reason else ""
                view.display.append(
                    self.theme.ansi_text("error", f"Disconnected{suffix} · [{timestamp}]")
                )
                should_count = True
            elif state == SessionState.RECONNECT_WAIT.value:
                view.clear_selection()
                delay = event.metadata.get("delay_seconds")
                suffix = f" in {delay:g}s" if isinstance(delay, (int, float)) else ""
                attempt = event.metadata.get("attempt")
                attempt_text = f" (attempt {attempt})" if isinstance(attempt, int) else ""
                view.display.append(
                    self.theme.ansi_text(
                        "warning", f"Reconnecting{suffix}{attempt_text} · [{timestamp}]"
                    )
                )
                should_count = True
            elif state == SessionState.RECONNECT_EXHAUSTED.value:
                view.clear_selection()
                attempts = event.metadata.get("attempts")
                suffix = f" after {attempts} attempts" if isinstance(attempts, int) else ""
                view.display.append(
                    self.theme.ansi_text(
                        "error",
                        f"Reconnect window exhausted{suffix}; use /reconnect · [{timestamp}]",
                    )
                )
                should_count = True
        if should_count and (self.effects_lab_open or event.world != self.active_alias):
            view.unread_events += 1
        self._sync_animation_task(restart=event.world == self.active_alias)
        self.application.invalidate()

    def world_bar(self) -> StyleAndTextTuples:
        output: StyleAndTextTuples = []
        for alias in self.aliases:
            view = self.views[alias]

            def select_world(mouse_event: MouseEvent, world: str = alias) -> None:
                if (
                    mouse_event.event_type is MouseEventType.MOUSE_UP
                    and mouse_event.button is MouseButton.LEFT
                ):
                    self.switch_world(world)

            classes = [
                "class:world.active"
                if alias == self.active_alias and not self.effects_lab_open
                else "class:world.inactive"
            ]
            if view.is_agent:
                classes.append("class:world.agent")
            if view.unread_events:
                classes.append("class:world.unread")
            marker = "A" if view.is_agent else "H"
            activity = (
                f" ({_format_elapsed(time.monotonic() - view.last_inbound_at)})"
                if view.last_inbound_at is not None
                else ""
            )
            unread = f" +{view.unread_events}" if view.unread_events else ""
            output.append(
                (" ".join(classes), f" [{marker}] {alias}{activity}{unread} ", select_world)
            )

        def select_effects_lab(mouse_event: MouseEvent) -> None:
            if (
                mouse_event.event_type is MouseEventType.MOUSE_UP
                and mouse_event.button is MouseButton.LEFT
            ):
                self._open_effects_lab()

        if self.effects_lab_enabled:
            output.append(
                (
                    "class:world.active" if self.effects_lab_open else "class:world.inactive",
                    " [L] Effects Lab ",
                    select_effects_lab,
                )
            )
        return output

    def status_bar(self) -> StyleAndTextTuples:
        view = self.active_view
        pager = view.display.pager
        start, end = pager.visible_range
        status: StyleAndTextTuples = [
            (
                "class:status",
                f" {'replay' if self.replay_mode else view.session.state.value}  "
                f"rows {start + 1 if end else 0}-{end}/{pager.total_rows} ",
            )
        ]
        if self.low_bandwidth:
            status.append(("class:status.lowbw", " LOWBW "))
        if not self.animations_enabled:
            status.append(("class:status.lowbw", " ANIM OFF "))
        if self.plugins is not None:
            for segment in self.plugins.render_status(self.active_alias):
                status.append(("class:status", f" {segment} "))
        if self.inspector_agent is not None:
            status.append(("class:status.more", f" Agent inspector: {self.inspector_agent} "))
        return status

    def agent_inspector_text(self) -> StyleAndTextTuples:
        if self.agents is None or self.inspector_agent is None:
            return []
        controller = self.agents.controllers.get(self.inspector_agent)
        if controller is None:
            return [("", "Agent not found")]
        inspection = controller.inspection
        lines = [
            f"Agent: {controller.name}",
            f"World: {controller.session.world}",
            f"State: {inspection.state}",
            f"Provider: {inspection.provider or controller.provider.name}",
            f"Endpoint: {inspection.endpoint or controller.provider.endpoint}",
            f"Model: {inspection.model or controller.config.model}",
            f"Request: {inspection.request_id or '-'}",
            "Selected events: "
            + (", ".join(str(value) for value in inspection.selected_event_ids) or "-"),
            f"Validation: {inspection.validation or '-'}",
            f"Command: {inspection.command or '-'}",
            "",
            "System message:",
            inspection.system_message or "-",
            "",
            "User message:",
            inspection.user_message or "-",
            "",
            "Response:",
            inspection.response or "-",
            "",
            "Reasoning summary:",
            inspection.reasoning_summary or "-",
            "",
            "Action:",
            str(dict(inspection.action)) if inspection.action is not None else "-",
        ]
        return [("", "\n".join(lines))]

    async def submit_text(self, alias: str, text: str) -> None:
        if alias in self._active_multiline_pastes:
            self.add_notice(alias, "A paced transfer is active; input was not sent")
            return
        if text.startswith("!!"):
            text = text[1:]
        elif text.startswith("!"):
            command = text[1:].lstrip()
            if not command:
                self.add_notice(alias, "Usage: ! command")
            else:
                await self.application.run_system_command(command, wait_for_enter=True)
            return
        if text.startswith("//"):
            text = text[1:]
        elif text.startswith("/"):
            await self._handle_client_command(alias, text)
            return

        if self.effects_lab_open:
            self._show_effects_lab_command_usage()
            return

        view = self.views[alias]
        if view.session.state not in {
            SessionState.CONNECTING,
            SessionState.CONNECTED,
            SessionState.RECONNECT_WAIT,
        }:
            self.add_notice(alias, "Not connected; use /connect")
            return
        original = text
        corrections: tuple[Correction, ...] = ()
        if self.spellcheck_enabled:
            protected_words = set(self._spellcheck_protected_words)
            protected_words.update(self._spellcheck_world_words.get(alias, ()))
            protected_words.update(self.aliases)
            protected_words.update(self.world_switch_aliases)
            protected_words.update(self._observed_speakers[alias])
            result = self._spellchecker.correct(text, protected_words=protected_words)
            text = result.text
            corrections = result.corrections
        request_id = uuid4()
        request = CommandRequest(
            session_id=view.session.session_id,
            world=alias,
            actor=Actor(ActorType.HUMAN, "operator"),
            text=text,
            request_id=request_id,
        )
        if corrections:
            if len(self._spellcheck_pending) >= 128:
                self._spellcheck_pending.pop(next(iter(self._spellcheck_pending)))
            self._spellcheck_pending[request_id] = (text, corrections)
        try:
            await self.command_bus.submit(request)
        except UnknownSessionError:
            self._spellcheck_pending.pop(request_id, None)
            self.add_notice(alias, "Connection is not accepting commands")
        except BaseException:
            self._spellcheck_pending.pop(request_id, None)
            raise
        else:
            if corrections:
                self._spellcheck_undo[alias] = original
            self._jump_to_end(alias)

    async def submit_multiline_paste(self, alias: str, text: str) -> None:
        view = self.views[alias]
        if view.session.state is not SessionState.CONNECTED:
            self.add_notice(alias, "Not connected; multiline paste was not sent")
            return
        if alias in self._active_multiline_pastes:
            self.add_notice(alias, "A multiline paste is already active for this world")
            return
        try:
            commands = _multiline_paste_commands(
                text,
                server=view.session.config.server,
                encoding=view.session.encoding,
            )
        except ValueError as exc:
            self.add_notice(alias, str(exc))
            return
        if not commands:
            return

        await self._submit_paced_commands(alias, commands, source="multiline_paste")

    async def _submit_paced_commands(
        self,
        alias: str,
        commands: Sequence[str],
        *,
        source: str,
        metadata: dict[str, Any] | None = None,
        reserved: bool = False,
        expected_generation: int | None = None,
        expected_server: str | None = None,
        expected_encoding: str | None = None,
    ) -> None:
        view = self.views[alias]
        label = "image" if source == "image" else "multiline paste"
        generation = (
            expected_generation
            if expected_generation is not None
            else view.session.connection_generation
        )
        if (
            view.session.state is not SessionState.CONNECTED
            or view.session.connection_generation != generation
            or (expected_server is not None and view.session.config.server != expected_server)
            or (expected_encoding is not None and view.session.encoding != expected_encoding)
        ):
            self.add_notice(alias, f"Not connected; {label} was not sent")
            if reserved:
                self._active_multiline_pastes.discard(alias)
            return
        if alias in self._active_multiline_pastes and not reserved:
            self.add_notice(alias, f"A paced transfer is already active for {alias}")
            return

        if not reserved:
            self._active_multiline_pastes.add(alias)
        self._jump_to_end(alias)
        self.add_notice(alias, f"Sending {label} as {len(commands)} paced @emit lines")
        try:
            for line_number, command in enumerate(commands, start=1):
                if line_number > 1:
                    await asyncio.sleep(_MULTILINE_PASTE_DELAY_SECONDS)
                if (
                    view.session.state is not SessionState.CONNECTED
                    or view.session.connection_generation != generation
                ):
                    raise ConnectionError
                line_metadata = dict(metadata or {})
                line_metadata.update(
                    {
                        f"{source}_line": line_number,
                        f"{source}_total_lines": len(commands),
                    }
                )
                await self.command_bus.submit(
                    CommandRequest(
                        session_id=view.session.session_id,
                        world=alias,
                        actor=Actor(ActorType.HUMAN, "operator"),
                        text=command,
                        expected_connection_generation=generation,
                        metadata=line_metadata,
                    )
                )
        except (ConnectionError, OSError, UnknownSessionError, ValueError):
            self.add_notice(alias, f"Connection stopped accepting the {label}")
        finally:
            self._active_multiline_pastes.discard(alias)

    def _image_commands(self, alias: str, rendered: RenderedImage) -> tuple[str, ...]:
        view = self.views[alias]
        return _emit_commands(
            rendered.lines,
            server=view.session.config.server,
            encoding=view.session.encoding,
            source="image",
        )

    async def open_image_preview(self, alias: str, parameters: list[str]) -> None:
        if self.replay_mode:
            self.add_notice(alias, "Image sending is unavailable in replay mode")
            return
        if self._image_operation_active or self.image_preview is not None:
            self.add_notice(alias, "An image operation is already active")
            return
        try:
            width, requested_mode, with_color, path = self._parse_image_parameters(parameters)
        except ValueError as exc:
            self.add_notice(alias, str(exc))
            return
        view = self.views[alias]
        source_generation = view.session.connection_generation
        source_server = view.session.config.server
        source_encoding = view.session.encoding
        unicode_allowed = view.session.config.capabilities.unicode
        mode: ImageGlyphMode = requested_mode or ("braille" if unicode_allowed else "ascii")
        if mode == "braille" and not unicode_allowed:
            self.add_notice(alias, "Unicode image glyphs are disabled for this world")
            return
        self._image_operation_active = True
        try:
            _emit_commands(
                (),
                server=view.session.config.server,
                encoding=view.session.encoding,
                source="image",
            )
            async with self._image_work_lock:
                image = await asyncio.to_thread(
                    load_image_file if path is not None else load_clipboard_image,
                    *([path] if path is not None else []),
                )
                rendered = await asyncio.to_thread(
                    render_image,
                    image,
                    width=width,
                    mode=mode,
                    with_color=with_color,
                )
            commands = _emit_commands(
                rendered.lines,
                server=source_server,
                encoding=source_encoding,
                source="image",
            )
            if (
                view.session.connection_generation != source_generation
                or view.session.config.server != source_server
                or view.session.encoding != source_encoding
            ):
                raise ValueError("world connection changed while creating the preview")
        except (OSError, ValueError) as exc:
            self.add_notice(alias, f"Image preview failed: {exc}")
            return
        finally:
            self._image_operation_active = False
        self.image_preview = ImagePreview(
            alias=alias,
            image=image,
            rendered=rendered,
            commands=commands,
            unicode_allowed=unicode_allowed,
            requested_width=width,
            requested_mode=rendered.mode,
            requested_with_color=with_color,
            connection_generation=source_generation,
            server=source_server,
            encoding=source_encoding,
        )
        self.application.layout.focus(self.image_preview_control)
        self.application.invalidate()

    @staticmethod
    def _parse_image_parameters(
        parameters: list[str],
    ) -> tuple[int, ImageGlyphMode | None, bool, Path | None]:
        width = DEFAULT_IMAGE_WIDTH
        mode: ImageGlyphMode | None = None
        with_color = False
        path: Path | None = None
        index = 0
        while index < len(parameters):
            parameter = parameters[index]
            if parameter == "--width":
                index += 1
                if index >= len(parameters):
                    raise ValueError(
                        "Usage: /image [--width 1-80] [--ascii|--unicode] [--withcolor] [path]"
                    )
                try:
                    width = int(parameters[index])
                except ValueError as exc:
                    raise ValueError("image width must be an integer") from exc
            elif parameter == "--ascii":
                if mode is not None:
                    raise ValueError("select only one image glyph mode")
                mode = "ascii"
            elif parameter == "--unicode":
                if mode is not None:
                    raise ValueError("select only one image glyph mode")
                mode = "braille"
            elif parameter == "--withcolor":
                with_color = True
            elif parameter.startswith("--") or path is not None:
                raise ValueError(
                    "Usage: /image [--width 1-80] [--ascii|--unicode] [--withcolor] [path]"
                )
            else:
                path = Path(parameter).expanduser()
            index += 1
        if not 1 <= width <= MAXIMUM_IMAGE_WIDTH:
            raise ValueError(f"image width must be between 1 and {MAXIMUM_IMAGE_WIDTH}")
        return width, mode, with_color, path

    async def _handle_client_command(self, alias: str, text: str) -> None:
        try:
            arguments = shlex.split(text[1:])
        except ValueError as exc:
            self.add_notice(alias, f"Invalid client command: {exc}")
            return
        if not arguments:
            return
        command, *parameters = arguments
        command = command.casefold()
        lab_commands = {
            "demoeffects",
            "diagnostics",
            "effects",
            "n",
            "next",
            "p",
            "prev",
            "previous",
            "testspeaker",
            "teststreak",
            "world",
        }
        if (
            self.effects_lab_open
            and command not in lab_commands
            and command not in self.world_switch_aliases
        ):
            self._show_effects_lab_command_usage()
            return
        if command == "help":
            query = parameters[0] if len(parameters) == 1 else None
            self.add_help(alias, query, self.help_text(query))
        elif command == "image":
            await self.open_image_preview(alias, parameters)
        elif command == "sh":
            if parameters:
                self.add_notice(alias, "Usage: /sh")
            else:
                shell = os.environ.get("SHELL")
                if not shell and os.name == "nt":
                    shell = os.environ.get("COMSPEC")
                await self.application.run_system_command(
                    shlex.quote(shell or "/bin/sh"),
                    wait_for_enter=False,
                )
        elif command in {"reload", "restart"}:
            if parameters:
                self.add_notice(alias, f"Usage: /{command}")
            elif not self.restart_supported:
                self.add_notice(alias, "Restart is available only for a gateway-attached UI")
            else:
                self.restart_requested = True
                get_app().exit(result=0)
        elif command == "gateway":
            if parameters == ["restart"]:
                await self._handle_gateway_profile_command(alias, parameters)
            elif parameters == ["reconnect"] and self.gateway_reconnect is None:
                self.add_notice(alias, "Gateway reconnect is available only in an attached UI")
            elif parameters == ["reconnect"]:
                self.add_notice(alias, "Reconnecting to Gateway...")
                try:
                    result = await self.gateway_reconnect()
                except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
                    self.add_notice(alias, f"Gateway reconnect failed: {exc}")
                else:
                    self.add_notice(alias, result)
            elif self.gateway_profiles is None:
                self.add_notice(alias, "Gateway profiles are unavailable for this connection")
            else:
                await self._handle_gateway_profile_command(alias, parameters)
        elif command == "update":
            await self._handle_update_command(alias, parameters)
        elif command == "web":
            await self._handle_web_command(alias, parameters)
        elif command == "config":
            if parameters == ["help"]:
                self.add_help(alias, "config", self.help_text("config"))
            else:
                await self._handle_config_command(alias, parameters)
        elif command == "settings":
            if parameters:
                self.add_notice(alias, "Usage: /settings")
            else:
                await self._open_settings_menu(alias)
        elif command == "ui":
            await self._handle_ui_command(alias, parameters)
        elif command == "diagnostics":
            await self._handle_diagnostics_command(alias, parameters)
        elif command == "compatibility":
            if parameters not in ([], ["json"]):
                self.add_notice(alias, "Usage: /compatibility [json]")
            elif self.service_runtime is None or not hasattr(
                self.service_runtime, "compatibility_status"
            ):
                self.add_notice(alias, "Compatibility status requires a Gateway")
            else:
                try:
                    report = await self.service_runtime.compatibility_status()
                except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
                    self.add_notice(alias, f"Compatibility status unavailable: {exc}")
                else:
                    self.add_notice(
                        alias,
                        json.dumps(report, indent=2, ensure_ascii=False)
                        if parameters == ["json"]
                        else compatibility_text(report),
                    )
        elif command == "releases":
            await self._handle_releases_command(alias, parameters)
        elif command == "plugins":
            if parameters == ["help"]:
                self.add_help(alias, "plugins", self.help_text("plugins"))
            elif not parameters and self.gateway_reconnect is None:
                self.add_notice(alias, self._plugin_status_text())
            else:
                await self._handle_plugins_command(alias, parameters)
        elif command == "version":
            if parameters:
                self.add_notice(alias, "Usage: /version")
            else:
                self.add_notice(alias, self._version_text())
        elif command in {"quit", "exit"}:
            get_app().exit(result=0)
        elif command == "world":
            if parameters:
                self.switch_world(parameters[0])
            else:
                worlds = ", ".join((*self.aliases, _EFFECTS_LAB_ALIAS))
                if self.effects_lab_open:
                    self.effects_display.append(f"Worlds: {worlds}", recallable=False)
                else:
                    self.add_notice(alias, f"Worlds: {worlds}")
        elif command in {"next", "n"}:
            self.switch_relative(1)
        elif command in {"previous", "prev", "p"}:
            self.switch_relative(-1)
        elif command == "connect":
            await self.connect_world(alias)
        elif command == "disconnect":
            await self.views[alias].session.stop()
        elif command == "reconnect":
            await self.reconnect_world(alias)
        elif command == "clear":
            await self._handle_clear_command(alias, parameters)
        elif command == "recall":
            await self._handle_recall_command(alias, parameters)
        elif command == "stats":
            if parameters == ["help"]:
                self.add_help(alias, "stats", self.help_text("stats"))
            else:
                await self._handle_stats_command(alias, parameters)
        elif command == "end":
            self._jump_to_end(alias)
        elif command == "agent":
            await self._handle_agent_command(alias, parameters)
        elif command == "nospoof":
            self._handle_nospoof_command(alias, parameters)
        elif command == "lowbw":
            self._handle_low_bandwidth_command(alias, parameters)
        elif command == "mouse":
            await self._handle_mouse_command(alias, parameters)
        elif command == "animations":
            self._handle_animations_command(alias, parameters)
        elif command == "spellcheck":
            await self._handle_spellcheck_command(alias, parameters)
        elif command == "gag":
            await self._handle_gag_command(alias, parameters)
        elif command == "streaks":
            await self._handle_speaking_streaks_command(alias, parameters)
        elif command in {"effects", "demoeffects"}:
            await self._handle_effects_command(parameters)
        elif command == "teststreak":
            await self._handle_teststreak(parameters)
        elif command == "testspeaker":
            self._handle_testspeaker(parameters)
        elif self.plugins is not None and await self.plugins.execute_command(
            command, tuple(parameters), alias
        ):
            pass
        elif command in self.world_switch_aliases:
            if parameters:
                self.add_notice(alias, f"Usage: /{command}")
            else:
                self.switch_world(self.world_switch_aliases[command])
        else:
            names = tuple(sorted(set(COMMAND_HELP) | set(self.plugins.registry.commands)))
            suggestions = suggest_help(command, names)
            next_action = (
                " Did you mean " + ", ".join(f"/{item}" for item in suggestions) + "?"
                if suggestions
                else " Use /help to browse available command topics."
            )
            self.add_notice(alias, f"Unknown client command: /{command}.{next_action}")

    def _shadowed_world_aliases(self) -> dict[str, str]:
        shadowed: dict[str, str] = {}
        for command in self.world_switch_aliases:
            if command in _CORE_CLIENT_COMMANDS:
                shadowed[command] = "core command"
            elif registered := self.plugins.registry.commands.get(command):
                shadowed[command] = f"{registered[0]} plugin command"
        return shadowed

    def _help_unavailable_reason(self, descriptor: CommandHelp) -> str | None:
        if descriptor.availability == "gateway" and self.gateway_reconnect is None:
            return "connect this UI to a Gateway"
        if descriptor.availability == "restart" and not self.restart_supported:
            return "UI restart management is not active"
        if descriptor.availability == "agents" and not getattr(
            self.agents, "controllers", self.agents
        ):
            return "no agents are configured"
        return None

    def help_text(self, query: str | None = None) -> str:
        dynamic: dict[str, CommandHelp] = {}
        for name, (plugin, _handler) in self.plugins.registry.commands.items():
            summary = self.plugins.registry.command_help.get(name, "Plugin command")
            dynamic[name] = CommandHelp(
                name=name,
                summary=summary,
                usage=f"/{name} [ARGS]",
                examples=(),
                topic="plugins",
                scope=f"{plugin} plugin",
                related=("plugins",),
            )
        descriptors = {**COMMAND_HELP, **dynamic}
        if query is not None:
            normalized = query.casefold().removeprefix("/")
            descriptor = descriptors.get(normalized)
            if descriptor is not None:
                return descriptor.render(unavailable=self._help_unavailable_reason(descriptor))
            if normalized in TOPIC_SUMMARIES:
                lines = [
                    f"Help topic: {normalized} — {TOPIC_SUMMARIES[normalized]}",
                    "Open command details with /help COMMAND.",
                    "",
                ]
                for item in sorted(descriptors.values(), key=lambda value: value.name):
                    if item.topic != normalized or self._help_unavailable_reason(item):
                        continue
                    lines.append(f"  /{item.name} — {item.summary}")
                if len(lines) == 3:
                    lines.append("  No commands in this topic are currently available.")
                return "\n".join(lines)
            names = tuple(sorted(set(descriptors) | set(TOPIC_SUMMARIES)))
            suggestions = suggest_help(normalized, names)
            suffix = (
                " Did you mean: " + ", ".join(suggestions) + "?"
                if suggestions
                else " Use /help to browse topics."
            )
            return f"Unknown help topic or command: {query}.{suffix}"
        lines = [
            "TFR help topics",
            "Open a topic with /help TOPIC or a command with /help COMMAND.",
            "",
        ]
        available_topics = {
            item.topic
            for item in descriptors.values()
            if self._help_unavailable_reason(item) is None
        }
        lines.extend(
            f"  {topic} — {summary}"
            for topic, summary in TOPIC_SUMMARIES.items()
            if topic in available_topics
        )
        lines.extend(
            (
                "",
                "Input shortcuts",
                "  ! command runs one local shell command; !!TEXT sends a literal !",
                "  //TEXT sends a literal leading slash",
                "  Enter sends; PageUp/PageDown pages; Ctrl-Q quits",
            )
        )
        return "\n".join(lines)

    def _effects_border_text(
        self,
        panel: str,
        edge: BorderEdge,
        inner_height: int,
    ) -> StyleAndTextTuples:
        notice = self._effects_notice
        alias = self.active_alias
        previous = self._combo_notices.get(alias)
        if notice is not None:
            self._combo_notices[alias] = notice
        try:
            fragments = self._border_text(
                self.active_view,
                panel,
                edge,
                inner_height,
                force_animation=self.effects_lab_force_motion,
            )
        finally:
            if previous is None:
                self._combo_notices.pop(alias, None)
            else:
                self._combo_notices[alias] = previous
        if notice is not None and time.monotonic() - notice.started_at >= 3.6:
            self._effects_notice = None
        return fragments

    def _effects_lab_text(self) -> StyleAndTextTuples:
        rows = self.effects_display.padded_visible_rows(
            elapsed_seconds=self._effects_animation_elapsed_seconds(),
            animations_enabled=self._effects_motion_enabled(),
            now_seconds=time.monotonic(),
        )
        return rows_to_formatted_text(rows)

    def _show_effects_lab_command_usage(self) -> None:
        self.effects_display.append(
            self.theme.ansi_text(
                "warning",
                "Effects Lab only accepts valid lab commands",
            ),
            recallable=False,
        )
        self.effects_display.append(self._effects_lab_help_text(), recallable=False)
        self.application.invalidate()

    def _effects_lab_help_text(self) -> str:
        speakers = tuple(demo.label for demo in self._effect_demos() if demo.category == "speaker")
        return "\n".join(
            (
                "Effects Lab",
                "  /teststreak all        play every combo tier",
                "  /teststreak 3..7       preview one tier immediately",
                "  /testspeaker NAME      preview the real configured rule",
                "  /effects effect NAME   preview a built-in text effect",
                "  /effects effect all    preview every built-in text effect",
                "  /effects force on|off  override motion only inside this lab",
                "  /effects close         return to the active world",
                "",
                "Configured speakers: " + (", ".join(speakers) if speakers else "none registered"),
            )
        )

    async def _handle_effects_command(self, parameters: list[str]) -> None:
        operation = parameters[0].casefold() if parameters else "open"
        if operation in {"close", "off", "stop"}:
            self._close_effects_lab()
            return
        self._open_effects_lab()
        if operation == "force":
            if len(parameters) != 2 or parameters[1].casefold() not in {"on", "off"}:
                self.effects_display.append("Usage: /effects force on|off", recallable=False)
                return
            self.effects_lab_force_motion = parameters[1].casefold() == "on"
            self._sync_animation_task(restart=True)
            self.application.invalidate()
            return
        if operation in {"open", "list"}:
            self.effects_display.append(self._effects_lab_help_text(), recallable=False)
        elif operation == "combos":
            await self._handle_teststreak(["all"])
        elif operation == "speakers":
            for speaker in (
                demo.label for demo in self._effect_demos() if demo.category == "speaker"
            ):
                self._handle_testspeaker([speaker])
        elif operation == "all":
            for speaker in (
                demo.label for demo in self._effect_demos() if demo.category == "speaker"
            ):
                self._handle_testspeaker([speaker])
            await self._handle_teststreak(["all"])
        elif operation == "effect" and len(parameters) == 2:
            if parameters[1].casefold() == "all":
                for effect in TextEffectKind:
                    self._show_text_effect_demo(effect.value, speaker="WilfordBrimley")
            else:
                self._show_text_effect_demo(parameters[1])
        else:
            names = ", ".join(effect.value for effect in TextEffectKind)
            self.effects_display.append(f"Built-in effects: {names}", recallable=False)
        self.application.invalidate()

    def _effects_motion_enabled(self) -> bool:
        return self.effects_lab_force_motion or (self.animations_enabled and not self.low_bandwidth)

    def _effects_animation_elapsed_seconds(self) -> float:
        if self.effects_lab_open and self.effects_lab_force_motion:
            return time.monotonic() - self._animation_epoch
        return self._animation_elapsed_seconds()

    def _effect_demo_event(
        self,
        speaker: str,
        kind: EventKind,
        text: str,
        *,
        world: str | None = None,
    ) -> Event:
        session = self.views[world].session if world in self.views else self.active_view.session
        return Event(
            session_id=session.session_id,
            world=session.world,
            connection_generation=session.connection_generation,
            sequence=0,
            direction=Direction.INBOUND,
            kind=kind,
            timestamp=datetime.now(UTC),
            canonical_text=text,
            plain_text=text,
            display_text=text,
            parser_name="effects-lab",
            provenance=Provenance(sender_name=speaker, confidence=Confidence.INFERRED),
        )

    def _effect_demos(self) -> Sequence[EffectDemo | ProjectedEffectDemo]:
        if self.gateway_reconnect is not None and self.gateway_effect_demos is not None:
            return self.gateway_effect_demos()
        return self.plugins.effect_demos()

    def _append_effect_demo(self, event: Event, *, gateway_owned: bool = False) -> None:
        text = event.display_text if gateway_owned else self.plugins.transform_display(event)
        text = text or event.display_text
        if text is None:
            return
        decorations = () if gateway_owned else self.plugins.decorate_display(event, text)
        programs = (
            tuple(
                program
                for _source, group in self._gateway_presentation_programs(
                    event, terminal_plain_text(text)
                )
                for program in group
            )
            if gateway_owned
            else self.plugins.presentation_programs(event, terminal_plain_text(text))
        )
        elapsed = self._effects_animation_elapsed_seconds()
        decorations = tuple(replace(item, phase_offset_seconds=-elapsed) for item in decorations)
        presentations = tuple(
            ActiveEffectProgram(item, phase_offset_seconds=-elapsed) for item in programs
        )
        self.effects_display.append(
            text,
            decorations=decorations,
            presentations=presentations,
            recallable=False,
        )
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    def _handle_testspeaker(self, parameters: list[str]) -> None:
        if not self.effects_lab_enabled:
            self.add_notice(self.active_alias, "Effects Lab is closed; use /effects")
            return
        self._open_effects_lab()
        if not parameters:
            speakers = tuple(
                demo.label for demo in self._effect_demos() if demo.category == "speaker"
            )
            self.effects_display.append(
                "Configured speakers: " + (", ".join(speakers) if speakers else "none"),
                recallable=False,
            )
            return
        speaker = " ".join(parameters)
        demo = next(
            (
                candidate
                for candidate in self._effect_demos()
                if candidate.label.casefold() == speaker.casefold()
            ),
            None,
        )
        if demo is None:
            self.effects_display.append(
                f"No configured effect demo for {speaker}", recallable=False
            )
            return
        self.effects_display.append(f"Configured speaker preview: {speaker}", recallable=False)
        world = next((candidate for candidate in demo.worlds if candidate in self.views), None)
        for sample in demo.samples:
            if isinstance(demo, ProjectedEffectDemo):
                self._append_effect_demo(sample, gateway_owned=True)
            else:
                self._append_effect_demo(
                    self._effect_demo_event(
                        speaker,
                        sample.kind,
                        sample.text,
                        world=world,
                    )
                )

    def _show_text_effect_demo(
        self,
        name: str,
        *,
        speaker: str | None = None,
        target_speaker: bool = False,
        base_color: str | None = None,
        accent_color: str | None = None,
        duration_seconds: float | None = None,
        effect_width: float | None = None,
    ) -> None:
        try:
            effect = TextEffectKind(name.casefold())
        except ValueError:
            self.effects_display.append(f"Unknown effect: {name}", recallable=False)
            return
        sample = f"{effect.value}: The quick brown fox previews this effect."
        text = f'{speaker} says, "{sample}"' if speaker is not None else sample
        start = text.index(sample)
        interval = (
            0.05
            if effect is TextEffectKind.TERMINAL_REVEAL
            else 0.08
            if effect in {TextEffectKind.CAPITALIZATION_ROLL, TextEffectKind.CASE_WAVE}
            else 2.0
        )
        target_start, target_end = (
            (0, len(speaker))
            if target_speaker and speaker is not None
            else (start, start + len(sample))
        )
        decoration = TextDecoration(
            start=target_start,
            end=target_end,
            effect=effect,
            base_color=base_color or self.theme.output_color,
            accent_color=accent_color or "#ffffff",
            interval_seconds=interval,
            repeat_seconds=duration_seconds or 10,
            phase_offset_seconds=-self._effects_animation_elapsed_seconds(),
            frames_per_second=20,
            loop=False,
            effect_width=effect_width or 3,
            sparkle_count=4,
        )
        self.effects_display.append(text, decorations=(decoration,), recallable=False)
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    async def _handle_teststreak(self, parameters: list[str]) -> None:
        if not self.effects_lab_enabled:
            self.add_notice(self.active_alias, "Effects Lab is closed; use /effects")
            return
        self._open_effects_lab()
        value = parameters[0].casefold() if parameters else "all"
        if value == "all":
            if self._effects_task is not None:
                self._effects_task.cancel()
            self._effects_task = asyncio.create_task(
                self._play_streak_demos(), name="tfr-effects-streak-demo"
            )
            self._background_tasks.add(self._effects_task)
            self._effects_task.add_done_callback(self._background_task_done)
            return
        try:
            count = int(value)
        except ValueError:
            count = 0
        if not 3 <= count <= 8:
            self.effects_display.append("Usage: /teststreak [all|3|4|5|6|7|8]", recallable=False)
            return
        self._show_combo_demo(count)

    async def _play_streak_demos(self) -> None:
        try:
            for count in range(3, 9):
                self._show_combo_demo(count)
                await asyncio.sleep(4.2)
        except asyncio.CancelledError:
            return
        finally:
            self._effects_task = None

    def _show_combo_demo(self, count: int) -> None:
        text = f'Demo says, "This message triggers combo level {count}."'
        body_start = text.index('"') + 1
        combo = Combo(count, "Demo", body_start, len(text) - 1)
        elapsed = self._effects_animation_elapsed_seconds()
        decoration = self._combo_decoration(combo, elapsed)
        transient = ()
        if count == 3:
            transient = (
                TransientStyleSpan(
                    start=body_start,
                    end=len(text) - 1,
                    style="bold",
                    start_color=self.theme.output_color,
                    end_color=self.theme.output_color,
                    started_at=time.monotonic(),
                    duration_seconds=0.25,
                    purpose="combo",
                ),
            )
        self.effects_display.append(
            text,
            decorations=(decoration,) if decoration is not None else (),
            transient_style_spans=transient,
            recallable=False,
        )
        self._effects_notice = ComboNotice(combo.notice, combo.color, time.monotonic(), count)
        if count == 7:
            self._start_fireworks(self._effect_demo_event("Demo", EventKind.SAY, text))
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    @staticmethod
    def _format_build(build: BuildIdentity) -> str:
        if build.commit is not None:
            return f"{build.version} ({build.commit[:12]})"
        return build.version

    def _version_text(self) -> str:
        channel = (
            self.update_checker.config.channel if self.update_checker is not None else "stable"
        )
        lines = [f"Channel: {channel}", f"UI:      {self._format_build(current_build())}"]
        if self.gateway_build is not None:
            lines.append(f"Gateway: {self._format_build(self.gateway_build)}")
        else:
            lines.append("Gateway: not separately attached (local, standalone, or replay mode)")
        return "\n".join(lines)

    def _plugin_status_text(self) -> str:
        requested = self.plugins.requested_plugins
        if not requested:
            return "No plugins are configured in plugins.enabled."
        loaded = set(self.plugins.loaded_plugins)
        lines = ["Configured plugins"]
        for name in requested:
            if name in loaded:
                lines.append(f"  {name}: loaded")
            else:
                reason = self.plugins.load_failures.get(name, "not loaded")
                lines.append(f"  {name}: failed ({reason})")
        return "\n".join(lines)

    async def _handle_gateway_profile_command(self, alias: str, parameters: list[str]) -> None:
        if parameters == ["restart"]:
            runtime = self.service_runtime
            if runtime is None or not hasattr(runtime, "restart_gateway"):
                self.add_notice(alias, "Gateway restart is unavailable")
                return
            try:
                await runtime.restart_gateway()
            except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
                self.add_notice(alias, f"Gateway restart failed: {exc}")
                return
            self.add_notice(alias, "Gateway restart requested; reconnecting…")
            return
        from tfr.gateway_profiles import (
            GatewayProfileStore,
            interactive_gateway_repair,
            interactive_gateway_setup,
        )

        store = self.gateway_profiles
        if not isinstance(store, GatewayProfileStore):
            self.add_notice(alias, "Gateway profiles are unavailable")
            return
        usage = command_usage("gateway")
        try:
            action = parameters[0] if parameters else ""
            if parameters == ["profiles"]:
                active = store.active
                lines = ["Gateway connection profiles:"]
                lines.extend(
                    f"  {'*' if active and item.name == active.name else ' '} {item.name}  "
                    f"{item.host}:{item.port}  TLS {item.tls_server_name}"
                    for item in store.profiles()
                )
                self.add_notice(alias, "\n".join(lines))
                return
            if parameters == ["profiles", "export"]:
                self.add_notice(alias, json.dumps(store.export(), indent=2, sort_keys=True))
                return
            if (
                len(parameters) == 4
                and parameters[:2] == ["profiles", "export"]
                and parameters[3] == "--include-token"
            ):
                destination = store.export_recovery(parameters[2])
                self.add_notice(
                    alias,
                    f"Wrote private UI recovery bundle to {destination}. It contains a live "
                    "Gateway credential; store it securely and delete it when no longer needed.",
                )
                return
            if parameters == ["setup"]:
                await run_in_terminal(lambda: interactive_gateway_setup(store))
                self.restart_requested = True
                get_app().exit(result=0)
                return
            if action == "switch" and len(parameters) == 2:
                store.switch(parameters[1])
                self.restart_requested = True
                get_app().exit(result=0)
                return
            if action == "rename" and len(parameters) == 3:
                renamed = store.rename(parameters[1], parameters[2])
                self.add_notice(alias, f"Renamed Gateway profile to {renamed.name}.")
                return
            if action == "repair" and len(parameters) == 2:
                await run_in_terminal(lambda: interactive_gateway_repair(store, parameters[1]))
                if store.active and store.active.name.casefold() == parameters[1].casefold():
                    self.restart_requested = True
                    get_app().exit(result=0)
                else:
                    self.add_notice(alias, f"Repaired Gateway profile {parameters[1]}.")
                return
            if action == "forget" and len(parameters) == 3 and parameters[2] == "--confirm":
                forgotten = store.forget(parameters[1])
                self.add_notice(alias, f"Forgot Gateway profile {forgotten.name}.")
                return
            self.add_notice(alias, usage)
        except (OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, f"Gateway profile error: {exc}")

    async def _handle_plugins_command(self, alias: str, parameters: list[str]) -> None:
        usage = command_usage("plugins")
        if self.service_runtime is None or not hasattr(self.service_runtime, "plugins_catalog"):
            self.add_notice(alias, usage)
            return
        try:
            action = parameters[0].casefold() if parameters else "enabled"
            if action in {"available", "installed", "enabled", "failed"} and len(parameters) <= 1:
                plugins = await self.service_runtime.plugins_catalog(action)
                groups: dict[str, list[dict[str, object]]] = {
                    "Loaded": [],
                    "Disabled": [],
                    "Failed": [],
                }
                for item in plugins:
                    heading = (
                        "Loaded"
                        if item.get("loaded")
                        else "Failed"
                        if item.get("failed")
                        else "Disabled"
                    )
                    groups[heading].append(item)
                lines = [f"Plugins: {action} ({len(plugins)})"]
                for heading, items in groups.items():
                    if not items:
                        continue
                    lines.extend(("", f"{heading} ({len(items)})"))
                    for item in items:
                        details = []
                        version = item.get("version")
                        if isinstance(version, str) and version.casefold() != "unknown":
                            details.append(f"version {version}")
                        if item.get("portable"):
                            details.append("portable")
                        suffix = f"  [{', '.join(details)}]" if details else ""
                        lines.append(f"  {item.get('name')}{suffix}")
                if not plugins:
                    lines.extend(("", "None"))
                lines.extend(("", "Details: /plugins show NAME"))
                self.add_command_report(alias, f"/plugins {action}", "\n".join(lines))
                return
            if action == "show" and len(parameters) == 2:
                result = await self.service_runtime.plugin_show(parameters[1])
                plugin = result["plugin"]
                version = plugin.get("version")
                lines = [
                    f"Plugin {plugin.get('name')}"
                    + (
                        f" {version}"
                        if isinstance(version, str) and version.casefold() != "unknown"
                        else ""
                    ),
                    f"  {plugin.get('summary')}",
                    f"  category: {plugin.get('category')}; enabled: {plugin.get('enabled')}; "
                    f"loaded: {plugin.get('loaded')}; portable: {plugin.get('portable')}",
                    "  capabilities: " + (", ".join(plugin.get("capabilities", [])) or "none"),
                ]
                for client in result.get("clients", []):
                    if isinstance(client, dict) and not client.get("compatible"):
                        lines.append(
                            f"  incompatible: {client.get('ui_name')} — {client.get('reason')}"
                        )
                self.add_command_report(
                    alias,
                    f"/plugins show {parameters[1]}",
                    "\n".join(lines),
                )
                return
            if action in {"enable", "disable"} and len(parameters) in {2, 3}:
                confirm = len(parameters) == 3 and parameters[2].casefold() == "confirm"
                status = await self.service_runtime.config_status()
                result = await self.service_runtime.plugin_enablement(
                    parameters[1],
                    enabled=action == "enable",
                    expected_revision=int(status["revision"]),
                    confirm=confirm,
                )
                if result.get("requires_confirmation"):
                    self.add_notice(
                        alias,
                        f"{action.title()} {parameters[1]} for Gateway, native UIs, and PWA? "
                        f"Required action: {result.get('restart')}. Confirm with: "
                        f"/plugins {action} {parameters[1]} confirm",
                    )
                else:
                    self.add_notice(
                        alias,
                        f"Plugin {parameters[1]} is now "
                        f"{'enabled' if action == 'enable' else 'disabled'} at revision "
                        f"{result.get('revision')}; "
                        + (
                            "Gateway restart requested automatically; reconnecting."
                            if result.get("restarting") is True
                            else "reload clients to converge."
                        ),
                    )
                return
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, f"Plugin management failed: {exc}")
            return
        self.add_notice(alias, usage)

    async def _handle_web_command(self, alias: str, parameters: list[str]) -> None:
        usage = command_usage("web")
        if self.service_runtime is None:
            self.add_notice(alias, "Web administration is available only in an attached UI")
            return
        action = parameters[0].casefold() if parameters else "status"
        try:
            if not parameters or (action == "status" and len(parameters) == 1):
                status = await self.service_runtime.web_status()
                if status.get("enabled") is not True:
                    self.add_notice(alias, "The Gateway web client is disabled")
                    return
                origin = status.get("origin")
                count = status.get("device_count")
                if origin is None and isinstance(count, int):
                    self.add_notice(
                        alias,
                        "PWA: ready for on-demand setup\n"
                        'Run /web pair "Device name" to configure private access.',
                    )
                    return
                if not isinstance(origin, str) or not isinstance(count, int):
                    raise ValueError("Gateway returned invalid web status")
                self.add_notice(
                    alias,
                    f"PWA origin: {origin}\nPaired devices: {count}\n"
                    f"Repair page: {origin}/repair.html",
                )
                return
            if action == "repair" and len(parameters) == 1:
                status = await self.service_runtime.web_status()
                origin = status.get("origin")
                if status.get("enabled") is not True or not isinstance(origin, str):
                    self.add_notice(alias, "The Gateway web client is disabled")
                    return
                repair_url = f"{origin}/repair.html"
                self.add_notice(
                    alias,
                    f"PWA repair page:\n{repair_url}\n\n"
                    f"Scan with the iPhone Camera:\n{pairing_qr_code(repair_url)}",
                )
                return
            if action == "pair" and len(parameters) >= 2:
                pair_args, gateway_target, gateway_error = _parse_web_pair_arguments(parameters[1:])
                if gateway_error is not None:
                    self.add_notice(alias, gateway_error)
                    return
                label = " ".join(pair_args).strip()
                if not label:
                    self.add_notice(alias, usage)
                    return
                status = await self.service_runtime.web_status()
                if status.get("enabled") is not True:
                    self.add_notice(
                        alias,
                        "Web device pairing is disabled on the Gateway. Set web_gateway.mode "
                        "to on-demand in the Gateway's active config.jsonc, then restart the "
                        "Gateway.",
                    )
                    return
                transport = status.get("transport")
                if gateway_target is not None:
                    if transport != "direct":
                        self.add_notice(
                            alias,
                            "A --gateway address requires direct transport. Set "
                            'web_gateway.transport to "direct" with direct_host, direct_port, '
                            "and a TLS certificate in the Gateway's config.jsonc, then restart "
                            "the Gateway.",
                        )
                        return
                    expected_origin = status.get("origin")
                    requested_origin = f"https://{gateway_target}"
                    if (
                        isinstance(expected_origin, str)
                        and expected_origin.rstrip("/") != requested_origin
                    ):
                        self.add_notice(
                            alias,
                            f"The Gateway's configured direct origin is {expected_origin}, "
                            f"not {requested_origin}. Pair without --gateway, or update "
                            "web_gateway.direct_host/direct_port to match.",
                        )
                        return
                result = await self.service_runtime.pair_web_device(label)
                pairing_url = result if isinstance(result, str) else result.get("pairing_url")
                if not isinstance(pairing_url, str):
                    raise ValueError("Gateway returned an invalid pairing URL")
                setup = result.get("setup") if isinstance(result, dict) else None
                setup_lines: list[str] = []
                direct = transport == "direct"
                if isinstance(setup, dict):
                    if setup.get("backend_started") is True:
                        if direct:
                            setup_lines.append("Started the PWA backend with Gateway TLS.")
                        else:
                            setup_lines.append("Started the private loopback PWA backend.")
                    if setup.get("serve_configured") is True:
                        setup_lines.append("Configured the private Tailscale Serve HTTPS route.")
                setup_text = "\n".join(setup_lines)
                if direct:
                    setup_text = (
                        (setup_text + "\n\n") if setup_text else ""
                    ) + "Direct TLS access is ready; Tailscale is not required.\n\n"
                elif setup_text:
                    setup_text += "\nFunnel was not enabled.\n\n"
                else:
                    setup_text = "Private Tailscale access is ready; Funnel was not enabled.\n\n"
                self.add_notice(
                    alias,
                    f"{setup_text}Pair {label!r} within ten minutes:\n{pairing_url}\n\n"
                    f"Scan with the iPhone Camera:\n{pairing_qr_code(pairing_url)}",
                )
                return
            if action == "devices" and len(parameters) == 1:
                devices = await self.service_runtime.list_web_devices()
                if not devices:
                    self.add_notice(alias, "No paired web devices")
                    return
                lines = ["Paired web devices"]
                for device in devices:
                    worlds = ", ".join(str(world) for world in device.get("allowed_worlds", ()))
                    activity = (
                        "active now"
                        if device.get("active") is True
                        else f"last used: {device.get('last_used_at', 'unknown')}"
                    )
                    lines.append(
                        f"  {device.get('device_id')}  "
                        f"{device.get('ui_name', device.get('label'))}  "
                        f"{device.get('tailscale_login')}\n"
                        f"    {activity}; created: {device.get('created_at', 'unknown')}\n"
                        f"    worlds: {worlds or 'none'}; expires: {device.get('expires_at')}"
                    )
                self.add_notice(alias, "\n".join(lines))
                return
            if action == "revoke" and len(parameters) == 2:
                try:
                    device_id = UUID(parameters[1])
                except (TypeError, ValueError, AttributeError):
                    self.add_notice(alias, "Device ID must be a UUID")
                    return
                await self.service_runtime.revoke_web_device(device_id)
                self.add_notice(alias, f"Revoked web device {device_id}")
                return
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, f"Web administration failed: {exc}")
            return
        self.add_notice(alias, usage)

    async def _settings_choice(
        self,
        *,
        title: str,
        text: str,
        values: list[tuple[str, object]],
        default: str | None = None,
        row_preview: Callable[[str, float], object] | None = None,
    ) -> str | None:
        choices = RadioList(values=values, default=default, select_on_focus=row_preview is not None)
        if row_preview is not None:
            original_values = tuple(choices.values)
            preview_state: dict[str, object] = {
                "value": choices.values[choices._selected_index][0],
                "started_at": time.monotonic(),
            }

            def dynamic_label(index: int, value: str, label: object) -> Callable[[], object]:
                def render() -> object:
                    if choices._selected_index != index:
                        return label
                    now = time.monotonic()
                    if preview_state["value"] != value:
                        preview_state["value"] = value
                        preview_state["started_at"] = now
                    try:
                        return row_preview(value, now - float(preview_state["started_at"]))
                    except Exception:
                        # Preview content is optional. A malformed draft or preview must
                        # not escape through prompt-toolkit's redraw callback.
                        return label

                return render

            choices.values = [
                (value, dynamic_label(index, value, label))
                for index, (value, label) in enumerate(original_values)
            ]
        activate = KeyBindings()

        @activate.add("enter", eager=True)
        def activate_current(_event: Any) -> None:
            value = choices.values[choices._selected_index][0]
            choices.current_value = value
            self._finish_settings_dialog(value)

        choices.control.key_bindings = merge_key_bindings([choices.control.key_bindings, activate])
        body: list[object] = [
            Label(
                text=(f"{text}\n\n↑/↓ move · Enter choose · Space mark · Esc cancel"),
                dont_extend_height=True,
            ),
            choices,
        ]
        dialog = Dialog(
            title=title,
            body=HSplit(body, padding=1),
            buttons=[
                Button(
                    text="Ok",
                    handler=lambda: self._finish_settings_dialog(choices.current_value),
                ),
                Button(text="Cancel", handler=lambda: self._finish_settings_dialog(None)),
            ],
            with_background=True,
        )
        ticker: asyncio.Task[None] | None = None
        if row_preview is not None:

            async def animate_preview() -> None:
                try:
                    while True:
                        await asyncio.sleep(1 / 20)
                        self.application.invalidate()
                except asyncio.CancelledError:
                    pass

            ticker = asyncio.create_task(animate_preview(), name="tfr-settings-preview")
        try:
            result = await self._run_settings_dialog(dialog, focus=choices)
        finally:
            if ticker is not None:
                ticker.cancel()
                await ticker
        return str(result) if isinstance(result, str) else None

    def _finish_settings_dialog(self, result: object) -> None:
        future = self._settings_dialog_result
        if future is not None and not future.done():
            future.set_result(result)

    async def _run_settings_dialog(self, dialog: Dialog, *, focus: object) -> object:
        if self._settings_dialog is not None:
            raise RuntimeError("a settings dialog is already open")
        escape = KeyBindings()

        @escape.add("escape")
        def cancel(_event: Any) -> None:
            self._finish_settings_dialog(None)

        for control in Layout(dialog).find_all_controls():
            if not hasattr(control, "key_bindings"):
                continue
            bindings = control.key_bindings
            control.key_bindings = (
                escape if bindings is None else merge_key_bindings([bindings, escape])
            )
        previous_control = self.application.layout.current_control
        previous_ttimeoutlen = self.application.ttimeoutlen
        previous_timeoutlen = self.application.timeoutlen
        future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        self._settings_dialog = dialog
        self._settings_dialog_result = future
        # Make a bare Escape responsive only while a modal menu owns input.
        # Outside settings, retain Prompt Toolkit's normal sequence timing.
        self.application.ttimeoutlen = 0.1
        self.application.timeoutlen = 0.1
        self.application.layout.focus(focus)
        self.application.invalidate()
        try:
            return await future
        finally:
            self._settings_dialog = None
            self._settings_dialog_result = None
            self.application.ttimeoutlen = previous_ttimeoutlen
            self.application.timeoutlen = previous_timeoutlen
            self.application.layout.focus(previous_control)
            self.application.invalidate()

    async def _settings_input(
        self,
        *,
        title: str,
        text: str,
        default: str = "",
    ) -> str | None:
        field = TextArea(
            text=default,
            multiline=False,
            accept_handler=lambda buffer: self._finish_settings_dialog(buffer.text),
        )
        dialog = Dialog(
            title=title,
            body=HSplit([Label(text=text, dont_extend_height=True), field], padding=1),
            buttons=[
                Button(text="Ok", handler=lambda: self._finish_settings_dialog(field.text)),
                Button(text="Cancel", handler=lambda: self._finish_settings_dialog(None)),
            ],
            with_background=True,
        )
        result = await self._run_settings_dialog(dialog, focus=field)
        return str(result) if isinstance(result, str) else None

    async def _settings_input_with_reset(
        self,
        *,
        title: str,
        text: str,
        default: str,
        reset_label: str | None,
        null_label: str | None = None,
    ) -> tuple[str, str | None] | None:
        field = TextArea(
            text=default,
            multiline=False,
            accept_handler=lambda buffer: self._finish_settings_dialog(("set", buffer.text)),
        )
        buttons = [
            Button(text="Save", handler=lambda: self._finish_settings_dialog(("set", field.text)))
        ]
        if reset_label is not None:
            buttons.append(
                Button(
                    text="Reset",
                    handler=lambda: self._finish_settings_dialog(("reset", None)),
                )
            )
        if null_label is not None:
            buttons.append(
                Button(
                    text=null_label,
                    handler=lambda: self._finish_settings_dialog(("null", None)),
                )
            )
        buttons.append(Button(text="Cancel", handler=lambda: self._finish_settings_dialog(None)))
        dialog = Dialog(
            title=title,
            body=HSplit(
                [
                    Label(
                        text=(
                            f"{text}\nReset action: {reset_label}"
                            if reset_label is not None
                            else text
                        ),
                        dont_extend_height=True,
                    ),
                    field,
                ],
                padding=1,
            ),
            buttons=buttons,
            with_background=True,
        )
        result = await self._run_settings_dialog(dialog, focus=field)
        if (
            not isinstance(result, tuple)
            or len(result) != 2
            or result[0] not in {"set", "reset", "null"}
        ):
            return None
        return str(result[0]), str(result[1]) if result[1] is not None else None

    async def _settings_multiselect(
        self,
        *,
        title: str,
        text: str,
        values: list[tuple[str, str]],
        defaults: list[str] | None = None,
        apply_text: str = "Ok",
    ) -> list[str] | None:
        choices = CheckboxList(values=values, default_values=defaults)
        dialog = Dialog(
            title=title,
            body=HSplit(
                [
                    Label(
                        text=f"{text}\n\n↑/↓ move · Space toggle · Tab buttons · Esc cancel",
                        dont_extend_height=True,
                    ),
                    choices,
                ],
                padding=1,
            ),
            buttons=[
                Button(
                    text=apply_text,
                    handler=lambda: self._finish_settings_dialog(list(choices.current_values)),
                ),
                Button(text="Cancel", handler=lambda: self._finish_settings_dialog(None)),
            ],
            with_background=True,
        )
        result = await self._run_settings_dialog(dialog, focus=choices)
        return list(result) if result is not None else None

    async def _settings_color(
        self,
        *,
        title: str,
        label: str,
        current: str | None,
        default_color: str | None = None,
        default_label: str = "Use effect default",
        reset_label: str | None = None,
    ) -> str | None:
        colors = [
            ("#d70000", "Red"),
            ("#ff8700", "Orange"),
            ("#ffdd76", "Warm gold"),
            ("#87d75f", "Green"),
            ("#5fd7ff", "Sky blue"),
            ("#5f87ff", "Blue"),
            ("#af87ff", "Purple"),
            ("#ff87d7", "Pink"),
            ("#ffffff", "White"),
        ]

        def swatch(color: str, text: str) -> StyleAndTextTuples:
            return [(f"fg:{color} bg:{color}", "██"), ("", f" {text}  {color}")]

        palette: list[tuple[str, object]] = []
        if current is not None and all(current.casefold() != color for color, _name in colors):
            palette.append((current, swatch(current, "Current custom color")))
        palette.extend((color, swatch(color, name)) for color, name in colors)
        palette.append(("custom", "Custom hexadecimal color"))
        if default_color is not None:
            palette.append(("", swatch(default_color, default_label)))
        if reset_label is not None:
            palette.append(("__reset__", reset_label))
        selected = await self._settings_choice(
            title=title,
            text=label,
            values=palette,
            default=current if current is not None else "" if default_color is not None else None,
        )
        if selected is None:
            return None
        if selected != "custom":
            return selected
        return await self._settings_input(
            title=title,
            text=f"{label} (#RRGGBB)",
            default=current or "#ffffff",
        )

    async def _settings_confirm(self, *, title: str, text: str) -> bool:
        apply = Button(text="Apply", handler=lambda: self._finish_settings_dialog(True))
        dialog = Dialog(
            title=title,
            body=Label(text=text),
            buttons=[
                apply,
                Button(text="Cancel", handler=lambda: self._finish_settings_dialog(False)),
            ],
            with_background=True,
        )
        return bool(await self._run_settings_dialog(dialog, focus=apply))

    async def _settings_message(self, *, title: str, text: str) -> None:
        button = Button(text="Continue", handler=lambda: self._finish_settings_dialog(None))
        dialog = Dialog(
            title=title,
            body=Label(text=text),
            buttons=[button],
            with_background=True,
        )
        await self._run_settings_dialog(dialog, focus=button)

    async def _save_settings_value(
        self,
        alias: str,
        setting: dict[str, object],
        value: object,
        *,
        reset: bool = False,
        old_value: object = None,
        retry: bool = True,
    ) -> bool:
        if self.service_runtime is None:
            return False
        key = str(setting["key"])
        if "edit_scope" in setting:
            scope = str(setting["edit_scope"])
            target_value = setting.get("edit_target")
            target = str(target_value) if target_value is not None else None
        else:
            scope, target = setting_destination(key, str(setting["scope"]))
        status = await self.service_runtime.config_status()
        operation = "reset" if reset else "set"
        preview = await self.service_runtime.config_mutate(
            operation,
            key,
            value=value,
            scope=scope,
            target=target,
            expected_revision=int(status["revision"]),
            confirm=False,
        )
        action = str(preview.get("restart", "live"))
        value_text = (
            self._reset_setting_text(setting, scope=scope)
            if reset
            else self._migration_value_summary(key, value)
        )
        current_ui_name = (
            self.service_runtime.current_ui_name()
            if hasattr(self.service_runtime, "current_ui_name")
            else "current UI"
        )
        target_text = (
            f"This UI — {current_ui_name}"
            if scope == "ui" and target is None
            else "All terminal UIs"
            if scope == "ui-type" and target == "terminal"
            else f"Named UI — {target}"
            if scope == "ui"
            else f"{scope}{f' · {target}' if target else ''}"
        )
        confirmed = await self._settings_confirm(
            title="Review configuration change",
            text=(
                f"{setting_label(key)}\n\n"
                f"Apply to: {target_text}\n"
                f"Current value: {self._migration_value_summary(key, old_value)}\n"
                f"New value: {value_text}\n"
                f"Required action: {self._settings_action_text(action)}"
            ),
        )
        if not confirmed:
            return False
        try:
            result = await self.service_runtime.config_mutate(
                operation,
                key,
                value=value,
                scope=scope,
                target=target,
                expected_revision=int(status["revision"]),
                confirm=True,
            )
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            if retry and "revision" in str(exc).casefold():
                await self._settings_message(
                    title="Configuration changed",
                    text="Another client changed configuration. Review the refreshed revision.",
                )
                return await self._save_settings_value(
                    alias,
                    setting,
                    value,
                    reset=reset,
                    old_value=old_value,
                    retry=False,
                )
            raise
        self.add_command_report(
            alias,
            "/config",
            f"Saved {setting_label(key)} = {value_text} at revision "
            f"{result.get('revision')}.\n"
            f"Required action: {self._settings_action_text(result.get('restart', action))}",
        )
        return True

    async def _choose_settings_target(self, setting: dict[str, object]) -> dict[str, object] | None:
        current_ui_name = (
            self.service_runtime.current_ui_name()
            if self.service_runtime is not None and hasattr(self.service_runtime, "current_ui_name")
            else "current UI"
        )
        choice = await self._settings_choice(
            title="Apply setting to",
            text="Choose where the value you just selected should apply.",
            values=[
                ("current", f"This UI — {current_ui_name}"),
                ("terminal", "All terminal UIs"),
                ("named", "A different named UI"),
            ],
            default="current",
        )
        if choice is None:
            return None
        output = dict(setting)
        if choice == "current":
            output.update(edit_scope="ui", edit_target=None)
        elif choice == "terminal":
            output.update(edit_scope="ui-type", edit_target="terminal")
        else:
            uis = await self.service_runtime.list_uis() if self.service_runtime else []
            name = await self._settings_choice(
                title="Named UI",
                text="Choose a UI.",
                values=[
                    (str(item.get("display_name")), str(item.get("display_name"))) for item in uis
                ],
            )
            if name is None:
                return None
            output.update(edit_scope="ui", edit_target=name)
        return output

    @staticmethod
    def _settings_action_text(action: object) -> str:
        return {
            "live": "Applies immediately",
            "client-reload": "Reload affected UIs",
            "client-restart": "Restart affected UIs",
            "gateway-restart": "Restart the Gateway",
        }.get(str(action), str(action))

    @classmethod
    def _reset_setting_text(
        cls,
        setting: Mapping[str, object],
        *,
        scope: str | None = None,
    ) -> str:
        key = str(setting.get("key", ""))
        if key == "plugins.sources":
            return "Remove all plugin sources"
        if key == "plugins.enabled":
            return "Disable all configured plugins"
        if key == "plugins.config.speaker_effects.rules":
            return "Remove all speaker rules"
        effective_scope = scope or str(setting.get("scope", ""))
        if effective_scope in {"ui", "ui-type"}:
            return "Remove this UI override and use the broader UI setting"
        if effective_scope == "world":
            return "Remove this world override and use the world default"
        if "default" in setting:
            summary = cls._migration_value_summary(key, setting["default"])
            return f"Reset to built-in default — {summary}"
        return "Remove the managed value"

    @staticmethod
    def _setting_editor_summary(setting: Mapping[str, object], detail: Mapping[str, object]) -> str:
        value = detail.get("value")
        current = TfrTui._migration_value_summary(str(setting.get("key", "")), value)
        return (
            f"Current value: {current}\n"
            f"Source: {detail.get('source')}\n"
            f"Required action: "
            f"{TfrTui._settings_action_text(setting.get('restart', 'live'))}"
        )

    @staticmethod
    def _migration_value_summary(key: str, value: object) -> str:
        if key == "plugins.sources" and isinstance(value, list):
            if not value:
                return "no plugin sources"
            labels = [
                TfrTui._plugin_source_label(source)
                for source in value[:4]
                if isinstance(source, Mapping)
            ]
            suffix = f", +{len(value) - 4} more" if len(value) > 4 else ""
            return f"{len(value)} plugin sources: {', '.join(labels)}{suffix}"
        if key == "plugins.config.speaker_effects.rules" and isinstance(value, list):
            if not value:
                return "no speaker rules"
            labels = []
            for rule in value[:6]:
                if isinstance(rule, dict):
                    speaker = str(rule.get("speaker") or "unnamed")
                    effect = str(rule.get("effect") or "unknown").replace("_", " ").title()
                    labels.append(f"{speaker} — {effect}")
            suffix = f", +{len(value) - 6} more" if len(value) > 6 else ""
            return f"{len(value)} speaker rules: {', '.join(labels)}{suffix}"
        if isinstance(value, list):
            return f"{len(value)} items"
        if isinstance(value, dict):
            return f"{len(value)} fields"
        if value is None:
            return "empty"
        if isinstance(value, bool):
            return "On" if value else "Off"
        if key.endswith("_seconds") and isinstance(value, (int, float)):
            return f"{value:g} seconds ({_format_elapsed(float(value))})"
        text = str(value)
        return text if len(text) <= 80 else text[:77] + "..."

    async def _save_settings_batch(
        self,
        alias: str,
        setting: dict[str, object],
        value: object,
        *,
        old_value: object,
    ) -> bool:
        if self.service_runtime is None:
            return False
        key = str(setting["key"])
        scope, target = setting_destination(key, str(setting["scope"]))
        changes = [
            {
                "operation": "set",
                "key": key,
                "value": value,
                "scope": scope,
                "target": target,
            }
        ]
        status = await self.service_runtime.config_status()
        preview = await self.service_runtime.config_batch(
            changes,
            expected_revision=int(status["revision"]),
            confirm=False,
        )
        if not await self._settings_confirm(
            title="Review configuration changes",
            text=(
                f"{setting_label(key)}\n\n"
                f"Current value: {self._migration_value_summary(key, old_value)}\n"
                f"New value: {self._migration_value_summary(key, value)}\n"
                f"Required action: "
                f"{self._settings_action_text(preview.get('restart', 'live'))}"
            ),
        ):
            return False
        result = await self.service_runtime.config_batch(
            changes,
            expected_revision=int(status["revision"]),
            confirm=True,
        )
        self.add_command_report(
            alias,
            "/config",
            f"Saved {len(changes)} related change at revision {result.get('revision')}.\n"
            + (
                "Gateway restart requested automatically; reconnecting."
                if result.get("restarting") is True
                else f"Required action: {self._settings_action_text(result.get('restart', 'live'))}"
            )
            + (f"\nWarning: {result['warning']}" if result.get("warning") else ""),
        )
        return True

    async def _reset_notification_settings(
        self, alias: str, settings: Sequence[dict[str, object]]
    ) -> None:
        if self.service_runtime is None:
            return
        notification_settings = [
            item for item in settings if str(item.get("key", "")).startswith("ui.notifications.")
        ]
        if not notification_settings:
            await self._settings_message(
                title="Notifications", text="Notification settings are unavailable."
            )
            return
        if not await self._settings_confirm(
            title="Reset notifications to defaults",
            text=(
                "Remove every notification override for this UI and restore the built-in "
                "defaults? Notifications will be disabled."
            ),
        ):
            return
        changes = [
            {
                "operation": "reset",
                "key": str(item["key"]),
                "scope": "ui",
                "target": None,
            }
            for item in notification_settings
        ]
        status = await self.service_runtime.config_status()
        try:
            result = await self.service_runtime.config_batch(
                changes,
                expected_revision=int(status["revision"]),
                confirm=True,
            )
        except ValueError as exc:
            if "no effect" not in str(exc):
                raise
            await self._settings_message(
                title="Notifications", text="Notifications already use the defaults."
            )
            return
        self.add_command_report(
            alias,
            "/config",
            f"Reset notifications to defaults at revision {result.get('revision')}.",
        )

    async def _test_notification(self) -> None:
        delivered = self.notification_transport.send("TFR test notification")
        self._record_notification_diagnostic(
            "test_handed_off" if delivered else "delivery_failed",
            f"test notification through {self.notification_transport.resolved}",
        )
        await self._settings_message(
            title="Test notification",
            text=(
                "Sent a test notification request."
                if delivered
                else ("The test notification could not be sent. Check /diagnostics notifications.")
            ),
        )

    async def _edit_generic_setting(
        self,
        alias: str,
        setting: dict[str, object],
        detail: dict[str, object],
    ) -> None:
        key = str(setting["key"])
        validation_value = setting.get("validation")
        nullable = isinstance(validation_value, dict) and validation_value.get("nullable") is True
        reset_label = (
            None if detail.get("source") == "default" else self._reset_setting_text(setting)
        )

        async def save_special(action: str) -> bool:
            nonlocal setting
            if action not in {"reset", "null"}:
                return False
            if str(setting.get("scope")) in {"ui", "ui-type"}:
                targeted = await self._choose_settings_target(setting)
                if targeted is None:
                    return True
                setting = targeted
            await self._save_settings_value(
                alias,
                setting,
                None,
                reset=action == "reset",
                old_value=detail.get("value"),
            )
            return True

        value_type = str(setting.get("type", "json"))
        validation = setting.get("validation")
        choices = validation.get("choices") if isinstance(validation, dict) else None
        value: object
        if key == "ui.notifications.worlds":
            current = detail.get("value")
            selected_worlds = await self._settings_multiselect(
                title="Notification worlds",
                text="Notify for activity in these worlds while TFR is unfocused.",
                values=[(world, world) for world in self.aliases],
                defaults=([str(item) for item in current] if isinstance(current, list) else []),
            )
            if selected_worlds is None:
                return
            value = selected_worlds
        elif value_type == "boolean":
            options = [("true", "On"), ("false", "Off")]
            if reset_label is not None:
                options.append(("__reset__", reset_label))
            if nullable:
                options.append(("__null__", "Set explicit empty value"))
            selected = await self._settings_choice(
                title=setting_label(key),
                text=self._setting_editor_summary(setting, detail),
                values=options,
                default="true" if detail.get("value") is True else "false",
            )
            if selected is None:
                return
            if await save_special(selected.removeprefix("__").removesuffix("__")):
                return
            value = selected == "true"
        elif isinstance(choices, list) and choices:
            encoded = [(json.dumps(item), str(item)) for item in choices]
            if reset_label is not None:
                encoded.append(("__reset__", reset_label))
            if nullable:
                encoded.append(("__null__", "Set explicit empty value"))
            current = json.dumps(detail.get("value"))
            selected = await self._settings_choice(
                title=setting_label(key),
                text=self._setting_editor_summary(setting, detail),
                values=encoded,
                default=current if any(value == current for value, _label in encoded) else None,
            )
            if selected is None:
                return
            if await save_special(selected.removeprefix("__").removesuffix("__")):
                return
            value = json.loads(selected)
        elif value_type == "string-list":
            current = detail.get("value")
            entries = list(current) if isinstance(current, list) else []
            original = list(entries)
            while True:
                selected = await self._settings_choice(
                    title=setting_label(key),
                    text=f"{len(entries)} entries",
                    values=[("add", "Add entry")]
                    + [(f"entry:{index}", entry) for index, entry in enumerate(entries)]
                    + ([("reset", reset_label)] if reset_label is not None else [])
                    + [("save", "Save list"), ("cancel", "Cancel")],
                )
                if selected in {None, "cancel"}:
                    return
                if selected == "save":
                    if entries == original:
                        return
                    value = entries
                    break
                if selected == "reset":
                    await save_special("reset")
                    return
                if selected == "add":
                    entry = await self._settings_input(
                        title=setting_label(key), text="New list entry"
                    )
                    if entry:
                        entries.append(entry)
                    continue
                index = int(selected.split(":", 1)[1])
                list_action = await self._settings_choice(
                    title=entries[index],
                    text="Choose an action.",
                    values=[
                        ("edit", "Edit"),
                        ("up", "Move earlier"),
                        ("down", "Move later"),
                        ("delete", "Delete"),
                    ],
                )
                if list_action == "edit":
                    replacement = await self._settings_input(
                        title=setting_label(key), text="List entry", default=entries[index]
                    )
                    if replacement:
                        entries[index] = replacement
                elif list_action == "up" and index > 0:
                    entries[index - 1], entries[index] = entries[index], entries[index - 1]
                elif list_action == "down" and index + 1 < len(entries):
                    entries[index + 1], entries[index] = entries[index], entries[index + 1]
                elif list_action == "delete":
                    entries.pop(index)
        elif value_type == "string" and (
            "color" in key
            or (isinstance(validation, dict) and validation.get("pattern") == r"#[0-9a-fA-F]{6}")
        ):
            selected_color = await self._settings_color(
                title=setting_label(key),
                label="Choose a color",
                current=(str(detail["value"]) if detail.get("value") is not None else None),
                reset_label=reset_label,
            )
            if selected_color is None:
                return
            if selected_color == "__reset__":
                await save_special("reset")
                return
            value = selected_color
        elif value_type in {"json", "object"}:
            await self._settings_message(
                title="Structured editor required",
                text=(
                    "This structured setting cannot be edited as raw JSON. Use its dedicated form."
                ),
            )
            return
        else:
            result = await self._settings_input_with_reset(
                title=setting_label(key),
                text=(f"{self._setting_editor_summary(setting, detail)}\nType: {value_type}"),
                default=(
                    "forever"
                    if key.endswith(".recall_retention_days") and detail.get("value") is None
                    else setting_value_text(detail.get("value"), value_type)
                ),
                reset_label=reset_label,
                null_label=(
                    "Keep forever"
                    if key.endswith(".recall_retention_days")
                    else "Set explicit empty value"
                    if nullable
                    else None
                ),
            )
            if result is None:
                return
            action, raw = result
            if await save_special(action):
                return
            if raw is None:
                return
            try:
                value = (
                    None
                    if key.endswith(".recall_retention_days")
                    and raw.strip().casefold() == "forever"
                    else parse_setting_value(raw, value_type)
                )
            except ValueError as exc:
                await self._settings_message(title="Invalid value", text=str(exc))
                return
        if str(setting.get("scope")) in {"ui", "ui-type"}:
            targeted = await self._choose_settings_target(setting)
            if targeted is None:
                return
            setting = targeted
        await self._save_settings_value(alias, setting, value, old_value=detail.get("value"))

    @staticmethod
    def _recommended_speaker_accent(base: str, effect: str) -> str:
        if effect == "cylon":
            return "#ff0000"
        if effect == "frost":
            return "#d7ffff"
        derived = derive_bright_color(base)
        if _color_contrast(base, derived) >= 1.35:
            return derived
        return _best_contrast(base, "#000000", "#ffffff")

    @classmethod
    def _speaker_preview_draft(
        cls,
        rule: Mapping[str, object],
        speaker: str,
        effect: str,
    ) -> dict[str, object]:
        preview = dict(rule)
        preview.update(speaker=speaker, effect=effect)
        if effect == "age_decay":
            preview.pop("color", None)
            preview.setdefault("end_color", "#5f87ff")
            base = str(preview["end_color"])
        else:
            preview.pop("end_color", None)
            preview.setdefault("color", "#180000" if effect == "cylon" else "#5f87ff")
            base = str(preview["color"])
        preview.setdefault("accent_color", cls._recommended_speaker_accent(base, effect))
        return preview

    async def _speaker_rule_form(
        self,
        existing: dict[str, object] | None = None,
    ) -> dict[str, object] | None:
        rule = normalize_speaker_rules([existing])[0] if existing else {}
        speaker = await self._settings_input(
            title="Speaker effect",
            text="Speaker name",
            default=str(rule.get("speaker", "")),
        )
        if speaker is None:
            return None
        effects = sorted(SPEAKER_EFFECT_NAMES)
        effect = await self._settings_choice(
            title="Speaker effect",
            text=(
                f"Choose the effect for {speaker}. Preview colors are high-contrast samples; "
                "choose the saved colors next."
            ),
            values=[(name, name.replace("_", " ").title()) for name in effects],
            default=(str(rule.get("effect")) if rule.get("effect") in effects else None),
            row_preview=lambda selected, elapsed: [
                ("", f"{selected.replace('_', ' ').title():<22} "),
                *self._speaker_rule_preview(
                    self._speaker_preview_draft(rule, speaker, selected), elapsed
                ),
            ],
        )
        if effect is None:
            return None
        rule.update({"speaker": speaker, "effect": effect})
        if effect not in {"comet", "cylon"}:
            rule.pop("trail_width", None)
        if effect != "shimmer":
            rule.pop("period_seconds", None)
        if effect not in {"capitalization_roll", "case_wave"}:
            rule.pop("step_seconds", None)
        color_key = "end_color" if effect == "age_decay" else "color"
        obsolete_color = "color" if color_key == "end_color" else "end_color"
        rule.pop(obsolete_color, None)
        color = await self._settings_color(
            title="Speaker effect",
            label="End color" if effect == "age_decay" else "Base color",
            current=(str(rule[color_key]) if color_key in rule else None),
            default_color=("#180000" if effect == "cylon" else None),
        )
        if color is None:
            return None
        if color:
            rule[color_key] = color
        else:
            rule.pop(color_key, None)
        if effect in {
            "shimmer",
            "capitalization_roll",
            "comet",
            "sparkle",
            "frost",
            "color_pulse",
            "case_wave",
            "cylon",
        }:
            base = str(rule.get(color_key, "#180000" if effect == "cylon" else "#ffffff"))
            recommended_accent = self._recommended_speaker_accent(base, effect)
            accent = await self._settings_color(
                title="Speaker effect",
                label="Accent color",
                current=(str(rule["accent_color"]) if "accent_color" in rule else None),
                default_color=recommended_accent,
                default_label="Recommended high-contrast accent",
            )
            if accent is None:
                return None
            if accent:
                rule["accent_color"] = accent
            else:
                rule["accent_color"] = recommended_accent
        else:
            rule.pop("accent_color", None)
        if effect == "comet":
            duration = await self._settings_input(
                title="Comet effect",
                text="Duration in seconds",
                default=str(rule.get("duration_seconds", 1.2)),
            )
            if duration is None:
                return None
            trail = await self._settings_input(
                title="Comet effect",
                text="Trail width",
                default=str(rule.get("trail_width", 3)),
            )
            if trail is None:
                return None
            try:
                rule["duration_seconds"] = float(duration)
                rule["trail_width"] = float(trail)
            except ValueError:
                await self._settings_message(
                    title="Invalid comet settings",
                    text="Duration and trail width must be numbers.",
                )
                return None
        worlds = await self._settings_multiselect(
            title="Speaker effect",
            text="Limit this rule to worlds. Select none for all worlds.",
            values=[(name, name) for name in self.aliases],
            defaults=[str(item) for item in rule.get("worlds", [])],
        )
        if worlds is None:
            return None
        if worlds:
            rule["worlds"] = worlds
        else:
            rule.pop("worlds", None)
        kinds = await self._settings_multiselect(
            title="Speaker effect",
            text=(
                "The effect targets only the displayed speaker name. Choose when it appears; "
                "select none for every supported line type."
            ),
            values=[
                ("say", "When they say something"),
                ("pose", "When they pose"),
            ],
            defaults=[str(item) for item in rule.get("kinds", [])],
        )
        if kinds is None:
            return None
        if kinds:
            rule["kinds"] = kinds
        else:
            rule.pop("kinds", None)
        try:
            return validate_speaker_rule(rule)
        except ValueError as exc:
            await self._settings_message(title="Invalid speaker rule", text=str(exc))
            return None

    def _speaker_rule_preview(
        self, rule: Mapping[str, object], elapsed_seconds: float
    ) -> StyleAndTextTuples:
        speaker = str(rule.get("speaker") or "Speaker")
        try:
            effect_name = str(rule.get("effect") or "shimmer")
            if effect_name == "cylon":
                base = str(rule.get("color", "#180000"))
                accent = str(rule.get("accent_color", "#ff0000"))
                duration = float(rule.get("duration_seconds", 2.0))
                repeat = float(rule.get("repeat_seconds", 2.0))
                loop = bool(rule.get("loop", True))
                repeat_count = min(20, int(300 // repeat)) if loop else 1
                program = character_sweep(
                    0,
                    len(speaker),
                    base_color=base,
                    head_color=accent,
                    trail_width=float(rule.get("trail_width", 3)),
                    uppercase_head=True,
                    duration_seconds=duration,
                    repeat_seconds=repeat if loop else duration,
                    repeat_count=repeat_count,
                    frames_per_second=float(rule.get("frames_per_second", 20.0)),
                    reduced_motion=PresentationStyle(foreground=accent, bold=True),
                )
                rows = wrap_ansi_text(
                    speaker,
                    max(1, len(speaker)),
                    presentations=(ActiveEffectProgram(program),),
                    elapsed_seconds=elapsed_seconds,
                    animations_enabled=True,
                )
                return [(f"noreverse nobold {style}".strip(), text) for style, text in rows[0]]

            effect = TextEffectKind(effect_name)
            base_value = (
                rule.get("end_color", "#ffffff")
                if effect_name == "age_decay"
                else rule.get("color", "#ffffff")
            )
            base = str(base_value if base_value is not None else "#ffffff")
            accent = str(
                rule.get(
                    "accent_color",
                    "#d7ffff" if effect_name == "frost" else derive_bright_color(base),
                )
            )
            defaults = {
                "shimmer": 1.4,
                "comet": 1.2,
                "sparkle": 1.2,
                "ember": 1.8,
                "frost": 1.6,
                "rainbow_wave": 1.8,
                "color_pulse": 1.2,
                "age_decay": 30.0,
            }
            interval = float(
                rule.get(
                    "period_seconds" if effect_name == "shimmer" else "duration_seconds",
                    defaults.get(effect_name, 1.0),
                )
            )
            repeat = float(rule.get("repeat_seconds", max(10.0, interval + 1)))
            decoration = TextDecoration(
                start=0,
                end=len(speaker),
                effect=effect,
                base_color=base,
                accent_color=accent,
                interval_seconds=interval,
                repeat_seconds=repeat,
                phase_offset_seconds=0,
                loop=bool(rule.get("loop", True)),
                effect_width=max(1, int(float(rule.get("trail_width", 3)))),
            )
            rows = wrap_ansi_text(
                speaker,
                max(1, len(speaker)),
                decorations=(decoration,),
                elapsed_seconds=elapsed_seconds,
                animations_enabled=True,
            )
        except (ArithmeticError, TypeError, ValueError):
            return [("", speaker)]
        return [(f"noreverse nobold {style}".strip(), text) for style, text in rows[0]]

    async def _declarative_item_form(
        self,
        form: dict[str, object],
        existing: dict[str, object] | None = None,
    ) -> dict[str, object] | None:
        item_schema = form.get("item")
        fields = item_schema.get("fields") if isinstance(item_schema, dict) else None
        if not isinstance(fields, list):
            await self._settings_message(
                title="Unsupported form", text="This collection has no bounded field schema."
            )
            return None
        item = dict(existing or {})
        for raw_field in fields:
            if not isinstance(raw_field, dict):
                continue
            key = raw_field.get("key")
            field_type = raw_field.get("type")
            if not isinstance(key, str) or not isinstance(field_type, str):
                continue
            condition = raw_field.get("visible_when")
            if isinstance(condition, dict) and any(
                item.get(condition_key) not in allowed
                for condition_key, allowed in condition.items()
                if isinstance(allowed, list)
            ):
                if raw_field.get("clear_when_hidden", True) is True:
                    item.pop(key, None)
                continue
            label = str(raw_field.get("label", key.replace("_", " ").title()))
            value: object | None
            if field_type == "color":
                value = await self._settings_color(
                    title=str(form.get("label", "Edit item")),
                    label=label,
                    current=(str(item[key]) if key in item else None),
                    default_color=(
                        str(raw_field["default_color"])
                        if isinstance(raw_field.get("default_color"), str)
                        else None
                    ),
                    default_label=str(raw_field.get("default_label", "Use effect default")),
                )
            elif field_type in {"multi-select", "world-multi-select"}:
                choices = (
                    self.aliases
                    if field_type == "world-multi-select"
                    else raw_field.get("choices", [])
                )
                value = await self._settings_multiselect(
                    title=str(form.get("label", "Edit item")),
                    text=label,
                    values=[(str(choice), str(choice)) for choice in choices],
                    defaults=[str(choice) for choice in item.get(key, [])],
                )
            elif field_type == "boolean":
                selected = await self._settings_choice(
                    title=str(form.get("label", "Edit item")),
                    text=label,
                    values=[("true", "On"), ("false", "Off")],
                    default=(
                        "true"
                        if item.get(key) is True
                        else "false"
                        if item.get(key) is False
                        else None
                    ),
                )
                value = None if selected is None else selected == "true"
            elif isinstance(raw_field.get("choices"), list):
                encoded = [(json.dumps(choice), str(choice)) for choice in raw_field["choices"]]
                selected = await self._settings_choice(
                    title=str(form.get("label", "Edit item")),
                    text=label,
                    values=encoded,
                    default=(json.dumps(item[key]) if key in item else None),
                )
                value = None if selected is None else json.loads(selected)
            else:
                raw = await self._settings_input(
                    title=str(form.get("label", "Edit item")),
                    text=label,
                    default=setting_value_text(item.get(key), field_type),
                )
                if raw is None:
                    return None
                value = parse_setting_value(raw, field_type if field_type != "effect" else "string")
            if value is None:
                return None
            if (value == "" or value == []) and raw_field.get("required") is not True:
                item.pop(key, None)
            else:
                item[key] = value
        return item

    async def _edit_structured_collection(
        self,
        alias: str,
        setting: dict[str, object],
        detail: dict[str, object],
        form: dict[str, object],
    ) -> None:
        raw = detail.get("value")
        if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
            await self._settings_message(
                title="Invalid collection", text="The current value is not a list of objects."
            )
            return
        items = [dict(item) for item in raw]
        original = json.dumps(items, sort_keys=True)
        item_schema = form.get("item")
        label_field = (
            str(item_schema.get("label_field", "name")) if isinstance(item_schema, dict) else "name"
        )
        while True:
            selected = await self._settings_choice(
                title=str(form.get("label", setting_label(str(setting["key"])))),
                text=f"{len(items)} items",
                values=[("add", "Add item")]
                + [
                    (f"item:{index}", str(item.get(label_field, f"Item {index + 1}")))
                    for index, item in enumerate(items)
                ]
                + [("save", "Save changes"), ("cancel", "Cancel")],
            )
            if selected in {None, "cancel"}:
                return
            if selected == "save":
                if json.dumps(items, sort_keys=True) != original:
                    await self._save_settings_batch(
                        alias, setting, items, old_value=detail.get("value")
                    )
                return
            if selected == "add":
                item = await self._declarative_item_form(form)
                if item is not None:
                    items.append(item)
                continue
            index = int(selected.split(":", 1)[1])
            operation = await self._settings_choice(
                title=str(items[index].get(label_field, "Item")),
                text="Choose an action.",
                values=[
                    ("edit", "Edit"),
                    ("up", "Move earlier"),
                    ("down", "Move later"),
                    ("delete", "Delete"),
                ],
            )
            if operation == "edit":
                replacement = await self._declarative_item_form(form, items[index])
                if replacement is not None:
                    items[index] = replacement
            elif operation == "up" and index > 0:
                items[index - 1], items[index] = items[index], items[index - 1]
            elif operation == "down" and index + 1 < len(items):
                items[index + 1], items[index] = items[index], items[index + 1]
            elif operation == "delete":
                items.pop(index)

    @staticmethod
    def _plugin_repository_identity(value: object) -> str:
        repository = str(value or "").strip().casefold()
        for prefix in ("https://github.com/", "http://github.com/", "git@github.com:"):
            if repository.startswith(prefix):
                repository = repository[len(prefix) :]
                break
        return repository.removesuffix(".git").strip("/")

    @classmethod
    def _is_official_plugin_source(cls, source: Mapping[str, object]) -> bool:
        current = cls._plugin_repository_identity(source.get("repo"))
        official = cls._plugin_repository_identity(_OFFICIAL_PLUGIN_REPOSITORY)
        return current == official

    @staticmethod
    def _plugin_source_label(source: Mapping[str, object]) -> str:
        repository = str(source.get("repo") or "Unnamed repository")
        policy = str(source.get("policy") or "legacy")
        path = str(source.get("path") or ".")
        suffix = f" · {path}" if path != "." else ""
        return f"{repository} — {policy}{suffix}"

    async def _plugin_source_form(
        self,
        existing: Mapping[str, object] | None = None,
    ) -> dict[str, object] | None:
        source = dict(existing or {})
        repository = await self._settings_input(
            title="Plugin source",
            text="Repository (OWNER/REPO, HTTPS, or SSH URL)",
            default=str(source.get("repo", "")),
        )
        if repository is None:
            return None
        policy = await self._settings_choice(
            title="Plugin source",
            text="Choose how TFR obtains releases from this repository.",
            values=[
                ("stable-auto", "Stable auto — install compatible verified releases"),
                ("stable-notify", "Stable notify — report compatible verified releases"),
                ("pinned", "Pinned — use one exact commit"),
                ("legacy", "Legacy — use a branch, tag, or repository default"),
            ],
            default=str(source.get("policy", "legacy")),
        )
        if policy is None:
            return None
        path = await self._settings_input(
            title="Plugin source",
            text="Repository subdirectory (use . for the repository root)",
            default=str(source.get("path", ".")),
        )
        if path is None:
            return None
        candidate: dict[str, object] = {"repo": repository, "policy": policy, "path": path or "."}
        if policy in {"stable-auto", "stable-notify"}:
            manifest = await self._settings_input(
                title="Plugin source",
                text="HTTPS release manifest URL",
                default=str(source.get("manifest_url", "")),
            )
            if manifest is None:
                return None
            candidate["manifest_url"] = manifest
        elif policy == "pinned":
            reference = await self._settings_input(
                title="Plugin source",
                text="Exact lowercase 40-character commit",
                default=str(source.get("ref", "")),
            )
            if reference is None:
                return None
            candidate["ref"] = reference
        else:
            reference = await self._settings_input(
                title="Plugin source",
                text="Optional branch, tag, or commit (blank uses the repository default)",
                default=str(source.get("ref", "")),
            )
            if reference is None:
                return None
            if reference:
                candidate["ref"] = reference
            auto_update = await self._settings_choice(
                title="Plugin source",
                text="Automatically fast-forward this legacy source when TFR starts?",
                values=[("false", "No"), ("true", "Yes")],
                default="true" if source.get("auto_update") is True else "false",
            )
            if auto_update is None:
                return None
            candidate["auto_update"] = auto_update == "true"
        try:
            return PluginSource.model_validate(candidate).model_dump(mode="json", exclude_none=True)
        except ValueError as exc:
            await self._settings_message(title="Invalid plugin source", text=str(exc))
            return None

    async def _edit_plugin_sources(
        self,
        alias: str,
        setting: dict[str, object],
        detail: dict[str, object],
    ) -> None:
        raw_sources = detail.get("value")
        if not isinstance(raw_sources, list) or any(
            not isinstance(item, dict) for item in raw_sources
        ):
            await self._settings_message(
                title="Plugin sources",
                text="The current plugin sources are not a list of editable entries.",
            )
            return
        sources = [dict(item) for item in raw_sources]
        original = json.dumps(sources, sort_keys=True)
        while True:
            has_official = any(self._is_official_plugin_source(source) for source in sources)
            values: list[tuple[str, str]] = []
            if not has_official:
                values.append(("official", "Add official TFR public plugins (recommended)"))
            values.append(("add", "Add plugin source"))
            values.extend(
                (f"source:{index}", self._plugin_source_label(source))
                for index, source in enumerate(sources)
            )
            if sources:
                values.append(("clear", "Remove all plugin sources"))
            values.extend((("save", "Save changes"), ("cancel", "Cancel")))
            selected = await self._settings_choice(
                title="Plugin sources",
                text=f"{len(sources)} configured sources. Raw JSON editing is disabled.",
                values=values,
            )
            if selected in {None, "cancel"}:
                return
            if selected == "save":
                if json.dumps(sources, sort_keys=True) != original:
                    await self._save_settings_batch(
                        alias, setting, sources, old_value=detail.get("value")
                    )
                return
            if selected == "official":
                official = PluginSource.model_validate(
                    {
                        "repo": _OFFICIAL_PLUGIN_REPOSITORY,
                        "policy": "stable-auto",
                        "manifest_url": _OFFICIAL_PLUGIN_MANIFEST,
                    }
                ).model_dump(mode="json", exclude_none=True)
                sources.append(official)
                continue
            if selected == "add":
                source = await self._plugin_source_form()
                if source is not None:
                    identity = self._plugin_repository_identity(source.get("repo"))
                    if any(
                        self._plugin_repository_identity(item.get("repo")) == identity
                        and str(item.get("path", ".")) == str(source.get("path", "."))
                        for item in sources
                    ):
                        await self._settings_message(
                            title="Plugin source already exists",
                            text=(
                                "Edit the existing repository source instead of adding a duplicate."
                            ),
                        )
                    else:
                        sources.append(source)
                continue
            if selected == "clear":
                if await self._settings_confirm(
                    title="Remove all plugin sources",
                    text=(
                        "No external plugin repositories will remain configured. "
                        "You can add the official TFR public plugins again from this screen."
                    ),
                ):
                    sources.clear()
                continue
            index = int(selected.split(":", 1)[1])
            operation = await self._settings_choice(
                title=self._plugin_source_label(sources[index]),
                text="Choose an action.",
                values=[
                    ("edit", "Edit fields"),
                    ("up", "Move earlier"),
                    ("down", "Move later"),
                    ("delete", "Delete source"),
                ],
            )
            if operation == "edit":
                replacement = await self._plugin_source_form(sources[index])
                if replacement is not None:
                    sources[index] = replacement
            elif operation == "up" and index > 0:
                sources[index - 1], sources[index] = sources[index], sources[index - 1]
            elif operation == "down" and index + 1 < len(sources):
                sources[index + 1], sources[index] = sources[index], sources[index + 1]
            elif operation == "delete":
                sources.pop(index)

    async def _edit_speaker_rules(
        self,
        alias: str,
        setting: dict[str, object],
        detail: dict[str, object],
    ) -> None:
        raw_rules = detail.get("value")
        if not isinstance(raw_rules, list) or any(not isinstance(item, dict) for item in raw_rules):
            await self._settings_message(
                title="Speaker effects",
                text="The current speaker rules are not a list of editable objects.",
            )
            return
        rules = [dict(item) for item in raw_rules]

        def editor_label(rule: dict[str, object]) -> str:
            try:
                return speaker_rule_label(validate_speaker_rule(rule))
            except ValueError as exc:
                speaker = str(rule.get("speaker") or "Unnamed speaker")
                return f"{speaker} — Invalid: {exc}"

        def list_label(rule: dict[str, object]) -> object:
            label = editor_label(rule)
            color = (
                rule.get("end_color") if rule.get("effect") == "age_decay" else rule.get("color")
            )
            if isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                return [("", f"{label}  "), (f"fg:{color} bg:{color}", "██")]
            return label

        def highlighted_preview(selected: str, elapsed: float) -> object:
            if not selected.startswith("rule:"):
                return next((label for value, label in values if value == selected), selected)
            rule = rules[int(selected.split(":", 1)[1])]
            try:
                validate_speaker_rule(rule)
            except ValueError:
                return list_label(rule)
            speaker = str(rule.get("speaker") or "Unnamed speaker")
            label = editor_label(rule)
            suffix = label[len(speaker) :]
            color = (
                rule.get("end_color") if rule.get("effect") == "age_decay" else rule.get("color")
            )
            output: StyleAndTextTuples = [
                *self._speaker_rule_preview(rule, elapsed),
                ("", f"{suffix}  "),
            ]
            if isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                output.append((f"fg:{color} bg:{color}", "██"))
            return output

        original = json.dumps(rules, sort_keys=True)
        plugin_status = "unknown"
        if self.service_runtime is not None and hasattr(self.service_runtime, "plugins_catalog"):
            catalog = await self.service_runtime.plugins_catalog("available")
            plugin = next((item for item in catalog if item.get("name") == "speaker_effects"), None)
            if isinstance(plugin, dict):
                plugin_status = (
                    "loaded"
                    if plugin.get("loaded")
                    else "failed"
                    if plugin.get("failed")
                    else "disabled"
                )
        while True:
            values = [("add", "Add speaker rule")]
            values.extend((f"rule:{index}", list_label(rule)) for index, rule in enumerate(rules))
            values.extend((("save", "Save changes"), ("cancel", "Cancel")))
            selected = await self._settings_choice(
                title="Speaker effects",
                text=(
                    f"Plugin: {plugin_status}\n"
                    f"{len(rules)} configured rule{'s' if len(rules) != 1 else ''}"
                ),
                values=values,
                row_preview=highlighted_preview,
            )
            if selected in {None, "cancel"}:
                return
            if selected == "save":
                if json.dumps(rules, sort_keys=True) == original:
                    return
                try:
                    rules = speaker_rules(rules)
                except ValueError as exc:
                    await self._settings_message(title="Cannot save speaker effects", text=str(exc))
                    continue
                if await self._save_settings_batch(
                    alias, setting, rules, old_value=detail.get("value")
                ):
                    self.add_command_report(
                        alias,
                        "/config",
                        "Speaker effects saved. Preview a configured speaker with "
                        "/effects and /testspeaker NAME.",
                    )
                return
            if selected == "add":
                rule = await self._speaker_rule_form()
                if rule is not None:
                    rules.append(rule)
                continue
            index = int(selected.split(":", 1)[1])
            operation = await self._settings_choice(
                title=editor_label(rules[index]),
                text="Choose an action.",
                values=[
                    ("edit", "Edit rule"),
                    ("up", "Move earlier"),
                    ("down", "Move later"),
                    ("delete", "Delete rule"),
                ],
            )
            if operation == "edit":
                replacement = await self._speaker_rule_form(rules[index])
                if replacement is not None:
                    rules[index] = replacement
            elif operation == "delete" and await self._settings_confirm(
                title="Delete speaker rule",
                text=f"Delete {speaker_rule_label(rules[index])}?",
            ):
                rules.pop(index)
            elif operation == "up" and index > 0:
                rules[index - 1], rules[index] = rules[index], rules[index - 1]
            elif operation == "down" and index + 1 < len(rules):
                rules[index + 1], rules[index] = rules[index], rules[index + 1]

    async def _open_setting_editor(self, alias: str, setting: dict[str, object]) -> None:
        key = str(setting["key"])
        runtime = self.service_runtime
        if runtime is None:
            raise RuntimeError("settings are unavailable without an attached Gateway")
        detail = await runtime.config_show(key)
        form = setting.get("form")
        if isinstance(form, dict) and form.get("schema_version", 1) != 1:
            form = None
        if key == "plugins.enabled":
            await self._edit_enabled_plugins(alias, setting, detail)
        elif key == "plugins.sources":
            await self._edit_plugin_sources(alias, setting, detail)
        elif isinstance(form, dict) and form.get("editor") == "speaker-rules":
            await self._edit_speaker_rules(alias, setting, detail)
        elif isinstance(form, dict) and form.get("editor") == "collection":
            await self._edit_structured_collection(alias, setting, detail, form)
        else:
            await self._edit_generic_setting(alias, setting, detail)

    async def _edit_enabled_plugins(
        self,
        alias: str,
        setting: dict[str, object],
        detail: dict[str, object],
    ) -> None:
        runtime = self.service_runtime
        if runtime is None or not hasattr(runtime, "plugins_catalog"):
            await self._settings_message(
                title="Manage plugins", text="The Gateway plugin catalog is unavailable."
            )
            return
        catalog = await runtime.plugins_catalog("available")
        current_value = detail.get("value")
        current = [str(item) for item in current_value] if isinstance(current_value, list) else []
        by_name = {str(item.get("name")): item for item in catalog if isinstance(item, dict)}
        names = sorted(set(by_name) | set(current), key=str.casefold)
        values = []
        for name in names:
            plugin = by_name.get(name)
            status = (
                "failed"
                if plugin and plugin.get("failed")
                else "available"
                if plugin
                else "enabled but unavailable"
            )
            values.append((name, f"{name} · {status}"))
        selected = await self._settings_multiselect(
            title="Manage plugins",
            text="Select the plugins to enable. Newly discovered plugins start unchecked.",
            values=values,
            defaults=current,
            apply_text="Apply",
        )
        if selected is None or selected == current:
            return
        await self._save_settings_value(
            alias,
            setting,
            selected,
            old_value=current,
        )

    async def _remove_world_from_settings(self, alias: str) -> bool:
        runtime = self.service_runtime
        if runtime is None:
            return False
        world = await self._settings_choice(
            title="Remove world",
            text="Choose a configured world to remove.",
            values=[(name, name) for name in sorted(self.aliases, key=str.casefold)],
        )
        if world is None:
            return False
        preview = await runtime.config_world_remove(world)
        agents = preview.get("agents")
        if isinstance(agents, list) and agents:
            await self._settings_message(
                title="Cannot remove world",
                text=f"{world} is used by agents: {', '.join(agents)}.",
            )
            return False
        last_world = ""
        if preview["remaining_worlds"] == 0:
            last_world = "\nThe terminal UI requires a configured world to reconnect."
        if not await self._settings_confirm(
            title="Remove world",
            text=(
                f"Remove {world} ({preview['state']})? The Gateway will restart.\n"
                "Existing logs and recall data are kept."
                f"{last_world}"
            ),
        ):
            return False
        result = await runtime.config_world_remove(
            world, expected_revision=int(str(preview["revision"]))
        )
        next_step = "Use /reload after the Gateway restarts to refresh the world list."
        if result["remaining_worlds"] == 0:
            next_step = "The Gateway is restarting with no configured worlds."
        self.add_command_report(
            alias,
            "/config",
            f"Removed {world} at revision {result['revision']}. {next_step}",
        )
        return True

    async def _open_settings_menu(self, alias: str) -> None:
        if self.service_runtime is None:
            self.add_notice(alias, "Settings are available only in an attached UI")
            return
        raw_settings = await self.service_runtime.config_list(None)
        settings = editable_settings(raw_settings, worlds=self.aliases)
        if not settings:
            self.add_notice(alias, "No editable settings are available")
            return
        last_operation: str | None = None
        last_category: str | None = None
        last_setting: dict[str, str] = {}
        last_search_setting: str | None = None
        operations: list[tuple[str, object]] = [
            ("browse", "Browse categories"),
            ("search", "Search settings"),
            ("undo", "Undo latest change"),
        ]
        if hasattr(self.service_runtime, "config_migration_preview"):
            operations.append(("migrate", "Resolve legacy configuration migration"))
        while True:
            operation = await self._settings_choice(
                title="TFR Settings",
                text="Manage Gateway configuration.",
                values=operations,
                default=last_operation,
            )
            if operation is None:
                return
            last_operation = operation
            if operation == "migrate":
                await self._handle_config_command(alias, ["migrate", "resolve"])
                return
            if operation == "undo":
                status = await self.service_runtime.config_status()
                preview = await self.service_runtime.config_undo(
                    expected_revision=int(status["revision"]), confirm=False
                )
                if await self._settings_confirm(
                    title="Undo latest change",
                    text=(
                        f"Undo {preview.get('key', 'the latest configuration change')}?\n"
                        f"Required action: {preview.get('restart', 'live')}"
                    ),
                ):
                    result = await self.service_runtime.config_undo(
                        expected_revision=int(status["revision"]), confirm=True
                    )
                    self.add_command_report(
                        alias,
                        "/config",
                        f"Undid the latest change at revision {result.get('revision')}.",
                    )
                continue
            candidates = settings
            if operation == "search":
                while True:
                    query = await self._settings_input(
                        title="Search settings",
                        text="Search by key, label, category, scope, or plugin.",
                    )
                    if query is None:
                        break
                    normalized = query.casefold().strip()
                    candidates = [
                        item
                        for item in settings
                        if normalized
                        in " ".join(
                            (
                                str(item.get("key", "")),
                                setting_label(str(item.get("key", ""))),
                                setting_category(item),
                                str(item.get("scope", "")),
                                str(item.get("description", "")),
                                str(
                                    item.get("form", {}).get("description", "")
                                    if isinstance(item.get("form"), dict)
                                    else ""
                                ),
                            )
                        ).casefold()
                    ]
                    if not candidates:
                        await self._settings_message(
                            title="Search settings",
                            text=f"No editable settings match {query!r}.",
                        )
                        continue
                    while True:
                        key = await self._settings_choice(
                            title="Search results",
                            text=f"{len(candidates)} matching settings. Choose one to edit.",
                            values=[
                                (
                                    str(item["key"]),
                                    f"{setting_category(item)} · {setting_label(str(item['key']))}",
                                )
                                for item in candidates
                            ],
                            default=last_search_setting,
                        )
                        if key is None:
                            break
                        last_search_setting = key
                        setting = next(item for item in candidates if item["key"] == key)
                        await self._open_setting_editor(alias, setting)
                continue
            categories = sorted({setting_category(item) for item in settings})
            while True:
                category = await self._settings_choice(
                    title="TFR Settings",
                    text="Choose a category. Scope and target are selected automatically.",
                    values=[(name, name) for name in categories],
                    default=last_category,
                )
                if category is None:
                    break
                last_category = category
                choices = [item for item in settings if setting_category(item) == category]
                world_actions = (
                    [("__remove_world__", "Remove world")]
                    if category == "Worlds" and hasattr(self.service_runtime, "config_world_remove")
                    else []
                )
                if len(choices) == 1 and not world_actions:
                    key = str(choices[0]["key"])
                    last_setting[category] = key
                    await self._open_setting_editor(alias, choices[0])
                    continue
                while True:
                    key = await self._settings_choice(
                        title=category,
                        text="Choose a setting.",
                        values=[
                            (str(item["key"]), setting_label(str(item["key"]))) for item in choices
                        ]
                        + world_actions
                        + (
                            [
                                ("__test_notifications__", "Send test notification"),
                                ("__reset_notifications__", "Reset to defaults"),
                            ]
                            if category == "Notifications"
                            else []
                        ),
                        default=last_setting.get(category),
                    )
                    if key is None:
                        break
                    if key == "__remove_world__":
                        if await self._remove_world_from_settings(alias):
                            return
                        continue
                    if key == "__test_notifications__":
                        await self._test_notification()
                        continue
                    if key == "__reset_notifications__":
                        await self._reset_notification_settings(alias, settings)
                        continue
                    last_setting[category] = key
                    setting = next(item for item in choices if item["key"] == key)
                    await self._open_setting_editor(alias, setting)

    async def _handle_config_command(self, alias: str, parameters: list[str]) -> None:
        action = parameters[0].casefold() if parameters else ""
        valid_summary = action == "summary" and len(parameters) == 1
        valid_status = action == "status" and len(parameters) == 1
        valid_list = action == "list" and len(parameters) <= 2
        valid_show = action == "show" and (
            len(parameters) == 2 or (len(parameters) == 4 and parameters[2].casefold() == "--ui")
        )
        valid_set = action == "set" and len(parameters) >= 3
        valid_reset = action == "reset" and len(parameters) >= 2
        valid_changes = action == "changes" and len(parameters) <= 2
        valid_undo = action == "undo" and len(parameters) <= 2
        valid_migrate = action == "migrate"
        valid_migration_status = action == "migration-status" and len(parameters) == 1
        valid_rollback_migration = action == "rollback-migration" and len(parameters) <= 2
        valid_export = action == "export" and 2 <= len(parameters) <= 3
        valid_import = action == "import" and 2 <= len(parameters) <= 3
        valid_import_status = action == "import-status" and len(parameters) == 1
        valid_rollback_import = action == "rollback-import" and len(parameters) <= 2
        valid_ui_profiles = action == "ui-profiles" and len(parameters) == 1
        valid_claim_profile = action == "claim-ui-profile" and 2 <= len(parameters) <= 3
        valid_remove_profile = action == "remove-ui-profile" and 2 <= len(parameters) <= 3
        if parameters and not (
            valid_status
            or valid_summary
            or valid_list
            or valid_show
            or valid_set
            or valid_reset
            or valid_changes
            or valid_undo
            or valid_migrate
            or valid_migration_status
            or valid_rollback_migration
            or valid_export
            or valid_import
            or valid_import_status
            or valid_rollback_import
            or valid_ui_profiles
            or valid_claim_profile
            or valid_remove_profile
        ):
            self.add_notice(alias, command_usage("config"))
            return
        if self.service_runtime is None:
            self.add_notice(alias, "Configuration inventory is available only in an attached UI")
            return
        try:
            if not parameters:
                await self._open_settings_menu(alias)
                return
            if valid_export:
                include_secrets = len(parameters) == 3 and parameters[2] == "--include-secrets"
                if len(parameters) == 3 and not include_secrets:
                    raise ValueError("export accepts only --include-secrets")
                if include_secrets:
                    raise ValueError(
                        "complete private recovery exports include Gateway world logs and must "
                        "run on the Gateway host: tfr config export PATH --include-secrets"
                    )
                document = await self.service_runtime.config_export(
                    include_secrets=include_secrets,
                    confirm=include_secrets,
                )
                write_configuration_archive(Path(parameters[1]), document)
                secrets_section = document.get("secrets", {})
                omitted = (
                    secrets_section.get("omitted_keys", [])
                    if isinstance(secrets_section, dict)
                    else []
                )
                self.add_notice(
                    alias,
                    f"Configuration exported to {parameters[1]}. "
                    + (
                        "WARNING: the private file contains plaintext secrets."
                        if include_secrets
                        else f"Omitted {len(omitted)} secret key(s)."
                    ),
                )
                return
            if valid_import:
                document = read_configuration_archive(Path(parameters[1]))
                preview = await self.service_runtime.config_import_preview(document)
                apply = len(parameters) == 3 and parameters[2].casefold() == "confirm"
                if len(parameters) == 3 and not apply:
                    raise ValueError("confirm an import with: /config import PATH confirm")
                if not apply:
                    self.add_notice(
                        alias,
                        f"Import preview: {preview.get('change_count', 0)} change(s), "
                        f"{len(preview.get('pending_profiles', []))} pending UI profile(s), "
                        f"{len(preview.get('missing_secret_keys', []))} missing secret(s). "
                        f"Required action: {preview.get('restart', 'live')}. "
                        f"Apply with: /config import {shlex.quote(parameters[1])} confirm",
                    )
                    return
                result = await self.service_runtime.config_import_apply(
                    document,
                    expected_revision=int(preview["base_revision"]),
                    expected_digest=str(preview["digest"]),
                    confirm=True,
                )
                self.add_notice(
                    alias,
                    f"Configuration imported at revision {result.get('revision')}; "
                    f"pending UI profiles: {len(result.get('pending_profiles', []))}."
                    + (" Gateway is restarting." if result.get("restarting") else ""),
                )
                return
            if valid_import_status:
                status = await self.service_runtime.config_import_status()
                self.add_notice(
                    alias,
                    f"Import status — revision {status.get('revision')}; rollback "
                    f"{'available' if status.get('rollback_safe') else 'unavailable'}; "
                    f"pending UI profiles: {len(status.get('pending_profiles', []))}.",
                )
                return
            if valid_rollback_import:
                status = await self.service_runtime.config_import_status()
                confirm = len(parameters) == 2 and parameters[1].casefold() == "confirm"
                result = await self.service_runtime.config_import_rollback(
                    expected_revision=int(status["revision"]), confirm=confirm
                )
                if not confirm:
                    self.add_notice(
                        alias,
                        "Roll back the latest import with: /config rollback-import confirm",
                    )
                else:
                    self.add_notice(
                        alias, f"Import rolled back at revision {result.get('revision')}."
                    )
                return
            if valid_ui_profiles:
                result = await self.service_runtime.config_ui_profiles()
                lines = [f"UI configuration profiles — revision {result.get('revision')}"]
                for profile in result.get("profiles", []):
                    if isinstance(profile, dict):
                        state = (
                            "pending"
                            if profile.get("pending")
                            else "claimed"
                            if profile.get("claimed")
                            else "dead"
                        )
                        lines.append(
                            f"  {profile.get('display_name') or '(unnamed)'} · "
                            f"{profile.get('profile_id')} · "
                            f"{profile.get('settings')} settings · {state}"
                        )
                self.add_notice(alias, "\n".join(lines))
                return
            if valid_claim_profile:
                confirm = len(parameters) == 3 and parameters[2].casefold() == "confirm"
                result = await self.service_runtime.config_ui_profile_claim(
                    parameters[1], confirm=confirm
                )
                self.add_notice(
                    alias,
                    (
                        f"UI settings restored from {result.get('display_name') or parameters[1]}."
                        if confirm
                        else f"Confirm with: /config claim-ui-profile {parameters[1]} confirm"
                    ),
                )
                return
            if valid_remove_profile:
                confirm = len(parameters) == 3 and parameters[2].casefold() == "confirm"
                profiles = await self.service_runtime.config_ui_profiles()
                result = await self.service_runtime.config_ui_profile_remove(
                    parameters[1],
                    expected_revision=int(profiles["revision"]),
                    confirm=confirm,
                )
                self.add_notice(
                    alias,
                    (
                        f"Removed UI configuration profile {parameters[1]}."
                        if confirm
                        else f"Confirm with: /config remove-ui-profile {parameters[1]} confirm"
                    ),
                )
                return
            if valid_migration_status:
                status = await self.service_runtime.config_migration_status()
                lines = [
                    f"Migration status — Gateway revision {status.get('revision')}",
                    f"  proposals: {status.get('proposal_count', 0)}",
                    f"  applied revision: {status.get('applied_revision') or 'none'}",
                ]
                for proposal in status.get("proposals", []):
                    if isinstance(proposal, dict):
                        lines.append(
                            f"  {proposal.get('ui_name')} at r{proposal.get('base_revision')} "
                            f"({len(proposal.get('settings', []))} settings)"
                        )
                self.add_notice(alias, "\n".join(lines))
                return
            if valid_rollback_migration:
                confirm = len(parameters) == 2 and parameters[1].casefold() == "confirm"
                status = await self.service_runtime.config_migration_status()
                if not confirm:
                    self.add_notice(
                        alias,
                        "Roll back the applied migration? Confirm with: "
                        "/config rollback-migration confirm",
                    )
                    return
                result = await self.service_runtime.config_migration_rollback(
                    expected_revision=int(status["revision"]), confirm=True
                )
                self.add_notice(
                    alias, f"Migration rolled back at revision {result.get('revision')}."
                )
                return
            if valid_migrate:
                subcommand = parameters[1].casefold() if len(parameters) > 1 else "submit"
                choices = getattr(self, "_migration_choices", {})
                if subcommand == "submit" and len(parameters) in {1, 2}:
                    preview = await self.service_runtime.config_migrate()
                elif subcommand in {"preview", "resolve"} and len(parameters) == 2:
                    preview = await self.service_runtime.config_migration_preview(choices)
                elif subcommand == "choose" and len(parameters) >= 4:
                    choices[parameters[2]] = " ".join(parameters[3:])
                    self._migration_choices = choices
                    preview = await self.service_runtime.config_migration_preview(choices)
                elif subcommand == "skip" and len(parameters) == 3:
                    choices[parameters[2]] = "skip"
                    self._migration_choices = choices
                    preview = await self.service_runtime.config_migration_preview(choices)
                elif subcommand == "rename" and len(parameters) == 5:
                    choices[parameters[2]] = f"rename:{parameters[3]}:{parameters[4]}"
                    self._migration_choices = choices
                    preview = await self.service_runtime.config_migration_preview(choices)
                elif subcommand == "apply" and parameters in (
                    ["migrate", "apply"],
                    ["migrate", "apply", "confirm"],
                ):
                    status = await self.service_runtime.config_status()
                    result = await self.service_runtime.config_migration_apply(
                        expected_revision=int(status["revision"]),
                        choices=choices,
                        confirm=True,
                    )
                    self.add_notice(
                        alias,
                        f"Migration applied atomically at revision {result.get('revision')}. "
                        + (
                            "Gateway restart requested automatically; reconnecting."
                            if result.get("restarting") is True
                            else f"Required action: "
                            f"{self._settings_action_text(result.get('restart', 'live'))}. "
                            "Clients will report convergence through /config status."
                        )
                        + (
                            f" Local legacy configuration was preserved because cleanup failed: "
                            f"{result['local_cleanup_error']}"
                            if result.get("local_cleanup_error")
                            else ""
                        ),
                    )
                    return
                else:
                    self.add_notice(
                        alias,
                        "Usage: /config migrate [submit|preview|resolve|choose KEY UI|skip KEY|"
                        "rename KEY UI NEW-NAME|"
                        "apply]",
                    )
                    return
                while conflicts := [
                    item for item in preview.get("conflicts", []) if isinstance(item, dict)
                ]:
                    conflict = conflicts[0]
                    key = str(conflict.get("key"))
                    title = f"{setting_label(key)} ({key})"
                    message = (
                        f"Migration needs a decision ({len(conflicts)} remaining). Nothing changed."
                    )
                    options: list[tuple[str, object]] = []
                    for candidate in conflict.get("candidates", []):
                        if not isinstance(candidate, dict):
                            continue
                        name = str(candidate.get("ui_name"))
                        summary = self._migration_value_summary(key, candidate.get("value"))
                        options.append((str(candidate.get("ui_id") or name), f"{name}: {summary}"))
                    if subcommand != "resolve":
                        self.add_notice(
                            alias,
                            "\n".join(
                                [
                                    message,
                                    "",
                                    title,
                                    *(f"  {label}" for _, label in options),
                                    "Choose with your keyboard: /config migrate resolve",
                                    f"Keep unchanged: /config migrate skip {key}",
                                ]
                            ),
                        )
                        return
                    selection = await self._settings_choice(
                        title="Resolve configuration migration",
                        text=f"{message}\n{title}",
                        values=[("skip", "Keep unchanged"), *options],
                        default="skip",
                    )
                    if selection is None:
                        return
                    proposed_choices = {**choices, key: selection}
                    preview = await self.service_runtime.config_migration_preview(proposed_choices)
                    if conflict in preview.get("conflicts", []):
                        raise ValueError(f"the selected source did not resolve {key}; try again")
                    choices = self._migration_choices = proposed_choices
                problems = [
                    item
                    for item in preview.get("skipped", [])
                    if isinstance(item, dict)
                    and (
                        str(item.get("reason", "")).startswith("unrecognized setting")
                        or str(item.get("reason", "")).startswith("secure storage")
                    )
                ]
                lines = [
                    f"Migration ready: {len(preview.get('accepted', []))} settings "
                    "will be imported.",
                ]
                if problems:
                    lines.append(f"Could not import {len(problems)} settings:")
                    lines.extend(f"  {item.get('key')}: {item.get('reason')}" for item in problems)
                lines.extend(
                    [
                        f"Required action: "
                        f"{self._settings_action_text(preview.get('restart', 'live'))}",
                        "Apply: /config migrate apply",
                    ]
                )
                self.add_notice(alias, "\n".join(lines))
                return
            if valid_changes:
                limit = int(parameters[1]) if len(parameters) == 2 else 50
                history = await self.service_runtime.config_changes(limit)
                lines = [f"Gateway configuration changes — revision {history['revision']}"]
                for change in history.get("changes", []):
                    if isinstance(change, dict):
                        lines.append(
                            f"  r{change.get('revision')} {change.get('operation')} "
                            f"{change.get('key')} [{change.get('scope')}] by "
                            f"{change.get('actor_ui_name')} — {change.get('restart')}"
                        )
                if len(lines) == 1:
                    lines.append("  none")
                self.add_notice(alias, "\n".join(lines))
                return
            if valid_undo:
                confirm = len(parameters) == 2 and parameters[1].casefold() == "confirm"
                status = await self.service_runtime.config_status()
                result = await self.service_runtime.config_undo(
                    expected_revision=int(status["revision"]),
                    confirm=confirm,
                )
                if result.get("requires_confirmation") is True:
                    self.add_notice(
                        alias,
                        "Undo the latest Gateway configuration change?\n"
                        "Confirm with: /config undo confirm",
                    )
                else:
                    self.add_notice(
                        alias,
                        f"Undid {result.get('key')} at revision {result.get('revision')}; "
                        f"action: {result.get('restart')}",
                    )
                return
            if valid_set or valid_reset:
                key = parameters[1]
                value: object = None
                option_start = 2
                if valid_set:
                    raw_value = parameters[2]
                    option_start = 3
                    try:
                        value = json.loads(raw_value)
                    except json.JSONDecodeError:
                        value = raw_value
                options = parameters[option_start:]
                scope: str | None = None
                target: str | None = None
                confirm = False
                index = 0
                while index < len(options):
                    option = options[index].casefold()
                    if option == "--confirm":
                        confirm = True
                        index += 1
                        continue
                    if option in {"--scope", "--ui", "--target"} and index + 1 < len(options):
                        argument = options[index + 1]
                        if option == "--scope":
                            scope = argument.casefold()
                        elif option == "--ui":
                            scope, target = "ui", argument
                        else:
                            target = argument
                        index += 2
                        continue
                    raise ValueError(f"invalid configuration option: {options[index]}")
                descriptor = await self.service_runtime.config_show(key)
                if scope is None:
                    scope = str(descriptor["scope"])
                    scope = {"ui-type": "ui", "bootstrap": "gateway"}.get(scope, scope)
                if target is None and scope == "world" and key.startswith("worlds."):
                    target = key.split(".", 2)[1]
                if target is None and scope == "plugin" and key.startswith("plugins.config."):
                    target = key.split(".", 3)[2]
                status = await self.service_runtime.config_status()
                result = await self.service_runtime.config_mutate(
                    "set" if valid_set else "reset",
                    key,
                    value=value,
                    scope=scope,
                    target=target,
                    expected_revision=int(status["revision"]),
                    confirm=confirm,
                )
                if result.get("requires_confirmation") is True:
                    command = shlex.join(["/config", *parameters, "--confirm"])
                    self.add_notice(
                        alias,
                        f"Proposed {result.get('operation')} for {key}; "
                        f"required action: {result.get('restart')}.\nConfirm with: {command}",
                    )
                else:
                    self.add_notice(
                        alias,
                        f"Saved {key} at revision {result.get('revision')}; "
                        + (
                            "Gateway restart requested automatically; reconnecting."
                            if result.get("restarting") is True
                            else f"required action: {result.get('restart')}"
                        )
                        + (f"\nWarning: {result['warning']}" if result.get("warning") else ""),
                    )
                return
            if valid_status:
                status = await self.service_runtime.config_status()
                counts = status.get("counts", {})
                lines = [
                    f"Configuration convergence — revision {status.get('revision', 'unknown')}",
                    "  "
                    + "; ".join(
                        f"{state}: {counts.get(state, 0)}"
                        for state in ("current", "behind", "ahead", "unreported")
                    ),
                ]
                for ui in status.get("uis", []):
                    if not isinstance(ui, dict):
                        continue
                    applied = ui.get("applied_revision")
                    applied_text = "not reported" if applied is None else str(applied)
                    lines.append(
                        f"  {ui.get('display_name', 'unknown')} "
                        f"[{ui.get('client_type', 'unknown')}]: "
                        f"{ui.get('convergence', 'unknown')} (applied {applied_text})"
                    )
                self.add_notice(alias, "\n".join(lines))
                return
            if valid_list:
                filter_value = parameters[1] if len(parameters) == 2 else None
                settings = await self.service_runtime.config_list(filter_value)
                lines = [
                    "Configuration settings"
                    + (f" — {filter_value}" if filter_value is not None else "")
                ]
                for setting in settings:
                    flags = [str(setting.get("scope", "unknown"))]
                    if setting.get("sensitive") is True:
                        flags.append("sensitive")
                    restart = setting.get("restart")
                    if restart != "live":
                        flags.append(str(restart))
                    lines.append(
                        f"  {setting.get('key', 'unknown')} "
                        f"({setting.get('type', 'unknown')}; {', '.join(flags)})"
                    )
                self.add_notice(alias, "\n".join(lines))
                return
            if valid_show:
                ui_name = parameters[3] if len(parameters) == 4 else None
                setting = await self.service_runtime.config_show(parameters[1], ui=ui_name)
                consumers = ", ".join(str(item) for item in setting.get("consumers", []))
                value_text = (
                    "<redacted>"
                    if setting.get("sensitive") is True
                    else "<unset>"
                    if setting.get("source") == "unset"
                    else repr(setting.get("value"))
                )
                ui_value = setting.get("ui")
                ui_text = (
                    f"\n  UI: {ui_value.get('name')} ({ui_value.get('id')})"
                    if isinstance(ui_value, dict)
                    else ""
                )
                self.add_notice(
                    alias,
                    f"Configuration: {setting.get('key')}\n"
                    f"  Value: {value_text}\n"
                    f"  Source: {setting.get('source')} "
                    f"({setting.get('source_detail')})\n"
                    f"  Type: {setting.get('type')}; scope: {setting.get('scope')}\n"
                    f"  Consumers: {consumers or 'none'}\n"
                    f"  Restart: {setting.get('restart')}"
                    f"{ui_text}",
                )
                return
            if not valid_summary:
                return
            summary = await self.service_runtime.config_summary()
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            context = {
                "migrate": "Configuration migration failed",
                "set": "Could not save configuration",
                "reset": "Could not reset configuration",
            }.get(action, "Configuration inventory failed")
            self.add_notice(alias, f"{context}: {exc}")
            return
        sources = summary.get("sources", {})
        scopes = summary.get("scopes", {})
        source_text = ", ".join(f"{name}: {count}" for name, count in sources.items())
        scope_text = ", ".join(f"{name}: {count}" for name, count in scopes.items())
        self.add_notice(
            alias,
            "Gateway configuration inventory\n"
            f"  Settings: {summary.get('setting_count', 'unknown')} "
            f"(+ {summary.get('template_count', 'unknown')} dynamic templates)\n"
            f"  Sensitive: {summary.get('sensitive_count', 'unknown')}; "
            f"required but unset: {summary.get('unset_required_count', 'unknown')}\n"
            f"  Sources: {source_text or 'none'}\n"
            f"  Scopes: {scope_text or 'none'}",
        )

    async def _handle_ui_command(self, alias: str, parameters: list[str]) -> None:
        if self.service_runtime is None:
            self.add_notice(alias, "UI inventory is available only in an attached UI")
            return
        action = parameters[0].casefold() if parameters else ""
        try:
            if action == "list" and len(parameters) == 1:
                records = await self.service_runtime.list_uis()
            elif action == "pair" and len(parameters) == 1:
                invitation = await self.service_runtime.create_ui_pairing()
                self.add_notice(
                    alias,
                    "Pair a new remote UI\n"
                    "  On the new machine, run setup-tfr and select Remote UI.\n"
                    "  Paste this single-use code when prompted:\n\n"
                    f"{invitation['code']}\n\n"
                    f"Expires: {invitation['expires_at']} (30 minutes after creation)",
                )
                return
            elif action == "show" and len(parameters) >= 2:
                record = await self.service_runtime.show_ui(" ".join(parameters[1:]))
                self.add_notice(alias, self._ui_record_text(record))
                return
            elif action == "rename" and len(parameters) == 2:
                record = await self.service_runtime.rename_ui(parameters[1])
                self.add_notice(alias, f"Renamed this UI to {record['display_name']}")
                return
            elif action == "rename" and len(parameters) == 3:
                record = await self.service_runtime.rename_other_ui(parameters[1], parameters[2])
                self.add_notice(
                    alias,
                    f"Renamed {parameters[1]} to {record['display_name']}",
                )
                return
            elif action == "forget" and len(parameters) == 2:
                target = parameters[1]
                self.add_notice(
                    alias,
                    f"Forget UI {target!r}? This removes its identity record but does not "
                    "revoke a PWA credential.\n"
                    f"Confirm with: /ui forget {shlex.quote(target)} confirm",
                )
                return
            elif (
                action == "forget"
                and len(parameters) == 3
                and parameters[2].casefold() == "confirm"
            ):
                record = await self.service_runtime.forget_ui(parameters[1], confirm=True)
                self.add_notice(alias, f"Forgot UI {record['display_name']}")
                return
            else:
                self.add_notice(alias, command_usage("ui"))
                return
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, f"UI inventory failed: {exc}")
            return
        if not records:
            self.add_notice(alias, "No Gateway-known UIs")
            return
        lines = ["Gateway-known UIs"]
        for record in records:
            revision = record.get("applied_config_revision")
            revision_text = "not reported" if revision is None else str(revision)
            display_name = record.get("display_name", "unknown")
            client_type = record.get("client_type", "unknown")
            lines.append(
                f"  {display_name}  [{client_type}]\n"
                f"    ID: {record.get('ui_id', 'unknown')}; "
                f"platform: {record.get('platform', 'unknown')}\n"
                f"    last seen: {record.get('last_seen_at', 'unknown')}; "
                f"config revision: {revision_text}"
            )
        self.add_notice(alias, "\n".join(lines))

    @staticmethod
    def _ui_record_text(record: dict[str, object]) -> str:
        versions = record.get("versions")
        version_text = (
            ", ".join(f"{name} {value}" for name, value in versions.items())
            if isinstance(versions, dict) and versions
            else "none reported"
        )
        capabilities = record.get("capabilities")
        capability_text = (
            ", ".join(str(value) for value in capabilities)
            if isinstance(capabilities, list) and capabilities
            else "none reported"
        )
        revision = record.get("applied_config_revision")
        revision_text = "not reported" if revision is None else str(revision)
        return (
            f"UI: {record.get('display_name', 'unknown')}\n"
            f"  ID: {record.get('ui_id', 'unknown')}\n"
            f"  Type: {record.get('client_type', 'unknown')}\n"
            f"  Platform: {record.get('platform', 'unknown')}\n"
            f"  Created: {record.get('created_at', 'unknown')}\n"
            f"  Last seen: {record.get('last_seen_at', 'unknown')}\n"
            f"  Applied config revision: {revision_text}\n"
            f"  Versions: {version_text}\n"
            f"  Capabilities: {capability_text}"
        )

    async def _handle_diagnostics_command(self, alias: str, parameters: list[str]) -> None:
        usage = command_usage("diagnostics")
        if self.service_runtime is None:
            self.add_notice(alias, "Diagnostics are available only in an attached UI")
            return
        diagnostic_categories = {
            "gateway",
            "config",
            "plugins",
            "presentations",
            "notifications",
            "web",
            "updates",
            "agents",
            "connector",
            "recall",
            "releases",
        }
        action = parameters[0].casefold() if parameters else None
        mode = "display"
        query_category: str | None = action
        if action == "copy":
            mode = "copy"
            query_category = parameters[1].casefold() if len(parameters) == 2 else None
            valid = len(parameters) <= 2 and query_category in diagnostic_categories | {None}
        elif action == "export":
            mode = "export"
            query_category = None
            valid = len(parameters) == 2
        elif action == "report":
            mode = "report"
            query_category = None
            valid = len(parameters) == 1
        elif action == "clear":
            mode = "clear"
            query_category = None
            valid = len(parameters) == 1
        else:
            valid = len(parameters) <= 1 and action in diagnostic_categories | {None}
        if not valid:
            self.add_notice(alias, usage)
            return
        try:
            if mode == "clear":
                await self.service_runtime.clear_diagnostics()
                self.add_notice(alias, "Cleared bounded runtime diagnostics")
                return
            if query_category == "recall":
                entries = await self._safe_recall_diagnostic_entries()
            elif query_category == "releases":
                entries = await self._safe_release_diagnostic_entries()
            else:
                entries = await self.service_runtime.diagnostics(query_category)
                if query_category is None:
                    if hasattr(self.service_runtime, "recall_status"):
                        entries.extend(await self._safe_recall_diagnostic_entries())
                    if hasattr(self.service_runtime, "release_status"):
                        entries.extend(await self._safe_release_diagnostic_entries())
            if query_category in {None, "plugins", "presentations"}:
                entries = [
                    *entries,
                    *(
                        entry.as_dict()
                        for entry in self.plugins.diagnostics.entries()
                        if query_category is None
                        or (query_category == "plugins" and entry.component in {"config", "plugin"})
                        or (query_category == "presentations" and entry.component == "presentation")
                    ),
                ]
            entries.sort(key=lambda entry: str(entry.get("timestamp", "")))
            local_status = (
                self.service_runtime.diagnostic_status()
                if hasattr(self.service_runtime, "diagnostic_status")
                else {}
            )
            web_status: dict[str, Any] | None = None
            web_error: str | None = None
            if query_category is None:
                try:
                    web_status = await self.service_runtime.web_status()
                except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
                    web_error = str(exc)
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, self._gateway_operation_error("Diagnostics", exc))
            return
        if not entries and not local_status and web_status is None:
            self.add_notice(alias, "No matching runtime diagnostics")
            return
        report = mode in {"report", "export", "copy"}
        incident_id = str(uuid4()) if report else None
        heading = (
            f"Runtime diagnostics — incident {incident_id}"
            if incident_id
            else (
                f"Runtime diagnostics — {query_category}"
                if query_category
                else "Runtime diagnostics"
            )
        )
        lines = [heading]
        if local_status:
            connected = local_status.get("connected") is True
            lines.extend(
                (
                    f"  Gateway connection: {'healthy' if connected else 'disconnected'}; "
                    "last transition: "
                    f"{local_status.get('seconds_since_transition', 'unknown')}s ago",
                    f"  Gateway ID: {local_status.get('gateway_id', 'unknown')}; "
                    f"config revision: {local_status.get('configuration_revision', 'unknown')}",
                    f"  Restart phase: {local_status.get('restart_phase', 'unknown')}; "
                    f"reconnect attempt: {local_status.get('reconnect_attempt', 0)}",
                    "  World states: "
                    + ", ".join(
                        f"{state}={count}"
                        for state, count in dict(local_status.get("worlds", {})).items()
                    ),
                    "  Automatic update checks: "
                    + (
                        "enabled"
                        if local_status.get("automatic_update_checks") is True
                        else "disabled"
                    ),
                )
            )
            if local_status.get("last_error"):
                lines.append(f"  Last connection error: {local_status['last_error']}")
        if web_status is not None:
            lines.append(
                f"  PWA: {'enabled' if web_status.get('enabled') else 'disabled'}; "
                f"devices: {web_status.get('device_count', 'unknown')}"
            )
        elif web_error is not None:
            lines.append(f"  PWA diagnostics: unavailable — {web_error}")
        if not entries:
            lines.append("  No recent diagnostic entries")
        selected_entries = entries if report else entries[-25:]
        for entry in selected_entries:
            client = str(entry.get("client", "gateway"))
            if entry.get("ui_name"):
                client = f"{client}:{entry['ui_name']}"
            source = f"{client}/{entry.get('component', 'unknown')}"
            lines.append(
                f"  {entry.get('timestamp', 'unknown')}  {entry.get('severity', 'warning')}  "
                f"{source}  {entry.get('code', 'unknown')}\n"
                f"    {entry.get('message', 'No message')}"
            )
            context = ", ".join(
                f"{key}={entry[key]}"
                for key in ("operation", "event_id", "shell_version")
                if entry.get(key) is not None
            )
            if context:
                lines.append(f"    Context: {context}")
        if report:
            lines.extend(
                (
                    "",
                    "Privacy: this report is local and has not been uploaded or transmitted.",
                    "Share it only if you choose to do so.",
                )
            )
        output = "\n".join(lines)
        if mode == "export":
            destination = Path(parameters[1]).expanduser()
            try:
                descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(output + "\n")
            except FileExistsError:
                self.add_notice(alias, f"Diagnostics export already exists: {destination}")
                return
            except OSError as exc:
                self.add_notice(alias, f"Diagnostics export failed: {exc}")
                return
            self.add_notice(
                alias,
                f"Wrote local diagnostics report to {destination}. Nothing was uploaded.",
            )
            return
        if mode == "copy":
            self._copy_selection(output + "\n")
            qualifier = f" {query_category}" if query_category else ""
            self.add_notice(
                alias,
                f"Copied complete{qualifier} diagnostics report to the clipboard "
                f"({len(selected_entries)} entries). Nothing was uploaded.",
            )
            return
        self.add_notice(alias, output)

    async def _handle_update_command(self, alias: str, parameters: list[str]) -> None:
        if parameters not in ([], ["status"], ["check"], ["force"]):
            self.add_notice(alias, command_usage("update"))
            return
        core_enabled = self.update_checker is not None and self.update_checker.config.enabled
        plugins_enabled = (
            self.plugin_update_checker is not None and self.plugin_update_checker.enabled
        )
        channel = (
            self.update_checker.config.channel if self.update_checker is not None else "stable"
        )
        if not core_enabled and not plugins_enabled:
            self.add_notice(alias, f"{channel.title()} update checks are disabled")
            return
        force = parameters == ["force"]
        if force and (
            self.update_checker is None or self.update_checker.config.channel != "candidate"
        ):
            self.add_notice(alias, "/update force is available only on the candidate channel")
            return
        if not parameters or force:
            if not core_enabled:
                self.add_notice(alias, f"{channel.title()} TFR updates are disabled")
                return
            self.add_notice(
                alias,
                f"Checking for {channel} updates on the Gateway and all connected UIs...",
            )
            try:
                if self.service_runtime is not None and hasattr(
                    self.service_runtime, "request_update"
                ):
                    result = await self.service_runtime.request_update(force=force)
                else:
                    core_result = await self.update_checker.check()
                    if core_result.error is not None:
                        raise ValueError(f"cannot check {channel} TFR updates: {core_result.error}")
                    core_available = core_result.available_for(self.update_checker.build)
                    plugin_available = (
                        await self.plugin_update_checker.stable_auto_update_available()
                        if self.plugin_update_checker is not None
                        else False
                    )
                    if not force and not core_available and not plugin_available:
                        result = {"updated": False}
                    else:
                        staged = await stage_managed_update(self.update_checker.config)
                        activate_managed_update(staged.release_id)
                        result = {
                            "updated": True,
                            "version": staged.version,
                            "release_url": staged.release_url,
                        }
                        self.update_restart_requested = True
                        get_app().exit(result=0)
            except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
                self.add_notice(alias, f"Update failed: {exc}")
                return
            if result.get("updated") is False:
                self.add_notice(alias, "TFR and stable-auto plugins are up to date")
            else:
                self.add_notice(
                    alias,
                    f"Update {result.get('version', 'release')} transaction started; "
                    f"connected UIs and the Gateway are preparing. "
                    f"{result.get('release_url', '')}".rstrip(),
                )
            return
        if parameters == ["check"]:
            scope = (
                "TFR and plugin"
                if core_enabled and plugins_enabled
                else "plugin"
                if plugins_enabled
                else "TFR"
            )
            self.add_notice(alias, f"Checking for {channel} {scope} updates...")
            if core_enabled and plugins_enabled:
                result, plugin_results = await asyncio.gather(
                    self.update_checker.check(),
                    self.plugin_update_checker.check(),
                )
            elif core_enabled:
                result = await self.update_checker.check()
                plugin_results = ()
            else:
                result = None
                plugin_results = await self.plugin_update_checker.check()
            if self.plugin_update_checker is not None:
                self.plugin_update_checker.mark_notified(plugin_results)
        else:
            result = self.update_checker.result if self.update_checker is not None else None
            plugin_results = (
                self.plugin_update_checker.results if self.plugin_update_checker is not None else ()
            )
        if result is not None:
            self._show_update_status(result, available_only=False, alias=alias)
        self._show_plugin_update_status(plugin_results, available_only=False, alias=alias)

    def _show_update_status(
        self,
        result: UpdateResult,
        *,
        available_only: bool,
        alias: str | None = None,
    ) -> None:
        target = alias or self.active_alias
        builds = [("UI", self.update_checker.build)] if self.update_checker is not None else []
        if self.gateway_build is not None:
            builds.append(("Gateway", self.gateway_build))
        for label, build in builds:
            if not available_only or result.available_for(build):
                channel = (
                    self.update_checker.config.channel if self.update_checker is not None else None
                )
                self.add_notice(
                    target,
                    format_update_status(label, build, result, channel=channel),
                )

    def _show_plugin_update_status(
        self,
        results: Sequence[PluginUpdateResult],
        *,
        available_only: bool,
        alias: str | None = None,
    ) -> None:
        target = alias or self.active_alias
        for result in results:
            if not available_only or result.available:
                self.add_notice(target, format_plugin_update_status(result))

    def _handle_nospoof_command(self, alias: str, parameters: list[str]) -> None:
        session = self.views[alias].session
        operation = parameters[0].casefold() if len(parameters) == 1 else ""
        if operation == "show":
            session.show_nospoof_prefix = True
        elif operation == "hide":
            session.show_nospoof_prefix = False
        elif operation not in {"", "status"} or len(parameters) > 1:
            self.add_notice(alias, command_usage("nospoof"))
            return
        visibility = "shown" if session.show_nospoof_prefix else "hidden"
        self.add_notice(alias, f"NOSPOOF prefixes are {visibility}")

    async def _handle_clear_command(self, alias: str, parameters: list[str]) -> None:
        available = self._screen_clear_plugins()
        operation = parameters[0].casefold() if parameters else ""
        if not parameters:
            self.clear_screen(alias)
            return
        if operation == "status" and len(parameters) == 1:
            selected = (
                f"locked to {self.screen_clear_effect}"
                if self.screen_clear_mode == "locked"
                else self.screen_clear_mode
            )
            text = f"Screen-clear mode is {selected}; effects: {', '.join(available) or 'none'}"
            if (
                self.screen_clear_effect
                and self.service_runtime is not None
                and hasattr(self.service_runtime, "plugin_show")
            ):
                try:
                    result = await self.service_runtime.plugin_show(self.screen_clear_effect)
                except (ConnectionError, OSError, RuntimeError, ValueError):
                    pass
                else:
                    exceptions = [
                        str(client.get("ui_name"))
                        for client in result.get("clients", [])
                        if isinstance(client, dict) and not client.get("compatible")
                    ]
                    text += (
                        "; shared enablement; incompatible clients: " + ", ".join(exceptions)
                        if exceptions
                        else "; shared enablement; all reported clients compatible"
                    )
            self.add_notice(alias, text)
            return
        if operation in {"cycle", "random"} and len(parameters) == 1:
            self.screen_clear_mode = operation
            self.screen_clear_effect = None
            self.add_notice(alias, f"Screen-clear mode is {operation}")
            return
        if operation == "lock" and len(parameters) == 2:
            requested = parameters[1].casefold()
            effect = next((name for name in available if name.casefold() == requested), None)
            if effect is None:
                state = (
                    self.plugins.plugin_state(parameters[1])
                    if self.plugins is not None
                    else "unavailable"
                )
                self.add_notice(
                    alias,
                    f"Unknown screen-clear effect: {parameters[1]} ({state}). "
                    f"Use /plugins show {parameters[1]} for availability and compatibility.",
                )
                return
            self.screen_clear_mode = "locked"
            self.screen_clear_effect = effect
            self.add_notice(alias, f"Screen-clear effect locked to {effect}")
            return
        self.add_notice(alias, command_usage("clear"))

    async def _handle_recall_command(self, alias: str, parameters: list[str]) -> None:
        if parameters == ["status"]:
            if self.service_runtime is None:
                self.add_notice(alias, "Recall status is available only through a Gateway")
                return
            try:
                status = await self.service_runtime.recall_status()
            except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
                self.add_notice(alias, f"Recall status failed: {exc}")
                return
            self.add_notice(alias, self._format_recall_status(status))
            return
        if parameters and any(":" in parameter for parameter in parameters):
            await self._handle_database_recall(alias, parameters)
            return
        if len(parameters) != 1:
            self.add_notice(alias, command_usage("recall"))
            return
        try:
            count = int(parameters[0])
        except ValueError:
            self.add_notice(alias, command_usage("recall"))
            return
        if count <= 0:
            self.add_notice(alias, "Recall count must be a positive integer")
            return
        view = self.views[alias]
        recalled = view.display.recent_entries(count)
        view.clear_selection()
        view.display.append(self.theme.ansi_text("warning", f"Recall {count}"), recallable=False)
        elapsed_seconds = self._animation_elapsed_seconds()
        for text, decorations, presentations, style_spans in recalled:
            replayed = tuple(
                replace(decoration, phase_offset_seconds=-elapsed_seconds)
                for decoration in decorations
            )
            view.display.append(
                text,
                decorations=replayed,
                presentations=presentations,
                style_spans=style_spans,
                recallable=False,
            )
        view.display.pager.jump_to_end()
        self._sync_animation_task(restart=True)
        self.application.invalidate()

    async def _handle_database_recall(self, alias: str, parameters: list[str]) -> None:
        if self.service_runtime is None:
            self.add_notice(alias, "Database recall is available only through a Gateway")
            return
        aliases = {
            "s": "speaker",
            "speaker": "speaker",
            "w": "words",
            "words": "words",
            "r": "regexp",
            "regexp": "regexp",
            "in": "world",
            "world": "world",
            "k": "kinds",
            "kind": "kinds",
            "a": "after",
            "after": "after",
            "b": "before",
            "before": "before",
            "d": "on",
            "on": "on",
            "si": "since",
            "since": "since",
            "c": "context",
            "context": "context",
            "ct": "context_time",
            "context-time": "context_time",
            "cs": "context_speakers",
            "context-speakers": "context_speakers",
            "l": "limit",
            "limit": "limit",
        }
        query: dict[str, Any] = {}
        provided: set[str] = set()
        all_worlds = False
        try:
            for parameter in parameters:
                if parameter.casefold() == "all":
                    if all_worlds:
                        raise ValueError("Recall field all was specified more than once")
                    all_worlds = True
                    continue
                name, separator, value = parameter.partition(":")
                key = aliases.get(name.casefold())
                if not separator or key is None or not value:
                    raise ValueError(f"Unknown or incomplete recall field: {parameter}")
                if key in provided:
                    raise ValueError(f"Recall field {name} was specified more than once")
                provided.add(key)
                if key == "kinds":
                    query[key] = [item for item in value.split(",") if item]
                elif key == "context":
                    counts = [int(item) for item in value.split(",")]
                    if len(counts) == 1:
                        query["context"] = counts[0]
                    elif len(counts) == 2:
                        query["context_before"], query["context_after"] = counts
                    else:
                        raise ValueError("Context must be COUNT or BEFORE,AFTER")
                elif key == "context_time":
                    durations = [self._recall_duration(item) for item in value.split(",")]
                    if len(durations) == 1:
                        query["context_time_before"] = durations[0]
                        query["context_time_after"] = durations[0]
                    elif len(durations) == 2:
                        query["context_time_before"], query["context_time_after"] = durations
                    else:
                        raise ValueError("Context time must be DURATION or BEFORE,AFTER")
                elif key == "limit":
                    query[key] = int(value)
                elif key in {"after", "before"}:
                    query[key] = datetime.fromisoformat(value).astimezone().isoformat()
                elif key == "on":
                    day = datetime.fromisoformat(value).astimezone()
                    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
                    query["after"] = start.isoformat()
                    query["before"] = (start + timedelta(days=1, microseconds=-1)).isoformat()
                elif key == "since":
                    try:
                        seconds = self._recall_duration(value)
                    except ValueError:
                        query["after"] = datetime.fromisoformat(value).astimezone().isoformat()
                    else:
                        query["after"] = (
                            datetime.now().astimezone() - timedelta(seconds=seconds)
                        ).isoformat()
                else:
                    query[key] = value
            if "words" in query and "regexp" in query:
                raise ValueError("w:/words: and r:/regexp: are mutually exclusive")
            if "on" in provided and provided & {"after", "before", "since"}:
                raise ValueError("on: cannot be combined with after:, before:, or since:")
            if "since" in provided and "after" in provided:
                raise ValueError("since: and after: are mutually exclusive")
            if "context" in query and "context_time_before" in query:
                raise ValueError("c:/context: and ct:/context-time: are mutually exclusive")
            if all_worlds and "world" in query:
                raise ValueError("all cannot be combined with in:/world:")
            if not all_worlds and "world" not in query:
                query["world"] = alias
            result = await self.service_runtime.recall_query(query)
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, f"Recall failed: {exc}")
            return
        events = result.get("events", [])
        if not isinstance(events, list) or not events:
            self.add_notice(alias, "No matching recalled events")
            return
        lines = [f"Recall: {result.get('matches', 0)} match(es)"]
        for event in events:
            if not isinstance(event, dict):
                continue
            marker = "▶" if event.get("matched") else " "
            attribution = event.get("speaker_attribution")
            if event.get("speaker") and attribution == "visible-text":
                speaker = f" [apparent {event['speaker']}]"
            elif event.get("speaker") and attribution == "configured-character":
                speaker = f" [local {event['speaker']}]"
            else:
                speaker = f" {event['speaker']}:" if event.get("speaker") else ""
            lines.append(
                f"{marker} [{event.get('timestamp', '?')}] {event.get('world', '?')}{speaker} "
                f"{event.get('text', '')}"
            )
        self.add_notice(alias, "\n".join(lines))

    async def _handle_stats_command(self, alias: str, parameters: list[str]) -> None:
        if self.service_runtime is None or not hasattr(self.service_runtime, "statistics"):
            self.add_notice(alias, "Statistics are available only through a Gateway")
            return
        views = {
            "summary",
            "speakers",
            "worlds",
            "words",
            "activity",
            "hours",
            "weekdays",
            "heatmap",
        }
        view = "summary"
        all_worlds = False
        query: dict[str, Any] = {}
        graph = "auto"
        now = datetime.now().astimezone()
        try:
            for parameter in parameters:
                folded = parameter.casefold()
                if folded in views:
                    if view != "summary":
                        raise ValueError("Specify only one statistics view")
                    view = folded
                    continue
                if folded == "all":
                    all_worlds = True
                    continue
                name, separator, value = parameter.partition(":")
                if not separator or not value:
                    raise ValueError(f"Unknown statistics option: {parameter}")
                key = name.casefold()
                if key in {"in", "world"}:
                    query["world"] = value
                elif key in {"s", "speaker"}:
                    query["speaker"] = value
                elif key in {"a", "after"}:
                    query["after"] = datetime.fromisoformat(value).astimezone().isoformat()
                elif key in {"b", "before"}:
                    query["before"] = datetime.fromisoformat(value).astimezone().isoformat()
                elif key in {"si", "since"}:
                    try:
                        seconds = self._recall_duration(value)
                    except ValueError:
                        query["after"] = datetime.fromisoformat(value).astimezone().isoformat()
                    else:
                        query["after"] = (now - timedelta(seconds=seconds)).isoformat()
                elif key in {"on", "d"}:
                    day = datetime.fromisoformat(value).astimezone()
                    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
                    query["after"] = start.isoformat()
                    query["before"] = (start + timedelta(days=1, microseconds=-1)).isoformat()
                elif key in {"top", "groups", "min"}:
                    query[{"min": "minimum_word_length"}.get(key, key)] = int(value)
                elif key == "by":
                    query["by"] = value.casefold()
                elif key == "bucket":
                    query["bucket"] = value.casefold()
                elif key == "stop":
                    if value.casefold() not in {"on", "off"}:
                        raise ValueError("stop must be on or off")
                    query["stop_words"] = value.casefold() == "on"
                elif key == "graph":
                    if value.casefold() not in {"auto", "bar", "line", "heatmap", "none"}:
                        raise ValueError("graph must be auto, bar, line, heatmap, or none")
                    graph = value.casefold()
                else:
                    raise ValueError(f"Unknown statistics option: {parameter}")
            if all_worlds and "world" in query:
                raise ValueError("all cannot be combined with in:/world:")
            if not all_worlds and "world" not in query:
                query["world"] = alias
            if "after" not in query and "before" not in query:
                query["after"] = (now - timedelta(days=7)).isoformat()
            if "speaker" in query and view == "summary":
                view = "speaker"
            query["view"] = view
            query["timezone_offset_minutes"] = int(
                (now.utcoffset() or timedelta()).total_seconds() // 60
            )
            result = await self.service_runtime.statistics(query)
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, f"Statistics failed: {exc}")
            return
        self.add_notice(alias, self._format_statistics(result, graph=graph))

    @classmethod
    def _format_statistics(cls, result: dict[str, Any], *, graph: str) -> str:
        view = str(result.get("view", "summary"))
        scope = result.get("world") or "all worlds"
        speaker = result.get("speaker")
        title = f"Statistics — {speaker + ' — ' if speaker else ''}{scope}"
        summary = result.get("summary", {})
        offset = int(result.get("timezone_offset_minutes", 0))
        sign = "+" if offset >= 0 else "-"
        absolute_offset = abs(offset)
        lines = [
            title,
            f"Local activity buckets: UTC{sign}{absolute_offset // 60:02d}:"
            f"{absolute_offset % 60:02d}",
            cls._stats_summary_text(summary),
        ]
        if view in {"speakers", "speaker", "worlds"}:
            rows = [item for item in result.get("rows", []) if isinstance(item, dict)]
            lines.extend(("", "Name                 Lines   Say%  Pose%  Share"))
            lines.extend(
                f"{str(row.get('name', '?'))[:20]:20} {int(row.get('lines', 0)):6} "
                f"{float(row.get('say_percent', 0)):5.1f} "
                f"{float(row.get('pose_percent', 0)):6.1f} "
                f"{float(row.get('share_percent', 0)):6.1f}%"
                for row in rows
            )
            if graph != "none":
                lines.extend(
                    ("", *cls._stats_bars([(str(row["name"]), int(row["lines"])) for row in rows]))
                )
        elif view == "words":
            if result.get("word_groups"):
                for group in result["word_groups"]:
                    lines.extend(
                        (
                            "",
                            f"Top words — {group.get('name')}",
                            *cls._stats_word_lines(group.get("words", []), graph),
                        )
                    )
            else:
                lines.extend(
                    ("", "Top words", *cls._stats_word_lines(result.get("words", []), graph))
                )
        elif view in {"hours", "weekdays"}:
            series = [(str(item["label"]), int(item["count"])) for item in result.get("series", [])]
            lines.extend(("", *cls._stats_bars(series)))
        elif view == "activity":
            series = [(str(item["label"]), int(item["count"])) for item in result.get("series", [])]
            lines.extend(("", *cls._stats_line(series)))
        elif view == "heatmap":
            lines.extend(("", *cls._stats_heatmap(result.get("matrix", []))))
        lines.append(f"Scanned {result.get('scanned_lines', 0)} recalled conversational lines")
        return "\n".join(lines)

    @staticmethod
    def _stats_summary_text(summary: dict[str, Any]) -> str:
        return (
            f"  {summary.get('lines', 0)} lines; {summary.get('speakers', 0)} speakers; "
            f"{summary.get('unattributed_lines', 0)} unattributed\n"
            f"  Says {summary.get('say_percent', 0)}%; poses {summary.get('pose_percent', 0)}%; "
            f"classification coverage {summary.get('classification_coverage', 0)}%\n"
            f"  Attribution: stored {summary.get('stored_attribution_lines', 0)}; "
            f"local character {summary.get('configured_character_lines', 0)}; "
            f"visible text {summary.get('inferred_attribution_lines', 0)}\n"
            f"  {summary.get('first') or 'no first event'} through "
            f"{summary.get('last') or 'no last event'}"
        )

    @staticmethod
    def _stats_bars(values: list[tuple[str, int]], width: int = 32) -> tuple[str, ...]:
        maximum = max((value for _label, value in values), default=0)
        label_width = min(18, max((len(label) for label, _value in values), default=1))
        return tuple(
            f"{label[:label_width]:<{label_width}} "
            f"{'█' * (round(value * width / maximum) if maximum else 0):<{width}} {value}"
            for label, value in values
        )

    @classmethod
    def _stats_word_lines(cls, words: object, graph: str) -> tuple[str, ...]:
        values = (
            [
                (str(item.get("word", "?")), int(item.get("count", 0)))
                for item in words
                if isinstance(item, dict)
            ]
            if isinstance(words, list)
            else []
        )
        if graph != "none":
            return cls._stats_bars(values)
        return tuple(f"{word:20} {count}" for word, count in values)

    @staticmethod
    def _stats_line(values: list[tuple[str, int]]) -> tuple[str, ...]:
        if not values:
            return ("No activity",)
        if len(values) > 60:
            chunk_size = (len(values) + 59) // 60
            values = [
                (chunk[0][0], sum(value for _label, value in chunk))
                for start in range(0, len(values), chunk_size)
                if (chunk := values[start : start + chunk_size])
            ]
        blocks = "▁▂▃▄▅▆▇█"
        maximum = max(value for _label, value in values)
        plot = "".join(
            blocks[round(value * 7 / maximum)] if maximum else blocks[0] for _label, value in values
        )
        return (
            f"{maximum:>6} ┤{plot}",
            "       "
            + values[0][0]
            + " " * max(1, len(plot) - len(values[0][0]) - len(values[-1][0]))
            + values[-1][0],
        )

    @staticmethod
    def _stats_heatmap(matrix: object) -> tuple[str, ...]:
        rows = matrix if isinstance(matrix, list) else []
        maximum = max((int(value) for row in rows for value in row), default=0)
        shades = "·░▒▓█"
        names = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        output = ["    " + " ".join(f"{hour:02d}" for hour in range(24))]
        for name, row in zip(names, rows, strict=False):
            cells = "  ".join(
                shades[round(int(value) * 4 / maximum)] if maximum else shades[0] for value in row
            )
            output.append(f"{name} {cells}")
        output.append("    · none  ░ low  ▒ medium  ▓ high  █ peak")
        return tuple(output)

    @staticmethod
    def _format_recall_status(status: dict[str, Any]) -> str:
        lines = [
            f"Recall database: {'enabled' if status.get('enabled') else 'disabled'}",
            f"  Projection: {status.get('projection', 'unavailable')}"
            + (" (rebuilt at startup)" if status.get("projection_rebuilt") else ""),
        ]
        if status.get("database_path"):
            lines.append(
                f"  {status.get('database_path')} ({status.get('database_bytes', 0)} bytes)"
            )
        backfill = status.get("backfill")
        if isinstance(backfill, dict):
            lines.append(
                "  Backfill: "
                f"{backfill.get('state', 'unknown')}; "
                f"files {backfill.get('files_completed', 0)}/{backfill.get('files_total', 0)}; "
                f"bytes {backfill.get('bytes_checkpointed', 0)}/{backfill.get('bytes_total', 0)}; "
                f"scanned {backfill.get('records_scanned', 0)}; "
                f"inserted {backfill.get('records_inserted', 0)}"
            )
            if backfill.get("error"):
                lines.append(f"  Backfill error: {backfill['error']}")
        worlds = status.get("worlds", [])
        enabled_count = sum(
            item.get("enabled") is True for item in worlds if isinstance(item, dict)
        )
        lines.append(f"  Worlds enabled: {enabled_count}/{len(worlds)}")
        for world in worlds:
            if not isinstance(world, dict):
                continue
            retention = world.get("retention_days")
            retention_text = "unlimited" if retention is None else f"{retention} days"
            lines.append(
                f"  {world.get('world')}: "
                f"{'enabled' if world.get('enabled') else 'disabled'}; "
                f"{world.get('count', 0)} events; retention {retention_text}; "
                f"{world.get('oldest') or 'no oldest'} through "
                f"{world.get('newest') or 'no newest'}"
            )
        if status.get("enabled") and enabled_count == 0:
            lines.extend(
                (
                    "  Warning: no worlds permit recall, so no logs will be indexed.",
                    "  Enable a world with: /config set "
                    "worlds.<WORLD>.recall_enabled true --confirm",
                )
            )
        return "\n".join(lines)

    async def _handle_releases_command(self, alias: str, parameters: list[str]) -> None:
        if parameters not in ([], ["status"], ["list"]):
            self.add_notice(alias, command_usage("releases"))
            return
        if self.service_runtime is None or not hasattr(self.service_runtime, "release_status"):
            self.add_notice(alias, "Gateway release status is unavailable")
            return
        try:
            status = await self.service_runtime.release_status()
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, self._gateway_operation_error("Release status", exc))
            return
        self.add_notice(alias, self._format_release_status(status, verbose=parameters == ["list"]))

    @staticmethod
    def _format_release_status(status: dict[str, Any], *, verbose: bool) -> str:
        if status.get("managed") is not True:
            return "Gateway is not running from a managed release installation."
        installed_count = status.get("installed_count")
        installed_bytes = status.get("installed_bytes")
        lines = [
            "Managed Gateway releases",
            f"  Root: {status.get('root')}",
            f"  Pruning: {'enabled' if status.get('pruning_enabled') else 'deferred'}; "
            f"retain {status.get('retention_target', 5)} recent releases",
            f"  Installed: {installed_count if installed_count is not None else 'unknown'} "
            "releases; "
            f"{installed_bytes if installed_bytes is not None else 'unknown'} bytes",
        ]
        if status.get("installation_busy") is True:
            lines.append(
                "  Installation/update in progress; detailed inventory is temporarily unavailable."
            )
        if status.get("deferred_reason") == "host-reboot-required":
            lines.append("  Cleanup deferred until the Gateway host reboots.")
        releases = status.get("releases", [])
        if verbose:
            for release in releases:
                if not isinstance(release, dict):
                    continue
                reasons = ", ".join(str(item) for item in release.get("reasons", []))
                lines.append(
                    f"  {release.get('release_id')} — "
                    f"{reasons or 'eligible for cleanup'}; {release.get('bytes', 0)} bytes"
                )
        else:
            eligible = sum(
                item.get("eligible") is True for item in releases if isinstance(item, dict)
            )
            lines.append(
                f"  Live leases: {len(status.get('live_releases', []))}; eligible: {eligible}"
            )
        cleanup = status.get("last_cleanup")
        if isinstance(cleanup, dict):
            lines.append(
                f"  Last cleanup: {cleanup.get('timestamp')}; "
                f"deleted {len(cleanup.get('deleted', []))}; "
                f"reclaimed {cleanup.get('reclaimed_bytes', 0)} bytes; "
                f"failures {len(cleanup.get('failures', []))}"
            )
        return "\n".join(lines)

    @classmethod
    def _recall_diagnostic_entries(cls, status: dict[str, Any]) -> list[dict[str, Any]]:
        backfill = status.get("backfill") if isinstance(status.get("backfill"), dict) else {}
        return [
            {
                "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "severity": "error" if backfill.get("state") == "failed" else "info",
                "client": "gateway",
                "component": "recall",
                "code": f"backfill_{backfill.get('state', 'unavailable')}",
                "message": cls._format_recall_status(status),
            }
        ]

    @classmethod
    def _release_diagnostic_entries(cls, status: dict[str, Any]) -> list[dict[str, Any]]:
        cleanup = status.get("last_cleanup")
        failures = cleanup.get("failures", []) if isinstance(cleanup, dict) else []
        return [
            {
                "timestamp": (
                    cleanup.get("timestamp")
                    if isinstance(cleanup, dict)
                    else datetime.now(UTC).isoformat().replace("+00:00", "Z")
                ),
                "severity": "error" if failures else "info",
                "client": "gateway",
                "component": "releases",
                "code": (
                    "cleanup_failed"
                    if failures
                    else "status_busy"
                    if status.get("installation_busy") is True
                    else "cleanup_status"
                ),
                "message": cls._format_release_status(status, verbose=True),
            }
        ]

    async def _safe_recall_diagnostic_entries(self) -> list[dict[str, Any]]:
        runtime = self.service_runtime
        if runtime is None:
            return [self._dynamic_status_error("recall", RuntimeError("Gateway unavailable"))]
        try:
            return self._recall_diagnostic_entries(await runtime.recall_status())
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            return [self._dynamic_status_error("recall", exc)]

    async def _safe_release_diagnostic_entries(self) -> list[dict[str, Any]]:
        runtime = self.service_runtime
        if runtime is None:
            return [self._dynamic_status_error("releases", RuntimeError("Gateway unavailable"))]
        try:
            return self._release_diagnostic_entries(await runtime.release_status())
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            return [self._dynamic_status_error("releases", exc)]

    @staticmethod
    def _dynamic_status_error(component: str, exc: BaseException) -> dict[str, Any]:
        return {
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "severity": "warning",
            "client": "ui",
            "component": component,
            "code": "status_unavailable",
            "message": f"Dynamic {component} status is temporarily unavailable: {exc}"[:240],
        }

    def _gateway_operation_error(self, operation: str, exc: BaseException) -> str:
        runtime = self.service_runtime
        if runtime is not None and hasattr(runtime, "diagnostic_status"):
            status = runtime.diagnostic_status()
            if status.get("connected") is not True:
                phase = status.get("restart_phase", "reconnecting")
                return (
                    f"{operation} is temporarily unavailable while the Gateway is "
                    f"updating or reconnecting ({phase})."
                )
        return f"{operation} failed: {exc}"

    @staticmethod
    def _recall_duration(value: str) -> int:
        units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
        if len(value) < 2 or value[-1].casefold() not in units:
            raise ValueError("Recall duration must end in s, m, h, or d")
        return int(value[:-1]) * units[value[-1].casefold()]

    def _handle_low_bandwidth_command(self, alias: str, parameters: list[str]) -> None:
        operation = parameters[0].casefold() if len(parameters) == 1 else ""
        if not parameters:
            self._set_low_bandwidth(not self.low_bandwidth)
        elif operation == "on":
            self._set_low_bandwidth(True)
        elif operation == "off":
            self._set_low_bandwidth(False)
        elif operation != "status" or len(parameters) > 1:
            self.add_notice(alias, command_usage("lowbw"))
            return
        self._sync_animation_task(restart=True)
        state = "on" if self.low_bandwidth else "off"
        self.add_notice(alias, f"Low-bandwidth mode is {state}")

    async def _handle_mouse_command(self, alias: str, parameters: list[str]) -> None:
        operation = parameters[0].casefold() if len(parameters) == 1 else ""
        if operation in {"auto", "terminal", "tfr"}:
            if self.local_ui_settings is not None:
                try:
                    await asyncio.to_thread(self.local_ui_settings.set_mouse_mode, operation)
                except (OSError, ValueError) as exc:
                    self.add_notice(alias, f"Mouse setting was not changed: {exc}")
                    return
            self.mouse_mode = operation
            if operation == "auto":
                self._mosh_detected = _running_under_mosh()
            self.application.invalidate()
        elif operation not in {"", "status"} or len(parameters) > 1:
            self.add_notice(alias, command_usage("mouse"))
            return
        reason = (
            "; mosh-server detected" if self.mouse_mode == "auto" and self._mosh_detected else ""
        )
        self.add_notice(
            alias,
            f"Mouse mode: {self.mouse_mode} ({self.effective_mouse_mode}{reason}) — "
            + (
                "saved on this device"
                if self.local_ui_settings is not None
                else f"temporary. To save:\n/config set ui.mouse_mode {self.mouse_mode} --scope ui"
            ),
        )

    def _set_low_bandwidth(self, enabled: bool) -> None:
        if enabled == self.low_bandwidth:
            return
        now = time.monotonic()
        if enabled:
            self._animation_paused_at = now
        else:
            assert self._animation_paused_at is not None
            self._animation_epoch += now - self._animation_paused_at
            self._animation_paused_at = None
        self.low_bandwidth = enabled
        if enabled:
            self._clear_combo_visuals()
        if enabled and self._screen_clear_world is not None:
            self._stop_screen_clear()

    def _handle_animations_command(self, alias: str, parameters: list[str]) -> None:
        operation = parameters[0].casefold() if len(parameters) == 1 else ""
        if not parameters:
            self.animations_enabled = not self.animations_enabled
        elif operation == "on":
            self.animations_enabled = True
        elif operation == "off":
            self.animations_enabled = False
        elif operation != "status" or len(parameters) > 1:
            self.add_notice(alias, command_usage("animations"))
            return
        if not self.animations_enabled:
            self._clear_combo_visuals()
        self._sync_animation_task()
        state = "on" if self.animations_enabled else "off"
        self.add_notice(alias, f"Continuous UI animations are {state}")

    def _clear_combo_visuals(self) -> None:
        self._combo_notices.clear()
        self._firework_particles.clear()
        for view in self.views.values():
            view.display.clear_combo_effects()

    async def _handle_speaking_streaks_command(self, alias: str, parameters: list[str]) -> None:
        operation = parameters[0].casefold() if len(parameters) == 1 else ""
        if operation not in {"on", "off", "status", ""} or len(parameters) > 1:
            self.add_notice(alias, command_usage("streaks"))
            return
        try:
            current = await self._shared_ui_setting("speaking_streaks", operation)
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, f"Speaking streak setting was not changed: {exc}")
            return
        changed = self.speaking_streaks_enabled != current["enabled"]
        self.speaking_streaks_enabled = current["enabled"]
        if changed:
            self._combo_tracker = ComboTracker()
            self._clear_combo_visuals()
            self._sync_animation_task(restart=True)
        state = "on" if self.speaking_streaks_enabled else "off"
        self.add_notice(
            alias,
            f"Speaking streak effects are {state} (Gateway-managed revision {current['revision']})",
        )

    async def _handle_spellcheck_command(self, alias: str, parameters: list[str]) -> None:
        operation = parameters[0].casefold() if len(parameters) == 1 else ""
        if operation == "undo":
            original = self._spellcheck_undo.get(alias)
            if original is None:
                self.add_notice(alias, "No spell-check correction is available to undo")
                return
            buffer = self.views[alias].input_buffer
            buffer.document = Document(original, cursor_position=len(original))
            self.application.layout.focus(buffer)
            self.application.invalidate()
            self.add_notice(alias, "Restored the original pre-correction draft")
            return
        if operation not in {"on", "off", "status", ""} or len(parameters) > 1:
            self.add_notice(alias, command_usage("spellcheck"))
            return
        try:
            current = await self._shared_ui_setting("spellcheck", operation)
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, f"Spellcheck setting was not changed: {exc}")
            return
        self.spellcheck_enabled = current["enabled"]
        state = "on" if self.spellcheck_enabled else "off"
        self.add_notice(
            alias,
            f"Submit-time spell checking is {state} "
            f"(Gateway-managed revision {current['revision']})",
        )

    async def _shared_ui_setting(self, setting: str, operation: str) -> dict[str, Any]:
        if self.service_runtime is None:
            current = (
                self.spellcheck_enabled
                if setting == "spellcheck"
                else self.speaking_streaks_enabled
            )
            if operation in {"on", "off"}:
                current = operation == "on"
            return {"revision": 0, "enabled": current, "changed": operation in {"on", "off"}}
        current = await self.service_runtime.manage_shared_ui_setting(setting, "get")
        if operation in {"on", "off"}:
            return await self.service_runtime.manage_shared_ui_setting(
                setting,
                "set",
                enabled=operation == "on",
                expected_revision=current["revision"],
            )
        return current

    def apply_shared_ui_settings(self, spellcheck: bool, speaking_streaks: bool) -> None:
        self.spellcheck_enabled = spellcheck
        if self.speaking_streaks_enabled != speaking_streaks:
            self.speaking_streaks_enabled = speaking_streaks
            self._combo_tracker = ComboTracker()
            self._clear_combo_visuals()
            self._sync_animation_task(restart=True)

    def apply_mouse_mode(self, mode: str) -> None:
        if mode not in {"auto", "terminal", "tfr"}:
            raise ValueError("mouse mode is invalid")
        self.mouse_mode = mode
        self._mosh_detected = _running_under_mosh() if mode == "auto" else False
        self.application.invalidate()

    def apply_notification_configuration(self, values: Mapping[str, object]) -> None:
        current = self.notification_policy.config.model_dump(mode="python")
        prefix = "ui.notifications."
        for key, value in values.items():
            if key.startswith(prefix):
                current[key.removeprefix(prefix)] = value
        config = NotificationConfig.model_validate(current)
        self.notification_policy.reconfigure(config)
        self.notification_transport = TerminalNotificationTransport(
            config.transport,
            write_raw=self._write_terminal_control,
        )
        self._record_notification_diagnostic(
            "reconfigured", "notification settings applied to this UI"
        )

    def notification_status(self) -> dict[str, object]:
        return {
            "enabled": self.notification_policy.config.enabled,
            **self.notification_transport.status(
                focused=self.notification_policy.focused,
                latched=self.notification_policy.notified_while_unfocused,
            ),
        }

    def _write_terminal_control(self, value: str) -> None:
        output = self.application.output
        output.write_raw(value)
        output.flush()

    def _record_notification_diagnostic(self, code: str, message: str) -> None:
        runtime = self.service_runtime
        if runtime is not None and hasattr(runtime, "record_notification_diagnostic"):
            runtime.record_notification_diagnostic(code, message, self.notification_status())

    async def _handle_gag_command(self, alias: str, parameters: list[str]) -> None:
        usage = command_usage("gag")
        if self.service_runtime is None:
            self.add_notice(alias, "Managed gag settings are unavailable")
            return
        operation = parameters[0].casefold() if parameters else ""
        if operation == "list" and len(parameters) == 1:
            pattern = None
        elif operation in {"add", "remove"} and len(parameters) >= 2:
            pattern = " ".join(parameters[1:])
        elif operation == "reset" and len(parameters) == 1:
            pattern = None
        else:
            self.add_notice(alias, usage)
            return
        try:
            current = await self.service_runtime.manage_gag(alias, "list")
            if operation == "list":
                patterns = current["patterns"]
                lines = [f"Gag patterns for {alias} (managed revision {current['revision']}):"]
                lines.extend(f"  {item!r}" for item in patterns)
                if not patterns:
                    lines.append("  none")
                self.add_notice(alias, "\n".join(lines))
                return
            result = await self.service_runtime.manage_gag(
                alias,
                operation,
                pattern=pattern,
                expected_revision=current["revision"],
            )
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            self.add_notice(alias, f"Gag settings failed: {exc}")
            return
        verb = {"add": "Added", "remove": "Removed", "reset": "Reset"}[operation]
        status = "restart required" if result.get("restart_required") else "active now"
        self.add_notice(
            alias,
            f"{verb} gag pattern settings for {alias}.\n"
            f"Saved in Gateway-managed settings (revision {result['revision']}; {status}).\n"
            "Canonical logging and agent processing are unchanged.",
        )

    def _animation_elapsed_seconds(self) -> float:
        now = self._animation_paused_at
        if now is None:
            now = time.monotonic()
        return now - self._animation_epoch

    def _sync_animation_task(self, *, restart: bool = False) -> None:
        has_border_effects = (
            self.plugins.has_animated_border_effects if self.plugins is not None else False
        )
        has_text_effects = self._text_frame_delay(self._animation_elapsed_seconds()) is not None
        has_spellcheck_effects = self._spellcheck_frame_delay() is not None
        has_typing_glow = self._typing_glow_frame_delay() is not None
        has_combo_notice = self._combo_frame_delay() is not None
        has_fireworks = self._firework_frame_delay() is not None
        can_animate = (
            self._animations_started
            and (
                (self.animations_enabled and not self.low_bandwidth)
                or (self.effects_lab_open and self.effects_lab_force_motion)
            )
            and not self.boss_mode
        )
        should_run = can_animate and (
            has_border_effects
            or has_text_effects
            or has_typing_glow
            or has_combo_notice
            or has_fireworks
        )
        should_run = should_run or (
            self._animations_started and not self.boss_mode and has_spellcheck_effects
        )
        if (
            should_run
            and restart
            and self._animation_task is not None
            and not self._animation_task.done()
            and self._animation_task is not asyncio.current_task()
        ):
            self._animation_task.cancel()
            self._animation_task = None
        if should_run and (self._animation_task is None or self._animation_task.done()):
            self._animation_task = asyncio.create_task(
                self._animate_ui(),
                name="tfr-ui-animation",
            )
        elif not should_run and self._animation_task is not None:
            self._animation_task.cancel()
            self._animation_task = None
        self._sync_activity_ticker()

    def _sync_activity_ticker(self) -> None:
        # A separate, much slower ticker so the world bar's per-world
        # "last activity" indicator keeps counting up even when no other
        # animation or event is causing a redraw. Deliberately independent
        # of animations_enabled (it's informational text, not a visual
        # effect), but still respects low_bandwidth/boss_mode like the
        # rest of the continuous-redraw machinery.
        should_run = self._animations_started and not self.low_bandwidth and not self.boss_mode
        if should_run and (self._activity_ticker_task is None or self._activity_ticker_task.done()):
            task = asyncio.create_task(self._animate_last_activity(), name="tfr-activity-ticker")
            self._activity_ticker_task = task
            self._background_tasks.add(task)
            task.add_done_callback(self._background_task_done)
        elif not should_run and self._activity_ticker_task is not None:
            self._activity_ticker_task.cancel()
            self._activity_ticker_task = None

    async def _animate_last_activity(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            self.application.invalidate()

    def _text_frame_delay(self, elapsed_seconds: float) -> float | None:
        if self.effects_lab_open:
            return self.effects_display.animation_frame_delay(
                self._effects_animation_elapsed_seconds()
            )
        if self.inspector_agent is not None or self._screen_clear_world == self.active_alias:
            return None
        return self.active_view.display.animation_frame_delay(elapsed_seconds)

    def _combo_frame_delay(self) -> float | None:
        notice = (
            self._effects_notice
            if self.effects_lab_open
            else self._combo_notices.get(self.active_alias)
        )
        if notice is None:
            return None
        remaining = notice.started_at + 3.6 - time.monotonic()
        return min(0.1, remaining) if remaining > 0 else None

    def _firework_frame_delay(self) -> float | None:
        now = time.monotonic()
        if not any(
            particle.world == self.active_alias and now - particle.started_at < 2.2
            for particle in self._firework_particles
        ):
            return None
        return 1 / 20

    def _spellcheck_frame_delay(self) -> float | None:
        now = time.monotonic()
        animated = self.animations_enabled and not self.low_bandwidth
        delays = (
            self.active_view.display.transient_style_frame_delay(now, animated=animated),
            self.active_view.transient_style_frame_delay(now, animated=animated),
        )
        return min((delay for delay in delays if delay is not None), default=None)

    def _typing_glow_frame_delay(self) -> float | None:
        if not self.typing_glow.enabled or not self.animations_enabled or self.low_bandwidth:
            return None
        return self.active_view.typing_glow_tracker.frame_delay(
            time.monotonic(), self.typing_glow.duration_seconds
        )

    async def _animate_ui(self) -> None:
        while True:
            elapsed_seconds = self._animation_elapsed_seconds()
            can_animate = (self.animations_enabled and not self.low_bandwidth) or (
                self.effects_lab_open and self.effects_lab_force_motion
            )
            border_delay = (
                self.plugins.border_frame_delay(elapsed_seconds)
                if can_animate and self.plugins is not None
                else None
            )
            text_delay = self._text_frame_delay(elapsed_seconds) if can_animate else None
            spellcheck_delay = self._spellcheck_frame_delay()
            typing_glow_delay = self._typing_glow_frame_delay() if can_animate else None
            combo_delay = self._combo_frame_delay() if can_animate else None
            firework_delay = self._firework_frame_delay() if can_animate else None
            delays = [
                delay
                for delay in (
                    border_delay,
                    text_delay,
                    spellcheck_delay,
                    typing_glow_delay,
                    combo_delay,
                    firework_delay,
                )
                if delay is not None
            ]
            delay = min(delays, default=None)
            if delay is None or self.boss_mode:
                return
            await asyncio.sleep(max(1 / 30, delay))
            self.application.invalidate()

    async def _handle_agent_command(self, alias: str, parameters: list[str]) -> None:
        if self.agents is None:
            self.add_notice(alias, "No agents are configured")
            return
        operation = parameters[0].casefold() if parameters else "status"
        default = self.agents.for_world(alias)
        name = parameters[1] if len(parameters) > 1 else (default.name if default else None)
        if operation == "close":
            self.inspector_agent = None
        elif operation == "status":
            names = ", ".join(
                f"{controller.name}:{controller.inspection.state}"
                for controller in self.agents.controllers.values()
            )
            self.add_notice(alias, f"Agents: {names or 'none'}")
        elif name is None or name not in self.agents.controllers:
            self.add_notice(alias, "Specify a configured agent name")
        elif operation == "inspect":
            self.inspector_agent = name
        elif operation == "pause":
            await self.agents.pause(name)
        elif operation == "resume":
            result = self.agents.resume(name)
            if inspect.isawaitable(result):
                await result
        elif operation == "trigger":
            result = self.agents.trigger(name)
            if inspect.isawaitable(result):
                result = await result
            if not result:
                self.add_notice(alias, f"Agent {name} cannot be triggered")
        else:
            self.add_notice(alias, f"Unknown agent operation: {operation}")
        self._sync_animation_task()
        self.application.invalidate()

    async def connect_world(self, alias: str) -> None:
        session = self.views[alias].session
        if session.state is not SessionState.STOPPED:
            self.add_notice(alias, f"Already {session.state.value}")
            return
        await session.start()

    async def reconnect_world(self, alias: str) -> None:
        session = self.views[alias].session
        await session.stop()
        await session.start()

    async def _pump_events(self) -> None:
        assert self._event_queue is not None
        while True:
            self.handle_event(await self._event_queue.get())

    async def run(self) -> int:
        self._event_queue = self.event_bus.subscribe()
        pump = asyncio.create_task(self._pump_events(), name="tfr-ui-events")
        loop = asyncio.get_running_loop()
        installed_signals: list[signal.Signals] = []
        try:
            self._write_terminal_control(ENABLE_FOCUS_REPORTING)
            self._record_notification_diagnostic(
                "initialized",
                "notification transport " + json.dumps(self.notification_status(), sort_keys=True),
            )
            self._before_render(self.application)
            self._accept_combo_events = False
            for event in self.initial_events:
                if not self.replay_mode and event.kind is EventKind.CONNECTION:
                    continue
                self.handle_event(event)
            self._accept_combo_events = True
            for alias, text in self._startup_notices:
                self.add_notice(alias, text)
            self._startup_notices.clear()
            if self.initial_scroll_to_end:
                for view in self.views.values():
                    view.display.pager.jump_to_end()
            if self.service_runtime is not None:
                await self.service_runtime.start()
            else:
                if self.plugins is not None:
                    await self.plugins.lifecycle(PluginLifecycleEvent(kind="application_start"))
                if self.agents is not None:
                    self.agents.start()
                await self.manager.start_autoconnect()
            if self.update_checker is not None and self.update_checker.config.enabled:
                self._spawn(
                    self.update_checker.run_periodically(
                        lambda result: self._show_update_status(result, available_only=True)
                    )
                )
            if self.plugin_update_checker is not None and self.plugin_update_checker.enabled:
                self._spawn(
                    self.plugin_update_checker.run_periodically(
                        lambda result: self._show_plugin_update_status(
                            (result,), available_only=True
                        )
                    )
                )
            self._animations_started = True
            self._sync_animation_task()
            self._notifications_ready = not self.replay_mode
            handled_signals = [signal.SIGTERM]
            if hasattr(signal, "SIGHUP"):
                handled_signals.append(signal.SIGHUP)
            for handled_signal in handled_signals:
                try:
                    loop.add_signal_handler(
                        handled_signal,
                        lambda code=128 + handled_signal.value: (
                            self.application.exit(result=code)
                            if self.application.is_running
                            else None
                        ),
                    )
                    installed_signals.append(handled_signal)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass
            return await self.application.run_async()
        finally:
            self._write_terminal_control(DISABLE_FOCUS_REPORTING)
            self._animations_started = False
            animation_task = self._animation_task
            self._animation_task = None
            if animation_task is not None:
                animation_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await animation_task
            boss_refresh_task = self._boss_refresh_task
            self._boss_refresh_task = None
            self._boss_refresh_interval = None
            if boss_refresh_task is not None:
                boss_refresh_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await boss_refresh_task
            for handled_signal in installed_signals:
                loop.remove_signal_handler(handled_signal)
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump
            self.event_bus.unsubscribe(self._event_queue)
            if self.service_runtime is not None:
                await self.service_runtime.stop()
            else:
                if self.agents is not None:
                    await self.agents.stop()
                await self.manager.stop_all()
                if self.plugins is not None:
                    await self.plugins.drain()
                    await self.plugins.lifecycle(PluginLifecycleEvent(kind="application_stop"))
                    await self.plugins.drain()
            for task in self._background_tasks:
                task.cancel()
            await asyncio.gather(*self._background_tasks, return_exceptions=True)


async def run_client(bundle: ConfigurationBundle) -> int:
    from tfr.gateway import GatewayRuntime, scrollback_for

    runtime = await GatewayRuntime.from_configuration(bundle, plugin_scope="all")
    managed_config = getattr(bundle.main, "managed_settings", None)
    local_ui_settings = (
        LocalUiSettingsStore(managed_config.state_directory) if managed_config is not None else None
    )
    mouse_mode = (
        local_ui_settings.mouse_mode if local_ui_settings is not None else None
    ) or bundle.main.ui.mouse_mode
    shared_ui = (
        runtime.shared_ui_settings()
        if hasattr(runtime, "shared_ui_settings")
        else {
            "spellcheck_enabled": bundle.main.ui.spellcheck.enabled,
            "speaking_streaks_enabled": bundle.main.ui.speaking_streaks.enabled,
        }
    )
    try:
        plugin_source_notices = getattr(runtime, "plugin_source_notices", ())
        tui = TfrTui(
            sessions=runtime.sessions,
            manager=runtime.manager,
            event_bus=runtime.event_bus,
            command_bus=runtime.command_bus,
            scrollback_lines={
                alias: scrollback_for(bundle, alias) for alias in bundle.worlds.worlds
            },
            agent_worlds={agent.world for agent in bundle.agents.agents.values()},
            pager_enabled=bundle.main.ui.pager.enabled,
            pager_overlap=bundle.main.ui.pager.overlap_lines,
            recent_input_lines=bundle.main.ui.recent_input_lines,
            mouse_mode=mouse_mode,
            local_ui_settings=local_ui_settings,
            spellcheck=bundle.main.ui.spellcheck.model_copy(
                update={"enabled": shared_ui["spellcheck_enabled"]}
            ),
            typing_glow=getattr(bundle.main.ui, "typing_glow", TypingGlowConfig()),
            animations_enabled=bundle.main.ui.animations_enabled,
            low_bandwidth=bundle.main.ui.low_bandwidth,
            speaking_streaks_enabled=shared_ui["speaking_streaks_enabled"],
            notifications=getattr(bundle.main.ui, "notifications", NotificationConfig()),
            output_color=bundle.main.ui.output_color,
            theme=bundle.main.ui.theme,
            screen_clear_mode=bundle.main.ui.screen_clear.mode,
            screen_clear_effect=bundle.main.ui.screen_clear.effect,
            boss_screen_mode=bundle.main.ui.boss.mode,
            boss_screen=bundle.main.ui.boss.screen,
            plugins=runtime.plugins,
            agents=runtime.agents,
            service_runtime=runtime,
            update_checker=UpdateChecker(bundle.main.updates),
            plugin_update_checker=PluginUpdateChecker(
                bundle.main.plugins.sources,
                plugins_directory=bundle.main.plugins.state_directory,
                config=bundle.main.updates,
                notified_versions={
                    notice.source_id: notice.available_version
                    for notice in plugin_source_notices
                    if notice.available_version is not None
                },
            ),
        )
        for message in getattr(runtime, "plugin_source_messages", ()):
            tui.queue_startup_notice(tui.active_alias, message)
    except BaseException:
        await runtime.stop()
        raise
    result = await tui.run()
    if getattr(tui, "update_restart_requested", False):
        from tfr.installations import managed_restart_command

        restart = managed_restart_command(sys.argv[1:])
        if restart is None:
            raise RuntimeError("activated TFR release cannot be restarted")
        os.execv(restart[0], restart)
    return result
