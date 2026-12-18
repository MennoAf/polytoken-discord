"""Unit tests for additive-vs-breaking Polytoken contract verification."""

from polytoken_discord.contracts import (
    REQUIRED_CLI_COMMANDS,
    REQUIRED_OPENAPI_ENDPOINTS,
    verify_cli_contract,
    verify_openapi_contract,
)


def _valid_commands_doc() -> dict:
    return {
        "name": "polytoken",
        "subcommands": [
            {"name": name} for name in (*REQUIRED_CLI_COMMANDS, "extra-new-command")
        ],
    }


def _valid_openapi_doc() -> dict:
    paths: dict[str, dict] = {}
    for method, path in REQUIRED_OPENAPI_ENDPOINTS:
        paths.setdefault(path, {})[method] = {"summary": "ok"}
    paths["/new-additive-endpoint"] = {"get": {"summary": "extra"}}
    return {"paths": paths}


def test_verify_contracts_accepts_additive_commands_and_endpoints():
    assert verify_cli_contract(_valid_commands_doc()) == []
    assert verify_openapi_contract(_valid_openapi_doc()) == []


def test_verify_contracts_reports_missing_cli_command():
    doc = _valid_commands_doc()
    doc["subcommands"] = [s for s in doc["subcommands"] if s["name"] != "sessions"]
    issues = verify_cli_contract(doc)
    assert issues == ["Missing required CLI subcommand: sessions"]


def test_verify_contracts_reports_missing_openapi_endpoint():
    doc = _valid_openapi_doc()
    del doc["paths"]["/sync"]["get"]
    issues = verify_openapi_contract(doc)
    assert issues == ["Missing required daemon endpoint: GET /sync"]
