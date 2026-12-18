"""Transport, replay, and native-contract tests with no external providers."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import socket
import uuid
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web

from polytoken_discord.runtime import (
    PolytokenRuntime,
    iter_sse_json,
    parse_snapshot,
    read_credential,
    validate_session_id,
)
from polytoken_discord.runtime_types import (
    OperationContext,
    RuntimeAmbiguous,
    RuntimeIncompatible,
    RuntimeRejected,
    RuntimeStateReset,
    Session,
    TurnTarget,
)

SESSION_ID = "0j9d04-curl"
EPOCH = "5oa1wUy6BplxV6hVhwK9Mg"
PROMPT_ID = "01a26281-b110-7663-84af-3937ca0c3a47"
REQUEST_ID = "550e8400-e29b-41d4-a716-446655440000"


def credential(directory: Path) -> tuple[Path, str]:
    directory.mkdir(mode=0o700, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path = directory / "credential.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "kind": "polytoken-daemon-credential",
                "token": token,
            }
        )
    )
    path.chmod(0o600)
    return path, token


def sync_body() -> dict[str, Any]:
    return {
        "version": 1,
        "daemon_epoch": EPOCH,
        "cursor": "opaque-signed-anchor",
        "features": [
            "session.sync.v1",
            "session.history.v1",
            "session.targeted-mutations.v1",
        ],
        "operation_window": {
            "window_id": "window-id",
            "token": "saved-window-token",
            "expires_at": "2026-12-11T12:10:00Z",
        },
        "interrogatives": [],
        "history": {"checkpoint_id": "history-1", "total_items": 0},
    }


def context() -> OperationContext:
    return OperationContext(EPOCH, "saved-window-token", str(uuid.uuid4()))


def operation_result(body: dict[str, Any], **extra: Any) -> dict[str, Any]:
    saved = body["operation_context"]
    return {
        "session_id": SESSION_ID,
        "prompt_id": PROMPT_ID,
        "operation_result": {
            "daemon_epoch": saved["daemon_epoch"],
            "window_id": "window-id",
            "operation": saved["operation"],
            "status": "completed",
            **extra,
        },
    }


@pytest_asyncio.fixture
async def daemon(tmp_path: Path):
    path, token = credential(tmp_path / "credentials")
    handlers: dict[str, Any] = {}
    seen: list[dict[str, Any]] = []

    async def dispatch(request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        body = json.loads(raw) if raw else None
        seen.append(
            {
                "method": request.method,
                "path": request.path,
                "query": dict(request.query),
                "body": body,
                "authorization": request.headers.get("Authorization"),
                "last_event_id": request.headers.get("Last-Event-ID"),
            }
        )
        if request.headers.get("Authorization") != f"Bearer {token}":
            return web.json_response({"code": "unauthorized"}, status=401)
        handler = handlers.get(request.path)
        if handler is not None:
            value = handler(request, body)
            if asyncio.iscoroutine(value):
                value = await value
            return value
        if request.path == "/version":
            return web.json_response({"version": "0.9.11"})
        if request.path == "/sync":
            return web.json_response(sync_body())
        if request.path == "/state":
            return web.json_response({"pending_interrogatives": []})
        return web.json_response({"code": "not_found"}, status=404)

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", dispatch)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    runtime = PolytokenRuntime(
        "polytoken", expected_version="0.9.11", http_timeout=2
    )
    session = Session(
        SESSION_ID,
        tmp_path,
        port=port,
        pid=123,
        credential_file=path,
        running=True,
    )
    try:
        yield runtime, session, handlers, seen, token
    finally:
        await runtime.close()
        await runner.cleanup()


def test_native_session_id_is_not_a_uuid() -> None:
    assert validate_session_id(SESSION_ID) == SESSION_ID
    with pytest.raises(RuntimeRejected):
        validate_session_id(str(uuid.uuid4()))
    with pytest.raises(RuntimeRejected):
        validate_session_id("--help")


def test_credentials_require_owned_private_files(tmp_path: Path) -> None:
    path, token = credential(tmp_path / "credentials")
    assert read_credential(path) == token
    path.chmod(0o644)
    with pytest.raises(RuntimeRejected) as failure:
        read_credential(path)
    assert failure.value.code == "credential_permissions"
    path.chmod(0o600)
    link = path.with_name("link.json")
    link.symlink_to(path)
    with pytest.raises(RuntimeRejected):
        read_credential(link)
    path.parent.chmod(0o755)
    with pytest.raises(RuntimeRejected):
        read_credential(path)


async def test_snapshot_enriches_questions_without_exporting_state_secrets(daemon):
    runtime, session, handlers, seen, token = daemon
    raw = sync_body()
    raw["interrogatives"] = [
        {
            "interrogative_id": REQUEST_ID,
            "preview": {
                "kind": "ask_user_question",
                "display": "Pick a color",
                "allowed_responses": ["ask_user_question_answers", "cancel"],
            },
        }
    ]
    question = {
        "type": "ask_user_question",
        "interrogative_id": REQUEST_ID,
        "payload": {
            "questions": [
                {
                    "id": "color",
                    "question": "Color?",
                    "mode": "text",
                    "allow_free_text": True,
                }
            ]
        },
    }
    handlers["/sync"] = lambda *_: web.json_response(raw)
    handlers["/state"] = lambda *_: web.json_response(
        {
            "pending_interrogatives": [question],
            "env": {"SECRET": "never-display"},
        }
    )
    snapshot = await runtime.snapshot(session)
    assert snapshot.pending_interrogatives[0].detail == question
    assert "env" not in snapshot.raw
    assert snapshot.operation_window.token == "saved-window-token"
    assert all(item["authorization"] == f"Bearer {token}" for item in seen)


@pytest.mark.parametrize(
    "kind",
    [
        "permission",
        "confirmation",
        "clarification",
        "capability",
        "plan_handoff",
        "goal_proposal",
        "ask_user_question",
    ],
)
async def test_snapshot_recovers_every_state_only_interrogative(daemon, kind):
    runtime, session, handlers, _, _ = daemon
    detail = {
        "type": "interrogative",
        "interrogative_type": kind,
        "interrogative_id": REQUEST_ID,
        "prompt_id": PROMPT_ID,
        "question": "Native pending interaction",
    }
    if kind == "ask_user_question":
        detail = {
            "type": kind,
            "interrogative_id": REQUEST_ID,
            "prompt_id": PROMPT_ID,
            "payload": {
                "questions": [
                    {
                        "id": "question-one",
                        "question": "What should happen?",
                        "mode": "text",
                        "allow_free_text": True,
                    }
                ]
            },
        }
    handlers["/state"] = lambda *_: web.json_response(
        {"pending_interrogatives": [detail], "env": {"SECRET": "never-display"}}
    )
    snapshot = await runtime.snapshot(session)
    assert len(snapshot.pending_interrogatives) == 1
    pending = snapshot.pending_interrogatives[0]
    assert pending.kind == kind
    assert pending.interrogative_id == REQUEST_ID
    assert pending.detail == detail
    assert pending.allowed_responses == ()
    assert "env" not in snapshot.raw
    assert snapshot.raw["interrogatives"] == []


async def test_state_reconciliation_preserves_native_preview_and_extension(daemon):
    runtime, session, handlers, _, _ = daemon
    extension = {
        "extension_name": "local-test-extension",
        "manifest_summary": "A native capability review.",
        "capabilities": ["read_files"],
    }
    raw = sync_body()
    raw["interrogatives"] = [
        {
            "interrogative_id": REQUEST_ID,
            "preview": {
                "kind": "capability",
                "display": "Native public preview",
                "allowed_responses": ["capability_answer", "cancel"],
                "extension_context": extension,
            },
        }
    ]
    detail = {
        "type": "interrogative",
        "interrogative_type": "capability",
        "interrogative_id": REQUEST_ID,
        "prompt_id": PROMPT_ID,
        "question": "Grant the extension its requested capabilities?",
        "extension_context": extension,
    }
    handlers["/sync"] = lambda *_: web.json_response(raw)
    handlers["/state"] = lambda *_: web.json_response(
        {"pending_interrogatives": [detail]}
    )
    snapshot = await runtime.snapshot(session)
    pending = snapshot.pending_interrogatives[0]
    assert pending.display == "Native public preview"
    assert pending.allowed_responses == ("capability_answer", "cancel")
    assert pending.extension_context == extension
    assert pending.detail == detail
    assert snapshot.raw == raw


async def test_state_reconciliation_removes_withdrawn_sync_interrogative(daemon):
    runtime, session, handlers, _, _ = daemon
    raw = sync_body()
    raw["interrogatives"] = [
        {
            "interrogative_id": REQUEST_ID,
            "preview": {
                "kind": "permission",
                "display": "A question already answered elsewhere.",
                "allowed_responses": ["permission_answer", "cancel"],
            },
        }
    ]
    handlers["/sync"] = lambda *_: web.json_response(raw)
    snapshot = await runtime.snapshot(session)
    assert snapshot.pending_interrogatives == ()
    assert snapshot.raw == raw


def test_unknown_phase_is_preserved_and_missing_capability_rejected() -> None:
    raw = sync_body()
    raw["turn"] = {"generation": 7, "phase": "future_phase", "cancel_requested": False}
    snapshot = parse_snapshot(SESSION_ID, raw)
    assert snapshot.busy
    assert snapshot.turn.phase == "future_phase"
    raw["features"].remove("session.targeted-mutations.v1")
    with pytest.raises(RuntimeIncompatible):
        parse_snapshot(SESSION_ID, raw)


async def test_ambiguous_mutation_is_not_retried_or_given_a_new_context(daemon):
    runtime, session, handlers, seen, _ = daemon
    attempts = 0

    def prompt(_request, body):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return web.json_response({"code": "internal"}, status=500)
        return web.json_response(operation_result(body), status=202)

    handlers["/prompt"] = prompt
    saved = context()
    with pytest.raises(RuntimeAmbiguous):
        await runtime.submit(session, "Do this once", operation_context=saved)
    assert attempts == 1
    result = await runtime.submit(session, "Do this once", operation_context=saved)
    assert result.status == "completed"
    assert seen[0]["body"] == seen[1]["body"]
    assert seen[0]["body"]["operation_context"] == saved.to_dict()


async def test_targeted_cancellation_preserves_the_original_turn(daemon):
    runtime, session, handlers, seen, _ = daemon
    handlers["/turn/cancel"] = lambda _request, body: web.json_response(
        operation_result(body),
        status=202,
    )
    saved = context()
    await runtime.cancel(
        session,
        TurnTarget(12, PROMPT_ID),
        operation_context=saved,
    )
    assert seen[-1]["body"] == {
        "generation": 12,
        "prompt_id": PROMPT_ID,
        "operation_context": saved.to_dict(),
    }
    assert not any(item["path"] == "/sync" for item in seen)


async def test_flattened_question_response_and_failed_operation_result(daemon):
    runtime, session, handlers, seen, _ = daemon
    path = f"/interrogative/{REQUEST_ID}/respond"
    handlers[path] = lambda _request, body: web.json_response(
        operation_result(
            body,
            status="failed",
            error={"code": "interrogative_withdrawn"},
        )
    )
    answer = {
        "kind": "ask_user_question_answers",
        "answers": [
            {"question_id": "color", "selected_option_ids": ["blue"]},
        ],
    }
    with pytest.raises(RuntimeRejected) as failure:
        await runtime.respond(session, REQUEST_ID, answer, operation_context=context())
    assert failure.value.code == "interrogative_withdrawn"
    assert seen[-1]["body"]["kind"] == "ask_user_question_answers"
    assert "response" not in seen[-1]["body"]


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [
        (401, "unauthorized", RuntimeRejected),
        (409, "epoch_mismatch", RuntimeStateReset),
        (410, "operation_expired", RuntimeAmbiguous),
    ],
)
async def test_protocol_errors_require_distinct_recovery(daemon, status, code, error):
    runtime, session, handlers, _, _ = daemon
    handlers["/prompt"] = lambda *_: web.json_response({"code": code}, status=status)
    with pytest.raises(error) as failure:
        await runtime.submit(session, "message", operation_context=context())
    assert failure.value.code == code


async def test_history_follows_checkpoint_tokens_and_preserves_identities(daemon):
    runtime, session, handlers, seen, _ = daemon
    item = {
        "lineage": "history-lineage",
        "raw_index": 3,
        "prompt_id": PROMPT_ID,
        "body": {
            "type": "assistant_message",
            "blocks": [
                {"type": "text", "text": {"text": "Result", "truncated": False}},
            ],
        },
    }

    def history(request, _body):
        first = request.query["checkpoint"] == "fresh"
        return web.json_response(
            {
                "checkpoint_id": "same-checkpoint",
                "total_items": 1,
                "items": [] if first else [item],
                "next_page": "opaque-next-token" if first else None,
                "truncated": False,
            }
        )

    handlers["/history"] = history
    assert await runtime.history(session) == [item]
    assert [row["query"] for row in seen] == [
        {"checkpoint": "fresh"},
        {"checkpoint": "opaque-next-token"},
    ]


async def test_history_never_returns_a_mixed_or_partial_snapshot(daemon):
    runtime, session, handlers, _, _ = daemon

    def history(request, _body):
        first = request.query["checkpoint"] == "fresh"
        return web.json_response(
            {
                "checkpoint_id": "first" if first else "different",
                "total_items": 1,
                "items": [],
                "next_page": "next" if first else None,
            }
        )

    handlers["/history"] = history
    with pytest.raises(RuntimeStateReset):
        await runtime.history(session)


async def test_event_revision_is_separate_from_the_signed_replay_anchor(daemon):
    runtime, session, handlers, seen, _ = daemon
    envelope = {
        "seq": None,
        "emitted_at": "now",
        "session_id": SESSION_ID,
        "event": {
            "revision": "8",
            "lineage": "stream-lineage",
            "emitted_at": "now",
            "record": {
                "type": "future_kind",
                "opaque": {"keep": True},
            },
        },
    }
    frame = "id: 8\ndata: " + json.dumps(envelope) + "\n\n"
    handlers["/events"] = lambda *_: web.Response(
        text=frame,
        content_type="text/event-stream",
    )
    snapshot = parse_snapshot(SESSION_ID, sync_body())
    events = runtime.events(session, snapshot)
    event = await anext(events)
    await events.aclose()
    assert event.revision == "8"
    assert event.replay_anchor == snapshot.cursor
    assert event.raw == envelope
    assert event.data["opaque"] == {"keep": True}
    assert seen[-1]["query"] == {"after": snapshot.cursor}
    assert seen[-1]["last_event_id"] is None


async def test_sse_handles_fragmented_utf8_and_bounds_an_unterminated_frame():
    raw = 'data: {"message":\r\ndata: "café"}\r\n\r\n'.encode()

    async def fragmented() -> AsyncIterator[bytes]:
        for byte in raw:
            yield bytes([byte])

    assert [
        value
        async for value in iter_sse_json(
            fragmented(),
            max_event_bytes=1024,
        )
    ] == [{"message": "café"}]

    async def oversized() -> AsyncIterator[bytes]:
        yield b"data: " + b"x" * 1024

    with pytest.raises(RuntimeStateReset):
        _ = [
            value
            async for value in iter_sse_json(
                oversized(),
                max_event_bytes=100,
            )
        ]


async def test_oversized_successful_mutation_stays_ambiguous(daemon):
    runtime, session, handlers, _, _ = daemon
    runtime.max_response_bytes = 10
    handlers["/prompt"] = lambda *_: web.json_response({"long": "x" * 30}, status=202)
    with pytest.raises(RuntimeAmbiguous):
        await runtime.submit(session, "message", operation_context=context())


async def test_empty_successful_mutation_body_is_a_verified_clear(daemon):
    runtime, session, handlers, seen, _ = daemon
    handlers["/clear"] = lambda _r, _b: web.Response(status=200)
    await runtime.clear_context(session)
    assert [entry["path"] for entry in seen if entry["path"] == "/clear"] == ["/clear"]


async def test_empty_successful_mutation_body_is_a_verified_terminate(daemon):
    runtime, session, handlers, _, _ = daemon
    handlers["/terminate"] = lambda _r, _b: web.Response(status=200)
    await runtime.stop(session)


async def test_empty_successful_read_stays_incompatible(daemon):
    runtime, session, handlers, _, _ = daemon

    def empty_state(request, _body):
        assert request.method == "GET"
        return web.Response(status=200)

    handlers["/state"] = empty_state
    with pytest.raises(RuntimeIncompatible):
        await runtime.snapshot(session)


async def test_nonempty_invalid_mutation_body_stays_ambiguous(daemon):
    runtime, session, handlers, _, _ = daemon
    handlers["/clear"] = lambda _r, _b: web.Response(text="ok", status=200)
    with pytest.raises(RuntimeAmbiguous):
        await runtime.clear_context(session)


async def test_attachment_chunks_are_bound_to_the_requested_artifact(daemon):
    runtime, session, handlers, _, _ = daemon
    artifact = "A" * 22

    def attachment(request, _body):
        offset = int(request.query["offset"])
        return web.json_response(
            {
                "artifact_id": artifact,
                "media_type": "text/plain",
                "total_length": 4,
                "offset": offset,
                "data_base64": base64.b64encode(b"abcd"[offset : offset + 2]).decode(),
            }
        )

    handlers[f"/attachments/{artifact}"] = attachment
    assert await runtime.read_attachment(session, artifact) == ("text/plain", b"abcd")


def test_untested_releases_are_not_enabled_by_changing_configuration():
    with pytest.raises(RuntimeIncompatible):
        PolytokenRuntime("polytoken", expected_version="not-a-version")


async def test_patch_release_in_supported_series_is_accepted_by_ready_and_snapshot(
    daemon, monkeypatch
):
    _, session, handlers, _, _ = daemon
    handlers["/health"] = lambda _r, _b: web.json_response({"session_id": SESSION_ID})
    handlers["/version"] = lambda _r, _b: web.json_response({"version": "0.10.4"})

    runtime = PolytokenRuntime("polytoken", expected_version="0.10.3", http_timeout=2)

    async def discover(_session_id):
        return session

    monkeypatch.setattr(runtime, "discover", discover)
    try:
        ready_session = await runtime._ready(SESSION_ID)
        assert ready_session.session_id == SESSION_ID
        snapshot = await runtime.snapshot(session)
        assert snapshot.session_id == SESSION_ID
        assert runtime.detected_daemon_versions[SESSION_ID] == "0.10.4"
    finally:
        await runtime.close()


async def test_unvalidated_minor_series_is_accepted_with_one_time_warning(
    daemon, monkeypatch, caplog
):
    _, session, handlers, _, _ = daemon
    handlers["/health"] = lambda _r, _b: web.json_response({"session_id": SESSION_ID})
    handlers["/version"] = lambda _r, _b: web.json_response({"version": "0.11.0"})

    runtime = PolytokenRuntime("polytoken", expected_version="0.10.3", http_timeout=2)

    async def discover(_session_id):
        return session

    monkeypatch.setattr(runtime, "discover", discover)
    try:
        with caplog.at_level("WARNING"):
            await runtime._ready(SESSION_ID)
            await runtime.snapshot(session)
            await runtime.snapshot(session)
        daemon_warnings = [
            r for r in caplog.records if "Polytoken daemon 0.11.0" in r.message
        ]
        assert len(daemon_warnings) == 1
        assert runtime.detected_daemon_versions[SESSION_ID] == "0.11.0"
    finally:
        await runtime.close()


@pytest.mark.parametrize("bad_version", ["0.10.", "", "not-a-version"])
async def test_invalid_daemon_version_is_rejected_by_ready_and_snapshot(
    daemon, monkeypatch, bad_version
):
    _, session, handlers, _, _ = daemon
    handlers["/health"] = lambda _r, _b: web.json_response({"session_id": SESSION_ID})
    handlers["/version"] = lambda _r, _b: web.json_response({"version": bad_version})

    runtime = PolytokenRuntime("polytoken", expected_version="0.10.3", http_timeout=2)

    async def discover(_session_id):
        return session

    monkeypatch.setattr(runtime, "discover", discover)
    try:
        with pytest.raises(RuntimeIncompatible) as ready_exc:
            await runtime._ready(SESSION_ID)
        assert ready_exc.value.code == "daemon_version"

        with pytest.raises(RuntimeIncompatible) as snapshot_exc:
            await runtime.snapshot(session)
        assert snapshot_exc.value.code == "daemon_version"
    finally:
        await runtime.close()


async def test_check_version_returns_detected_version_and_warns_on_new_series(
    monkeypatch, caplog
):
    runtime = PolytokenRuntime("polytoken", expected_version="0.10.3")

    async def fake_cli_patch(*_args, **_kwargs):
        return "polytoken 0.10.4\n"

    monkeypatch.setattr(runtime, "_run_cli", fake_cli_patch)
    assert await runtime.check_version() == "0.10.4"
    assert runtime.detected_cli_version == "0.10.4"

    runtime_new = PolytokenRuntime("polytoken", expected_version="0.10.3")

    async def fake_cli_minor(*_args, **_kwargs):
        return "polytoken 0.11.0\n"

    monkeypatch.setattr(runtime_new, "_run_cli", fake_cli_minor)
    with caplog.at_level("WARNING"):
        assert await runtime_new.check_version() == "0.11.0"
    assert any("Polytoken cli 0.11.0" in r.message for r in caplog.records)

    runtime_bad = PolytokenRuntime("polytoken", expected_version="0.10.3")

    async def fake_cli_bad(*_args, **_kwargs):
        return "unexpected output\n"

    monkeypatch.setattr(runtime_bad, "_run_cli", fake_cli_bad)
    with pytest.raises(RuntimeIncompatible) as exc:
        await runtime_bad.check_version()
    assert exc.value.code == "binary_version"


@pytest.mark.parametrize("failing_phase", ["readiness", "client_context"])
async def test_known_launch_identity_survives_initialization_failure(
    tmp_path, monkeypatch, failing_phase
):
    runtime = PolytokenRuntime("polytoken")
    session = Session(SESSION_ID, tmp_path)
    failure = RuntimeRejected(
        "Authentication failed.",
        code="unauthorized",
        status=401,
        detail={"reason": "expired"},
    )

    async def version():
        return "0.9.11"

    async def command(*_arguments, **_kwargs):
        return f"session_id={SESSION_ID} port=5555"

    async def ready(_session_id):
        if failing_phase == "readiness":
            raise failure
        return session

    async def client_context(_session):
        raise failure

    monkeypatch.setattr(runtime, "check_version", version)
    monkeypatch.setattr(runtime, "_run_cli", command)
    monkeypatch.setattr(runtime, "_ready", ready)
    monkeypatch.setattr(runtime, "_set_client_context", client_context)
    with pytest.raises(RuntimeRejected) as caught:
        await runtime.start(tmp_path)
    assert caught.value is failure
    assert caught.value.detail == {"reason": "expired", "session_id": SESSION_ID}
    assert caught.value.code == "unauthorized"
    assert caught.value.status == 401


@dataclass
class MockModelReply:
    """One isolated OpenAI-compatible provider response for native tests."""

    text: str | None = None
    tool_name: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class NativeHarness:
    runtime: PolytokenRuntime
    session: Session
    process: asyncio.subprocess.Process
    root: Path
    provider_requests: list[dict[str, Any]]
    provider_replies: deque[MockModelReply]
    provider_gate: asyncio.Event


@pytest_asyncio.fixture
async def native_daemon(tmp_path: Path):
    """Opt-in real daemon with a loopback mock; never read provider credentials."""
    configured_binary = os.environ.get("POLYTOKEN_TEST_BINARY")
    if not configured_binary:
        pytest.skip(
            "Set POLYTOKEN_TEST_BINARY to a real binary in a supported contract "
            "series (for example 0.10.3)."
        )
    binary = await asyncio.to_thread(Path(configured_binary).resolve, strict=True)
    root = tmp_path
    for name in ("config", "project", "sessions", "logs"):
        (root / name).mkdir(mode=0o700)
    cred, _ = credential(root / "credentials")
    requests: list[dict[str, Any]] = []
    replies: deque[MockModelReply] = deque()
    provider_gate = asyncio.Event()
    provider_gate.set()

    async def models(_request):
        return web.json_response(
            {
                "object": "list",
                "data": [
                    {
                        "id": "smoke",
                        "object": "model",
                        "created": 0,
                        "owned_by": "local-test",
                    }
                ],
            }
        )

    async def completion(request):
        body = await request.json()
        requests.append(body)
        await provider_gate.wait()
        reply = (
            replies.popleft()
            if replies
            else MockModelReply(text="Verified local smoke answer.")
        )
        deltas: list[tuple[dict[str, Any], str | None]] = [
            ({"role": "assistant"}, None)
        ]
        if reply.text is not None:
            deltas.append(({"content": reply.text}, None))
        if reply.tool_name:
            deltas.append(
                (
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"isolated-tool-{len(requests)}",
                                "type": "function",
                                "function": {
                                    "name": reply.tool_name,
                                    "arguments": json.dumps(reply.arguments),
                                },
                            }
                        ]
                    },
                    None,
                )
            )
        deltas.append(({}, "tool_calls" if reply.tool_name else "stop"))
        stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        for delta, finish in deltas:
            chunk = {
                "id": "local-smoke",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "smoke",
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": finish},
                ],
            }
            await stream.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        await stream.write(b"data: [DONE]\n\n")
        await stream.write_eof()
        return stream

    app = web.Application()
    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", completion)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    provider_port = runner.addresses[0][1]
    config = {
        "providers": {
            "smoke": {
                "kind": {"type": "custom_open_ai_compatible"},
                "url": f"http://127.0.0.1:{provider_port}/v1",
                "auth": {"type": "no_auth"},
            }
        },
        "models": {
            "smoke": {
                "provider": "smoke",
                "provider_name": "smoke",
                "class": "full",
                "variant": "other",
                "context_window": 32768,
                "max_tokens": 1024,
                "max_output_tokens_per_turn": 1024,
            }
        },
        "modelgroups": {"polytoken:default_model_full": "smoke"},
        "goal_driver": {"max_continuations_per_goal": 0},
        "data": {"automatic_crash_reporting": False},
        "updates": {"automatic_check": False},
    }
    (root / "config" / "config.yaml").write_text(json.dumps(config))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TZ"}
    }
    environment["POLYTOKEN_DATA_PATH"] = str(root)
    output = (root / "daemon-output.log").open("wb")
    process = await asyncio.create_subprocess_exec(
        str(binary),
        "daemon",
        "--harness-type",
        "discord",
        "--project-dir",
        str(root / "project"),
        "--global-config-dir",
        str(root / "config"),
        "--sessions-dir",
        str(root / "sessions"),
        "--log-dir",
        str(root / "logs"),
        "--credential-file",
        str(cred),
        "--listen",
        f"127.0.0.1:{port}",
        stdout=output,
        stderr=output,
        env=environment,
    )
    runtime = PolytokenRuntime(
        binary,
        config_dir=root / "config",
        environment=environment,
        cli_timeout=30,
        http_timeout=5,
    )
    session = None
    try:
        async with asyncio.timeout(20):
            while True:
                if process.returncode is not None:
                    pytest.fail("Native daemon exited during isolated startup.")
                sessions = await runtime.list_sessions()
                if sessions:
                    session = sessions[0]
                    await runtime.snapshot(session)
                    break
                await asyncio.sleep(0.1)
        yield NativeHarness(
            runtime, session, process, root, requests, replies, provider_gate
        )
    finally:
        if session is not None:
            try:
                await runtime.stop(session)
            except Exception:
                pass
        await runtime.close()
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
                await process.wait()
        output.close()
        await runner.cleanup()


async def test_live_native_submit_replay_and_public_history(native_daemon):
    harness = native_daemon
    runtime, session = harness.runtime, harness.session
    initial = await runtime.snapshot(session)
    assert initial.operation_window is not None
    saved = OperationContext(
        initial.epoch,
        initial.operation_window.token,
        str(uuid.uuid4()),
    )
    first = await runtime.submit(session, "Run local smoke.", operation_context=saved)
    assert first.status == "completed"
    async with asyncio.timeout(15):
        while True:
            snapshot = await runtime.snapshot(session)
            history = await runtime.history(session)
            assistant = [
                item for item in history if item["body"]["type"] == "assistant_message"
            ]
            if assistant and not snapshot.busy:
                break
            await asyncio.sleep(0.1)
    assert (
        assistant[-1]["body"]["blocks"][0]["text"]["text"]
        == "Verified local smoke answer."
    )
    replay = await runtime.submit(session, "Run local smoke.", operation_context=saved)
    assert replay.operation_result == first.operation_result
    second_history = await runtime.history(session)
    assert [(item["lineage"], item["raw_index"]) for item in history] == [
        (item["lineage"], item["raw_index"]) for item in second_history
    ]
    users = [item for item in second_history if item["body"]["type"] == "user_message"]
    assert len(users) == 1
    assert users[0]["prompt_id"] == first.prompt_id
    assert harness.provider_requests
