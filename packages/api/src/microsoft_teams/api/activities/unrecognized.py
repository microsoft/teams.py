"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from ..models import ActivityBase


class UnrecognizedActivity(ActivityBase):
    """
    An inbound activity whose type, action or name the SDK has no model for.

    Teams can send activity shapes the SDK doesn't list yet, such as `endOfConversation`, `trace`, `handoff`, or an
    unlisted event or invoke name. Rather than failing the request, these are validated as this generic model (see
    `validate_inbound_activity`) and reach only `on_activity` handlers and middleware: typed handlers such as
    `on_event` or `on_invoke` never receive one. Annotate an `on_activity` handler as
    `ActivityContext[Activity | UnrecognizedActivity]` and check `isinstance(ctx.activity, UnrecognizedActivity)` to
    tell them apart; the original `type`, `name` and other fields are kept.
    """
