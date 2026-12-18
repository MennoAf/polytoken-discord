"""Project picker ranking, alias naming, and the /projects listing format."""

from dataclasses import replace
from pathlib import Path

from polytoken_discord.config import DiscoveryRoot, Project, Settings
from polytoken_discord.discord_client import (
    _ranked_projects,
    format_available_projects,
)
from polytoken_discord.discovery import ProjectDiscovery


def make_project(name: str, folder: str, label: str | None = None) -> Project:
    return Project(name, Path("/roots/code") / folder, label)


def ranked_names(projects, query: str) -> list[str]:
    return [project.display_name for project in _ranked_projects(projects, query)]


def test_exact_basename_match_beats_prefix_and_substring():
    exact = make_project("canary", "Canary")
    prefix = make_project("canary_run", "canary-run")
    substring = make_project("run_canary", "run-canary")
    noise = make_project("bridge", "claude-discord-bridge", "bridge")
    assert ranked_names([noise, substring, prefix, exact], "canary") == [
        "Canary",
        "canary-run",
        "run-canary",
    ]


def test_query_matches_are_case_insensitive_and_noise_drops_out():
    alias = make_project("delphi", "Delphi")
    assert ranked_names([alias], "DELPHI") == ["Delphi"]
    assert ranked_names([alias], "muttr") == []


def test_label_substrings_still_match_at_lowest_rank():
    discovered = make_project("dir:abc", "wktw-anchor", "work/wktw-anchor")
    assert ranked_names([discovered], "work/") == ["work/wktw-anchor"]


def test_empty_query_returns_everything_in_label_order():
    second = make_project("b_alias", "Boiler", "personal/Boiler")
    first = make_project("a_alias", "AIO_cleanroom", "work/AIO_cleanroom")
    assert ranked_names([second, first], "") == [
        "personal/Boiler",
        "work/AIO_cleanroom",
    ]


def test_format_available_projects_lists_all_under_limit():
    projects = [make_project(f"p{i}", f"folder{i}") for i in range(5)]
    text = format_available_projects(projects)
    assert text.startswith("5 project folders available.")
    assert "- folder4" in text
    assert "more" not in text


def test_format_available_projects_truncates_with_notice():
    projects = [make_project(f"p{i}", f"folder{i}") for i in range(30)]
    text = format_available_projects(projects)
    assert "- folder24" in text
    assert "- folder25" not in text
    assert "…and 5 more" in text


def test_unlabeled_project_display_falls_back_to_folder_name():
    assert make_project("aio", "/roots/code/AIO_cleanroom").display_name == (
        "AIO_cleanroom"
    )
    assert make_project("weft", "/roots/code/Weft", "code/Weft").display_name == (
        "code/Weft"
    )


async def test_unlabeled_aliases_display_folder_names_and_dedupe(tmp_path):
    root = tmp_path / "code"
    root.mkdir()
    settings = Settings(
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
    make_dir = root / "Delphi"
    make_dir.mkdir()
    settings = replace(
        settings,
        projects={
            "delphi": Project("delphi", make_dir),
            "delphi_two": Project("delphi_two", make_dir),
        },
    )
    projects = await ProjectDiscovery(settings).refresh()
    assert [project.display_name for project in projects] == ["Delphi"]
    assert [project.name for project in projects] == ["delphi"]
