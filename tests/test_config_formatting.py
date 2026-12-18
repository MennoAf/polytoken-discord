"""Validate trust boundaries and provider-authored interaction identities."""

import json

import pytest

from polytoken_discord.config import ConfigurationError, load_settings
from polytoken_discord.formatting import parse_answer, question_text, split_message


@pytest.fixture
def config_file(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    path = tmp_path / "config.toml"
    path.write_text(
        f"""[discord]
guild_id = 10
owner_ids = [30]
token_env = "POLYTOKEN_TEST_TOKEN"

[runtime]
binary = {json.dumps(str(tmp_path / "polytoken"))}
expected_version = "0.9.11"
max_sessions = 3
cli_timeout_seconds = 180

[storage]
path = {json.dumps(str(tmp_path / "state" / "gateway.sqlite3"))}

[projects.alpha]
path = {json.dumps(str(project))}
""",
        encoding="utf-8",
    )
    return path


def replace_config(path, old, new):
    contents = path.read_text(encoding="utf-8")
    assert old in contents
    path.write_text(contents.replace(old, new, 1), encoding="utf-8")


def ask_payload(questions):
    return {
        "preview": {"kind": "ask_user_question", "display": "Choose options"},
        "detail": {
            "type": "ask_user_question",
            "payload": {"questions": questions},
        },
    }


@pytest.fixture
def multi_question():
    return ask_payload(
        [
            {
                "id": "question-A",
                "question": "Choose the target",
                "mode": "single_select",
                "options": [
                    {"id": "alpha-id", "label": "Alpha"},
                    {"id": "beta-id", "label": "Beta"},
                ],
            },
            {
                "id": "question-B",
                "question": "Select checks",
                "mode": "multi_select",
                "options": [
                    {"id": "check-one", "label": "First"},
                    {"id": "check-two", "label": "Second"},
                ],
            },
        ]
    )


@pytest.mark.parametrize(
    ("guild", "user", "allowed"),
    [(10, 30, True), (10, 31, False), (11, 30, False), (None, 30, False)],
)
def test_authorization_requires_both_configured_guild_and_owner(
    config_file, guild, user, allowed
):
    assert load_settings(config_file).authorized(guild, user) is allowed


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("guild_id = 10", "guild_id = true"),
        ("owner_ids = [30]", "owner_ids = []"),
        ("owner_ids = [30]", "owner_ids = [true]"),
        ("owner_ids = [30]", 'owner_ids = ["30"]'),
        ("max_sessions = 3", "max_sessions = 0"),
        ("max_sessions = 3", "max_sessions = 33"),
        ("cli_timeout_seconds = 180", "cli_timeout_seconds = 601"),
        ('expected_version = "0.9.11"', 'expected_version = "not-a-version"'),
        ('token_env = "POLYTOKEN_TEST_TOKEN"', 'token_env = "1BAD_NAME"'),
    ],
)
def test_invalid_identity_limits_and_runtime_version_are_rejected(
    config_file, old, new
):
    replace_config(config_file, old, new)
    with pytest.raises(ConfigurationError):
        load_settings(config_file)


@pytest.mark.parametrize("section", ["runtime", "storage", "projects.alpha"])
def test_service_paths_must_be_absolute(config_file, section):
    contents = config_file.read_text(encoding="utf-8")
    before, block = contents.split(f"[{section}]", 1)
    field = "binary" if section == "runtime" else "path"
    lines = block.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith(field + " ="))
    lines[index] = f'{field} = "relative/path"'
    config_file.write_text(before + f"[{section}]" + "\n".join(lines), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="absolute"):
        load_settings(config_file)


def test_project_path_must_exist_and_symlink_resolves_to_real_directory(config_file):
    project = config_file.parent / "project"
    alias = config_file.parent / "project-link"
    alias.symlink_to(project, target_is_directory=True)
    replace_config(config_file, json.dumps(str(project)), json.dumps(str(alias)))
    assert load_settings(config_file).projects["alpha"].path == project.resolve()
    alias.unlink()
    with pytest.raises(ConfigurationError, match="does not exist"):
        load_settings(config_file)


def test_malformed_project_section_is_a_configuration_error(config_file):
    contents = config_file.read_text(encoding="utf-8").split("[projects.alpha]")[0]
    config_file.write_text("projects = []\n" + contents, encoding="utf-8")
    with pytest.raises(ConfigurationError):
        load_settings(config_file)


def test_token_is_read_only_from_named_environment_and_not_stored_in_settings(
    config_file, monkeypatch
):
    settings = load_settings(config_file)
    marker = "synthetic-test-token-never-print"
    monkeypatch.setenv("POLYTOKEN_TEST_TOKEN", f"  {marker}\n")
    assert settings.token() == marker
    assert marker not in repr(settings)
    assert marker not in config_file.read_text(encoding="utf-8")
    monkeypatch.delenv("POLYTOKEN_TEST_TOKEN")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", marker)
    with pytest.raises(ConfigurationError) as failure:
        settings.token()
    assert "POLYTOKEN_TEST_TOKEN" in str(failure.value)
    assert marker not in str(failure.value)


@pytest.mark.parametrize(
    ("kind", "wire_kind", "field"),
    [
        ("permission", "permission_answer", "granted"),
        ("confirmation", "confirmation_answer", "confirmed"),
        ("capability", "capability_answer", "granted"),
        ("goal_proposal", "goal_proposal_answer", "accepted"),
    ],
)
def test_boolean_answers_have_explicit_wire_kind_and_no_implicit_approval(
    kind, wire_kind, field
):
    payload = {
        "preview": {"kind": kind},
        "detail": {"type": "interrogative", "interrogative_type": kind},
    }
    assert parse_answer(payload, " YES ") == {"kind": wire_kind, field: True}
    assert parse_answer(payload, "deny") == {"kind": wire_kind, field: False}
    with pytest.raises(ValueError):
        parse_answer(payload, "maybe")


def test_multi_question_answer_preserves_exact_provider_ids(multi_question):
    answers = [
        {
            "question_id": "question-B",
            "selected_option_ids": ["check-two", "check-one"],
        },
        {"question_id": "question-A", "selected_option_ids": ["beta-id"]},
    ]
    assert parse_answer(multi_question, json.dumps({"answers": answers})) == {
        "kind": "ask_user_question_answers",
        "answers": answers,
    }


@pytest.mark.parametrize(
    "answers",
    [
        [{"question_id": "question-A", "selected_option_ids": ["alpha-id"]}],
        [
            {"question_id": "question-A", "selected_option_ids": ["alpha-id"]},
            {"question_id": "question-A", "selected_option_ids": ["beta-id"]},
        ],
        [
            {"question_id": "question-A", "selected_option_ids": ["Alpha"]},
            {"question_id": "question-B", "selected_option_ids": ["check-one"]},
        ],
        [
            {
                "question_id": "question-A",
                "selected_option_ids": ["alpha-id", "beta-id"],
            },
            {"question_id": "question-B", "selected_option_ids": ["check-one"]},
        ],
        [
            {"question_id": "old-question", "selected_option_ids": ["alpha-id"]},
            {"question_id": "question-B", "selected_option_ids": ["check-one"]},
        ],
        [
            {"question_id": ["question-A"], "selected_option_ids": ["alpha-id"]},
            {"question_id": "question-B", "selected_option_ids": ["check-one"]},
        ],
        [
            {"question_id": "question-A", "selected_option_ids": [["alpha-id"]]},
            {"question_id": "question-B", "selected_option_ids": ["check-one"]},
        ],
        [
            {"question_id": "question-A", "selected_option_ids": ["alpha-id"]},
            {
                "question_id": "question-B",
                "selected_option_ids": ["check-one", "check-one"],
            },
        ],
    ],
)
def test_invalid_multi_question_answers_are_rejected_cleanly(multi_question, answers):
    with pytest.raises(ValueError):
        parse_answer(multi_question, json.dumps({"answers": answers}))


def test_free_text_requires_text_and_explicit_provider_permission():
    payload = ask_payload([{"id": "text-question", "mode": "text", "options": []}])
    assert parse_answer(payload, "Use the staging environment") == {
        "kind": "ask_user_question_answers",
        "answers": [
            {
                "question_id": "text-question",
                "selected_option_ids": [],
                "free_text": "Use the staging environment",
            }
        ],
    }
    for value in [42, ["staging"], {"environment": "staging"}, "   "]:
        with pytest.raises(ValueError):
            parse_answer(
                payload,
                json.dumps(
                    {"answers": [{"question_id": "text-question", "free_text": value}]}
                ),
            )


def test_clarification_and_plan_handoff_preserve_named_choices():
    payload = {
        "detail": {
            "type": "interrogative",
            "interrogative_type": "clarification",
            "clarification_options": [{"key": "safe-option", "label": "Safe choice"}],
        }
    }
    assert parse_answer(payload, "Safe choice") == {
        "kind": "clarification_choice",
        "choice": "safe-option",
    }
    assert parse_answer(payload, "Something else") == {
        "kind": "clarification_text",
        "text": "Something else",
    }
    handoff = {"preview": {"kind": "plan_handoff"}}
    assert parse_answer(handoff, "cancel") == {
        "kind": "plan_handoff_answer",
        "decision": "cancel",
    }
    with pytest.raises(ValueError):
        parse_answer(handoff, "yes")


def test_question_rendering_shows_ids_without_dumping_private_fields(multi_question):
    multi_question["private_state"] = {"credential": "synthetic-private-value"}
    text = question_text("local-question", multi_question)
    assert "question-A" in text and "question-B" in text
    assert "alpha-id" in text and "check-two" in text
    assert "local-question" in text
    assert "synthetic-private-value" not in text


def test_message_splitting_preserves_every_character_and_bounds_chunks():
    text = "first line\n" * 20 + "😀" * 200 + "\nlast line"
    chunks = split_message(text, limit=64)
    assert "".join(chunks) == text
    assert all(0 < len(chunk) <= 64 for chunk in chunks)
    assert split_message("") == []
