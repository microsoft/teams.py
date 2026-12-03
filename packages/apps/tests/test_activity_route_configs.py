"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import pytest
from microsoft_teams.api import (
    Account,
    ConversationAccount,
    ConversationChannelData,
    ConversationUpdateActivity,
)
from microsoft_teams.api.activities import ActivityTypeAdapter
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


@pytest.mark.parametrize("action", ["add-upgrade", "remove-upgrade"])
def test_upgrade_install_updates_reach_generic_install_routes_only(action: str) -> None:
    """add-upgrade and remove-upgrade reach on_installation_update and on_activity, not on_install_add/remove."""
    activity = ActivityTypeAdapter.validate_python(
        {
            "type": "installationUpdate",
            "action": action,
            "id": "install-update-1",
            "channelId": "msteams",
            "serviceUrl": "https://service.url",
            "from": {"id": "user-1", "name": "Test User"},
            "conversation": {"id": "conversation-1", "conversationType": "personal"},
            "recipient": {"id": "bot-1", "name": "Test Bot"},
        }
    )

    assert ACTIVITY_ROUTES["installation_update"].selector(activity)
    assert ACTIVITY_ROUTES["activity"].selector(activity)
    assert not ACTIVITY_ROUTES["install.add"].selector(activity)
    assert not ACTIVITY_ROUTES["install.remove"].selector(activity)
