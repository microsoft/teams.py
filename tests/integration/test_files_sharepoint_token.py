"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# Integration test for getting a real SharePoint token from a certificate or a federated identity credential.
#
# It gets the token the way the download helper does on a bot turn, with the SharePoint credential the app selects, and
# checks that it's for SharePoint and in the app's tenant. It doesn't download a file.
#
# It needs a SharePoint host and the app's certificate or managed identity, as `.env.example` shows, and is skipped
# without them. The agentic app instance's test needs a SharePoint host, the app's client secret and
# `TEST_AGENTIC_APP_ID` instead, and checks that the token is issued to the agentic app instance rather than the bot.

import base64
import json
import logging
import os
from typing import Any, Optional, cast

import pytest
from dotenv import load_dotenv
from microsoft_teams.api import Account
from microsoft_teams.apps import App
from microsoft_teams.apps.files_credential import select_sharepoint_credential


def _load_env_file() -> None:
    """Loads the env file the rest of this suite uses, as `conftest.py` does. Variables already set win."""
    test_dir = os.path.dirname(os.path.abspath(__file__))
    for env_file in [".env.botid-prod", ".env"]:
        env_path = os.path.join(test_dir, env_file)
        if os.path.exists(env_path):
            load_dotenv(env_path)
            break


_load_env_file()

# The SharePoint host to get a token for, such as `https://contoso.sharepoint.com`.
SHAREPOINT_ROOT = os.environ.get("TEST_SHAREPOINT_ROOT", "").rstrip("/")

# The app's IDs, under the names `conftest.py` uses.
CLIENT_ID = os.environ.get("AZURE_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("AZURE_CLIENT_SECRET", "")
TENANT_ID = os.environ.get("AZURE_TENANT_ID", "")

# An agentic app instance's agentic app ID. Its own app-only token is requested with the app's credentials (here the
# app's client secret) through the agentic app token exchange.
AGENTIC_APP_ID = os.environ.get("TEST_AGENTIC_APP_ID", "")

# The settings the app reads for a SharePoint credential other than a client secret: a certificate from a file or from
# base64, or a managed identity for its federated identity credential.
CREDENTIAL_SETTINGS = ("CLIENT_CERTIFICATE_PATH", "CLIENT_CERTIFICATE_BASE64", "MANAGED_IDENTITY_CLIENT_ID")

# SharePoint's app ID. The download helper sends a token when this is its audience, or the SharePoint host it was
# requested for.
SHAREPOINT_APP_ID = "00000003-0000-0ff1-ce00-000000000000"

requires_certificate = pytest.mark.skipif(
    not all([SHAREPOINT_ROOT, CLIENT_ID, TENANT_ID]) or not any(os.environ.get(name) for name in CREDENTIAL_SETTINGS),
    reason="no SharePoint host and credential are configured. Set TEST_SHAREPOINT_ROOT, AZURE_CLIENT_ID, "
    "AZURE_TENANT_ID, and one of CLIENT_CERTIFICATE_PATH, CLIENT_CERTIFICATE_BASE64 or MANAGED_IDENTITY_CLIENT_ID",
)

_log = logging.getLogger(__name__)


def _claims(token: Optional[str]) -> dict[str, Any]:
    """A JWT's claims, decoded here rather than with SDK code. Empty when there's no token or it isn't a JWT."""
    segments = token.split(".") if token else []
    if len(segments) != 3:
        return {}

    payload = segments[1] + "=" * (-len(segments[1]) % 4)
    try:
        claims: object = json.loads(base64.urlsafe_b64decode(payload))
    except ValueError:
        return {}

    return cast(dict[str, Any], claims) if isinstance(claims, dict) else {}


class TestFilesSharePointToken:
    """Tests for getting a real SharePoint token with the credential the download helper uses on a bot turn."""

    @requires_certificate
    @pytest.mark.asyncio
    async def test_gets_a_sharepoint_token_from_a_certificate_or_federated_identity_credential(self):
        """Gets a SharePoint token from a certificate or federated identity credential, in the app's tenant."""
        app = App(client_id=CLIENT_ID, tenant_id=TENANT_ID)
        processor = app.activity_processor
        kind = processor.get_sharepoint_credential_kind() if processor.get_sharepoint_credential_kind else None
        _log.info("SharePoint credential: %s", kind)

        # The app reads the certificate or managed identity from the environment, as it would for a bot.
        assert kind in ("certificate", "federated_identity", "managed_identity")

        # The credential a bot turn selects, so the token comes from the one the download helper uses.
        credential = select_sharepoint_credential(
            channel_id="msteams",
            recipient=None,
            agentic_user_turn=False,
            tenant_id=TENANT_ID,
            get_sharepoint_token=processor.get_sharepoint_token,
            credential_kind=kind,
            get_agentic_sharepoint_token=processor.get_agentic_sharepoint_token,
        )
        assert credential is not None

        # The scope the download helper asks for with a download URL on this host. Only the claims are kept, so the
        # token can't be printed.
        claims = _claims(await credential.token(f"{SHAREPOINT_ROOT}/.default", TENANT_ID))

        # Booleans only, so a failed assertion can't print a claim either.
        is_jwt = bool(claims)
        # The audiences the download helper accepts for this host: SharePoint's app ID, alone or followed by `/`, or the
        # host that was requested.
        audience = str(claims.get("aud", "")).lower()
        is_for_sharepoint = (
            audience == SHAREPOINT_APP_ID
            or audience.startswith(f"{SHAREPOINT_APP_ID}/")
            or audience.rstrip("/") == SHAREPOINT_ROOT.lower()
        )
        in_the_tenant = str(claims.get("tid", "")).lower() == TENANT_ID.lower()

        assert is_jwt
        assert is_for_sharepoint
        assert in_the_tenant

        _log.info("got a SharePoint token from the %s credential", kind)

    @pytest.mark.skipif(
        not all([SHAREPOINT_ROOT, CLIENT_ID, CLIENT_SECRET, TENANT_ID, AGENTIC_APP_ID]),
        reason="no agentic app instance is configured. Set TEST_SHAREPOINT_ROOT, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET, "
        "AZURE_TENANT_ID and TEST_AGENTIC_APP_ID",
    )
    @pytest.mark.asyncio
    async def test_gets_an_agentic_app_instances_own_sharepoint_token_not_the_bots(self):
        """
        On an agentic app instance's turn, the SharePoint token is issued to the agentic app instance, in the app's
        tenant.
        """
        app = App(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, tenant_id=TENANT_ID)
        processor = app.activity_processor
        bot_token_requests: list[str] = []

        async def get_bot_token(scope: str, tenant: Optional[str]):
            bot_token_requests.append(scope)
            return await processor.get_sharepoint_token(scope, tenant)

        # The credential an agentic app instance's turn selects, wired the way the app wires it.
        credential = select_sharepoint_credential(
            channel_id="msteams",
            recipient=Account(
                id="agentic-app-instance",
                role="agenticAppInstance",
                agentic_app_id=AGENTIC_APP_ID,
                agentic_app_blueprint_id=CLIENT_ID,
            ),
            agentic_user_turn=False,
            tenant_id=TENANT_ID,
            get_sharepoint_token=get_bot_token,
            get_agentic_sharepoint_token=processor.get_agentic_sharepoint_token,
        )
        assert credential is not None
        assert credential.kind == "agentic_app"

        claims = _claims(await credential.token(f"{SHAREPOINT_ROOT}/.default", TENANT_ID))

        # Booleans only, so a failed assertion can't print a claim.
        audience = str(claims.get("aud", "")).lower()
        is_for_sharepoint = (
            audience == SHAREPOINT_APP_ID
            or audience.startswith(f"{SHAREPOINT_APP_ID}/")
            or audience.rstrip("/") == SHAREPOINT_ROOT.lower()
        )
        in_the_tenant = str(claims.get("tid", "")).lower() == TENANT_ID.lower()
        issued_to_the_agentic_app_instance = str(claims.get("appid") or claims.get("azp") or "") == AGENTIC_APP_ID

        assert bool(claims)
        assert is_for_sharepoint
        assert in_the_tenant
        assert issued_to_the_agentic_app_instance
        assert bot_token_requests == []

        _log.info("got the agentic app instance's own SharePoint token")
