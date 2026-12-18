"""Command line entry points and bounded service startup."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import logging
import os
import signal
import sys
from pathlib import Path

from . import __version__
from .config import (
    DEFAULT_CONFIG,
    SUPPORTED_CONTRACT_SERIES,
    ConfigurationError,
    contract_series,
    load_settings,
)
from .runtime_types import RuntimeIncompatible

EXAMPLE = """# Edit the Discord IDs and code root before running doctor.
[discord]
guild_id = 0
owner_ids = []
token_env = "DISCORD_BOT_TOKEN"

[runtime]
binary = "~/.local/bin/polytoken"
# Patch releases within a supported series are accepted automatically.
expected_version = "0.10.3"
max_sessions = 3
cli_timeout_seconds = 180

[storage]
path = "~/.local/state/polytoken-discord/state.db"

[discovery]
refresh_seconds = 30
max_projects = 200
max_entries = 5000

[discovery.roots.code]
path = "~/projects"
depth = 1
"""


@contextlib.contextmanager
def instance_lock(database: Path):
    """Prevent two gateway instances from consuming the same durable queue."""
    database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(str(database) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigurationError(
                "Another gateway already owns this database."
            ) from exc
        yield
    finally:
        os.close(descriptor)


async def doctor(config_path: Path) -> None:
    from .discovery import ProjectDiscovery
    from .runtime import PolytokenRuntime

    settings = load_settings(config_path)
    runtime = PolytokenRuntime(
        binary=str(settings.binary),
        expected_version=settings.expected_version,
        cli_timeout=settings.cli_timeout_seconds,
        environment=settings.child_environment(),
    )
    try:
        version = await runtime.check_version()
        if contract_series(version) in SUPPORTED_CONTRACT_SERIES:
            print(f"[ok] Polytoken {version}; validated contract series")
        else:
            print(
                f"[notice] Polytoken {version} is outside validated contract series "
                f"({', '.join(SUPPORTED_CONTRACT_SERIES)}); using capability-based compatibility"
            )
        if hasattr(runtime, "check_contracts"):
            issues = await runtime.check_contracts()
            if issues:
                raise RuntimeIncompatible(
                    "Breaking contract drift detected: " + "; ".join(issues),
                    code="contract_drift",
                )
            print("[ok] Live CLI and OpenAPI contract surface verified")
        discovery = ProjectDiscovery(settings)
        available = await discovery.refresh()
        print(
            f"[ok] {len(available)} available projects; {len(settings.discovery_roots)} configured discovery root(s)"
        )
        for warning in discovery.warnings:
            print(f"[notice] {warning}")
        print(f"[ok] {len(settings.owner_ids)} authorized Discord owner(s)")
        settings.token()
        print("[ok] Discord token environment variable is present (value hidden)")
        settings.database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not os.access(settings.database.parent, os.W_OK):
            raise ConfigurationError("The state directory is not writable.")
        print("[ok] State directory is writable")
        print(
            "[pending] Live Discord login, channel permissions, provider credentials, and Pi reboot test are checked during deployment."
        )
    finally:
        await runtime.close()


async def serve(config_path: Path) -> None:
    from .discord_client import BridgeClient
    from .runtime import PolytokenRuntime
    from .storage import Store

    settings = load_settings(config_path)
    token = settings.token()
    runtime = PolytokenRuntime(
        binary=str(settings.binary),
        expected_version=settings.expected_version,
        cli_timeout=settings.cli_timeout_seconds,
        environment=settings.child_environment(),
    )
    await runtime.check_version()
    with instance_lock(settings.database):
        store = await Store.open(settings.database)
        client = BridgeClient(settings, store, runtime)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        try:
            async with client:
                connection = asyncio.create_task(
                    client.start(token), name="discord-connection"
                )
                ready = asyncio.create_task(
                    client.wait_until_ready(), name="discord-readiness"
                )
                stopping = asyncio.create_task(stop.wait(), name="stop-signal")
                try:
                    done, _ = await asyncio.wait(
                        {connection, ready, stopping},
                        timeout=settings.startup_timeout_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if connection in done:
                        await connection
                        raise ConfigurationError("Discord disconnected during startup.")
                    if stopping in done:
                        return
                    if ready not in done:
                        raise ConfigurationError(
                            "Discord startup exceeded 60 seconds. Check the token, guild ID, intents, permissions, and network."
                        )
                    await ready
                    done, _ = await asyncio.wait(
                        {connection, stopping}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if connection in done:
                        await connection
                finally:
                    for task in (ready, stopping):
                        task.cancel()
                    await client.engine.close()
                    await client.close()
                    connection.cancel()
                    await asyncio.gather(
                        connection, ready, stopping, return_exceptions=True
                    )
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)
            await store.close()
            await runtime.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="A project-aware Discord client for Polytoken."
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "init",
        help="Write a new configuration template without overwriting existing files",
    )
    commands.add_parser(
        "doctor",
        help="Validate configuration and the pinned runtime without contacting Discord",
    )
    commands.add_parser("serve", help="Run the Discord gateway in the foreground")
    args = parser.parse_args(argv)
    os.umask(0o077)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        if args.command == "init":
            path = args.config.expanduser()
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as stream:
                stream.write(EXAMPLE)
            path.chmod(0o600)
            print(
                f"Created {path}. Set your guild/owner IDs and project paths, and provide DISCORD_BOT_TOKEN in the environment."
            )
        else:
            asyncio.run(
                doctor(args.config) if args.command == "doctor" else serve(args.config)
            )
        return 0
    except (ConfigurationError, FileExistsError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        logging.getLogger(__name__).error("Service failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
