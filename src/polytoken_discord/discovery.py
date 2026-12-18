"""Bounded project discovery within explicitly configured filesystem roots."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import DiscoveryRoot, Project, Settings

EXCLUDED_DIRECTORY_NAMES = frozenset(
    {
        "__pycache__",
        "node_modules",
        "bower_components",
        "vendor",
        "build",
        "dist",
        "target",
        "venv",
        "env",
        "site-packages",
        "coverage",
        "htmlcov",
        "out",
    }
)
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_WARNINGS = 20


class ProjectUnavailable(ValueError):
    """A previously selected directory is no longer authorized or available."""


@dataclass(frozen=True)
class _Record:
    project: Project
    root: DiscoveryRoot | None = None


@dataclass
class _Scan:
    max_projects: int
    max_entries: int
    records: dict[str, _Record] = field(default_factory=dict)
    paths: set[Path] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)
    partial: bool = False
    scanned_entries: int = 0
    exhausted: bool = False

    def warn(self, message: str) -> None:
        self.partial = True
        bounded = message[:300]
        if len(self.warnings) < _MAX_WARNINGS and bounded not in self.warnings:
            self.warnings.append(bounded)

    def project_limit(self) -> None:
        self.warn(
            f"Project limit ({self.max_projects}) reached; the list may be incomplete."
        )
        self.exhausted = True


def _excluded(name: str) -> bool:
    return name.startswith(".") or name.casefold() in EXCLUDED_DIRECTORY_NAMES


def _canonical_directory(path: Path) -> None:
    """Require the same absolute directory, without a newly introduced symlink."""
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise ProjectUnavailable(
                "The directory path changed or contains a symlink."
            )
        mode = path.stat(follow_symlinks=False).st_mode
        if not stat.S_ISDIR(mode) or not os.access(path, os.R_OK | os.X_OK):
            raise ProjectUnavailable("The project directory is unavailable.")
    except (OSError, RuntimeError) as exc:
        raise ProjectUnavailable("The project directory is unavailable.") from exc


def _validate_record(record: _Record) -> Project:
    project = record.project
    _canonical_directory(project.path)
    if record.root is not None:
        root = record.root
        _canonical_directory(root.path)
        try:
            relative = project.path.relative_to(root.path)
        except ValueError as exc:
            raise ProjectUnavailable(
                "The project is outside its configured root."
            ) from exc
        if not 1 <= len(relative.parts) <= root.depth or any(
            _excluded(part) for part in relative.parts
        ):
            raise ProjectUnavailable(
                "The project no longer matches its discovery root."
            )
        current = root.path
        for part in relative.parts:
            current /= part
            _canonical_directory(current)
    return project


def _matches_open_directory(path: Path, descriptor: int) -> bool:
    """Do not publish an entry replaced while its parent was being scanned."""
    try:
        _canonical_directory(path)
        expected = path.stat(follow_symlinks=False)
        actual = os.fstat(descriptor)
        return (expected.st_dev, expected.st_ino) == (actual.st_dev, actual.st_ino)
    except (OSError, ProjectUnavailable):
        return False


def _discovered_project(root: DiscoveryRoot, path: Path) -> Project:
    identity = "dir:" + hashlib.sha256(os.fsencode(str(path))).hexdigest()
    label = f"{root.name}/{path.relative_to(root.path).as_posix()}"
    return Project(identity, path, label)


def _scan_directory(
    root: DiscoveryRoot,
    path: Path,
    descriptor: int,
    depth: int,
    scan: _Scan,
) -> None:
    names: list[str] = []
    try:
        with os.scandir(descriptor) as entries:
            while True:
                if scan.scanned_entries >= scan.max_entries:
                    scan.warn(
                        f"Entry limit ({scan.max_entries}) reached; the list may be incomplete."
                    )
                    scan.exhausted = True
                    break
                try:
                    entry = next(entries)
                except StopIteration:
                    break
                scan.scanned_entries += 1
                if _excluded(entry.name) or entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    names.append(entry.name)
    except OSError:
        scan.warn(
            f"Could not read directory {root.name}/{path.relative_to(root.path)}."
        )
        return

    # Even when the entry budget ends, publish the bounded set already read.
    entry_budget_ended = scan.exhausted
    for name in sorted(names, key=lambda value: (value.casefold(), value)):
        child = path / name
        try:
            child_descriptor = os.open(name, _DIRECTORY_FLAGS, dir_fd=descriptor)
        except OSError:
            scan.warn(
                f"Directory changed or is unavailable: {root.name}/{child.relative_to(root.path)}."
            )
            continue
        try:
            if not _matches_open_directory(child, child_descriptor):
                scan.warn(
                    f"Directory changed during scan: {root.name}/{child.relative_to(root.path)}."
                )
                continue
            if child not in scan.paths:
                if len(scan.records) >= scan.max_projects:
                    scan.project_limit()
                    return
                project = _discovered_project(root, child)
                scan.records[project.name] = _Record(project, root)
                scan.paths.add(child)
            if depth < root.depth and not scan.exhausted:
                _scan_directory(root, child, child_descriptor, depth + 1, scan)
            if scan.exhausted and not entry_budget_ended:
                return
        finally:
            os.close(child_descriptor)


def _scan_projects(settings: Settings) -> _Scan:
    scan = _Scan(settings.discovery_max_projects, settings.discovery_max_entries)
    for name, project in sorted(settings.projects.items()):
        try:
            _validate_record(_Record(project))
        except ProjectUnavailable:
            scan.warn(f"Explicit project {name!r} is no longer available.")
            continue
        if project.path in scan.paths:
            continue
        if len(scan.records) >= scan.max_projects:
            scan.project_limit()
            break
        scan.records[name] = _Record(project)
        scan.paths.add(project.path)

    for name, root in sorted(settings.discovery_roots.items()):
        if scan.exhausted:
            break
        if len(scan.records) >= scan.max_projects:
            scan.project_limit()
            break
        try:
            _canonical_directory(root.path)
            descriptor = os.open(root.path, _DIRECTORY_FLAGS)
        except (OSError, ProjectUnavailable):
            scan.warn(
                f"Discovery root {name!r} is unavailable; check its configured path."
            )
            continue
        try:
            if not _matches_open_directory(root.path, descriptor):
                scan.warn(f"Discovery root {name!r} changed during the scan.")
                continue
            _scan_directory(root, root.path, descriptor, 1, scan)
        finally:
            os.close(descriptor)
    return scan


class ProjectDiscovery:
    """Refresh a bounded project snapshot without blocking the Discord loop."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._records = {
            name: _Record(project) for name, project in settings.projects.items()
        }
        self._warnings: tuple[str, ...] = (
            ("Project discovery has not run yet.",) if settings.discovery_roots else ()
        )
        self._partial = bool(settings.discovery_roots)
        self._scanned_entries = 0
        self._last_refreshed_at: float | None = None
        self._refresh_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    @property
    def warnings(self) -> tuple[str, ...]:
        return self._warnings

    @property
    def partial(self) -> bool:
        return self._partial

    @property
    def scanned_entries(self) -> int:
        return self._scanned_entries

    @property
    def last_refreshed_at(self) -> float | None:
        return self._last_refreshed_at

    def projects(self) -> tuple[Project, ...]:
        seen: set[Path] = set()
        ordered: list[Project] = []
        for record in sorted(
            self._records.values(),
            key=lambda record: (
                record.project.display_name.casefold(),
                record.project.name,
            ),
        ):
            # Multiple explicit aliases may target one folder; list it once.
            if record.project.path in seen:
                continue
            seen.add(record.project.path)
            ordered.append(record.project)
        return tuple(ordered)

    async def refresh(self) -> tuple[Project, ...]:
        async with self._refresh_lock:
            scan = await asyncio.to_thread(_scan_projects, self.settings)
            self._records = scan.records
            self._warnings = tuple(scan.warnings)
            self._partial = scan.partial
            self._scanned_entries = scan.scanned_entries
            self._last_refreshed_at = time.time()
            return self.projects()

    async def resolve(
        self, project_id: str, *, bound_path: str | Path | None = None
    ) -> Project:
        record = self._records.get(project_id)
        if record is None:
            # Explicit aliases remain authorized even if the visible snapshot
            # is truncated or a second manual alias names the same directory.
            manual = self.settings.projects.get(project_id)
            if manual is not None:
                record = _Record(manual)
        if bound_path is not None:
            recorded_path = Path(bound_path)
            if record is not None and record.project.path != recorded_path:
                raise ProjectUnavailable(
                    "The configured project no longer matches this channel's recorded directory."
                )
            if record is None and recorded_path.is_absolute():
                for _, root in sorted(self.settings.discovery_roots.items()):
                    try:
                        relative = recorded_path.relative_to(root.path)
                    except ValueError:
                        continue
                    if not 1 <= len(relative.parts) <= root.depth or any(
                        _excluded(part) for part in relative.parts
                    ):
                        continue
                    project = _discovered_project(root, recorded_path)
                    if project.name == project_id:
                        record = _Record(project, root)
                        break
        if record is None:
            raise ProjectUnavailable(
                "That project is no longer in the available list. Refresh and choose again."
            )
        try:
            return await asyncio.to_thread(_validate_record, record)
        except ProjectUnavailable as exc:
            raise ProjectUnavailable(
                f"Project {record.project.display_name!r} changed or is unavailable. Refresh and choose again."
            ) from exc

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        await self.refresh()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="project-discovery")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.settings.discovery_refresh_seconds)
            await self.refresh()

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
