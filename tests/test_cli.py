"""CLI setup, credential hygiene, and exclusive instance ownership."""

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from polytoken_discord import cli
from polytoken_discord.config import ConfigurationError, load_settings
from polytoken_discord.storage import Store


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


@pytest.fixture
def send_file_config(tmp_path):
    """A send-file config with a tiny attachment limit for cheap size tests."""
    project = tmp_path / "project"
    project.mkdir()
    config = tmp_path / "send-file.toml"
    config.write_text(
        f"""[discord]
guild_id = 10
owner_ids = [30]
token_env = "POLYTOKEN_SEND_FILE_TEST_TOKEN"
attachment_limit_bytes = 64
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


def seed_session(config, channel_id):
    """Bind a session to channel_id through the real store (setup only)."""

    async def seed():
        store = await Store.open(load_settings(config).database)
        try:
            return await store.pin(10, channel_id, "alpha", str(load_settings(config).projects["alpha"].path))
        finally:
            await store.close()

    return asyncio.run(seed())


def load_outbox(config):
    async def load():
        store = await Store.open(load_settings(config).database)
        try:
            async with store._connection.execute(
                "SELECT * FROM outbox ORDER BY id"
            ) as cursor:
                return [dict(row) async for row in cursor]
        finally:
            await store.close()

    return asyncio.run(load())


def test_send_file_queues_attachments_for_explicit_channel(
    send_file_config, tmp_path, capsys, monkeypatch
):
    monkeypatch.delenv("POLYTOKEN_SEND_FILE_TEST_TOKEN", raising=False)
    first = tmp_path / "report.txt"
    second = tmp_path / "notes.md"
    first.write_bytes(b"report-bytes")
    second.write_bytes(b"notes-bytes")

    exit_code = cli.main(
        [
            "--config",
            str(send_file_config),
            "send-file",
            "--channel",
            "777",
            "--file",
            str(first),
            "--file",
            str(second),
            "--caption",
            "See attached",
        ]
    )

    assert exit_code == 0
    out = capsys.readouterr().out
    key = re.search(r"outbox key ([0-9a-f]+)", out).group(1)
    settings = load_settings(send_file_config)
    staged_directory = settings.attachment_directory / "channel-777" / "out" / key
    rows = load_outbox(send_file_config)
    assert len(rows) == 1
    row = rows[0]
    assert row["key"] == key
    assert row["channel_id"] == 777
    assert row["content"] == "See attached"
    assert row["state"] == "pending"
    attachments = json.loads(row["attachments"])
    assert [entry["filename"] for entry in attachments] == ["report.txt", "notes.md"]
    for entry in attachments:
        staged = Path(entry["path"])
        assert staged.parent == staged_directory
        assert stat.S_IMODE(staged.stat().st_mode) == 0o600
        assert staged.read_bytes() in (b"report-bytes", b"notes-bytes")
    # The token never had to exist for the enqueue path to work.
    assert "POLYTOKEN_SEND_FILE_TEST_TOKEN" not in out


def test_send_file_resolves_channel_from_session(send_file_config, tmp_path):
    source = tmp_path / "artifact.log"
    source.write_bytes(b"log-bytes")
    binding = seed_session(send_file_config, 555)

    exit_code = cli.main(
        [
            "--config",
            str(send_file_config),
            "send-file",
            "--session",
            binding["session_id"],
            "--file",
            str(source),
        ]
    )

    assert exit_code == 0
    row = load_outbox(send_file_config)[0]
    assert row["channel_id"] == 555
    staged = json.loads(row["attachments"])[0]
    expected_scope = binding["session_id"]
    assert Path(staged["path"]).parent == (
        load_settings(send_file_config).attachment_directory
        / expected_scope
        / "out"
        / row["key"]
    )
    assert Path(staged["path"]).read_bytes() == b"log-bytes"


def test_send_file_defaults_to_the_most_recent_session(send_file_config, tmp_path, capsys):
    import sqlite3

    seed_session(send_file_config, 444)
    seed_session(send_file_config, 555)
    database = str(load_settings(send_file_config).database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sessions SET updated_at = updated_at + 10 WHERE channel_id = 555"
        )
    source = tmp_path / "default.txt"
    source.write_bytes(b"default-bytes")

    exit_code = cli.main(
        ["--config", str(send_file_config), "send-file", "--file", str(source)]
    )

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "most recently updated session" in out
    assert "(channel 555)" in out
    row = load_outbox(send_file_config)[0]
    assert row["channel_id"] == 555


def test_send_file_rejects_oversized_file_before_staging(send_file_config, tmp_path, capsys):
    oversized = tmp_path / "big.bin"
    oversized.write_bytes(b"x" * 65)

    exit_code = cli.main(
        [
            "--config",
            str(send_file_config),
            "send-file",
            "--channel",
            "777",
            "--file",
            str(oversized),
        ]
    )

    assert exit_code == 2
    assert "exceeds the configured attachment limit" in capsys.readouterr().err
    assert load_outbox(send_file_config) == []
    assert not load_settings(send_file_config).attachment_directory.exists()


def test_send_file_rejects_missing_files_and_unknown_sessions(
    send_file_config, tmp_path, capsys
):
    missing = tmp_path / "absent.txt"
    exit_code = cli.main(
        [
            "--config",
            str(send_file_config),
            "send-file",
            "--channel",
            "777",
            "--file",
            str(missing),
        ]
    )
    assert exit_code == 2
    assert "Not a readable file" in capsys.readouterr().err

    present = tmp_path / "anything.txt"
    present.write_bytes(b"content")
    exit_code = cli.main(
        [
            "--config",
            str(send_file_config),
            "send-file",
            "--session",
            "no-such-session",
            "--file",
            str(present),
        ]
    )
    assert exit_code == 2
    assert "Unknown session" in capsys.readouterr().err
    assert load_outbox(send_file_config) == []
    assert not load_settings(send_file_config).attachment_directory.exists()
