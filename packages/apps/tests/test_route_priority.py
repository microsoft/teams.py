"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""
# pyright: basic

from unittest.mock import MagicMock

import pytest
from microsoft_teams.api import (
    Account,
    AdaptiveCardInvokeActivity,
    ConversationAccount,
    ConversationChannelData,
    ConversationUpdateActivity,
    MessageActivity,
    SignInFailureInvokeActivity,
    TaskFetchInvokeActivity,
    TaskModuleRequest,
    TaskSubmitInvokeActivity,
)
from microsoft_teams.api.models import SignInFailure
from microsoft_teams.api.models.adaptive_card import AdaptiveCardInvokeAction, AdaptiveCardInvokeValue
from microsoft_teams.apps import App
from microsoft_teams.apps.routing.activity_route_configs import ACTIVITY_ROUTES

FROM = Account(id="user-123", name="Test User", role="user")
RECIPIENT = Account(id="bot-456", name="Test Bot", role="bot")
CONVERSATION = ConversationAccount(id="conv-789", conversation_type="personal")

REGISTRATION_ORDERS = pytest.mark.parametrize("reverse", [False, True], ids=["broad_first", "specific_first"])


@pytest.fixture
def app() -> App:
    return App(storage=MagicMock(), client_id="test-client-id", client_secret="test-secret")


def make_handler(name: str):
    async def handler(ctx) -> None:
        await ctx.next()

    handler.__name__ = name
    return handler


def register(registrations, reverse: bool) -> None:
    for add, handler in reversed(registrations) if reverse else registrations:
        add(handler)


@REGISTRATION_ORDERS
def test_card_action_execute_handlers_run_most_specific_first(app: App, reverse: bool) -> None:
    on_activity, on_invoke, on_card_action, on_execute, on_execute_submit = (
        make_handler(name) for name in ("activity", "invoke", "card_action", "execute", "execute_submit")
    )
    register(
        [
            (app.on_activity, on_activity),
            (app.on_invoke, on_invoke),
            (app.on_card_action, on_card_action),
            (app.on_card_action_execute, on_execute),
            (lambda handler: app.on_card_action_execute("submit_feedback", handler), on_execute_submit),
        ],
        reverse,
    )
    activity = AdaptiveCardInvokeActivity(
        id="activity-1",
        type="invoke",
        name="adaptiveCard/action",
        from_=FROM,
        recipient=RECIPIENT,
        conversation=CONVERSATION,
        channel_id="msteams",
        value=AdaptiveCardInvokeValue(
            action=AdaptiveCardInvokeAction(type="Action.Execute", data={"action": "submit_feedback"})
        ),
    )

    assert app.router.select_handlers(activity) == [
        on_execute_submit,
        on_execute,
        on_card_action,
        on_invoke,
        on_activity,
    ]


@REGISTRATION_ORDERS
def test_dialog_open_handlers_run_most_specific_first(app: App, reverse: bool) -> None:
    on_invoke, on_open, on_open_form = (make_handler(name) for name in ("invoke", "open", "open_form"))
    register(
        [
            (app.on_invoke, on_invoke),
            (app.on_dialog_open, on_open),
            (lambda handler: app.on_dialog_open("my_form", handler), on_open_form),
        ],
        reverse,
    )
    activity = TaskFetchInvokeActivity(
        id="activity-1",
        type="invoke",
        name="task/fetch",
        from_=FROM,
        recipient=RECIPIENT,
        conversation=CONVERSATION,
        channel_id="msteams",
        value=TaskModuleRequest(data={"dialog_id": "my_form"}),
    )

    assert app.router.select_handlers(activity) == [on_open_form, on_open, on_invoke]


@REGISTRATION_ORDERS
def test_dialog_submit_handlers_run_most_specific_first(app: App, reverse: bool) -> None:
    on_invoke, on_submit, on_submit_save = (make_handler(name) for name in ("invoke", "submit", "submit_save"))
    register(
        [
            (app.on_invoke, on_invoke),
            (app.on_dialog_submit, on_submit),
            (lambda handler: app.on_dialog_submit("save", handler), on_submit_save),
        ],
        reverse,
    )
    activity = TaskSubmitInvokeActivity(
        id="activity-1",
        type="invoke",
        name="task/submit",
        from_=FROM,
        recipient=RECIPIENT,
        conversation=CONVERSATION,
        channel_id="msteams",
        value=TaskModuleRequest(data={"action": "save"}),
    )

    assert app.router.select_handlers(activity) == [on_submit_save, on_submit, on_invoke]


@REGISTRATION_ORDERS
def test_conversation_update_handlers_run_most_specific_first(app: App, reverse: bool) -> None:
    on_activity, on_update, on_channel_created = (
        make_handler(name) for name in ("activity", "update", "channel_created")
    )
    register(
        [
            (app.on_activity, on_activity),
            (app.on_conversation_update, on_update),
            (app.on_channel_created, on_channel_created),
        ],
        reverse,
    )
    activity = ConversationUpdateActivity(
        id="activity-1",
        from_=FROM,
        recipient=RECIPIENT,
        conversation=CONVERSATION,
        channel_data=ConversationChannelData(event_type="channelCreated"),
    )

    assert app.router.select_handlers(activity) == [on_channel_created, on_update, on_activity]


@REGISTRATION_ORDERS
def test_message_pattern_runs_before_message(app: App, reverse: bool) -> None:
    on_message, on_hello = (make_handler(name) for name in ("message", "hello"))
    register(
        [
            (app.on_message, on_message),
            (lambda handler: app.on_message_pattern("hello", handler), on_hello),
        ],
        reverse,
    )
    activity = MessageActivity(
        id="activity-1", text="hello", from_=FROM, recipient=RECIPIENT, conversation=CONVERSATION
    )

    assert app.router.select_handlers(activity) == [on_hello, on_message]


def test_same_route_handlers_keep_registration_order(app: App) -> None:
    first, second = make_handler("first"), make_handler("second")
    app.on_message(first)
    app.on_message(second)
    activity = MessageActivity(id="activity-1", text="hi", from_=FROM, recipient=RECIPIENT, conversation=CONVERSATION)

    assert app.router.select_handlers(activity) == [first, second]


def test_middleware_runs_before_handlers_registered_earlier(app: App) -> None:
    on_message, middleware = make_handler("message"), make_handler("middleware")
    app.on_message(on_message)
    app.use(middleware)
    activity = MessageActivity(id="activity-1", text="hi", from_=FROM, recipient=RECIPIENT, conversation=CONVERSATION)

    assert app.router.select_handlers(activity) == [middleware, on_message]


def test_builtin_signin_handler_runs_before_middleware(app: App) -> None:
    middleware, on_invoke, on_signin_failure = (
        make_handler(name) for name in ("middleware", "invoke", "signin_failure")
    )
    app.on_invoke(on_invoke)
    app.on_signin_failure(on_signin_failure)
    app.use(middleware)
    activity = SignInFailureInvokeActivity(
        id="activity-1",
        type="invoke",
        name="signin/failure",
        from_=FROM,
        recipient=RECIPIENT,
        conversation=CONVERSATION,
        channel_id="msteams",
        value=SignInFailure(code="resourcematchfailed", message="Resource match failed"),
    )

    builtin, *rest = app.router.select_handlers(activity)

    assert builtin.__name__ == "sign_in_failure"
    assert rest == [middleware, on_signin_failure, on_invoke]


@pytest.mark.parametrize(
    "broader, narrower",
    [
        ("activity", "message"),
        ("activity", "invoke"),
        ("invoke", "card.action"),
        ("invoke", "signin.failure"),
        ("event", "read_receipt"),
        ("event", "meeting_start"),
        ("event", "agent_lifecycle"),
        ("agent_lifecycle", "agentic_user_enabled"),
        ("conversation_update", "channel_created"),
        ("conversation_update", "team_renamed"),
        ("message_update", "edit_message"),
        ("message_update", "undelete_message"),
        ("message_delete", "soft_delete_message"),
        ("installation_update", "install.add"),
        ("installation_update", "install.remove"),
        ("message.submit", "message.submit.feedback"),
    ],
)
def test_narrower_routes_have_higher_priority(broader: str, narrower: str) -> None:
    assert ACTIVITY_ROUTES[narrower].priority > ACTIVITY_ROUTES[broader].priority
