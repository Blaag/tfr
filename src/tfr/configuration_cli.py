from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tfr.gateway_client import GatewayClient
from tfr.gateway_profiles import GatewayProfileStore
from tfr.gateway_transport import create_gateway_client_tls_context
from tfr.recovery_archive import (
    is_complete_recovery_archive,
    read_complete_recovery_configuration,
    write_complete_recovery_archive,
)
from tfr.settings_ui import parse_setting_value


def build_config_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tfr config",
        description="Inspect and safely change Gateway-managed configuration.",
    )
    parser.add_argument("--socket", type=Path, help="local Gateway Unix socket")
    parser.add_argument("--gateway-profile", help="authenticated remote Gateway profile")
    parser.add_argument("--json", action="store_true", help="emit stable JSON output")
    commands = parser.add_subparsers(dest="action", required=True)

    list_parser = commands.add_parser("list", help="list available settings")
    list_parser.add_argument("query", nargs="?", help="filter by key or metadata")
    get_parser = commands.add_parser("get", help="show one effective setting")
    get_parser.add_argument("key")
    get_parser.add_argument("--ui", help="show the value effective for a named UI")

    set_parser = commands.add_parser("set", help="preview or atomically set values")
    set_parser.add_argument(
        "assignments",
        nargs="+",
        help="KEY=VALUE entries, or one KEY VALUE pair",
    )
    set_parser.add_argument("--apply", action="store_true", help="persist the batch")
    _target_arguments(set_parser)

    reset_parser = commands.add_parser("reset", help="preview or reset a setting")
    reset_parser.add_argument("key")
    reset_parser.add_argument("--apply", action="store_true", help="persist the reset")
    _target_arguments(reset_parser)

    remove_world = commands.add_parser("remove-world", help="preview or remove a configured world")
    remove_world.add_argument("world", metavar="NAME")
    remove_world.add_argument("--apply", action="store_true", help="confirm the removal")

    commands.add_parser("status", help="show configuration convergence status")
    changes = commands.add_parser("changes", help="show recent changes")
    changes.add_argument("--limit", type=int, default=50)
    undo = commands.add_parser("undo", help="preview or undo the latest batch")
    undo.add_argument("--apply", action="store_true", help="persist the undo")
    export = commands.add_parser("export", help="write a portable configuration backup")
    export.add_argument("path", type=Path)
    export.add_argument("--include-secrets", action="store_true")
    import_parser = commands.add_parser("import", help="preview or restore a portable backup")
    import_parser.add_argument("path", type=Path)
    import_parser.add_argument("--apply", action="store_true", help="persist the import")
    import_parser.add_argument("--defer-restart", action="store_true", help=argparse.SUPPRESS)
    commands.add_parser("import-status", help="show import rollback and pending UI status")
    rollback = commands.add_parser("rollback-import", help="preview or roll back the latest import")
    rollback.add_argument("--apply", action="store_true", help="persist the rollback")
    commands.add_parser("ui-profiles", help="review active, pending, and dead UI settings")
    remove_profile = commands.add_parser("remove-ui-profile", help="remove a dead UI's settings")
    remove_profile.add_argument("profile_id")
    remove_profile.add_argument("--apply", action="store_true", help="persist the removal")
    claim_profile = commands.add_parser(
        "claim-ui-profile", help="restore pending settings to this connected UI"
    )
    claim_profile.add_argument("profile_id")
    claim_profile.add_argument("--apply", action="store_true", help="persist the claim")
    return parser


def _target_arguments(parser: argparse.ArgumentParser) -> None:
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--ui", help="apply to one named UI")
    targets.add_argument("--ui-type", help="apply to a UI type, normally terminal")
    targets.add_argument("--world", help="apply to one world")
    targets.add_argument("--shared", action="store_true", help="apply as a shared value")


def run_config_cli(argv: Sequence[str]) -> int:
    parser = build_config_parser()
    args = parser.parse_args(_normalize_global_options(argv))
    try:
        result = asyncio.run(_run(args))
    except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"tfr config: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"ok": True, **result}, ensure_ascii=False, sort_keys=True))
    else:
        print(_human_output(result))
    return 0


def _normalize_global_options(argv: Sequence[str]) -> list[str]:
    """Allow connection/output options before or after the config subcommand."""

    values = list(argv)
    global_values: list[str] = []
    remaining: list[str] = []
    index = 0
    while index < len(values):
        value = values[index]
        if value == "--json":
            global_values.append(value)
            index += 1
            continue
        if value in {"--socket", "--gateway-profile"}:
            if index + 1 >= len(values):
                remaining.append(value)
                index += 1
                continue
            global_values.extend((value, values[index + 1]))
            index += 2
            continue
        remaining.append(value)
        index += 1
    return [*global_values, *remaining]


async def _connect(args: argparse.Namespace) -> GatewayClient:
    if args.gateway_profile:
        store = GatewayProfileStore()
        profile = store.get(args.gateway_profile)
        token = store.credentials.load(profile.credential_reference)
        return await GatewayClient.connect_tcp(
            profile.host,
            profile.port,
            auth_token=token,
            tls_context=create_gateway_client_tls_context(profile.tls_ca),
            server_hostname=profile.tls_server_name,
            allow_empty_worlds=True,
        )
    from tfr.gateway import default_gateway_socket

    return await GatewayClient.connect(
        args.socket or default_gateway_socket(),
        allow_empty_worlds=True,
    )


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    client = await _connect(args)
    client.start()
    try:
        if args.action == "list":
            return {"action": "list", "settings": await client.config_list(args.query)}
        if args.action == "get":
            return {
                "action": "get",
                "setting": await client.config_show(args.key, ui=args.ui),
            }
        if args.action == "status":
            return {"action": "status", "status": await client.config_status()}
        if args.action == "changes":
            if not 1 <= args.limit <= 1_000:
                raise ValueError("--limit must be between 1 and 1000")
            return {"action": "changes", **await client.config_changes(args.limit)}
        if args.action == "export":
            if args.include_secrets and args.gateway_profile is not None:
                raise ValueError(
                    "complete private recovery exports must run on the Gateway host "
                    "through its local socket"
                )
            log_directory = None
            if args.include_secrets:
                log_setting = await client.config_show("logging.directory")
                log_value = log_setting.get("value")
                if not isinstance(log_value, str) or not log_value:
                    raise ValueError("Gateway logging directory is unavailable")
                log_directory = Path(log_value)
            document = await client.config_export(
                include_secrets=args.include_secrets,
                confirm=args.include_secrets,
            )
            log_summary = write_configuration_archive(
                args.path,
                document,
                include_recovery_logs=args.include_secrets,
                recovery_log_directory=log_directory,
            )
            secrets_section = document.get("secrets", {})
            return {
                "action": "export",
                "path": str(args.path.expanduser()),
                "included_secrets": args.include_secrets,
                "included_recovery": document.get("recovery") is not None,
                "included_log_files": log_summary["files"],
                "included_log_bytes": log_summary["bytes"],
                "omitted_keys": (
                    secrets_section.get("omitted_keys", [])
                    if isinstance(secrets_section, dict)
                    else []
                ),
            }
        if args.action == "import":
            document = read_configuration_archive(args.path)
            preview = await client.config_import_preview(document)
            if not args.apply:
                return {"action": "import", "applied": False, **preview}
            result = await client.config_import_apply(
                document,
                expected_revision=int(preview["base_revision"]),
                expected_digest=str(preview["digest"]),
                confirm=True,
                defer_restart=args.defer_restart,
            )
            return {"action": "import", "applied": True, **result}
        if args.action == "import-status":
            return {"action": "import-status", **await client.config_import_status()}
        if args.action == "rollback-import":
            status = await client.config_import_status()
            result = await client.config_import_rollback(
                expected_revision=int(status["revision"]), confirm=args.apply
            )
            return {"action": "rollback-import", "applied": args.apply, **result}
        if args.action == "remove-world":
            result = await client.config_world_remove(args.world)
            if args.apply:
                result = await client.config_world_remove(
                    args.world, expected_revision=int(result["revision"])
                )
            return {"action": "remove-world", "applied": args.apply, **result}
        if args.action == "ui-profiles":
            return {"action": "ui-profiles", **await client.config_ui_profiles()}
        if args.action == "remove-ui-profile":
            status = await client.config_ui_profiles()
            result = await client.config_ui_profile_remove(
                args.profile_id,
                expected_revision=int(status["revision"]),
                confirm=args.apply,
            )
            return {"action": "remove-ui-profile", "applied": args.apply, **result}
        if args.action == "claim-ui-profile":
            result = await client.config_ui_profile_claim(args.profile_id, confirm=args.apply)
            return {"action": "claim-ui-profile", "applied": args.apply, **result}
        status = await client.config_status()
        revision = int(status["revision"])
        if args.action == "undo":
            result = await client.config_undo(expected_revision=revision, confirm=args.apply)
            return {"action": "undo", "applied": args.apply, **result}
        settings = {str(item["key"]): item for item in await client.config_list(None)}
        if args.action == "reset":
            setting = _known_setting(settings, args.key)
            scope, target = _destination(setting, args)
            changes = [
                {
                    "operation": "reset",
                    "key": args.key,
                    "scope": scope,
                    "target": target,
                }
            ]
        else:
            changes = []
            for key, raw in _assignments(args.assignments):
                setting = _known_setting(settings, key)
                value = (
                    None
                    if key.endswith(".recall_retention_days")
                    and raw.strip().casefold() == "forever"
                    else parse_setting_value(raw, str(setting.get("type", "json")))
                )
                scope, target = _destination(setting, args)
                changes.append(
                    {
                        "operation": "set",
                        "key": key,
                        "value": value,
                        "scope": scope,
                        "target": target,
                    }
                )
        result = await client.config_batch(changes, expected_revision=revision, confirm=args.apply)
        return {
            "action": args.action,
            "applied": args.apply,
            "base_revision": revision,
            **result,
            "changes": changes,
        }
    finally:
        await client.stop()


def _known_setting(settings: dict[str, dict[str, object]], key: str) -> dict[str, object]:
    try:
        return settings[key]
    except KeyError as exc:
        raise ValueError(f"unknown setting: {key}; use `tfr config list` to inspect keys") from exc


def _assignments(values: list[str]) -> list[tuple[str, str]]:
    if len(values) == 2 and "=" not in values[0]:
        return [(values[0], values[1])]
    output = []
    for value in values:
        key, separator, raw = value.partition("=")
        if not separator or not key or not raw:
            raise ValueError("multiple settings must use KEY=VALUE assignments")
        output.append((key, raw))
    if len({key for key, _raw in output}) != len(output):
        raise ValueError("a setting can appear only once in an atomic batch")
    return output


def _destination(setting: dict[str, object], args: argparse.Namespace) -> tuple[str, str | None]:
    key = str(setting["key"])
    if args.ui:
        return "ui", args.ui
    if args.ui_type:
        return "ui-type", args.ui_type
    if args.world:
        return "world", args.world
    if args.shared:
        return "shared", None
    scope = str(setting["scope"])
    if scope == "ui-type":
        return "ui-type", "terminal"
    if scope == "ui":
        raise ValueError(f"{key} requires --ui NAME")
    if scope == "world":
        parts = key.split(".", 2)
        if len(parts) < 3 or parts[1] == "*":
            raise ValueError(f"{key} requires --world NAME")
        return "world", parts[1]
    if scope == "plugin":
        parts = key.split(".", 3)
        return "plugin", parts[2] if len(parts) > 3 else None
    return scope, None


def _human_output(result: dict[str, Any]) -> str:
    action = result["action"]
    if action == "list":
        settings = result["settings"]
        return (
            "\n".join(
                f"{item.get('key')}  [{item.get('type')}; {item.get('scope')}]" for item in settings
            )
            or "No matching settings."
        )
    if action == "get":
        item = result["setting"]
        display_value = (
            "forever"
            if str(item.get("key", "")).endswith(".recall_retention_days")
            and item.get("value") is None
            else json.dumps(item.get("value"), ensure_ascii=False)
        )
        return "\n".join(
            (
                f"{item.get('key')} = {display_value}",
                f"Source: {item.get('source')}",
                f"Required action: {item.get('restart')}",
            )
        )
    if action in {"set", "reset"}:
        state = "Applied" if result.get("applied") else "Preview only; add --apply to save"
        lines = [state, f"Required action: {result.get('restart', 'live')}"]
        for change in result.get("changes", []):
            value = (
                (
                    "forever"
                    if str(change.get("key", "")).endswith(".recall_retention_days")
                    and change.get("value") is None
                    else json.dumps(change.get("value"), ensure_ascii=False)
                )
                if change.get("operation") == "set"
                else "inherited/default"
            )
            target = f" · {change.get('target')}" if change.get("target") else ""
            lines.append(f"  {change.get('key')} = {value} [{change.get('scope')}{target}]")
        if result.get("applied"):
            lines.append(f"Revision: {result.get('revision')}")
        return "\n".join(lines)
    if action == "remove-world":
        world = result["world"]
        if result["applied"]:
            status = "The Gateway is restarting; reload attached terminal UIs."
            if result["remaining_worlds"] == 0:
                status = "The Gateway is restarting with no configured worlds."
            return f"Removed {world!r} at revision {result['revision']}. {status}"
        lines = [f"World: {world} ({result['state']})"]
        if result["agents"]:
            lines.append(f"Removal blocked by agents: {', '.join(result['agents'])}")
        else:
            lines.append("Preview only; add --apply to remove and restart the Gateway.")
            if result["remaining_worlds"] == 0:
                lines.append("This is the last configured world.")
        lines.append("Existing logs and recall data are kept.")
        return "\n".join(lines)
    if action == "export":
        warning = (
            " WARNING: this file contains plaintext secrets."
            if result.get("included_secrets")
            else ""
        )
        omitted = result.get("omitted_keys", [])
        return (
            f"Configuration exported to {result.get('path')}.{warning}\n"
            f"Omitted secret keys: {len(omitted) if isinstance(omitted, list) else 0}\n"
            "Gateway recovery state: "
            f"{'included' if result.get('included_recovery') else 'not included'}\n"
            f"Canonical world logs: {result.get('included_log_files', 0)} file(s), "
            f"{result.get('included_log_bytes', 0)} byte(s)"
        )
    if action == "import":
        state = "Imported" if result.get("applied") else "Preview only; add --apply to restore"
        return "\n".join(
            (
                state,
                f"Changes: {result.get('change_count', 0)}",
                f"Pending UI profiles: {len(result.get('pending_profiles', []))}",
                f"Missing secrets: {len(result.get('missing_secret_keys', []))}",
                "Gateway recovery state: "
                f"{'included' if result.get('recovery_included') else 'not included'}",
                f"Required action: {result.get('restart', 'live')}",
            )
        )
    if action == "ui-profiles":
        profiles = result.get("profiles", [])
        lines = []
        for item in profiles:
            state = (
                "pending" if item.get("pending") else "claimed" if item.get("claimed") else "dead"
            )
            lines.append(
                f"{item.get('display_name') or '(unnamed)'}  {item.get('profile_id')}  "
                f"[{item.get('settings')} settings; {state}]"
            )
        return "\n".join(lines) or "No individual-UI configuration profiles."
    return json.dumps({key: value for key, value in result.items() if key != "action"}, indent=2)


def read_configuration_archive(path: Path) -> dict[str, object]:
    path = path.expanduser()
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"configuration import must be a regular file: {path}")
    if is_complete_recovery_archive(path):
        return read_complete_recovery_configuration(path)
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("configuration import exceeds 4 MiB")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read configuration import: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError("configuration import must contain a JSON object")
    return value


def write_configuration_archive(
    path: Path,
    value: dict[str, object],
    *,
    include_recovery_logs: bool = False,
    recovery_log_directory: Path | None = None,
) -> dict[str, int]:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        raise ValueError(f"refusing to overwrite existing export: {path}")
    if include_recovery_logs:
        if recovery_log_directory is None:
            raise ValueError("Gateway logging directory is required for complete recovery")
        return write_complete_recovery_archive(path, value, recovery_log_directory)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            json.dump(value, stream, ensure_ascii=True, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
    return {"files": 0, "bytes": 0}
