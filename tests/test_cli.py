"""CLI setup, credential hygiene, and exclusive instance ownership."""

import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from polytoken_discord import cli
from polytoken_discord.config import ConfigurationError


@pytest.fixture(autouse=True)
def restore_process_umask():
    previous_mask = os.umask(0o077)
    os.umask(previous_mask)
    try:
        yield
    finally:
        os.umask(previous_mask)


def test_init_creates_private_configuration_without_embedding_token(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "private-config" / "config.toml"
    marker = "synthetic-cli-token-never-write"
    monkeypatch.setenv("DISCORD_BOT_TOKEN", marker)
    assert cli.main(["--config", str(config), "init"]) == 0
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert stat.S_IMODE(config.parent.stat().st_mode) == 0o700
    text = config.read_text(encoding="utf-8")
    parsed = tomllib.loads(text)
    assert parsed["runtime"]["expected_version"] == "0.10.3"
    assert parsed["discord"]["token_env"] == "DISCORD_BOT_TOKEN"
    assert marker not in text
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err


def test_init_never_overwrites_existing_configuration(tmp_path, capsys):
    config = tmp_path / "config.toml"
    original = "existing configuration must survive\n"
    config.write_text(original, encoding="utf-8")
    config.chmod(0o640)
    assert cli.main(["--config", str(config), "init"]) == 2
    assert config.read_text(encoding="utf-8") == original
    assert stat.S_IMODE(config.stat().st_mode) == 0o640
    assert "Configuration error" in capsys.readouterr().err


def test_init_failure_does_not_follow_existing_symlink(tmp_path):
    original = tmp_path / "owned-existing-file"
    original.write_text("untouched", encoding="utf-8")
    config = tmp_path / "config.toml"
    config.symlink_to(original)
    assert cli.main(["--config", str(config), "init"]) == 2
    assert original.read_text(encoding="utf-8") == "untouched"


def test_instance_lock_rejects_second_owner_and_releases_after_exception(tmp_path):
    database = tmp_path / "state" / "gateway.sqlite3"
    with pytest.raises(RuntimeError, match="simulated crash"):
        with cli.instance_lock(database):
            with pytest.raises(ConfigurationError, match="already owns"):
                with cli.instance_lock(database):
                    pytest.fail("second instance acquired the lock")
            raise RuntimeError("simulated crash")
    with cli.instance_lock(database):
        assert stat.S_IMODE(Path(str(database) + ".lock").stat().st_mode) == 0o600


def test_instance_lock_is_exclusive_across_processes(tmp_path):
    database = tmp_path / "state" / "gateway.sqlite3"
    source = """
import sys
from pathlib import Path
from polytoken_discord.cli import instance_lock
from polytoken_discord.config import ConfigurationError
try:
    with instance_lock(Path(sys.argv[1])):
        pass
except ConfigurationError:
    raise SystemExit(23)
"""
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    command = [sys.executable, "-c", source, str(database)]
    with cli.instance_lock(database):
        blocked = subprocess.run(
            command, capture_output=True, text=True, env=environment, timeout=5
        )
    assert blocked.returncode == 23, blocked.stderr
    released = subprocess.run(
        command, capture_output=True, text=True, env=environment, timeout=5
    )
    assert released.returncode == 0, released.stderr


@pytest.fixture
def doctor_config(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    config = tmp_path / "doctor.toml"
    config.write_text(
        f"""[discord]
guild_id = 10
owner_ids = [30]
token_env = "POLYTOKEN_DOCTOR_TEST_TOKEN"
[runtime]
binary = {json.dumps(str(tmp_path / "unused-binary"))}
expected_version = "0.9.11"
[storage]
path = {json.dumps(str(tmp_path / "state" / "gateway.sqlite3"))}
[projects.alpha]
path = {json.dumps(str(project))}
""",
        encoding="utf-8",
    )
    return config


@pytest.fixture
def fake_runtime(monkeypatch):
    from polytoken_discord import runtime

    instances = []

    class FakeRuntime:
        def __init__(self, **kwargs):
            self.closed = False
            instances.append(self)

        async def check_version(self):
            return "0.9.11"

        async def close(self):
            self.closed = True

    monkeypatch.setattr(runtime, "PolytokenRuntime", FakeRuntime)
    return instances


@pytest.mark.asyncio
async def test_doctor_reports_presence_without_revealing_token(
    doctor_config, fake_runtime, monkeypatch, capsys
):
    marker = "synthetic-doctor-token-never-print"
    monkeypatch.setenv("POLYTOKEN_DOCTOR_TEST_TOKEN", marker)
    await cli.doctor(doctor_config)
    output = capsys.readouterr()
    assert marker not in output.out + output.err
    assert "value hidden" in output.out
    assert fake_runtime[0].closed


@pytest.mark.asyncio
async def test_doctor_closes_runtime_after_missing_token(
    doctor_config, fake_runtime, monkeypatch
):
    monkeypatch.delenv("POLYTOKEN_DOCTOR_TEST_TOKEN", raising=False)
    with pytest.raises(ConfigurationError, match="POLYTOKEN_DOCTOR_TEST_TOKEN"):
        await cli.doctor(doctor_config)
    assert fake_runtime[0].closed


@pytest.mark.asyncio
async def test_doctor_verifies_contracts_and_rejects_breaking_drift(
    doctor_config, monkeypatch, capsys
):
    from polytoken_discord import runtime
    from polytoken_discord.runtime_types import RuntimeIncompatible

    instances = []

    class ContractRuntime:
        def __init__(self, **_kwargs):
            self.closed = False
            self.issues = []
            instances.append(self)

        async def check_version(self):
            return "0.11.0"

        async def check_contracts(self):
            return self.issues

        async def close(self):
            self.closed = True

    monkeypatch.setattr(runtime, "PolytokenRuntime", ContractRuntime)
    monkeypatch.setenv("POLYTOKEN_DOCTOR_TEST_TOKEN", "synthetic-token")
    await cli.doctor(doctor_config)
    out = capsys.readouterr().out
    assert "outside validated contract series" in out
    assert "Live CLI and OpenAPI contract surface verified" in out
    assert instances[0].closed

    class BrokenRuntime(ContractRuntime):
        async def check_contracts(self):
            return ["Missing required daemon endpoint: GET /sync"]

    monkeypatch.setattr(runtime, "PolytokenRuntime", BrokenRuntime)
    with pytest.raises(RuntimeIncompatible, match="Breaking contract drift"):
        await cli.doctor(doctor_config)
    assert instances[-1].closed
