"""Curated child environment for spawned Polytoken processes."""

import pytest

from polytoken_discord.config import ConfigurationError, load_settings

BASE_CONFIG = """[discord]
guild_id = 10
owner_ids = [30]
token_env = "POLYTOKEN_TEST_TOKEN"

[runtime]
binary = "{binary}"
expected_version = "0.10.3"
max_sessions = 3
cli_timeout_seconds = 180

[storage]
path = "{state}"

[projects.alpha]
path = "{project}"
"""


def write_config(tmp_path, extra_runtime=""):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    path = tmp_path / "config.toml"
    path.write_text(
        BASE_CONFIG.format(
            binary=str(tmp_path / "polytoken"),
            state=str(tmp_path / "state" / "gateway.sqlite3"),
            project=str(project),
        ).replace("[storage]", extra_runtime + "\n[storage]"),
        encoding="utf-8",
    )
    return path


def test_default_passthrough_is_deny_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("POLYTOKEN_TEST_TOKEN", "secret-token")
    monkeypatch.setenv("BRIDGE_ONLY_VAR", "nope")
    monkeypatch.delenv("TERM", raising=False)
    settings = load_settings(write_config(tmp_path))
    child = settings.child_environment()
    assert child["PATH"] == "/usr/bin:/bin"
    assert "POLYTOKEN_TEST_TOKEN" not in child
    assert "BRIDGE_ONLY_VAR" not in child
    assert "TERM" not in child


def test_configured_passthrough_replaces_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("WEFT_MCP_URL", "https://weft.example/mcp")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    path = write_config(
        tmp_path,
        extra_runtime='[runtime.environment]\npassthrough = ["WEFT_MCP_URL"]\n',
    )
    child = load_settings(path).child_environment()
    assert child == {"WEFT_MCP_URL": "https://weft.example/mcp"}


def test_explicit_set_values_apply_and_override_passthrough(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", "/service-tmp")
    path = write_config(
        tmp_path,
        extra_runtime='[runtime.environment]\nset = { TMPDIR = "/explicit" , LANG = "C"}\n',
    )
    child = load_settings(path).child_environment()
    assert child["TMPDIR"] == "/explicit"
    assert child["LANG"] == "C"


def test_empty_passthrough_denies_everything_except_set(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    path = write_config(
        tmp_path,
        extra_runtime='[runtime.environment]\npassthrough = []\nset = { A = "b" }\n',
    )
    child = load_settings(path).child_environment()
    assert child == {"A": "b"}


def test_token_env_rejected_in_passthrough(tmp_path):
    path = write_config(
        tmp_path,
        extra_runtime='[runtime.environment]\npassthrough = ["POLYTOKEN_TEST_TOKEN"]\n',
    )
    with pytest.raises(ConfigurationError, match="must not be passed"):
        load_settings(path)


def test_token_env_rejected_in_set(tmp_path):
    path = write_config(
        tmp_path,
        extra_runtime='[runtime.environment]\nset = { POLYTOKEN_TEST_TOKEN = "x" }\n',
    )
    with pytest.raises(ConfigurationError, match="must not be passed"):
        load_settings(path)


def test_invalid_passthrough_name_rejected(tmp_path):
    path = write_config(
        tmp_path,
        extra_runtime='[runtime.environment]\npassthrough = ["not a name"]\n',
    )
    with pytest.raises(ConfigurationError, match="environment variable names"):
        load_settings(path)


def test_invalid_set_value_rejected(tmp_path):
    path = write_config(
        tmp_path, extra_runtime='[runtime.environment]\nset = { A = 5 }\n'
    )
    with pytest.raises(ConfigurationError, match="runtime.environment.set.A"):
        load_settings(path)


def test_passthrough_over_limit_rejected(tmp_path):
    names = ", ".join(f'"V{i}"' for i in range(65))
    path = write_config(
        tmp_path, extra_runtime=f"[runtime.environment]\npassthrough = [{names}]\n"
    )
    with pytest.raises(ConfigurationError, match="at most 64"):
        load_settings(path)
