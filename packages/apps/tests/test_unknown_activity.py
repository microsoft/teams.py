"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""
# pyright: basic

import warnings
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from microsoft_teams.api import TokenProtocol, UnrecognizedActivity
from microsoft_teams.api.activities import Activity, EventActivity
from microsoft_teams.apps import App
from microsoft_teams.apps.events import ActivityEvent, CoreActivity
from microsoft_teams.apps.routing.activity_context import ActivityContext
from pydantic import ValidationError


def _payload(**fields: Any) -> dict[str, Any]:
    return {
        "id": "activity-1",
        "channelId": "msteams",
        "serviceUrl": "https://service.url",
        "from": {"id": "user-1", "name": "Test User"},
        "conversation": {"id": "conversation-1", "conversationType": "personal"},
        "recipient": {"id": "bot-1", "name": "Test Bot"},
        **fields,
    }


async def _process(payload: dict[str, Any]) -> tuple[Any, list[Any]]:
    app = App(storage=MagicMock(), client_id="test-client-id", client_secret="test-secret")
    seen: list[Any] = []

    @app.on_activity
    async def handle(ctx: ActivityContext[Activity]) -> None:
        seen.append(ctx.activity)

    token = MagicMock(spec=TokenProtocol)
    token.service_url = "https://service.url"
    with patch("microsoft_teams.apps.app_process.ApiClient") as api_client:
        api = MagicMock()
        api.users.token.get = AsyncMock(side_effect=Exception("no token"))
        api.clone.return_value = api
        api_client.return_value = api
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            result = await app.activity_processor.process_activity(
                [], ActivityEvent(body=CoreActivity.model_validate(payload), token=token)
            )
    return result, seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"type": "endOfConversation"},
        {"type": "trace", "name": "debug"},
        {"type": "handoff"},
        {"type": "event", "name": "application/vnd.unknown"},
        {"type": "invoke", "name": "unknown/thing"},
        {"type": "installationUpdate", "action": "weird"},
    ],
    ids=["endOfConversation", "trace", "handoff", "unknown-event", "unknown-invoke", "unknown-install-action"],
)
async def test_unrecognized_activity_reaches_on_activity(fields: dict[str, Any]) -> None:
    result, seen = await _process(_payload(**fields))

    assert result.status == 200
    assert len(seen) == 1
    assert isinstance(seen[0], UnrecognizedActivity)
    assert seen[0].type == fields["type"]
    assert seen[0].id == "activity-1"


@pytest.mark.asyncio
async def test_recognized_activity_missing_a_required_field_still_fails() -> None:
    payload = _payload(type="message", text="hi")
    del payload["recipient"]

    with pytest.raises(ValidationError):
        await _process(payload)


@pytest.mark.asyncio
async def test_unrecognized_event_skips_typed_event_handlers() -> None:
    app = App(storage=MagicMock(), client_id="test-client-id", client_secret="test-secret")
    calls: list[str] = []

    @app.on_event
    async def on_event(ctx: ActivityContext[EventActivity]) -> None:
        calls.append("on_event")

    @app.on_activity
    async def on_activity(ctx: ActivityContext[Activity]) -> None:
        calls.append(f"on_activity:{type(ctx.activity).__name__}")

    token = MagicMock(spec=TokenProtocol)
    token.service_url = "https://service.url"
    with patch("microsoft_teams.apps.app_process.ApiClient") as api_client:
        api = MagicMock()
        api.users.token.get = AsyncMock(side_effect=Exception("no token"))
        api.clone.return_value = api
        api_client.return_value = api
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            result = await app.activity_processor.process_activity(
                [],
                ActivityEvent(
                    body=CoreActivity.model_validate(_payload(type="event", name="application/vnd.unknown")),
                    token=token,
                ),
            )

    assert result.status == 200
    assert calls == ["on_activity:UnrecognizedActivity"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"type": 123},
        {"type": "event", "name": 5},
        {"type": "installationUpdate", "action": ["add"]},
        {"type": "event", "name": "agentLifecycle", "valueType": 5},
        {"type": "event", "name": "agentLifecycle", "value_type": 5},
    ],
    ids=["int-type", "int-name", "list-action", "int-valueType", "int-value_type"],
)
async def test_non_string_discriminator_still_fails(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await _process(_payload(**fields))


@pytest.mark.asyncio
async def test_on_activity_handler_can_be_annotated_with_unrecognized_activity() -> None:
    app = App(storage=MagicMock(), client_id="test-client-id", client_secret="test-secret")
    seen: list[Any] = []

    # The runtime check accepts this widened annotation; the generated `on_activity` signature still says `Activity`.
    @app.on_activity  # pyright: ignore[reportArgumentType]
    async def handle(ctx: ActivityContext[Activity | UnrecognizedActivity]) -> None:
        seen.append(ctx.activity)

    token = MagicMock(spec=TokenProtocol)
    token.service_url = "https://service.url"
    with patch("microsoft_teams.apps.app_process.ApiClient") as api_client:
        api = MagicMock()
        api.users.token.get = AsyncMock(side_effect=Exception("no token"))
        api.clone.return_value = api
        api_client.return_value = api
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            await app.activity_processor.process_activity(
                [], ActivityEvent(body=CoreActivity.model_validate(_payload(type="handoff")), token=token)
            )

    assert len(seen) == 1
    assert isinstance(seen[0], UnrecognizedActivity)


def test_typed_handler_cannot_be_annotated_with_unrecognized_activity() -> None:
    app = App(storage=MagicMock(), client_id="test-client-id", client_secret="test-secret")

    async def handle(ctx: ActivityContext[EventActivity | UnrecognizedActivity]) -> None:
        return None

    with pytest.raises(TypeError):
        app.on_event(handle)  # pyright: ignore[reportArgumentType]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"type": "trace", "valueType": 5},
        {"type": "handoff", "action": 7},
        {"type": "event", "name": "application/vnd.unknown", "action": 3},
    ],
    ids=["trace-int-valueType", "handoff-int-action", "unknown-event-int-action"],
)
async def test_fields_outside_the_discriminator_path_do_not_block_the_fallback(fields: dict[str, Any]) -> None:
    result, seen = await _process(_payload(**fields))

    assert result.status == 200
    assert len(seen) == 1
    assert isinstance(seen[0], UnrecognizedActivity)
