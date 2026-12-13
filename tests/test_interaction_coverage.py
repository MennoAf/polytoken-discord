"""Interaction coverage is enumerated from the pinned native contracts."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from polytoken_discord.formatting import (
    KNOWN_INTERACTION_KINDS,
    available_response_kinds,
    interaction_kind,
    parse_answer,
    question_text,
    split_message,
)

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts" / "0.9.11"
OPENAPI = json.loads((CONTRACTS / "openapi.json").read_text())
EVENTS = json.loads((CONTRACTS / "event-schema.json").read_text())
SCHEMAS = OPENAPI["components"]["schemas"]
GENERIC_KINDS = SCHEMAS["InterrogativeType"]["enum"]
PERSISTENCE_TARGETS = SCHEMAS["PersistenceTarget"]["enum"]
QUESTION_MODES = SCHEMAS["AskUserQuestionMode"]["enum"]
EVENT_VALIDATOR = Draft202012Validator(EVENTS, format_checker=FormatChecker())
RESPONSE_VALIDATOR = Draft202012Validator(
    {
        "$ref": "#/components/schemas/InterrogativeResponse",
        "components": OPENAPI["components"],
    }
)
PREVIEW_VALIDATOR = Draft202012Validator(
    {
        "$ref": "#/components/schemas/PublicInterrogativePreviewV1",
        "components": OPENAPI["components"],
    }
)


def native_payload(kind):
    """Build the actual native envelope, not a fabricated *_request event."""
    detail = {
        "type": "interrogative",
        "interrogative_type": kind,
        "prompt_id": "00000000-0000-4000-8000-000000000001",
        "interrogative_id": "00000000-0000-4000-8000-000000000002",
        "question": "Review this native request",
    }
    if kind == "permission":
        detail["permission_tool_call"] = {
            "tool_name": "shell",
            "tool_use_id": "call-contract-fixture",
            "input": {"command": "printf contract-canary"},
        }
        detail["permission_candidate_rule"] = {
            "candidate_rule_raw": "allow shell:printf *",
            "candidate_rule_resolved_today": "allow shell:/usr/bin/printf *",
            "keep_targets": list(PERSISTENCE_TARGETS),
            "default_target": "session",
            "floor_context": {
                "tool_name": "shell",
                "subject_kind": "command",
                "subject": "/usr/bin/printf",
            },
        }
        detail["permission_classifier_unsure_report"] = {
            "risk_level": "medium",
            "user_permissiveness_level": "uncertain",
            "explanation": "This display-only explanation does not grant authority.",
        }
    if kind == "clarification":
        detail["clarification_options"] = [
            {"key": "staging", "label": "Staging environment"}
        ]
    if kind == "capability":
        detail["extension_context"] = {
            "extension_name": "fixture-extension",
            "manifest_summary": "Contract fixture extension summary",
            "capabilities": list(SCHEMAS["Capability"]["enum"]),
            "plugin_package_digest": "a" * 64,
            "signature": {"status": "signed", "identity": "fixture-signer"},
        }
    if kind == "plan_handoff":
        detail["plan_handoff"] = {
            "plan_path": "/workspace/project/plan.md",
            "display_path": "project/plan.md",
            "plan_text": "First preserve the goal proposal, then ask its owner.",
            "target_facet": "code",
            "title": "Review implementation plan",
            "action_labels": {
                "implement_new_context": "Implement with fresh context",
                "implement_current_context": "Implement in this context",
                "cancel": "Cancel this handoff",
                "refuse": "Request plan changes",
            },
        }
    if kind == "goal_proposal":
        detail["question"] = "Accept this goal?"
        detail["goal_proposal"] = {
            "proposed_summary": "Verify explicit goal approval reaches the native runtime.",
            "proposed_file_path": "/workspace/project/GOAL.md",
            "title": "Accept this goal?",
            "action_labels": {"accept": "Accept goal", "reject": "Reject goal"},
        }
    return {
        "preview": {"kind": kind, "display": detail["question"]},
        "detail": detail,
    }


def ask_payload(mode="single_select"):
    question = {
        "id": "question-choice",
        "question": "Choose the deployment target",
        "context": "This affects only the contract fixture project.",
        "mode": mode,
        "allow_free_text": mode == "text",
        "options": [],
    }
    if mode != "text":
        question["options"] = [
            {
                "id": "staging",
                "label": "Staging",
                "description": "Isolated staging environment",
                "justification": "The reversible first deployment",
            },
            {
                "id": "production",
                "label": "Production",
                "description": "Public production environment",
                "justification": None,
            },
        ]
    return {
        "preview": {"kind": "ask_user_question", "display": question["question"]},
        "detail": {
            "type": "ask_user_question",
            "prompt_id": "00000000-0000-4000-8000-000000000001",
            "interrogative_id": "00000000-0000-4000-8000-000000000003",
            "payload": {"questions": [question]},
        },
    }


GENERIC_ANSWERS = {
    "permission": ("yes", {"kind": "permission_answer", "granted": True}),
    "confirmation": ("no", {"kind": "confirmation_answer", "confirmed": False}),
    "clarification": (
        "staging",
        {"kind": "clarification_choice", "choice": "staging"},
    ),
    "capability": ("yes", {"kind": "capability_answer", "granted": True}),
    "plan_handoff": (
        "implement_current_context",
        {"kind": "plan_handoff_answer", "decision": "implement_current_context"},
    ),
    "goal_proposal": (
        "yes",
        {"kind": "goal_proposal_answer", "accepted": True},
    ),
}


def test_generic_inventory_matches_both_exported_contracts():
    assert set(GENERIC_ANSWERS) == set(GENERIC_KINDS)
    assert set(EVENTS["$defs"]["InterrogativeType"]["enum"]) == set(GENERIC_KINDS)


@pytest.mark.parametrize("kind", GENERIC_KINDS)
def test_actual_generic_event_envelope_parses(kind):
    text, expected = GENERIC_ANSWERS[kind]
    assert parse_answer(native_payload(kind), text) == expected


def test_request_event_inventory_includes_structured_questions_separately():
    request_events = {
        event["properties"]["type"]["const"]
        for event in EVENTS["oneOf"]
        if "interrogative_id" in event.get("properties", {})
    }
    assert request_events == {
        "interrogative",
        "ask_user_question",
        "interrogative_withdrawn",
    }
    assert KNOWN_INTERACTION_KINDS == set(GENERIC_KINDS) | {"ask_user_question"}


@pytest.mark.parametrize("kind", [*GENERIC_KINDS, "ask_user_question"])
def test_request_fixtures_validate_against_exported_native_schemas(kind):
    payload = ask_payload() if kind == "ask_user_question" else native_payload(kind)
    EVENT_VALIDATOR.validate(payload["detail"])
    PREVIEW_VALIDATOR.validate(payload["preview"])
    assert interaction_kind(payload) == kind


RESPONSE_CASES = {
    "cancel": ("goal_proposal", {"kind": "cancel"}),
    "permission_answer": (
        "permission",
        {"kind": "permission_answer", "granted": True},
    ),
    "confirmation_answer": (
        "confirmation",
        {"kind": "confirmation_answer", "confirmed": False},
    ),
    "clarification_choice": (
        "clarification",
        {"kind": "clarification_choice", "choice": "staging"},
    ),
    "clarification_text": (
        "clarification",
        {"kind": "clarification_text", "text": "Use an isolated preview"},
    ),
    "capability_answer": (
        "capability",
        {"kind": "capability_answer", "granted": False},
    ),
    "plan_handoff_answer": (
        "plan_handoff",
        {"kind": "plan_handoff_answer", "decision": "implement_new_context"},
    ),
    "goal_proposal_answer": (
        "goal_proposal",
        {"kind": "goal_proposal_answer", "accepted": True},
    ),
    "ask_user_question_answers": (
        "ask_user_question",
        {
            "kind": "ask_user_question_answers",
            "answers": [
                {
                    "question_id": "question-choice",
                    "selected_option_ids": ["staging"],
                }
            ],
        },
    ),
}


def test_response_cases_cover_every_exported_wire_variant():
    kinds = {
        kind
        for variant in SCHEMAS["InterrogativeResponse"]["oneOf"]
        for kind in variant["properties"]["kind"]["enum"]
    }
    assert set(RESPONSE_CASES) == kinds


@pytest.mark.parametrize("wire_kind", RESPONSE_CASES)
def test_every_native_response_variant_round_trips_and_is_schema_valid(wire_kind):
    kind, expected = RESPONSE_CASES[wire_kind]
    payload = ask_payload() if kind == "ask_user_question" else native_payload(kind)
    payload["preview"]["allowed_responses"] = [wire_kind]
    response = parse_answer(payload, json.dumps(expected))
    assert response == expected
    RESPONSE_VALIDATOR.validate(response)


@pytest.mark.parametrize("kind", [*GENERIC_KINDS, "ask_user_question"])
def test_explicit_request_cancel_is_distinct_from_turn_or_plan_cancellation(kind):
    payload = ask_payload() if kind == "ask_user_question" else native_payload(kind)
    assert parse_answer(payload, '{"kind":"cancel"}') == {"kind": "cancel"}


def test_plain_cancel_remains_literal_clarification_or_structured_free_text():
    assert parse_answer(native_payload("clarification"), "cancel") == {
        "kind": "clarification_text",
        "text": "cancel",
    }
    assert (
        parse_answer(ask_payload("text"), "cancel")["answers"][0]["free_text"]
        == "cancel"
    )
    assert parse_answer(native_payload("plan_handoff"), "cancel") == {
        "kind": "plan_handoff_answer",
        "decision": "cancel",
    }


PLAN_DECISIONS = [
    *[
        variant["enum"][0]
        for variant in SCHEMAS["PlanHandoffDecision"]["oneOf"]
        if variant.get("type") == "string"
    ],
    {"refuse": {"feedback": "Include a rollback procedure first."}},
]


@pytest.mark.parametrize("decision", PLAN_DECISIONS)
def test_every_plan_handoff_decision_including_refusal(decision):
    expected = {"kind": "plan_handoff_answer", "decision": decision}
    parsed = parse_answer(native_payload("plan_handoff"), json.dumps(expected))
    assert parsed == expected
    RESPONSE_VALIDATOR.validate(parsed)
    if isinstance(decision, dict):
        text = "refuse: " + decision["refuse"]["feedback"]
        assert parse_answer(native_payload("plan_handoff"), text) == expected


@pytest.mark.parametrize("target", PERSISTENCE_TARGETS)
def test_every_schema_persistence_target_requires_an_offered_choice(target):
    payload = native_payload("permission")
    expected = {
        "kind": "permission_answer",
        "granted": True,
        "persistence_target": target,
    }
    assert parse_answer(payload, f"yes {target}") == expected
    assert parse_answer(payload, json.dumps(expected)) == expected
    RESPONSE_VALIDATOR.validate(expected)
    payload["preview"]["persistence_choices"] = [
        choice for choice in PERSISTENCE_TARGETS if choice != target
    ]
    with pytest.raises(ValueError, match="persistence target"):
        parse_answer(payload, json.dumps(expected))


def test_ordinary_yes_does_not_select_a_persistence_target():
    assert parse_answer(native_payload("permission"), "yes") == {
        "kind": "permission_answer",
        "granted": True,
    }


@pytest.mark.parametrize("mode", QUESTION_MODES)
def test_every_question_mode_is_valid_and_preserves_native_ids(mode):
    payload = ask_payload(mode)
    EVENT_VALIDATOR.validate(payload["detail"])
    answer = "Use the review environment" if mode == "text" else "staging"
    if mode == "multi_select":
        answer = "staging, production"
    parsed = parse_answer(payload, answer)
    RESPONSE_VALIDATOR.validate(parsed)
    assert parsed["answers"][0]["question_id"] == "question-choice"
    assert interaction_kind(payload) == "ask_user_question"


def test_schema_nullable_free_text_is_accepted_with_a_selection():
    payload = ask_payload()
    parsed = parse_answer(
        payload,
        json.dumps(
            {
                "answers": [
                    {
                        "question_id": "question-choice",
                        "selected_option_ids": ["staging"],
                        "free_text": None,
                    }
                ]
            }
        ),
    )
    assert parsed["answers"] == [
        {"question_id": "question-choice", "selected_option_ids": ["staging"]}
    ]
    RESPONSE_VALIDATOR.validate(parsed)


@pytest.mark.parametrize(
    ("kind", "markers"),
    [
        (
            "goal_proposal",
            [
                "Accept this goal?",
                "Verify explicit goal approval reaches the native runtime.",
                "/workspace/project/GOAL.md",
                "Accept goal",
                "Reject goal",
            ],
        ),
        (
            "plan_handoff",
            [
                "Review implementation plan",
                "project/plan.md",
                "First preserve the goal proposal, then ask its owner.",
                "code",
                "Implement with fresh context",
                "Implement in this context",
                "Cancel this handoff",
                "Request plan changes",
                "refuse: <feedback>",
            ],
        ),
        (
            "permission",
            [
                "shell",
                "call-contract-fixture",
                "printf contract-canary",
                "allow shell:printf *",
                "allow shell:/usr/bin/printf *",
                "/usr/bin/printf",
                "This display-only explanation does not grant authority.",
                *PERSISTENCE_TARGETS,
            ],
        ),
        (
            "capability",
            [
                "fixture-extension",
                "Contract fixture extension summary",
                "fixture-signer",
                "a" * 64,
                *SCHEMAS["Capability"]["enum"],
            ],
        ),
        ("clarification", ["staging", "Staging environment"]),
    ],
)
def test_public_decision_context_is_rendered_without_private_state(kind, markers):
    payload = native_payload(kind)
    payload["private_state"] = {"credential": "private-marker-not-for-discord"}
    payload["detail"]["private_debug"] = "private-marker-not-for-discord"
    rendered = question_text("local-request-id", payload)
    assert all(marker in rendered for marker in markers)
    assert "private-marker-not-for-discord" not in rendered
    assert "local-request-id" in rendered


def test_structured_question_context_description_and_justification_are_visible():
    rendered = question_text("local-request-id", ask_payload())
    for marker in (
        "question-choice",
        "This affects only the contract fixture project.",
        "single_select",
        "Free text: not allowed",
        "staging",
        "Isolated staging environment",
        "The reversible first deployment",
        "Public production environment",
    ):
        assert marker in rendered


def test_long_plan_is_split_without_losing_review_content():
    payload = native_payload("plan_handoff")
    plan = "Review this implementation step.\n" * 300 + "FINAL REVIEW CONDITION"
    payload["detail"]["plan_handoff"]["plan_text"] = plan
    rendered = question_text("long-plan", payload)
    chunks = split_message(rendered)
    assert plan in rendered
    assert "".join(chunks) == rendered
    assert all(len(chunk) <= 1900 for chunk in chunks)
    assert "FINAL REVIEW CONDITION" in rendered


def test_unknown_question_is_visible_without_hiding_other_pending_questions():
    unknown = {
        "preview": {"kind": "future_approval", "display": "A future request"},
        "detail": {"type": "interrogative", "interrogative_type": "future_approval"},
    }
    pending = [native_payload("permission"), unknown, native_payload("goal_proposal")]
    rendered = [
        question_text(str(index), question) for index, question in enumerate(pending)
    ]
    assert "printf contract-canary" in rendered[0]
    assert "Unsupported interaction" in rendered[1]
    assert "local Polytoken TUI" in rendered[1]
    assert "/answer" not in rendered[1]
    assert "Verify explicit goal approval" in rendered[2]
    with pytest.raises(ValueError, match="Unsupported interaction"):
        parse_answer(unknown, '{"kind":"cancel"}')


@pytest.mark.parametrize(
    "response",
    [
        {"kind": "goal_proposal_answer", "accepted": "yes"},
        {"kind": "goal_proposal_answer", "accepted": 1},
        {"kind": "goal_proposal_answer", "accepted": True, "operation_context": {}},
        {"kind": "permission_answer", "granted": True},
        {"kind": "cancel", "accepted": True},
    ],
)
def test_malformed_or_cross_kind_json_never_becomes_an_approval(response):
    with pytest.raises(ValueError):
        parse_answer(native_payload("goal_proposal"), json.dumps(response))


def test_native_response_allowlist_is_enforced():
    payload = native_payload("goal_proposal")
    payload["preview"]["allowed_responses"] = ["cancel"]
    with pytest.raises(ValueError, match="does not advertise"):
        parse_answer(payload, "yes")
    assert parse_answer(payload, '{"kind":"cancel"}') == {"kind": "cancel"}


@pytest.mark.parametrize("kind", [*GENERIC_KINDS, "ask_user_question"])
def test_available_responses_intersect_schema_support_with_native_vocabulary(kind):
    payload = ask_payload() if kind == "ask_user_question" else native_payload(kind)
    supported = available_response_kinds(payload)
    assert "cancel" in supported
    payload["preview"]["allowed_responses"] = ["cancel", "future_response"]
    assert available_response_kinds(payload) == {"cancel"}
    payload["preview"]["allowed_responses"] = ["future_response"]
    assert available_response_kinds(payload) == frozenset()
    payload["preview"]["allowed_responses"] = []
    assert available_response_kinds(payload) == supported


def test_unknown_request_never_acquires_supported_response_controls():
    assert not available_response_kinds(
        {"preview": {"kind": "future_kind", "allowed_responses": ["cancel"]}}
    )


def test_clarification_label_collision_requires_an_exact_current_key():
    payload = native_payload("clarification")
    payload["detail"]["clarification_options"].append(
        {"key": "other-staging", "label": "Staging environment"}
    )
    with pytest.raises(ValueError, match="ambiguous"):
        parse_answer(payload, "Staging environment")
    assert parse_answer(payload, "other-staging")["choice"] == "other-staging"
    with pytest.raises(ValueError, match="current request"):
        parse_answer(payload, '{"kind":"clarification_choice","choice":"old-key"}')


def test_empty_refusal_does_not_submit_a_plan_decision():
    with pytest.raises(ValueError, match="feedback"):
        parse_answer(native_payload("plan_handoff"), "refuse:   ")


def test_preview_extension_context_remains_visible_without_state_detail():
    source = native_payload("capability")
    payload = {"preview": deepcopy(source["preview"]), "detail": {}}
    payload["preview"]["extension_context"] = source["detail"]["extension_context"]
    rendered = question_text("preview-only", payload)
    assert "fixture-extension" in rendered
    assert "fixture-signer" in rendered


def test_missing_generic_discriminator_cannot_fall_back_to_an_approval_preview():
    payload = native_payload("goal_proposal")
    del payload["detail"]["interrogative_type"]
    assert interaction_kind(payload) == "interrogative"
    with pytest.raises(ValueError, match="Unsupported interaction"):
        parse_answer(payload, "yes")
