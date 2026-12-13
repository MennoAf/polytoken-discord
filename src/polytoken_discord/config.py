"""Explicit configuration for the Discord client and pinned runtime."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG = Path("~/.config/polytoken-discord/config.toml")


class ConfigurationError(ValueError):
    """A configuration problem that the operator can correct."""


@dataclass(frozen=True)
class Project:
    name: str
    path: Path
    label: str | None = None

    @property
    def display_name(self) -> str:
        return self.label or self.name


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


def _positive_int(value: object, field: str, maximum: int | None = None) -> int:
    if type(value) is not int or value <= 0:
        raise ConfigurationError(f"{field} must be a positive integer.")
    if maximum is not None and value > maximum:
        raise ConfigurationError(f"{field} must be at most {maximum}.")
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
        version = runtime.get("expected_version", "0.9.11")
        if version != "0.9.11":
            raise ConfigurationError(
                "This release's adapter supports Polytoken 0.9.11. Run the compatibility suite before changing that contract."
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
        )
    except ConfigurationError:
        raise
    except (OSError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(f"Cannot load {path.expanduser()}: {exc}") from exc
