"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import re
from typing import Annotated, Any, Union, cast

from pydantic import Field, TypeAdapter, ValidationError
from pydantic_core import ErrorDetails

from . import event, install_update, invoke, message
from .activity_params import ActivityParams
from .command import CommandActivity, CommandResultActivity, CommandResultValue, CommandSendActivity, CommandSendValue
from .conversation import (
    ConversationActivity,
    ConversationChannelData,
    ConversationEventType,
    ConversationUpdateActivity,
)
from .event import *  # noqa: F403
from .event import EventActivity
from .install_update import *  # noqa: F403
from .install_update import InstallUpdateActivity
from .invoke import *  # noqa: F403
from .invoke import InvokeActivity
from .message import *  # noqa: F403
from .message import MessageActivities
from .sent_activity import SentActivity
from .typing import TypingActivity, TypingActivityInput
from .unrecognized import UnrecognizedActivity

Activity = Annotated[
    Union[
        TypingActivity,
        CommandActivity,
        ConversationActivity,
        MessageActivities,
        EventActivity,
        InvokeActivity,
        InstallUpdateActivity,
    ],
    Field(discriminator="type"),
]

# Use this if you want to validate an incoming activity.
ActivityTypeAdapter = TypeAdapter[Activity](Activity)
ActivityTypeAdapter.rebuild()


def validate_inbound_activity(data: dict[str, Any]) -> Union[Activity, UnrecognizedActivity]:
    """
    Validate an inbound activity into its typed model, or an `UnrecognizedActivity` when the SDK has no model for it.

    The fallback applies only when validation fails on a union discriminator, and the discriminator that failed (for
    example `type`, `name`, `action` or `valueType`, whichever the activity's shape is selected by) holds a string.
    Other fields don't affect the decision. An activity that fails for any other reason, such as a missing required
    field or a discriminator that isn't a string, still raises.
    """
    try:
        return ActivityTypeAdapter.validate_python(data)
    except ValidationError as error:
        tag_errors = [detail for detail in error.errors() if detail["type"] == "union_tag_invalid"]
        if not tag_errors or not all(_is_string_tag(detail) for detail in tag_errors):
            raise
        return UnrecognizedActivity.model_validate(data)


def _is_string_tag(detail: ErrorDetails) -> bool:
    """Whether the discriminator a `union_tag_invalid` error is about holds a string in the input it checked."""
    if not isinstance(detail["input"], dict):
        return False
    source = cast(dict[str, Any], detail["input"])
    # The discriminator is named in quotes, with each accepted alias, e.g. "'value_type' | 'valueType'".
    keys = re.findall(r"'([^']+)'", str(detail.get("ctx", {}).get("discriminator", "")))
    values = [source[key] for key in keys if key in source]
    return bool(values) and all(isinstance(value, str) for value in values)


# Combine all exports from submodules
__all__: list[str] = [
    "Activity",
    "ActivityTypeAdapter",
    "CommandSendActivity",
    "CommandResultActivity",
    "CommandSendValue",
    "CommandResultValue",
    "ConversationActivity",
    "ConversationUpdateActivity",
    "ConversationChannelData",
    "EventActivity",
    "InstallUpdateActivity",
    "TypingActivity",
    "TypingActivityInput",
    "UnrecognizedActivity",
    "validate_inbound_activity",
    "ConversationEventType",
    "InvokeActivity",
    "ActivityParams",
    "SentActivity",
]
__all__.extend(event.__all__)
__all__.extend(install_update.__all__)
__all__.extend(message.__all__)
__all__.extend(invoke.__all__)
