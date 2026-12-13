"""Bounded Discord rendering and explicit replies to native daemon questions."""

from __future__ import annotations

import json
from typing import Any

KNOWN_INTERACTION_KINDS = frozenset(
    {
        "permission",
        "confirmation",
        "clarification",
        "capability",
        "plan_handoff",
        "goal_proposal",
        "ask_user_question",
    }
)
_ALIASES = {f"{kind}_request": kind for kind in KNOWN_INTERACTION_KINDS}
_BOOLEAN_RESPONSES = {
    "permission": ("permission_answer", "granted"),
    "confirmation": ("confirmation_answer", "confirmed"),
    "capability": ("capability_answer", "granted"),
    "goal_proposal": ("goal_proposal_answer", "accepted"),
}
_RESPONSE_KINDS = {
    **{kind: {wire_kind} for kind, (wire_kind, _) in _BOOLEAN_RESPONSES.items()},
    "clarification": {"clarification_choice", "clarification_text"},
    "plan_handoff": {"plan_handoff_answer"},
    "ask_user_question": {"ask_user_question_answers"},
}
_PERSISTENCE_TARGETS = frozenset(
    {"session", "project_local", "project", "user_local", "user"}
)
_PLAN_DECISIONS = frozenset(
    {"implement_new_context", "implement_current_context", "cancel"}
)
_YES = frozenset({"yes", "y", "allow", "approve", "true"})
_NO = frozenset({"no", "n", "deny", "reject", "false"})


def _utf16_length(text: str) -> int:
    """Length in UTF-16 code units, the accounting Discord applies to limits."""
    return len(text.encode("utf-16-le")) // 2


def split_message(text: str, limit: int = 1900) -> list[str]:
    """Split deterministically, preferring line boundaries without discarding text.

    Length is measured in UTF-16 code units, so emoji-heavy text cannot exceed
    the wire limit even though Python's len() counts each emoji once. Overflow
    never produces a whitespace-only chunk; a short whitespace-only input is
    still returned as-is.
    """
    if limit < 32:
        raise ValueError("Message limit is too small.")
    chunks: list[str] = []
    while _utf16_length(text) > limit:
        boundary = _split_boundary(text, limit)
        head, text = text[:boundary], text[boundary:]
        if head.strip():
            chunks.append(head)
    if text.strip():
        chunks.append(text)
    elif not chunks and text:
        chunks.append(text)
    return chunks


def _split_boundary(text: str, limit: int) -> int:
    index = 0
    units = 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > limit:
            break
        units += width
        index += 1
    boundary = text.rfind("\n", 0, index)
    if boundary < index // 2:
        boundary = index
    else:
        boundary += 1
    return max(boundary, 1)


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _parts(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    return _object(payload.get("preview")), _object(payload.get("detail", payload))


def interaction_kind(payload: dict[str, Any]) -> str:
    """Normalize the native event envelope before choosing decision controls.

    Generic questions have ``type=interrogative`` and a separate
    ``interrogative_type``. Structured model questions have their own
    ``type=ask_user_question`` event. The outer generic event type is not an
    approval discriminator.
    """
    preview, detail = _parts(payload)
    kind = detail.get("type")
    if kind == "interrogative":
        kind = detail.get("interrogative_type") or "interrogative"
    elif not kind:
        kind = (
            detail.get("interrogative_type")
            or preview.get("kind")
            or payload.get("kind", "")
        )
    return _ALIASES.get(kind, kind) if isinstance(kind, str) else ""


def available_response_kinds(payload: dict[str, Any]) -> frozenset[str]:
    """Return implemented response kinds permitted by the current preview.

    A state-only native event may have no advertised response vocabulary. In
    that case the pinned schema mapping supplies the supported kinds. Unknown
    request kinds never acquire an invented cancellation or answer path.
    """
    kind = interaction_kind(payload)
    if kind not in KNOWN_INTERACTION_KINDS:
        return frozenset()
    supported = _RESPONSE_KINDS[kind] | {"cancel"}
    preview, _ = _parts(payload)
    advertised = preview.get("allowed_responses", [])
    if advertised:
        if not isinstance(advertised, list):
            return frozenset()
        return frozenset(
            item for item in advertised if isinstance(item, str) and item in supported
        )
    return frozenset(supported)


def _clarification_options(detail: dict[str, Any]) -> list[dict[str, Any]]:
    options = detail.get("clarification_options", detail.get("options", []))
    if not isinstance(options, list):
        return []
    return [option for option in options if isinstance(option, dict)]


def _questions(detail: dict[str, Any]) -> list[dict[str, Any]]:
    questions = _object(detail.get("payload")).get("questions", [])
    if not isinstance(questions, list):
        return []
    return [question for question in questions if isinstance(question, dict)]


def _persistence_choices(preview: dict[str, Any], detail: dict[str, Any]) -> list[str]:
    choices = preview.get("persistence_choices") or _object(
        detail.get("permission_candidate_rule")
    ).get("keep_targets", [])
    if not isinstance(choices, list):
        return []
    return [
        choice
        for choice in choices
        if isinstance(choice, str) and choice in _PERSISTENCE_TARGETS
    ]


def _add_field(lines: list[str], label: str, value: Any) -> None:
    if value is None or value == "" or value == [] or value == {}:
        return
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, indent=2)
    lines.append(f"**{label}:** {value}")


def _render_extension(lines: list[str], context: dict[str, Any]) -> None:
    for label, key in (
        ("Extension", "extension_name"),
        ("Manifest", "manifest_summary"),
        ("Requested capabilities", "capabilities"),
        ("Package digest", "plugin_package_digest"),
    ):
        _add_field(lines, label, context.get(key))
    signature = _object(context.get("signature"))
    _add_field(lines, "Signature status", signature.get("status"))
    _add_field(lines, "Verified signer", signature.get("identity"))


def _render_permission(lines: list[str], detail: dict[str, Any]) -> None:
    tool = _object(detail.get("permission_tool_call"))
    for label, key in (
        ("Tool", "tool_name"),
        ("Tool call ID", "tool_use_id"),
        ("Tool input", "input"),
    ):
        _add_field(lines, label, tool.get(key))
    rule = _object(detail.get("permission_candidate_rule"))
    for label, key in (
        ("Proposed rule", "candidate_rule_raw"),
        ("Rule resolved now", "candidate_rule_resolved_today"),
        ("Suggested persistence target", "default_target"),
    ):
        _add_field(lines, label, rule.get(key))
    floor = _object(rule.get("floor_context"))
    for label, key in (
        ("Rule tool", "tool_name"),
        ("Subject kind", "subject_kind"),
        ("Subject", "subject"),
    ):
        _add_field(lines, label, floor.get(key))
    report = _object(detail.get("permission_classifier_unsure_report"))
    for label, key in (
        ("Classifier risk assessment", "risk_level"),
        ("Classifier permissiveness assessment", "user_permissiveness_level"),
        ("Classifier explanation (display only)", "explanation"),
    ):
        _add_field(lines, label, report.get(key))


def _render_structured_questions(lines: list[str], detail: dict[str, Any]) -> None:
    questions = _questions(detail)
    if not questions:
        lines.append(
            "Structured question details are unavailable. Attach the native TUI to inspect them."
        )
        return
    for index, question in enumerate(questions, 1):
        lines.append(f"{index}. {question.get('question', '')}")
        lines.append(f"Question ID: `{question.get('id', '')}`")
        _add_field(lines, "Context", question.get("context"))
        _add_field(lines, "Answer mode", question.get("mode"))
        lines.append(
            "Free text: "
            + (
                "allowed"
                if question.get("allow_free_text") or question.get("mode") == "text"
                else "not allowed"
            )
        )
        for option in question.get("options", []):
            lines.append(f"• `{option.get('id', '')}` — {option.get('label', '')}")
            _add_field(lines, "Description", option.get("description"))
            _add_field(lines, "Justification", option.get("justification"))
    if len(questions) > 1:
        lines.append(
            'Answer every question using JSON: {"answers":[{"question_id":"id","selected_option_ids":["option-id"],"free_text":"optional text"}]}'
        )
    else:
        lines.append(
            "Use an option ID, comma-separated IDs for multiple selections, or free text where allowed."
        )


def question_text(question_id: str, payload: dict[str, Any]) -> str:
    """Render explicit public decision fields without truncating decision details."""
    preview, detail = _parts(payload)
    kind = interaction_kind(payload)
    context_key = {
        "goal_proposal": "goal_proposal",
        "plan_handoff": "plan_handoff",
    }.get(kind)
    context = _object(detail.get(context_key)) if context_key else {}
    title = (
        context.get("title")
        or detail.get("question")
        or detail.get("summary")
        or preview.get("display")
        or "The agent needs your input."
    )
    lines = ["**Input needed**", str(title), f"Request type: `{kind or 'unknown'}`"]
    if detail.get("question") and detail["question"] != title:
        lines.append(str(detail["question"]))
    _add_field(lines, "Subagent", detail.get("subagent_handle"))
    if kind not in KNOWN_INTERACTION_KINDS:
        lines.append(
            "**Unsupported interaction.** Attach the local Polytoken TUI to inspect and answer it. No Discord answer is implemented for this kind."
        )
        return "\n".join(lines)

    if kind == "goal_proposal":
        _add_field(lines, "Proposed goal", context.get("proposed_summary"))
        _add_field(lines, "Proposed goal file", context.get("proposed_file_path"))
        labels = _object(context.get("action_labels"))
        lines.append(
            f"`yes` — {labels.get('accept', 'Accept goal')}; `no` — {labels.get('reject', 'Reject goal')}."
        )
    elif kind == "plan_handoff":
        _add_field(
            lines, "Plan file", context.get("display_path") or context.get("plan_path")
        )
        _add_field(lines, "Target facet", context.get("target_facet"))
        _add_field(lines, "Plan", context.get("plan_text"))
        labels = _object(context.get("action_labels"))
        for choice in ("implement_new_context", "implement_current_context", "cancel"):
            lines.append(f"`{choice}` — {labels.get(choice, choice.replace('_', ' '))}")
        lines.append(
            f"`refuse: <feedback>` — {labels.get('refuse', 'Refuse with feedback')}"
        )
    elif kind == "clarification":
        for option in _clarification_options(detail):
            lines.append(f"• `{option.get('key', '')}` — {option.get('label', '')}")
        lines.append("Reply with a displayed choice key or free text.")
    elif kind == "ask_user_question":
        _render_structured_questions(lines, detail)
    elif kind == "permission":
        _render_permission(lines, detail)
        lines.append("Reply `yes` or `no` for this request.")
        choices = _persistence_choices(preview, detail)
        if choices:
            lines.append(
                "Available persistence targets: "
                + ", ".join(f"`{choice}`" for choice in choices)
            )
            lines.append(
                "To explicitly retain an approval rule, use `yes <target>`; ordinary Yes does not select persistence."
            )
    else:
        lines.append("Reply `yes` or `no`.")
    _render_extension(
        lines,
        _object(detail.get("extension_context") or preview.get("extension_context")),
    )
    allowed = preview.get("allowed_responses", [])
    if allowed:
        lines.append(
            "Native response kinds: " + ", ".join(str(item) for item in allowed)
        )
    if "cancel" in available_response_kinds(payload):
        lines.append(
            'To cancel only this request, use Cancel request or reply with {"kind":"cancel"}. `/cancel` cancels the active turn instead.'
        )
    lines.append(
        f"Use `/answer question:{question_id} response:...` or reply directly to this question message."
    )
    return "\n".join(lines)


def _only_keys(value: dict[str, Any], allowed: set[str], label: str) -> None:
    if set(value) - allowed:
        raise ValueError(f"{label} contains unsupported fields; no decision was sent.")


def _validate_plan_decision(decision: Any) -> str | dict[str, Any]:
    if isinstance(decision, str) and decision in _PLAN_DECISIONS:
        return decision
    if isinstance(decision, dict) and set(decision) == {"refuse"}:
        refusal = decision["refuse"]
        if isinstance(refusal, dict) and set(refusal) == {"feedback"}:
            feedback = refusal["feedback"]
            if isinstance(feedback, str) and feedback.strip():
                return {"refuse": {"feedback": feedback}}
    raise ValueError(
        "Use implement_new_context, implement_current_context, cancel, or refuse: <feedback>."
    )


def _validate_question_answers(
    detail: dict[str, Any], answers: Any
) -> list[dict[str, Any]]:
    questions = _questions(detail)
    if not questions:
        raise ValueError(
            "Structured question details are unavailable. Attach the local Polytoken TUI to answer."
        )
    if not isinstance(answers, list) or not answers:
        raise ValueError("JSON must contain a nonempty answers array.")
    known = {str(question["id"]): question for question in questions}
    seen: set[str] = set()
    normalized = []
    for answer in answers:
        if (
            not isinstance(answer, dict)
            or not isinstance(answer.get("question_id"), str)
            or answer["question_id"] not in known
        ):
            raise ValueError("Each answer must name a current question_id.")
        _only_keys(
            answer, {"question_id", "selected_option_ids", "free_text"}, "Answer"
        )
        question_id = answer["question_id"]
        if question_id in seen:
            raise ValueError("A question cannot be answered twice.")
        seen.add(question_id)
        question = known[question_id]
        selected = answer.get("selected_option_ids", [])
        permitted = {str(option["id"]) for option in question.get("options", [])}
        if not isinstance(selected, list) or any(
            not isinstance(item, str) or item not in permitted for item in selected
        ):
            raise ValueError("An answer contains an unknown option ID.")
        if len(set(selected)) != len(selected):
            raise ValueError("An option cannot be selected twice.")
        free_text = answer.get("free_text")
        if free_text is None:
            free_text = ""
        if not isinstance(free_text, str):
            raise ValueError("free_text must be a string or null.")
        if question.get("mode") == "single_select" and len(selected) > 1:
            raise ValueError("This question permits only one selected option.")
        if question.get("mode") == "text" and selected:
            raise ValueError("A text question does not accept selected options.")
        if not selected and not free_text.strip():
            raise ValueError("Each question needs a selection or free text.")
        if free_text and not (
            question.get("allow_free_text") or question.get("mode") == "text"
        ):
            raise ValueError("This question does not allow free text.")
        clean: dict[str, Any] = {
            "question_id": question_id,
            "selected_option_ids": selected,
        }
        if free_text:
            clean["free_text"] = free_text
        normalized.append(clean)
    if seen != set(known):
        raise ValueError("Answer every question before submitting.")
    return normalized


def _validate_response(
    payload: dict[str, Any], response: dict[str, Any]
) -> dict[str, Any]:
    preview, detail = _parts(payload)
    kind = interaction_kind(payload)
    wire_kind = response.get("kind")
    if not isinstance(wire_kind, str) or wire_kind not in _RESPONSE_KINDS[kind] | {
        "cancel"
    }:
        raise ValueError("This response kind does not match the pending request.")
    if wire_kind not in available_response_kinds(payload):
        raise ValueError(
            "The runtime does not advertise that response for this request."
        )
    if wire_kind == "cancel":
        _only_keys(response, {"kind"}, "Cancellation")
        return {"kind": "cancel"}
    if kind in _BOOLEAN_RESPONSES:
        _, field = _BOOLEAN_RESPONSES[kind]
        fields = {"kind", field} | (
            {"persistence_target"} if kind == "permission" else set()
        )
        _only_keys(response, fields, "Decision")
        if type(response.get(field)) is not bool:
            raise ValueError(f"{field} must be true or false.")
        result = {"kind": wire_kind, field: response[field]}
        target = response.get("persistence_target")
        if target is not None:
            if not isinstance(target, str) or target not in _persistence_choices(
                preview, detail
            ):
                raise ValueError(
                    "Choose a persistence target advertised by this request."
                )
            if not response[field]:
                raise ValueError("Persistence applies only to an explicit approval.")
            result["persistence_target"] = target
        return result
    if kind == "clarification":
        field = "choice" if wire_kind == "clarification_choice" else "text"
        _only_keys(response, {"kind", field}, "Clarification")
        value = response.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be nonempty text.")
        if field == "choice" and value not in {
            option.get("key") for option in _clarification_options(detail)
        }:
            raise ValueError("Choose a clarification key from the current request.")
        return {"kind": wire_kind, field: value}
    if kind == "plan_handoff":
        _only_keys(response, {"kind", "decision"}, "Plan decision")
        return {
            "kind": wire_kind,
            "decision": _validate_plan_decision(response.get("decision")),
        }
    _only_keys(response, {"kind", "answers"}, "Structured answer")
    return {
        "kind": wire_kind,
        "answers": _validate_question_answers(detail, response.get("answers")),
    }


def parse_answer(payload: dict[str, Any], text: str) -> dict[str, Any]:
    """Translate explicit input into a validated pinned native response variant."""
    _, detail = _parts(payload)
    kind = interaction_kind(payload)
    if kind not in KNOWN_INTERACTION_KINDS:
        raise ValueError(
            f"Unsupported interaction kind {kind!r}. Attach the local Polytoken TUI to answer it."
        )
    text = text.strip()
    if not text:
        raise ValueError("An answer cannot be empty.")
    if text.startswith("{"):
        try:
            response = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "The JSON answer is invalid; no decision was sent."
            ) from exc
        if not isinstance(response, dict):
            raise ValueError("The JSON answer must be an object.")
        if kind == "ask_user_question" and "kind" not in response:
            response = {"kind": "ask_user_question_answers", **response}
        return _validate_response(payload, response)
    if kind in _BOOLEAN_RESPONSES:
        decision, *targets = text.lower().split()
        if decision not in _YES | _NO or len(targets) > (
            1 if kind == "permission" else 0
        ):
            raise ValueError(
                "Answer yes or no; permission approvals may add one displayed persistence target."
            )
        wire_kind, field = _BOOLEAN_RESPONSES[kind]
        response = {"kind": wire_kind, field: decision in _YES}
        if targets:
            response["persistence_target"] = targets[0]
    elif kind == "clarification":
        options = _clarification_options(detail)
        exact = [option for option in options if text == str(option.get("key", ""))]
        matches = exact or [
            option for option in options if text == str(option.get("label", ""))
        ]
        if len(matches) > 1:
            raise ValueError("That label is ambiguous; use its displayed choice key.")
        response = (
            {"kind": "clarification_choice", "choice": matches[0]["key"]}
            if matches
            else {"kind": "clarification_text", "text": text}
        )
    elif kind == "plan_handoff":
        decision = (
            {"refuse": {"feedback": text.partition(":")[2].strip()}}
            if text.lower().startswith("refuse:")
            else text
        )
        response = {"kind": "plan_handoff_answer", "decision": decision}
    else:
        questions = _questions(detail)
        if len(questions) != 1:
            raise ValueError(
                "Several questions require JSON with an answers array, using the displayed question and option IDs."
            )
        question = questions[0]
        options = {str(option["id"]) for option in question.get("options", [])}
        selections = [part.strip() for part in text.split(",")]
        answer = {"question_id": question["id"], "selected_option_ids": []}
        if (
            options
            and all(part in options for part in selections)
            and question.get("mode") != "text"
        ):
            answer["selected_option_ids"] = selections
        elif question.get("mode") == "text" or question.get("allow_free_text"):
            answer["free_text"] = text
        else:
            raise ValueError(
                "Use the displayed option IDs, separated by commas for multiple selections."
            )
        response = {"kind": "ask_user_question_answers", "answers": [answer]}
    return _validate_response(payload, response)
