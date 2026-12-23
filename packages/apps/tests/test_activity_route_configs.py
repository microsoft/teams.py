"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from typing import Awaitable, Callable
from unittest.mock import MagicMock

import pytest
from microsoft_teams.api import (
    Account,
    ActivityBase,
    ActivityTypeAdapter,
    ConversationAccount,
    ConversationChannelData,
    ConversationReference,
    ConversationUpdateActivity,
    InstalledUpgradeActivity,
)
from microsoft_teams.api.auth.cloud_environment import PUBLIC
from microsoft_teams.apps import ActivityContext, App
from microsoft_teams.apps.routing.activity_route_configs import ACTIVITY_ROUTES


def _conversation_update_activity(channel_data: ConversationChannelData | None = None) -> ConversationUpdateActivity:
    return ConversationUpdateActivity(
        id="conversation-update-1",
        from_=Account(id="user-1", name="Test User"),
        conversation=ConversationAccount(id="conversation-1", conversation_type="personal"),
        recipient=Account(id="bot-1", name="Test Bot"),
        channel_data=channel_data,
    )


def test_conversation_event_routes_ignore_missing_channel_data() -> None:
    activity = _conversation_update_activity()

    assert ACTIVITY_ROUTES["conversation_update"].selector(activity)
    assert not ACTIVITY_ROUTES["channel_created"].selector(activity)


def test_conversation_event_routes_match_event_type() -> None:
    activity = _conversation_update_activity(ConversationChannelData(event_type="channelCreated"))

    assert ACTIVITY_ROUTES["channel_created"].selector(activity)
    assert not ACTIVITY_ROUTES["channel_deleted"].selector(activity)


def test_member_routes_match_nonempty_lists_without_channel_data() -> None:
    activity = _conversation_update_activity()
    added = ACTIVITY_ROUTES["members_added"].selector
    removed = ACTIVITY_ROUTES["members_removed"].selector

    assert not added(activity)
    assert not removed(activity)
    # The bot itself counts as a member, including during installation.
    joined = activity.model_copy(update={"members_added": [activity.recipient], "members_removed": []})
    assert added(joined)
    assert not removed(joined)
    left = activity.model_copy(update={"members_added": [], "members_removed": [activity.from_]})
    assert not added(left)
    assert removed(left)


def test_channel_member_update_matches_both_member_and_event_routes() -> None:
    payload = _conversation_update_activity().model_dump(by_alias=True, exclude_none=True)
    payload["channelData"] = {"eventType": "channelMemberAdded"}
    payload["membersAdded"] = [{"id": "user-2", "name": "New Member"}]
    activity = ActivityTypeAdapter.validate_python(payload)

    assert ACTIVITY_ROUTES["conversation_update"].selector(activity)
    assert ACTIVITY_ROUTES["members_added"].selector(activity)
    assert ACTIVITY_ROUTES["channel_member_added"].selector(activity)
    assert not ACTIVITY_ROUTES["team_member_added"].selector(activity)
    assert not ACTIVITY_ROUTES["members_removed"].selector(activity)


@pytest.mark.parametrize(
    ("route", "event_type"),
    [
        ("channel_shared", "channelShared"),
        ("channel_unshared", "channelUnshared"),
        ("channel_member_added", "channelMemberAdded"),
        ("channel_member_removed", "channelMemberRemoved"),
        ("team_member_added", "teamMemberAdded"),
        ("team_member_removed", "teamMemberRemoved"),
    ],
)
def test_conversation_event_routes_match_specific_event(route: str, event_type: str) -> None:
    selector = ACTIVITY_ROUTES[route].selector
    activity = _conversation_update_activity(ConversationChannelData(event_type=event_type))
    assert selector(activity)
    assert not selector(_conversation_update_activity(ConversationChannelData(event_type="channelCreated")))
    assert not selector(_conversation_update_activity())


def test_install_upgrade_route() -> None:
    activity = InstalledUpgradeActivity(
        id="upgrade-1",
        from_=Account(id="user-1", name="Test User"),
        conversation=ConversationAccount(id="conversation-1", conversation_type="personal"),
        recipient=Account(id="bot-1", name="Test Bot"),
    )
    assert ACTIVITY_ROUTES["installation_update"].selector(activity)
    assert ACTIVITY_ROUTES["install.upgrade"].selector(activity)
    assert not ACTIVITY_ROUTES["install.add"].selector(activity)
    assert not ACTIVITY_ROUTES["install.remove"].selector(activity)
    assert not ACTIVITY_ROUTES["members_added"].selector(activity)


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"membersAdded": [{"id": "new"}]}, ["members_added"]),
        ({"membersRemoved": [{"id": "old"}]}, ["members_removed"]),
        ({"channelData": {"eventType": "channelShared"}}, ["channel_shared"]),
        ({"channelData": {"eventType": "channelUnshared"}}, ["channel_unshared"]),
        ({"channelData": {"eventType": "channelMemberAdded"}}, ["channel_member_added"]),
        ({"channelData": {"eventType": "channelMemberRemoved"}}, ["channel_member_removed"]),
        ({"channelData": {"eventType": "teamMemberAdded"}}, ["team_member_added"]),
        ({"channelData": {"eventType": "teamMemberRemoved"}}, ["team_member_removed"]),
        ({"type": "installationUpdate", "action": "upgrade"}, ["install_upgrade"]),
        (
            {"membersAdded": [{"id": "new"}], "channelData": {"eventType": "channelMemberAdded"}},
            ["members_added", "channel_member_added"],
        ),
        ({"channelData": {"eventType": "channelCreated"}}, []),
    ],
)
@pytest.mark.asyncio
async def test_app_dispatches_update_handlers(event: dict[str, object], expected: list[str]) -> None:
    app = App(client_id="test-client-id", client_secret="test-secret")
    calls: list[str] = []

    def record(name: str) -> Callable[[ActivityContext[ConversationUpdateActivity]], Awaitable[None]]:
        async def handler(ctx: ActivityContext[ConversationUpdateActivity]) -> None:
            calls.append(name)
            await ctx.next()

        return handler

    async def upgraded(ctx: ActivityContext[InstalledUpgradeActivity]) -> None:
        calls.append("install_upgrade")
        await ctx.next()

    app.on_members_added()(record("members_added"))
    app.on_members_removed()(record("members_removed"))
    app.on_channel_shared()(record("channel_shared"))
    app.on_channel_unshared()(record("channel_unshared"))
    app.on_channel_member_added()(record("channel_member_added"))
    app.on_channel_member_removed()(record("channel_member_removed"))
    app.on_team_member_added()(record("team_member_added"))
    app.on_team_member_removed()(record("team_member_removed"))
    app.on_install_upgrade()(upgraded)

    payload = _conversation_update_activity().model_dump(by_alias=True, exclude_none=True)
    activity = ActivityTypeAdapter.validate_python({**payload, **event})
    context = ActivityContext[ActivityBase](
        activity=activity,
        app_id="test-client-id",
        storage=MagicMock(),
        api=MagicMock(),
        user_token=None,
        conversation_ref=MagicMock(spec=ConversationReference),
        is_signed_in=True,
        connection_name="default_connection",
        app_token=lambda: None,
        cloud=PUBLIC,
    )
    handlers = app.router.select_handlers(activity)
    await app.activity_processor.execute_middleware_chain(context, handlers)
    assert calls == expected
