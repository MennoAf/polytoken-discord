"""Explicit configuration for the Discord client and pinned runtime."""

from __future__ import annotations

import logging
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_CONFIG = Path("~/.config/polytoken-discord/config.toml")

# Variable names copied from the service environment into spawned Polytoken
# processes when [runtime.environment] does not override passthrough.
DEFAULT_ENVIRONMENT_PASSTHROUGH = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "TERM",
)

ENVIRONMENT_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Validated contract series this adapter holds exported native contracts for.
# Unvalidated minor series are allowed with a warning; runtime compatibility is
# enforced via /sync protocol version 1 and REQUIRED_FEATURES. To validate a new
# series, run scripts/check-contracts.sh against its binary, export the
# contracts under contracts/<version>/, and add its series here.
SUPPORTED_CONTRACT_SERIES = ("0.9", "0.10")
DEFAULT_EXPECTED_VERSION = "0.10.3"


class ConfigurationError(ValueError):
    """A configuration problem that the operator can correct."""


@dataclass(frozen=True)
class Project:
    name: str
    path: Path
    label: str | None = None

    @property
    def display_name(self) -> str:
        # Unlabeled aliases surface as the folder name they point at, not the
        # alias key ("aio" -> "AIO_cleanroom"), so the picker matches what the
        # operator sees on disk.
        return self.label or self.path.name


@dataclass(frozen=True)
class DiscoveryRoot:
    name: str
    path: Path
    depth: int = 1


@dataclass(frozen=True)
class Settings:
    guild_id: int
    owner_ids: frozenset[int]
    token_env: str
    binary: Path
    expected_version: str
    max_sessions: int
    cli_timeout_seconds: float
    database: Path
    projects: dict[str, Project]
    attachment_limit_bytes: int = 20 * 1024 * 1024
    max_prompt_characters: int = 100_000
    max_queue_per_session: int = 20
    startup_timeout_seconds: float = 60
    discovery_roots: dict[str, DiscoveryRoot] = field(default_factory=dict)
    discovery_refresh_seconds: float = 30
    discovery_max_projects: int = 200
    discovery_max_entries: int = 5000
    environment_passthrough: tuple[str, ...] = DEFAULT_ENVIRONMENT_PASSTHROUGH
    environment_set: dict[str, str] = field(default_factory=dict)

    @property
    def attachment_directory(self) -> Path:
        return self.database.parent / "attachments"

    def token(self) -> str:
        value = os.environ.get(self.token_env, "").strip()
        if not value:
            raise ConfigurationError(
                f"Set {self.token_env} in the service environment. "
                "The Discord token does not belong in config.toml."
            )
        return value

    def authorized(self, guild_id: int | None, user_id: int) -> bool:
        return guild_id == self.guild_id and user_id in self.owner_ids

    def child_environment(self) -> dict[str, str]:
        """Curated environment for spawned Polytoken processes.

        Default-deny: only allowlisted variable names pass through from this
        process's environment, plus explicit runtime.environment.set values.
        The Discord token variable is rejected at load time, so it is never
        present here. Callers that spawn Polytoken must use this instead of
        inheriting the service environment.
        """
        child: dict[str, str] = {}
        for name in self.environment_passthrough:
            value = os.environ.get(name)
            if value is not None:
                child[name] = value
        child.update(self.environment_set)
        return child


def _positive_int(value: object, field: str, maximum: int | None = None) -> int:
    if type(value) is not int or value <= 0:
        raise ConfigurationError(f"{field} must be a positive integer.")
    if maximum is not None and value > maximum:
        raise ConfigurationError(f"{field} must be at most {maximum}.")
    return value


def contract_series(version: str) -> str:
    """Return the major.minor contract series of a version string."""
    parts = version.strip().split(".")
    if (
        len(parts) < 3
        or not all(part.isdigit() for part in parts[:2])
        or not parts[2].strip()
    ):
        raise ConfigurationError(
            f"expected_version must look like X.Y.Z: {version!r}"
        )
    return f"{parts[0]}.{parts[1]}"


def _environment_name(value: object, field: str) -> str:
    if not isinstance(value, str) or not ENVIRONMENT_NAME_RE.fullmatch(value):
        raise ConfigurationError(f"{field} entries must be environment variable names.")
    return value


def _path(value: object, field: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{field} must be an absolute path or ~/path.")
    result = Path(value).expanduser()
    if not result.is_absolute():
        raise ConfigurationError(
            f"{field} must be absolute; relative paths are ambiguous in services."
        )
    try:
        return result.resolve()
    except RuntimeError as exc:
        raise ConfigurationError(f"{field} cannot contain a symlink loop.") from exc


def load_settings(path: Path = DEFAULT_CONFIG) -> Settings:
    try:
        with path.expanduser().open("rb") as stream:
            data = tomllib.load(stream)
        for section_name in ("discord", "runtime", "storage", "projects", "discovery"):
            if section_name in data and not isinstance(data[section_name], dict):
                raise ConfigurationError(f"{section_name} must be a TOML table.")
        discord = data["discord"]
        runtime = data["runtime"]
        owners = discord["owner_ids"]
        if not isinstance(owners, list) or not owners:
            raise ConfigurationError(
                "discord.owner_ids must contain at least one user ID."
            )
        token_env = discord.get("token_env", "DISCORD_BOT_TOKEN")
        if not isinstance(token_env, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", token_env
        ):
            raise ConfigurationError(
                "discord.token_env must be an environment variable name."
            )
        environment = runtime.get("environment", {})
        if not isinstance(environment, dict):
            raise ConfigurationError("runtime.environment must be a TOML table.")
        if "passthrough" in environment:
            raw_passthrough = environment["passthrough"]
            if not isinstance(raw_passthrough, list) or len(raw_passthrough) > 64:
                raise ConfigurationError(
                    "runtime.environment.passthrough must be a list of at most 64 variable names."
                )
            passthrough = tuple(
                _environment_name(item, "runtime.environment.passthrough")
                for item in raw_passthrough
            )
        else:
            passthrough = DEFAULT_ENVIRONMENT_PASSTHROUGH
        environment_set: dict[str, str] = {}
        if "set" in environment:
            raw_set = environment["set"]
            if not isinstance(raw_set, dict) or len(raw_set) > 64:
                raise ConfigurationError(
                    "runtime.environment.set must be a table of at most 64 string values."
                )
            for name, value in raw_set.items():
                _environment_name(name, "runtime.environment.set")
                if not isinstance(value, str) or len(value) > 8192:
                    raise ConfigurationError(
                        f"runtime.environment.set.{name} must be a string of at most 8192 characters."
                    )
                environment_set[name] = value
        if token_env in passthrough or token_env in environment_set:
            raise ConfigurationError(
                f"{token_env} must not be passed to spawned Polytoken processes."
            )
        version = runtime.get("expected_version", DEFAULT_EXPECTED_VERSION)
        if not isinstance(version, str):
            raise ConfigurationError(
                "runtime.expected_version must be a version string."
            )
        try:
            series = contract_series(version)
        except ConfigurationError as exc:
            raise ConfigurationError(
                f"runtime.expected_version is invalid: {exc}"
            ) from exc
        if series not in SUPPORTED_CONTRACT_SERIES:
            log.warning(
                "runtime.expected_version %s (series %s) is outside validated contract "
                "series (%s); continuing with capability-based compatibility checks. "
                "Run scripts/check-contracts.sh to validate this release.",
                version,
                series,
                ", ".join(SUPPORTED_CONTRACT_SERIES),
            )
        projects: dict[str, Project] = {}
        for name, section in data.get("projects", {}).items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
                raise ConfigurationError(f"Invalid project alias: {name!r}")
            if not isinstance(section, dict):
                raise ConfigurationError(
                    f"projects.{name} must be a TOML table containing path."
                )
            project_path = _path(section["path"], f"projects.{name}.path")
            if not project_path.is_dir():
                raise ConfigurationError(
                    f"Project {name!r} does not exist: {project_path}"
                )
            label = section.get("label")
            if label is not None and (
                not isinstance(label, str) or not label.strip() or len(label) > 128
            ):
                raise ConfigurationError(
                    f"projects.{name}.label must be nonempty text of at most 128 characters."
                )
            projects[name] = Project(name, project_path, label)
        discovery = data.get("discovery", {})
        configured_roots = discovery.get("roots", {})
        if not isinstance(configured_roots, dict):
            raise ConfigurationError("discovery.roots must be a TOML table.")
        roots: dict[str, DiscoveryRoot] = {}
        if len(configured_roots) > 32:
            raise ConfigurationError("Configure at most 32 discovery roots.")
        for name, section in configured_roots.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
                raise ConfigurationError(f"Invalid discovery root name: {name!r}")
            if not isinstance(section, dict):
                raise ConfigurationError(
                    f"discovery.roots.{name} must be a TOML table containing path."
                )
            roots[name] = DiscoveryRoot(
                name=name,
                path=_path(section["path"], f"discovery.roots.{name}.path"),
                depth=_positive_int(
                    section.get("depth", 1), f"discovery.roots.{name}.depth", 3
                ),
            )
        if not projects and not roots:
            raise ConfigurationError(
                "Configure a [discovery.roots.NAME] directory or an explicit [projects.NAME]."
            )
        return Settings(
            guild_id=_positive_int(discord["guild_id"], "discord.guild_id"),
            owner_ids=frozenset(
                _positive_int(owner, "discord.owner_ids") for owner in owners
            ),
            token_env=token_env,
            binary=_path(runtime["binary"], "runtime.binary"),
            expected_version=version,
            max_sessions=_positive_int(
                runtime.get("max_sessions", 3), "runtime.max_sessions", 32
            ),
            cli_timeout_seconds=float(
                _positive_int(
                    runtime.get("cli_timeout_seconds", 180),
                    "runtime.cli_timeout_seconds",
                    600,
                )
            ),
            database=_path(
                data.get("storage", {}).get(
                    "path", "~/.local/state/polytoken-discord/state.db"
                ),
                "storage.path",
            ),
            projects=projects,
            discovery_roots=roots,
            discovery_refresh_seconds=float(
                _positive_int(
                    discovery.get("refresh_seconds", 30),
                    "discovery.refresh_seconds",
                    3600,
                )
            ),
            discovery_max_projects=_positive_int(
                discovery.get("max_projects", 200), "discovery.max_projects", 1000
            ),
            discovery_max_entries=_positive_int(
                discovery.get("max_entries", 5000), "discovery.max_entries", 100_000
            ),
            attachment_limit_bytes=_positive_int(
                discord.get("attachment_limit_bytes", 20 * 1024 * 1024),
                "discord.attachment_limit_bytes",
                100 * 1024 * 1024,
            ),
            max_prompt_characters=_positive_int(
                discord.get("max_prompt_characters", 100_000),
                "discord.max_prompt_characters",
                1_000_000,
            ),
            max_queue_per_session=_positive_int(
                discord.get("max_queue_per_session", 20),
                "discord.max_queue_per_session",
                1000,
            ),
            environment_passthrough=passthrough,
            environment_set=environment_set,
        )
    except ConfigurationError:
        raise
    except (OSError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(f"Cannot load {path.expanduser()}: {exc}") from exc
