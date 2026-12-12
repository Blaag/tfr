from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from tfr.config import (
    ConfigurationError,
    MainConfig,
    UiConfiguration,
    default_config_path,
    gateway_bootstrap_bundle,
    load_configuration,
    load_gateway_bootstrap,
    load_ui_configuration,
)
from tfr.deployment import reconcile_remote_ui_deployment
from tfr.gateway_transport import DEFAULT_GATEWAY_PORT
from tfr.updates import current_build


def _configured_default_mode() -> str | None:
    value = reconcile_remote_ui_deployment()
    if value is not None and value["profile"] == "remote-ui":
        return "ui"
    return None


def build_parser() -> argparse.ArgumentParser:
    build = current_build()
    build_version = (
        f"{build.version} ({build.commit[:12]})" if build.commit is not None else build.version
    )
    parser = argparse.ArgumentParser(
        prog="tfr",
        description="Connect to and supervise human and LLM world sessions.",
    )
    parser.add_argument(
        "mode",
        nargs="?",
        choices=(
            "ui",
            "gateway",
            "doctor",
            "admin",
            "recall",
            "releases",
            "pair",
            "devices",
            "revoke-device",
            "profiles",
        ),
        help="run a client, the Gateway, setup diagnostics, or web-device administration",
    )
    parser.add_argument(
        "admin_action",
        nargs="?",
        choices=("restart-gateway", "reload-tls", "query", "status", "list", "export", "restore"),
        help="admin mode operation",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=default_config_path(),
        help=("Gateway bootstrap or standalone legacy configuration file (default: %(default)s)"),
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="validate configuration and exit",
    )
    parser.add_argument(
        "--rollback-plugin",
        metavar="REPO[:PATH]",
        help="activate the previous verified stable release for a configured plugin source",
    )
    parser.add_argument(
        "--replay",
        type=Path,
        help="open a JSONL event transcript without connecting",
    )
    parser.add_argument(
        "--socket",
        type=Path,
        help="gateway Unix socket path",
    )
    parser.add_argument(
        "--device-name",
        help="pair mode: label for the mobile device",
    )
    parser.add_argument(
        "--gateway",
        metavar="HOST:PORT",
        help="pair mode: confirm the direct-transport PWA address the device should use",
    )
    parser.add_argument(
        "--device-id",
        help="revoke-device mode: paired device UUID",
    )
    parser.add_argument("--path", type=Path, help="profile export/restore bundle path")
    parser.add_argument(
        "--include-token",
        action="store_true",
        help="profile export: include the live Gateway token in a private recovery bundle",
    )
    parser.add_argument(
        "--same-ui",
        action="store_true",
        help="profile restore: preserve the exported stable UI identity",
    )
    parser.add_argument(
        "--new-ui-name",
        help="profile restore: create a new UI identity with this display name",
    )
    parser.add_argument(
        "--listen-host",
        help="gateway mode: also listen for authenticated TLS clients on this host",
    )
    parser.add_argument(
        "--listen-port",
        type=int,
        default=DEFAULT_GATEWAY_PORT,
        help="gateway mode: network listener port (default: %(default)s)",
    )
    parser.add_argument(
        "--gateway-host",
        help="UI mode: connect to an authenticated TLS gateway at this host",
    )
    parser.add_argument(
        "--gateway-port",
        type=int,
        default=DEFAULT_GATEWAY_PORT,
        help="UI mode: remote gateway port (default: %(default)s)",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        help="private authentication token file for a network gateway",
    )
    parser.add_argument("--tls-cert", type=Path, help="gateway mode: TLS certificate chain")
    parser.add_argument("--tls-key", type=Path, help="gateway mode: private TLS key")
    parser.add_argument("--tls-ca", type=Path, help="UI mode: custom CA for gateway TLS")
    parser.add_argument(
        "--tls-server-name",
        help="UI mode: TLS certificate hostname (defaults to --gateway-host)",
    )
    parser.add_argument(
        "--profile",
        choices=("all-in-one", "local-split", "gateway", "remote-ui"),
        help="doctor mode: deployment profile to validate",
    )
    parser.add_argument(
        "--compatibility",
        action="store_true",
        help="doctor mode: include the Gateway-owned compatibility report",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="doctor compatibility mode: emit the report as JSON",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {build_version}")
    parser.add_argument("--speaker", help="recall query: exact attributed speaker")
    parser.add_argument("--words", help="recall query: whole words, phrase, or * wildcard")
    parser.add_argument("--regexp", help="recall query: regular expression")
    parser.add_argument("--world", help="recall query: world name")
    parser.add_argument("--kind", action="append", default=[], help="recall query: event kind")
    parser.add_argument("--after", help="recall query: inclusive ISO date/time lower bound")
    parser.add_argument("--before", help="recall query: inclusive ISO date/time upper bound")
    parser.add_argument("--on", help="recall query: local calendar date")
    parser.add_argument("--since", help="recall query: duration such as 2h or ISO date/time")
    parser.add_argument("--context", type=int, default=0, help="recall query: events before/after")
    parser.add_argument("--context-time", help="recall query: time before/after, such as 5m")
    parser.add_argument("--limit", type=int, default=50, help="recall query: maximum matches")
    return parser


async def _run_recall_cli(args: argparse.Namespace) -> int:
    from tfr.gateway import default_gateway_socket
    from tfr.gateway_client import GatewayClient
    from tfr.gateway_profiles import GatewayProfileStore
    from tfr.gateway_transport import create_gateway_client_tls_context

    profiles = GatewayProfileStore()
    active = profiles.active
    if args.socket is not None or active is None:
        client = await GatewayClient.connect(args.socket or default_gateway_socket())
    else:
        client = await GatewayClient.connect_tcp(
            active.host,
            active.port,
            auth_token=profiles.credentials.load(active.credential_reference),
            tls_context=create_gateway_client_tls_context(active.tls_ca),
            server_hostname=active.tls_server_name,
            client_id=active.ui_id,
        )
    try:
        if args.admin_action == "status":
            status = await client.recall_status()
            if not status["enabled"]:
                print("Recall database is disabled.")
                return 0
            print(
                f"Recall database: {status.get('database_path')} "
                f"({status.get('database_bytes', 0)} bytes)"
            )
            backfill = status.get("backfill")
            if isinstance(backfill, dict):
                print(
                    f"Backfill: {backfill.get('state', 'unknown')}; "
                    f"files {backfill.get('files_completed', 0)}/"
                    f"{backfill.get('files_total', 0)}; "
                    f"bytes {backfill.get('bytes_checkpointed', 0)}/"
                    f"{backfill.get('bytes_total', 0)}; "
                    f"scanned {backfill.get('records_scanned', 0)}; "
                    f"inserted {backfill.get('records_inserted', 0)}"
                )
            for world in status.get("worlds", []):
                print(
                    f"{world.get('world')}: "
                    f"{'enabled' if world.get('enabled') else 'disabled'}; "
                    f"{world.get('count')} events; "
                    f"{world.get('oldest')} through {world.get('newest')}"
                )
            return 0
        after = args.after
        before = args.before
        if args.on:
            if after or before or args.since:
                raise ValueError("--on cannot be combined with --after, --before, or --since")
            day = datetime.fromisoformat(args.on).astimezone()
            start = day.replace(hour=0, minute=0, second=0, microsecond=0)
            after = start.isoformat()
            before = (start + timedelta(days=1, microseconds=-1)).isoformat()
        elif args.since:
            if after:
                raise ValueError("--since and --after are mutually exclusive")
            try:
                amount = int(args.since[:-1])
                multiplier = {"s": 1, "m": 60, "h": 3600, "d": 86400}[args.since[-1]]
            except (KeyError, ValueError):
                after = datetime.fromisoformat(args.since).astimezone().isoformat()
            else:
                after = (
                    datetime.now().astimezone() - timedelta(seconds=amount * multiplier)
                ).isoformat()
        context_time = 0
        if args.context_time:
            if args.context:
                raise ValueError("--context and --context-time are mutually exclusive")
            try:
                amount = int(args.context_time[:-1])
                multiplier = {"s": 1, "m": 60, "h": 3600, "d": 86400}[args.context_time[-1]]
            except (KeyError, ValueError):
                raise ValueError("--context-time must end in s, m, h, or d") from None
            context_time = amount * multiplier
        query = {
            key: value
            for key, value in {
                "speaker": args.speaker,
                "words": args.words,
                "regexp": args.regexp,
                "world": args.world,
                "kinds": args.kind,
                "after": after,
                "before": before,
                "context": args.context,
                "context_time_before": context_time,
                "context_time_after": context_time,
                "limit": args.limit,
            }.items()
            if value is not None and value != ()
        }
        result = await client.recall_query(query)
        for event in result["events"]:
            marker = ">" if event.get("matched") else " "
            speaker = f" {event['speaker']}:" if event.get("speaker") else ""
            print(
                f"{marker} [{event.get('timestamp')}] {event.get('world')}{speaker} "
                f"{event.get('text', '')}"
            )
        print(f"{result.get('matches', 0)} match(es)", file=sys.stderr)
        return 0
    finally:
        await client.stop()
        await client.event_bus.close()


def _run_releases_cli(action: str) -> int:
    from tfr.installations import managed_release_status

    status = managed_release_status()
    if status.get("managed") is not True:
        print("TFR is not running from a managed release installation.")
        return 0
    installed_count = status.get("installed_count")
    installed_bytes = status.get("installed_bytes")
    print(
        f"Managed releases: {installed_count if installed_count is not None else 'unknown'} "
        f"({installed_bytes if installed_bytes is not None else 'unknown'} bytes); pruning "
        f"{'enabled' if status.get('pruning_enabled') else 'deferred'}; "
        f"retain {status.get('retention_target', 5)} recent"
    )
    if status.get("installation_busy") is True:
        print("Installation/update in progress; detailed inventory is temporarily unavailable.")
    if status.get("deferred_reason") == "host-reboot-required":
        print("Cleanup is deferred until this host reboots.")
    releases = status.get("releases", [])
    if action == "list":
        for release in releases:
            reasons = ", ".join(str(item) for item in release.get("reasons", []))
            print(f"{release.get('release_id')} [{reasons or 'eligible for cleanup'}]")
    cleanup = status.get("last_cleanup")
    if isinstance(cleanup, dict):
        print(
            f"Last cleanup: {cleanup.get('timestamp')}; "
            f"deleted {len(cleanup.get('deleted', []))}; "
            f"reclaimed {cleanup.get('reclaimed_bytes', 0)} bytes; "
            f"failures {len(cleanup.get('failures', []))}"
        )
    return 0


def run(argv: Sequence[str] | None = None) -> int:
    original_arguments = list(argv) if argv is not None else sys.argv[1:]
    if not original_arguments:
        default_mode = _configured_default_mode()
        if default_mode is not None:
            original_arguments = [default_mode]
            argv = original_arguments
    if original_arguments and original_arguments[0] == "config":
        from tfr.configuration_cli import run_config_cli

        return run_config_cli(original_arguments[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.mode == "ui":
        reconcile_remote_ui_deployment()
    network_arguments = (
        any(
            value is not None
            for value in (
                args.listen_host,
                args.gateway_host,
                args.token_file,
                args.tls_cert,
                args.tls_key,
                args.tls_ca,
                args.tls_server_name,
            )
        )
        or args.listen_port != DEFAULT_GATEWAY_PORT
        or args.gateway_port != DEFAULT_GATEWAY_PORT
    )

    if args.profile is not None and args.mode != "doctor":
        print("tfr: --profile requires doctor mode", file=sys.stderr)
        return 2

    if args.mode == "recall":
        if args.admin_action not in {"query", "status"}:
            print("tfr: recall mode requires query or status", file=sys.stderr)
            return 2
        if args.words is not None and args.regexp is not None:
            print("tfr: --words and --regexp are mutually exclusive", file=sys.stderr)
            return 2
        if network_arguments:
            print(
                "tfr: recall uses the active Gateway profile or --socket; direct network "
                "options are not accepted",
                file=sys.stderr,
            )
            return 2
        try:
            return asyncio.run(_run_recall_cli(args))
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            print(f"tfr: recall error: {exc}", file=sys.stderr)
            return 2

    if args.mode == "releases":
        if args.admin_action not in {"status", "list"}:
            print("tfr: releases mode requires status or list", file=sys.stderr)
            return 2
        return _run_releases_cli(args.admin_action)

    if args.mode == "profiles":
        from tfr.gateway_profiles import GatewayProfileStore

        store = GatewayProfileStore()
        if args.admin_action == "list":
            active = store.active
            for profile in store.profiles():
                marker = "*" if active is not None and active.name == profile.name else " "
                print(
                    f"{marker} {profile.name}  {profile.host}:{profile.port}  "
                    f"TLS {profile.tls_server_name}"
                )
            return 0
        if args.admin_action == "export":
            if args.path is None or not args.include_token:
                print(
                    "tfr: profiles export requires --path PATH --include-token for a "
                    "complete recovery bundle",
                    file=sys.stderr,
                )
                return 2
            try:
                destination = store.export_recovery(args.path)
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"tfr: profile export failed: {exc}", file=sys.stderr)
                return 2
            print(
                f"Wrote private UI recovery bundle to {destination}. It contains a live "
                "Gateway token."
            )
            return 0
        if args.admin_action == "restore":
            if (
                args.path is None
                or args.same_ui == (args.new_ui_name is not None)
                or args.include_token
            ):
                print(
                    "tfr: profiles restore requires --path PATH and exactly one of "
                    "--same-ui or --new-ui-name NAME",
                    file=sys.stderr,
                )
                return 2
            try:
                restored = store.restore_recovery(
                    args.path,
                    recover_identity=args.same_ui,
                    ui_name=args.new_ui_name,
                )
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"tfr: profile restore failed: {exc}", file=sys.stderr)
                return 2
            print(
                f"Restored profile {restored.name} for {restored.host}:{restored.port}. "
                "Run tfr doctor or start the UI to verify it."
            )
            return 0
        print("tfr: profiles mode requires list, export, or restore", file=sys.stderr)
        return 2

    if args.mode == "admin":
        if args.admin_action not in {"restart-gateway", "reload-tls"}:
            print("tfr: admin mode requires restart-gateway or reload-tls", file=sys.stderr)
            return 2
        if args.check_config or args.replay is not None or network_arguments:
            print(f"tfr: admin {args.admin_action} accepts only --socket", file=sys.stderr)
            return 2
        from tfr.gateway import default_gateway_socket
        from tfr.world_connector import request_gateway_restart

        gateway_path = args.socket or default_gateway_socket()
        if args.admin_action == "reload-tls":
            from tfr.gateway_client import GatewayClient

            async def reload_tls() -> str:
                client = await GatewayClient.connect(gateway_path, allow_empty_worlds=True)
                client.start()
                try:
                    return await client.reload_gateway_tls()
                finally:
                    await client.stop()
                    await client.event_bus.close()

            try:
                expires = asyncio.run(reload_tls())
            except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
                print(f"tfr: Gateway TLS reload failed: {exc}", file=sys.stderr)
                return 2
            print(f"Gateway TLS certificate reloaded; expires {expires}.")
            return 0
        connector_path = gateway_path.with_name(f"{gateway_path.name}.worlds")
        try:
            asyncio.run(request_gateway_restart(connector_path))
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            print(f"tfr: Gateway application restart failed: {exc}", file=sys.stderr)
            return 2
        print("Gateway application restart requested; world connections remain active.")
        return 0

    if args.admin_action is not None:
        print(
            "tfr: restart-gateway is an admin action, not a gateway action.\n"
            "Run: tfr admin restart-gateway [--socket PATH]",
            file=sys.stderr,
        )
        return 2

    if args.rollback_plugin is not None:
        if (
            args.mode is not None
            or args.check_config
            or args.replay is not None
            or args.socket is not None
            or network_arguments
            or args.device_name is not None
            or args.device_id is not None
        ):
            print(
                "tfr: --rollback-plugin cannot be combined with runtime or transport options",
                file=sys.stderr,
            )
            return 2
        try:
            bundle = load_configuration(args.config)
            from tfr.plugin_sources import plugin_source_id

            exact_matches = [
                source
                for source in bundle.main.plugins.sources
                if plugin_source_id(source.repo, source.path) == args.rollback_plugin
            ]
            matches = exact_matches or [
                source
                for source in bundle.main.plugins.sources
                if source.repo == args.rollback_plugin
            ]
            if len(matches) != 1:
                raise ValueError("--rollback-plugin must name exactly one configured plugin source")
            source = matches[0]
            if source.policy not in {"stable-auto", "stable-notify"}:
                raise ValueError("plugin rollback requires a stable plugin source policy")
            from tfr.plugin_releases import (
                PluginReleaseLayout,
                current_plugin_release,
                rollback_plugin_release,
            )
            from tfr.plugin_sources import normalize_repo_url, stable_source_slug

            repo_url = normalize_repo_url(source.repo)
            layout = PluginReleaseLayout(
                (
                    bundle.main.plugins.state_directory.expanduser()
                    / "managed"
                    / stable_source_slug(source)
                ).resolve()
            )
            manifest_url = str(source.manifest_url)
            rollback_plugin_release(
                layout,
                repo_url=repo_url,
                manifest_url=manifest_url,
                source_path=source.path,
            )
            current = current_plugin_release(
                layout,
                repo_url=repo_url,
                manifest_url=manifest_url,
                source_path=source.path,
            )
            if current is None:  # pragma: no cover - rollback guarantees a current release
                raise ValueError("plugin rollback did not activate a release")
            print(f"Rolled back {source.repo} to {current[1].version} at {current[1].commit}.")
            if source.policy == "stable-auto":
                print(
                    "Set this source to stable-notify before the next launch to hold the rollback.",
                    file=sys.stderr,
                )
            return 0
        except (ConfigurationError, OSError, RuntimeError, ValueError) as exc:
            print(f"tfr: plugin rollback error: {exc}", file=sys.stderr)
            return 2

    if args.replay is not None:
        if (
            args.check_config
            or args.mode is not None
            or args.socket is not None
            or network_arguments
            or args.device_name is not None
            or args.device_id is not None
        ):
            print(
                "tfr: --replay cannot be combined with gateway mode, --socket, or --check-config",
                file=sys.stderr,
            )
            return 2
        from tfr.replay import ReplayError, run_replay

        try:
            return asyncio.run(run_replay(args.replay))
        except ReplayError as exc:
            print(f"tfr: replay error: {exc}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            return 130

    if args.mode in {"pair", "devices", "revoke-device"}:
        expected_device_name = args.mode == "pair"
        expected_device_id = args.mode == "revoke-device"
        if (
            args.check_config
            or network_arguments
            or (args.device_name is not None) != expected_device_name
            or (args.device_id is not None) != expected_device_id
            or (args.gateway is not None and args.mode != "pair")
        ):
            print(
                "tfr: web device administration accepts only --socket plus its required "
                "device option",
                file=sys.stderr,
            )
            return 2
        gateway_target: str | None = None
        if args.gateway is not None:
            from tfr.gateway_transport import normalize_web_gateway_target

            gateway_target = normalize_web_gateway_target(args.gateway)
            if gateway_target is None:
                print(
                    f"tfr: invalid --gateway address {args.gateway!r}; expected HOST:PORT",
                    file=sys.stderr,
                )
                return 2
        try:
            from tfr.gateway_admin import (
                create_device_pairing_url,
                list_web_devices,
                revoke_web_device,
            )

            if args.mode == "pair":
                pairing_url = asyncio.run(create_device_pairing_url(args.socket, args.device_name))
                if gateway_target is not None:
                    expected_origin = f"https://{gateway_target}"
                    actual_origin = pairing_url.split("/#", 1)[0].rstrip("/")
                    if actual_origin != expected_origin:
                        print(
                            f"tfr: the Gateway's direct origin is {actual_origin}, not "
                            f"{expected_origin}; configure web_gateway.transport 'direct' with "
                            "direct_host/direct_port to match",
                            file=sys.stderr,
                        )
                        return 2
                print(pairing_url)
            elif args.mode == "devices":
                devices = asyncio.run(list_web_devices(args.socket))
                if not devices:
                    print("No paired web devices.")
                for device in devices:
                    worlds = ",".join(str(world) for world in device["allowed_worlds"])
                    print(
                        f"{device['device_id']}  {device['label']}  "
                        f"{device['tailscale_login']}  {device['scope']}  {worlds}  "
                        f"expires {device['expires_at']}"
                    )
            else:
                try:
                    device_id = UUID(args.device_id)
                except (TypeError, ValueError, AttributeError):
                    raise ValueError("--device-id must be a UUID") from None
                asyncio.run(revoke_web_device(args.socket, device_id))
                print(f"Revoked web device {device_id}.")
            return 0
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            print(f"tfr: web device administration error: {exc}", file=sys.stderr)
            return 2

    if args.device_name is not None or args.device_id is not None:
        print("tfr: web device options require a device administration mode", file=sys.stderr)
        return 2

    if args.mode == "doctor":
        if args.profile is None:
            print("tfr: doctor mode requires --profile", file=sys.stderr)
            return 2
        from tfr.doctor import run_doctor

        try:
            return asyncio.run(
                run_doctor(
                    profile=args.profile,
                    config=args.config,
                    socket_path=args.socket,
                    listen_host=args.listen_host,
                    listen_port=args.listen_port,
                    gateway_host=args.gateway_host,
                    gateway_port=args.gateway_port,
                    token_file=args.token_file,
                    tls_certificate=args.tls_cert,
                    tls_private_key=args.tls_key,
                    tls_ca=args.tls_ca,
                    tls_server_name=args.tls_server_name,
                    compatibility=args.compatibility,
                    json_output=args.json,
                )
            )
        except KeyboardInterrupt:
            return 130

    if args.check_config and (args.socket is not None or network_arguments):
        print("tfr: transport options cannot be combined with --check-config", file=sys.stderr)
        return 2

    if not args.check_config:
        if args.mode == "ui":
            if (
                args.listen_host is not None
                or args.listen_port != DEFAULT_GATEWAY_PORT
                or args.tls_cert is not None
                or args.tls_key is not None
            ):
                print(
                    "tfr: --listen-host, --tls-cert, and --tls-key require gateway mode",
                    file=sys.stderr,
                )
                return 2
            if args.gateway_host is not None and args.socket is not None:
                print(
                    "tfr: UI mode accepts either --socket or --gateway-host, not both",
                    file=sys.stderr,
                )
                return 2
            if args.gateway_host is None and (
                args.gateway_port != DEFAULT_GATEWAY_PORT
                or any(
                    value is not None
                    for value in (args.token_file, args.tls_ca, args.tls_server_name)
                )
            ):
                print(
                    "tfr: --token-file and UI TLS options require --gateway-host", file=sys.stderr
                )
                return 2
            if args.gateway_host is not None and args.token_file is None:
                print("tfr: --gateway-host requires --token-file", file=sys.stderr)
                return 2
        elif args.mode == "gateway":
            if (
                args.gateway_host is not None
                or args.gateway_port != DEFAULT_GATEWAY_PORT
                or args.tls_ca is not None
                or args.tls_server_name is not None
            ):
                print("tfr: --gateway-host and UI TLS options require ui mode", file=sys.stderr)
                return 2
            if args.listen_host is None and (
                args.listen_port != DEFAULT_GATEWAY_PORT
                or any(
                    value is not None for value in (args.token_file, args.tls_cert, args.tls_key)
                )
            ):
                print("tfr: network gateway options require --listen-host", file=sys.stderr)
                return 2
            if args.listen_host is not None and any(
                value is None for value in (args.token_file, args.tls_cert, args.tls_key)
            ):
                print(
                    "tfr: --listen-host requires --token-file, --tls-cert, and --tls-key",
                    file=sys.stderr,
                )
                return 2
        elif network_arguments:
            print("tfr: network gateway options require gateway or ui mode", file=sys.stderr)
            return 2

    if args.mode == "ui" and not args.check_config:
        try:
            configuration_file_exists = args.config.exists()
            try:
                configuration = load_ui_configuration(args.config)
            except ConfigurationError:
                if args.config.exists():
                    raise
                configuration = UiConfiguration(main_path=args.config.resolve(), main=MainConfig())
            from tfr.gateway_client import run_gateway_ui

            if args.gateway_host is None and args.socket is not None:
                return asyncio.run(run_gateway_ui(configuration, args.socket))
            if args.gateway_host is None:
                from tfr.gateway_profiles import GatewayProfileStore, interactive_gateway_setup

                profiles = GatewayProfileStore()
                active = profiles.active
                if active is None and configuration_file_exists:
                    return asyncio.run(run_gateway_ui(configuration, args.socket))
                active = active or interactive_gateway_setup(profiles)
                return asyncio.run(
                    run_gateway_ui(
                        configuration,
                        gateway_host=active.host,
                        gateway_port=active.port,
                        token_file=None,
                        tls_ca=Path(active.tls_ca) if active.tls_ca else None,
                        tls_server_name=active.tls_server_name,
                        client_id=active.ui_id,
                        gateway_profiles=profiles,
                        auth_token=profiles.credentials.load(active.credential_reference),
                        desired_ui_name=active.ui_name,
                    )
                )
            return asyncio.run(
                run_gateway_ui(
                    configuration,
                    gateway_host=args.gateway_host,
                    gateway_port=args.gateway_port,
                    token_file=args.token_file,
                    tls_ca=args.tls_ca,
                    tls_server_name=args.tls_server_name,
                )
            )
        except ConfigurationError as exc:
            print(f"tfr: configuration error: {exc}", file=sys.stderr)
            return 2
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            print(f"tfr: gateway error: {exc}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            return 130

    if (
        args.mode == "gateway"
        and not args.check_config
        and os.environ.get("TFR_GATEWAY_APP") != "1"
    ):
        from tfr.gateway import default_gateway_socket
        from tfr.world_connector import launch_gateway_supervisor

        gateway_path = args.socket or default_gateway_socket()
        connector_path = gateway_path.with_name(f"{gateway_path.name}.worlds")
        launch_gateway_supervisor(connector_path, original_arguments)
        raise RuntimeError("gateway supervisor exec unexpectedly returned")

    try:
        if args.mode == "gateway":
            bootstrap = load_gateway_bootstrap(args.config)
            bundle = gateway_bootstrap_bundle(bootstrap)
        else:
            bundle = load_configuration(args.config)
    except ConfigurationError as exc:
        print(f"tfr: configuration error: {exc}", file=sys.stderr)
        return 2

    for warning in bundle.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if args.check_config:
        print(
            "Configuration valid: "
            f"{len(bundle.worlds.worlds)} world(s), {len(bundle.agents.agents)} agent(s)."
        )
        return 0
    if args.socket is not None and args.mode not in {"gateway", "ui"}:
        print("tfr: --socket requires gateway or ui mode", file=sys.stderr)
        return 2
    if args.mode != "gateway" and not bundle.worlds.worlds:
        print("tfr: configuration error: no worlds are configured", file=sys.stderr)
        return 2

    try:
        if args.mode == "gateway":
            from tfr.gateway import run_gateway

            if args.listen_host is None:
                return asyncio.run(run_gateway(bundle, args.socket))
            return asyncio.run(
                run_gateway(
                    bundle,
                    args.socket,
                    listen_host=args.listen_host,
                    listen_port=args.listen_port,
                    token_file=args.token_file,
                    tls_certificate=args.tls_cert,
                    tls_private_key=args.tls_key,
                )
            )
        from tfr.tui import run_client

        return asyncio.run(run_client(bundle))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"tfr: gateway error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


def main() -> None:
    raise SystemExit(run())
