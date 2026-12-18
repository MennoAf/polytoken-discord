"""Contract-series version policy: supported series, patch tolerance."""

import pytest

from polytoken_discord.config import (
    ConfigurationError,
    DEFAULT_EXPECTED_VERSION,
    SUPPORTED_CONTRACT_SERIES,
    contract_series,
    load_settings,
)
from polytoken_discord.runtime import PolytokenRuntime
from polytoken_discord.runtime_types import RuntimeIncompatible

from test_child_environment import write_config


def versioned_config(tmp_path, version):
    path = write_config(tmp_path)
    contents = path.read_text(encoding="utf-8")
    marker = 'expected_version = "0.10.3"'
    assert marker in contents
    path.write_text(
        contents.replace(marker, f'expected_version = "{version}"', 1),
        encoding="utf-8",
    )
    return path


def test_default_expected_version_is_in_a_supported_series():
    assert contract_series(DEFAULT_EXPECTED_VERSION) in SUPPORTED_CONTRACT_SERIES
    assert DEFAULT_EXPECTED_VERSION == "0.10.3"


def test_config_accepts_any_patch_within_a_supported_series(tmp_path):
    assert load_settings(write_config(tmp_path)).expected_version == "0.10.3"
    assert load_settings(versioned_config(tmp_path, "0.10.4")).expected_version == "0.10.4"


def test_config_warns_on_unvalidated_series_but_allows_capability_mode(
    tmp_path, caplog
):
    with caplog.at_level("WARNING"):
        settings = load_settings(versioned_config(tmp_path, "0.11.0"))
    assert settings.expected_version == "0.11.0"
    assert any("check-contracts.sh" in record.message for record in caplog.records)


def test_config_rejects_malformed_versions(tmp_path):
    for bad in ("10", "0.10", "0.10.", "not-a-version", "a.b.c"):
        with pytest.raises(ConfigurationError, match="expected_version"):
            load_settings(versioned_config(tmp_path, bad))


def test_runtime_accepts_validated_and_unvalidated_series_but_rejects_malformed():
    PolytokenRuntime("polytoken", expected_version="0.9.11")
    PolytokenRuntime("polytoken", expected_version="0.10.3")
    PolytokenRuntime("polytoken", expected_version="11.0.0")
    with pytest.raises(RuntimeIncompatible):
        PolytokenRuntime("polytoken", expected_version="0.10.")
