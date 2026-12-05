"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from microsoft_teams.api import TokenProtocol
from microsoft_teams.api.auth.cloud_environment import PUBLIC, CloudEnvironment
from microsoft_teams.api.auth.credentials import (
    AgenticAppTokenProviderProtocol,
    AgenticUserTokenProviderProtocol,
)

from .token_manager import TokenManager


class AppTokenProvider(
    AgenticUserTokenProviderProtocol,
    AgenticAppTokenProviderProtocol,
):
    """Public token source backed by the credentials configured on an App."""

    def __init__(self, token_manager: TokenManager, cloud: CloudEnvironment = PUBLIC):
        self._token_manager = token_manager
        self._cloud = cloud

    async def get_app_token(
        self,
        scope: str | None = None,
        tenant_id: str | None = None,
    ) -> TokenProtocol | None:
        """Acquire an app-only token.

        The tenant is ``tenant_id``, then the credentials' tenant, then a default that depends
        on the scope: ``common`` for the Graph scope, the cloud's login tenant for every other
        scope (the Bot Framework scope included).
        """
        return await self._token_manager.get_app_token(scope or self._cloud.bot_scope, tenant_id)

    async def get_agentic_user_token(
        self,
        scope: str | None,
        agentic_app_id: str,
        agentic_user_id: str,
        tenant_id: str | None = None,
    ) -> TokenProtocol | None:
        """Acquire a token carrying an agentic user identity."""
        return await self._token_manager.get_agentic_user_token(
            scope or self._cloud.agent_bot_scope,
            agentic_app_id,
            agentic_user_id,
            tenant_id,
        )

    async def get_agentic_app_token(
        self,
        scope: str,
        agentic_app_id: str,
        tenant_id: str | None = None,
    ) -> TokenProtocol | None:
        """Acquire an app-only token for an agentic app."""
        return await self._token_manager.get_agentic_app_token(
            scope,
            agentic_app_id,
            tenant_id,
        )


__all__ = ["AppTokenProvider"]
