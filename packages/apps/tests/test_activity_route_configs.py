"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import pytest
from microsoft_teams.api import (
    Account,
    ActivityTypeAdapter,
    ConversationAccount,
    ConversationChannelData,
    ConversationUpdateActivity,
    InstalledUpgradeActivity,
)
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
