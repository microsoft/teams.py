"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from collections.abc import Awaitable, Callable
from typing import Optional

from microsoft_teams.api import Account, AgenticIdentity, TokenProtocol
from microsoft_teams.common.http.client_token import Token, resolve_token

from .diagnostics._constants import APP_AUTH_CREDENTIAL_KINDS
from .files.download import (
    BotApiCredential,
    GraphCredential,
    SharePointCredential,
    UnexpectedActivityError,
    is_agentic_turn,
    is_teams_turn,
)
from .files.errors import FileActor


def is_agentic_user_turn(recipient: Optional[Account]) -> bool:
    """
    Whether the inbound activity is an agentic user's turn: its recipient has an agentic user ID, or its role is
    `agenticUser` (in any letter case).

    Either one is enough, and the role is not required. The SDK treats the agentic user ID as the mark of an agentic
    user's turn. This fails closed: if the role were missing, an agentic user's turn would otherwise be read as a bot
    turn, and the bot's own credential would read the file.

    An agentic app instance acting as itself has no agentic user ID and a different role, so it is not one.
    """
    if recipient is None:
        return False

    return bool(recipient.agentic_user_id) or (recipient.role or "").lower() == "agenticuser"


def is_agentic_app_instance_turn(recipient: Optional[Account]) -> bool:
    """
    Whether the inbound activity is an agentic app instance's turn: it is not an agentic user's turn (see
    `is_agentic_user_turn`), and its recipient has an agentic app ID, or its role is `agenticAppInstance` (in any letter
    case).
    """
    if recipient is None or is_agentic_user_turn(recipient):
        return False

    return bool(recipient.agentic_app_id) or (recipient.role or "").lower() == "agenticappinstance"


def _missing_agentic_user_ids(recipient: Optional[Account]) -> list[str]:
    """The IDs an agentic user's Graph token is requested with that `recipient` lacks, named for an error message."""
    named = (
        ("agentic app ID", recipient.agentic_app_id if recipient else None),
        ("agentic user ID", recipient.agentic_user_id if recipient else None),
    )
    return [name for name, value in named if not value]


def select_files_credential(
    *,
    recipient: Optional[Account],
    agentic_user_turn: bool,
    graph_base_url_root: Optional[str],
    get_agentic_graph_token: Callable[[Account], Awaitable[Optional[TokenProtocol]]],
) -> Optional[GraphCredential]:
    """
    Choose which identity reads a file's bytes, for the current inbound activity.

    On an agentic user's turn (see `is_agentic_user_turn`), the agentic user reads as itself, never with the app
    token: an app-only token sees what the app may read tenant-wide, a different set from what was shared with the
    agentic user, so it would 403 on exactly the files the agentic user was given. Its token is requested with the
    recipient's agentic app ID and agentic user ID. When either is missing, no token is requested, and reading a file
    fails before any request is made, with a `FileCredentialError` that says it's an unexpected activity and names the
    missing IDs.

    Any other turn gets no Graph credential: a bot's or an agentic app instance's turn reads a file from its
    `download_url`, and the app's Graph token would read as a different identity.

    The token is resolved lazily, so a turn that never touches files never acquires one.
    """

    # Only the actor and how its token is fetched vary. Building the rest here means a new actor is one arm rather
    # than a third copy of the whole credential, and cannot silently omit the host root.
    def _as(actor: FileActor, token: Callable[[], Awaitable[Optional[str]]]) -> GraphCredential:
        return GraphCredential(actor=actor, token=token, base_url_root=graph_base_url_root)

    if agentic_user_turn:
        missing = _missing_agentic_user_ids(recipient)
        if missing or recipient is None:
            detail = f"agentic user recipient has no {' or '.join(missing)}"

            # Still the agentic user's credential, not `None`: without one, the turn would be read as a bot turn and
            # the file fetched another way. This keeps it on the Graph route, which fails before any request.
            async def no_token() -> Optional[str]:
                raise UnexpectedActivityError(detail)

            return _as("agentic_user", no_token)

        agentic_user = recipient

        async def agentic_token() -> Optional[str]:
            token = await get_agentic_graph_token(agentic_user)
            return str(token) if token else None

        return _as("agentic_user", agentic_token)

    return None


def select_sharepoint_credential(
    *,
    channel_id: Optional[str],
    recipient: Optional[Account],
    agentic_user_turn: bool,
    tenant_id: Optional[str],
    get_sharepoint_token: Callable[[str, str], Awaitable[Optional[TokenProtocol]]],
    get_agentic_sharepoint_token: Callable[[str, str, str], Awaitable[Optional[TokenProtocol]]],
    credential_kind: Optional[str] = None,
) -> Optional[SharePointCredential]:
    """
    Build the credential that sends an app-only SharePoint token to a personal file's `download_url`, for the current
    inbound activity.

    Only a Teams turn gets one, including a Teams sub-channel such as `msteams:COPILOT`. On any other channel the sender
    controls the attachment, so the token could be sent to any SharePoint file the app can read.

    On a Teams turn:
    - An agentic user's turn (see `is_agentic_user_turn`) gets none. Its files are read through Graph as the agentic
      user.
    - An agentic app instance's turn (see `is_agentic_app_instance_turn`) gets the agentic app instance's own app-only
      token, from `get_agentic_sharepoint_token(scope, agentic_app_id, tenant)`. Without an agentic app ID, it gets
      none.
    - A recipient with an agentic app blueprint ID but no agentic app ID gets none.
    - A bot's turn gets the bot's token, from `get_sharepoint_token`.

    The bot's token is never sent for an agentic app instance or an agentic user.

    `tenant_id` is the activity's tenant, used when the attachment carries no `tenant_id`. `get_sharepoint_token`
    gets the bot's app-only SharePoint token, never with a client secret. `credential_kind` is the kind of credential
    it uses, for telemetry.

    The token is resolved lazily, so a turn that never downloads a file never acquires one.
    """
    if not is_teams_turn(channel_id) or agentic_user_turn:
        return None

    if is_agentic_app_instance_turn(recipient):
        agentic_app_id = recipient.agentic_app_id if recipient else None
        if not agentic_app_id:
            return None
        get_agentic_token = get_agentic_sharepoint_token

        async def agentic_token(scope: str, tenant: str) -> Optional[str]:
            resolved = await get_agentic_token(scope, agentic_app_id, tenant)
            return str(resolved) if resolved else None

        return SharePointCredential(
            token=agentic_token, conversation_tenant_id=tenant_id, kind=APP_AUTH_CREDENTIAL_KINDS.agentic_app
        )

    if is_agentic_turn(recipient):
        return None

    async def token(scope: str, tenant: str) -> Optional[str]:
        resolved = await get_sharepoint_token(scope, tenant)
        return str(resolved) if resolved else None

    return SharePointCredential(token=token, conversation_tenant_id=tenant_id, kind=credential_kind)


def select_inline_image_credential(
    *,
    agentic_identity: Optional[AgenticIdentity],
    service_url: Optional[str],
    get_token: Callable[[], Token],
) -> BotApiCredential:
    """
    Build the credential that reads inline images for the current activity, using the turn's Bot API token.

    `service_url` is the activity's service URL; the token is only sent to URLs under it.
    `get_token` returns the API client's token source: a string, a string-like value, or a factory.

    The token is resolved lazily, so a turn that never downloads an inline image never acquires one.
    """

    async def token() -> Optional[str]:
        resolved = await resolve_token(get_token())
        # `resolve_token` passes a blank value through, and a blank bearer token is no token at all.
        value = resolved.strip() if resolved else None
        return value or None

    return BotApiCredential(
        actor="agentic_user" if agentic_identity is not None else "app",
        service_url=service_url,
        token=token,
    )
