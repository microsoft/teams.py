"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from collections.abc import Awaitable, Callable
from typing import Optional

from microsoft_teams.api import Account, AgenticIdentity, TokenProtocol
from microsoft_teams.common.http.client_token import Token, resolve_token

from .files.download import BotApiCredential, GraphCredential
from .files.errors import FileActor


def is_agentic_user_recipient(recipient: Optional[Account]) -> bool:
    """Whether the recipient is an agentic user's: it has an agentic user ID, or its role is `agenticUser`."""
    if recipient is None:
        return False

    return bool(recipient.agentic_user_id) or (recipient.role or "").lower() == "agenticuser"


def select_files_credential(
    *,
    recipient: Optional[Account],
    graph_base_url_root: Optional[str],
    get_app_graph_token: Callable[[], Awaitable[Optional[TokenProtocol]]],
    get_agentic_graph_token: Callable[[AgenticIdentity], Awaitable[Optional[TokenProtocol]]],
) -> GraphCredential:
    """
    Choose which identity reads a file's bytes, for the current inbound activity.

    An Agentic User reads as itself, never the app token: an app-only token sees what the app may read tenant-wide, a
    different set from what was shared with the agent, so it would 403 on exactly the files the agent was given.

    The token is resolved lazily, so a turn that never touches files never acquires one.
    """

    # Only the actor and how its token is fetched vary. Building the rest here means a new actor is one arm rather
    # than a third copy of the whole credential, and cannot silently omit the host root.
    def _as(
        actor: FileActor, token: Callable[[], Awaitable[Optional[str]]], agentic_app_instance: bool = False
    ) -> GraphCredential:
        return GraphCredential(
            actor=actor, token=token, base_url_root=graph_base_url_root, agentic_app_instance=agentic_app_instance
        )

    if recipient is not None and is_agentic_user_recipient(recipient):
        missing = [
            name
            for name, value in (
                ("agentic app ID", recipient.agentic_app_id),
                ("agentic user ID", recipient.agentic_user_id),
            )
            if not value
        ]
        if missing:
            detail = f"agentic user recipient has no {' or '.join(missing)}"

            async def no_token() -> Optional[str]:
                raise RuntimeError(detail)

            return _as("agentic_user", no_token)

        agentic_user = recipient.agentic_identity or AgenticIdentity(
            agentic_app_blueprint_id="",
            agentic_app_id=recipient.agentic_app_id,
            agentic_user_id=recipient.agentic_user_id,
            tenant_id=recipient.tenant_id,
        )

        async def agentic_user_token() -> Optional[str]:
            token = await get_agentic_graph_token(agentic_user)
            return str(token) if token else None

        return _as("agentic_user", agentic_user_token)

    agentic_identity = recipient.agentic_identity if recipient is not None else None
    if agentic_identity is not None:
        identity = agentic_identity

        async def agentic_token() -> Optional[str]:
            token = await get_agentic_graph_token(identity)
            return str(token) if token else None

        return _as("agentic_user", agentic_token, agentic_app_instance=True)

    async def app_token() -> Optional[str]:
        token = await get_app_graph_token()
        return str(token) if token else None

    return _as("app", app_token)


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
