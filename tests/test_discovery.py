"""Bounded filesystem discovery and revalidation of chosen project paths."""

import asyncio
import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

import polytoken_discord.discovery as discovery_module
from polytoken_discord.config import (
    ConfigurationError,
    DiscoveryRoot,
    Project,
    Settings,
    load_settings,
)
from polytoken_discord.discovery import (
    EXCLUDED_DIRECTORY_NAMES,
    ProjectDiscovery,
    ProjectUnavailable,
)


@pytest.fixture
def settings(tmp_path):
    root = tmp_path / "code"
    root.mkdir()
    return Settings(
        guild_id=10,
        owner_ids=frozenset({30}),
        token_env="TEST_DISCORD_TOKEN",
        binary=tmp_path / "polytoken",
        expected_version="0.9.11",
        max_sessions=3,
        cli_timeout_seconds=180,
        database=tmp_path / "state.db",
        projects={},
        discovery_roots={"code": DiscoveryRoot("code", root)},
    )


def make_dirs(root: Path, *names: str) -> None:
    for name in names:
        (root / name).mkdir(parents=True, exist_ok=True)


async def test_immediate_children_refresh_addition_and_removal(settings):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "weft/src", "sandbox")
    (root / "README.md").write_text("not a project directory")
    discovery = ProjectDiscovery(settings)
    projects = await discovery.refresh()
    assert {project.path for project in projects} == {root / "weft", root / "sandbox"}
    assert {project.display_name for project in projects} == {
        "code/weft",
        "code/sandbox",
    }
    assert not discovery.partial
    assert discovery.warnings == ()
    previous = next(project for project in projects if project.path == root / "weft")
    (root / "sandbox").rmdir()
    (root / "added").mkdir()
    projects = await discovery.refresh()
    assert {project.path for project in projects} == {root / "weft", root / "added"}
    assert await discovery.resolve(previous.name) == previous


@pytest.mark.parametrize("depth", [1, 2, 3])
async def test_depth_is_bounded_and_never_includes_the_root(settings, depth):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "a/b/c/d")
    settings = replace(
        settings, discovery_roots={"code": DiscoveryRoot("code", root, depth)}
    )
    projects = await ProjectDiscovery(settings).refresh()
    assert {len(project.path.relative_to(root).parts) for project in projects} == set(
        range(1, depth + 1)
    )
    assert root not in {project.path for project in projects}


async def test_hidden_build_dependency_and_vendor_directories_are_excluded(settings):
    root = settings.discovery_roots["code"].path
    required = {"vendor", "build", "dist", "node_modules", "target"}
    assert required <= EXCLUDED_DIRECTORY_NAMES
    names = [*EXCLUDED_DIRECTORY_NAMES, ".git", ".venv", ".private", "BUILD"]
    make_dirs(root, "real/src", *(f"{name}/hidden-project" for name in names))
    settings = replace(
        settings, discovery_roots={"code": DiscoveryRoot("code", root, 3)}
    )
    projects = await ProjectDiscovery(settings).refresh()
    assert {project.path for project in projects} == {root / "real", root / "real/src"}


async def test_symlinks_are_not_followed_even_when_target_is_inside_root(settings):
    root = settings.discovery_roots["code"].path
    outside = root.parent / "outside"
    make_dirs(root, "real")
    make_dirs(outside, "private-project")
    (root / "escape").symlink_to(outside, target_is_directory=True)
    (root / "alias").symlink_to(root / "real", target_is_directory=True)
    (root / "loop").symlink_to(root / "loop", target_is_directory=True)
    projects = await ProjectDiscovery(settings).refresh()
    assert {project.path for project in projects} == {root / "real"}


async def test_stable_identity_survives_refresh_and_root_display_name_changes(settings):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "weft")
    first = (await ProjectDiscovery(settings).refresh())[0]
    renamed = replace(settings, discovery_roots={"work": DiscoveryRoot("work", root)})
    second = (await ProjectDiscovery(renamed).refresh())[0]
    assert first.name == second.name
    assert first.name.startswith("dir:")
    assert first.display_name == "code/weft"
    assert second.display_name == "work/weft"
    assert len(first.name) <= 100


async def test_overlapping_roots_and_manual_aliases_deduplicate_paths(settings):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "weft/src")
    manual = Project("weft", root / "weft", "Weft manually allowed")
    settings = replace(
        settings,
        projects={"weft": manual},
        discovery_roots={
            "code": DiscoveryRoot("code", root, 2),
            "nested": DiscoveryRoot("nested", root / "weft", 1),
        },
    )
    discovery = ProjectDiscovery(settings)
    projects = await discovery.refresh()
    assert len(projects) == 2
    assert len({project.path for project in projects}) == len(projects)
    assert await discovery.resolve("weft") == manual


async def test_explicit_project_outside_roots_remains_authorized(settings):
    outside = settings.database.parent / "explicit-project"
    outside.mkdir()
    manual = Project("explicit", outside)
    settings = replace(settings, projects={"explicit": manual})
    discovery = ProjectDiscovery(settings)
    assert await discovery.resolve("explicit") == manual
    assert manual in await discovery.refresh()
    assert await discovery.resolve("explicit") == manual
    with pytest.raises(ProjectUnavailable):
        await discovery.resolve(str(outside))


@pytest.mark.parametrize("swap", ["delete", "outside-symlink", "inside-symlink"])
async def test_selection_revalidates_after_directory_changes(settings, swap):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "weft", "other")
    discovery = ProjectDiscovery(settings)
    projects = await discovery.refresh()
    selected = next(project for project in projects if project.path == root / "weft")
    selected.path.rmdir()
    if swap == "outside-symlink":
        outside = root.parent / "outside"
        outside.mkdir()
        selected.path.symlink_to(outside, target_is_directory=True)
    elif swap == "inside-symlink":
        selected.path.symlink_to(root / "other", target_is_directory=True)
    with pytest.raises(ProjectUnavailable, match="changed or is unavailable"):
        await discovery.resolve(selected.name)


async def test_selection_rejects_replaced_ancestor_and_root(settings):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "group/weft")
    settings = replace(
        settings, discovery_roots={"code": DiscoveryRoot("code", root, 2)}
    )
    discovery = ProjectDiscovery(settings)
    projects = await discovery.refresh()
    selected = next(
        project for project in projects if project.path == root / "group/weft"
    )
    (root / "group").rename(root / "moved")
    (root / "group").symlink_to(root / "moved", target_is_directory=True)
    with pytest.raises(ProjectUnavailable):
        await discovery.resolve(selected.name)
    (root / "group").unlink()
    (root / "moved").rename(root / "group")
    relocated = root.with_name("relocated-code")
    root.rename(relocated)
    root.symlink_to(relocated, target_is_directory=True)
    with pytest.raises(ProjectUnavailable):
        await discovery.resolve(selected.name)


async def test_project_count_limit_reports_partial_snapshot(settings):
    root = settings.discovery_roots["code"].path
    make_dirs(root, *(f"project-{number}" for number in range(8)))
    discovery = ProjectDiscovery(replace(settings, discovery_max_projects=2))
    projects = await discovery.refresh()
    assert len(projects) == 2
    assert discovery.partial
    assert any("Project limit" in warning for warning in discovery.warnings)


async def test_entry_budget_bounds_nonproject_directory_entries(settings):
    root = settings.discovery_roots["code"].path
    for number in range(20):
        (root / f"file-{number}").write_text("ordinary file")
    make_dirs(root, "last-project")
    discovery = ProjectDiscovery(replace(settings, discovery_max_entries=3))
    projects = await discovery.refresh()
    assert len(projects) <= 3
    assert discovery.scanned_entries == 3
    assert discovery.partial
    assert any("Entry limit" in warning for warning in discovery.warnings)


async def test_missing_roots_leave_available_manual_projects_and_bound_warnings(
    settings,
):
    manual_path = settings.database.parent / "manual"
    manual_path.mkdir()
    manual = Project("manual", manual_path)
    roots = {
        f"missing{number}": DiscoveryRoot(
            f"missing{number}", settings.database.parent / f"absent-{number}"
        )
        for number in range(32)
    }
    discovery = ProjectDiscovery(
        replace(settings, projects={"manual": manual}, discovery_roots=roots)
    )
    assert await discovery.refresh() == (manual,)
    assert discovery.partial
    assert 1 <= len(discovery.warnings) <= 20
    assert all(len(warning) <= 300 for warning in discovery.warnings)


async def test_manual_only_settings_stay_compatible_and_revalidate(settings):
    path = settings.database.parent / "manual"
    path.mkdir()
    manual = Project("manual", path)
    discovery = ProjectDiscovery(
        replace(settings, projects={"manual": manual}, discovery_roots={})
    )
    assert discovery.projects() == (manual,)
    assert await discovery.refresh() == (manual,)
    assert not discovery.partial
    path.rmdir()
    with pytest.raises(ProjectUnavailable):
        await discovery.resolve("manual")
    assert await discovery.refresh() == ()
    assert discovery.partial


async def test_refresh_runs_scan_off_the_event_loop(settings, monkeypatch):
    thread_ids = []
    original = discovery_module._scan_projects

    def record_thread(current_settings):
        thread_ids.append(threading.get_ident())
        return original(current_settings)

    monkeypatch.setattr(discovery_module, "_scan_projects", record_thread)
    await ProjectDiscovery(settings).refresh()
    assert thread_ids and all(value != threading.get_ident() for value in thread_ids)


async def test_background_refresh_finds_new_folders_and_close_stops_it(
    settings, monkeypatch
):
    discovery = ProjectDiscovery(replace(settings, discovery_refresh_seconds=0.01))
    root = settings.discovery_roots["code"].path
    refreshed = asyncio.Event()
    original_refresh = discovery.refresh

    async def signal_refresh():
        result = await original_refresh()
        if any(project.path == root / "added" for project in result):
            refreshed.set()
        return result

    monkeypatch.setattr(discovery, "refresh", signal_refresh)
    await discovery.start()
    try:
        (root / "added").mkdir()
        await asyncio.wait_for(refreshed.wait(), timeout=2)
        assert discovery.projects()[0].path == root / "added"
    finally:
        await discovery.close()
    last_refresh = discovery.last_refreshed_at
    await asyncio.sleep(0.03)
    assert discovery.last_refreshed_at == last_refresh


def write_config(tmp_path, discovery_text, projects_text=""):
    config = tmp_path / "config.toml"
    top_level = ""
    if discovery_text.startswith("discovery ="):
        top_level, discovery_text = discovery_text + "\n", ""
    config.write_text(
        f"""{top_level}[discord]
guild_id = 10
owner_ids = [30]

[runtime]
binary = {json.dumps(str(tmp_path / "polytoken"))}

{discovery_text}
{projects_text}
"""
    )
    return config


def test_roots_only_configuration_loads_and_uses_explicit_bounds(tmp_path):
    root = tmp_path / "code"
    root.mkdir()
    path = write_config(
        tmp_path,
        f"""[discovery]
refresh_seconds = 30
max_projects = 200
max_entries = 5000
[discovery.roots.code]
path = {json.dumps(str(root))}
""",
    )
    settings = load_settings(path)
    assert settings.projects == {}
    assert settings.discovery_roots == {"code": DiscoveryRoot("code", root, 1)}
    assert settings.discovery_refresh_seconds == 30
    assert settings.discovery_max_projects == 200
    assert settings.discovery_max_entries == 5000


def test_missing_configured_root_can_recover_on_later_refresh(tmp_path):
    absent = tmp_path / "not-mounted-yet"
    config = write_config(
        tmp_path, f"[discovery.roots.code]\npath = {json.dumps(str(absent))}\n"
    )
    assert load_settings(config).discovery_roots["code"].path == absent


@pytest.mark.parametrize(
    "discovery_text",
    [
        "discovery = []",
        "[discovery]\nroots = []",
        '[discovery.roots.code]\npath = "relative/path"',
        '[discovery.roots.code]\npath = "/tmp/code"\ndepth = 0',
        '[discovery.roots.code]\npath = "/tmp/code"\ndepth = 4',
        '[discovery.roots.code]\npath = "/tmp/code"\ndepth = true',
        '[discovery]\nrefresh_seconds = 0\n[discovery.roots.code]\npath = "/tmp/code"',
        '[discovery]\nmax_projects = 1001\n[discovery.roots.code]\npath = "/tmp/code"',
        '[discovery]\nmax_entries = 0\n[discovery.roots.code]\npath = "/tmp/code"',
    ],
)
def test_invalid_discovery_configuration_is_rejected(tmp_path, discovery_text):
    path = write_config(tmp_path, discovery_text)
    with pytest.raises(ConfigurationError):
        load_settings(path)


def test_explicit_project_can_supply_a_human_display_label(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    path = write_config(
        tmp_path,
        "",
        f'[projects.weft]\npath = {json.dumps(str(project))}\nlabel = "Weft application"',
    )
    settings = load_settings(path)
    assert settings.projects["weft"].display_name == "Weft application"
    assert settings.discovery_roots == {}


async def test_recorded_project_omitted_by_scan_limit_can_resume_safely(settings):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "a", "z")
    original = ProjectDiscovery(settings)
    selected = next(
        project for project in await original.refresh() if project.path == root / "z"
    )
    restarted = ProjectDiscovery(replace(settings, discovery_max_projects=1))
    await restarted.refresh()
    assert restarted.partial
    assert selected not in restarted.projects()
    with pytest.raises(ProjectUnavailable):
        await restarted.resolve(selected.name)
    assert await restarted.resolve(selected.name, bound_path=selected.path) == selected
    assert selected not in restarted.projects()


async def test_recorded_path_cannot_expand_discovery_authority(settings):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "weft")
    original = ProjectDiscovery(settings)
    selected = (await original.refresh())[0]
    restarted = ProjectDiscovery(settings)
    with pytest.raises(ProjectUnavailable):
        await restarted.resolve("unrelated-id", bound_path=selected.path)
    with pytest.raises(ProjectUnavailable):
        await restarted.resolve(selected.name, bound_path=root.parent / "outside")
    with pytest.raises(ProjectUnavailable):
        await restarted.resolve(selected.name, bound_path="relative/path")
    selected.path.rmdir()
    outside = root.parent / "outside"
    outside.mkdir()
    selected.path.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ProjectUnavailable):
        await restarted.resolve(selected.name, bound_path=selected.path)


async def test_recorded_path_cannot_bypass_changed_root_or_depth(settings):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "group/weft")
    expanded = replace(
        settings, discovery_roots={"code": DiscoveryRoot("code", root, 2)}
    )
    selected = next(
        project
        for project in await ProjectDiscovery(expanded).refresh()
        if project.path == root / "group/weft"
    )
    with pytest.raises(ProjectUnavailable):
        await ProjectDiscovery(settings).resolve(
            selected.name, bound_path=selected.path
        )
    with pytest.raises(ProjectUnavailable):
        await ProjectDiscovery(replace(settings, discovery_roots={})).resolve(
            selected.name, bound_path=selected.path
        )


async def test_bound_manual_alias_cannot_silently_change_directories(settings):
    root = settings.discovery_roots["code"].path
    make_dirs(root, "old", "new")
    discovery = ProjectDiscovery(
        replace(settings, projects={"manual": Project("manual", root / "new")})
    )
    with pytest.raises(ProjectUnavailable, match="recorded directory"):
        await discovery.resolve("manual", bound_path=root / "old")
