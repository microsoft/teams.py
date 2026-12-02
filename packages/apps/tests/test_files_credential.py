"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

from typing import Optional
from unittest.mock import AsyncMock, Mock

import pytest
from microsoft_teams.api import Account, AgenticIdentity
from microsoft_teams.apps.files.download import UnexpectedActivityError
from microsoft_teams.apps.files_credential import (
    is_agentic_user_turn,
    select_files_credential,
    select_inline_image_credential,
    select_sharepoint_credential,
)


class FakeToken:
    """Minimal stand-in for a token; only `str()` is consumed by the credential."""

    def __init__(self, value: str) -> None:
        self._value = value

    def __str__(self) -> str:
        return self._value


AGENTIC = AgenticIdentity(
    agentic_app_blueprint_id="blueprint-1",
    agentic_app_id="agentic-app-1",
    agentic_user_id="agentic-user-1",
    tenant_id="tenant-1",
)

AGENTIC_USER = Account(
    id="bot-1",
    agentic_app_blueprint_id="blueprint-1",
    agentic_app_id="agentic-app-1",
    agentic_user_id="agentic-user-1",
    tenant_id="tenant-1",
)


def _selector(
    *,
    recipient: Optional[Account] = None,
    agentic_user_turn: bool = False,
    agentic_token: Optional[FakeToken] = None,
    base_url_root: Optional[str] = None,
):
    get_agentic = AsyncMock(return_value=agentic_token)
    credential = select_files_credential(
        recipient=recipient,
        agentic_user_turn=agentic_user_turn,
        graph_base_url_root=base_url_root,
        get_agentic_graph_token=get_agentic,
    )
    return credential, get_agentic


class TestIsAgenticUserTurn:
    @pytest.mark.parametrize(
        ("recipient", "expected"),
        [
            pytest.param(Account(id="bot-1", role="agenticUser"), True, id="the role alone"),
            pytest.param(Account(id="bot-1", role="AGENTICUSER"), True, id="the role in another letter case"),
            pytest.param(Account(id="bot-1", agentic_user_id="agentic-user-1"), True, id="the user ID alone"),
            pytest.param(Account(id="bot-1", role="agenticUser", agentic_user_id="agentic-user-1"), True, id="both"),
            pytest.param(Account(id="bot-1"), False, id="neither"),
            pytest.param(
                Account(id="bot-1", role="agenticAppInstance", agentic_app_id="agentic-app-1"),
                False,
                id="an agentic app instance with no user",
            ),
            pytest.param(Account(id="bot-1", agentic_user_id=""), False, id="an empty user ID"),
            pytest.param(None, False, id="no recipient"),
        ],
    )
    def test_marks_a_turn_by_its_agentic_user_id_or_its_role(self, recipient: Optional[Account], expected: bool):
        assert is_agentic_user_turn(recipient) is expected


class TestSelectFilesCredential:
    @pytest.mark.asyncio
    async def test_builds_none_on_a_bot_turn(self):
        # A bot reads a file from its download URL, so it needs no Graph credential.
        credential, get_agentic = _selector(
            recipient=Account(id="bot-1"), agentic_token=FakeToken("agentic-token"), base_url_root="https://graph"
        )

        assert credential is None
        get_agentic.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reads_as_the_agentic_user_for_an_agentic_user(self):
        # Every other file test supplies a credential directly, so they would all pass even if this branch were
        # inverted, and the failure would look like a consent problem rather than a wrong-identity one.
        credential, _ = _selector(
            recipient=AGENTIC_USER,
            agentic_user_turn=True,
            agentic_token=FakeToken("agentic-token"),
        )

        assert credential is not None
        assert credential.actor == "agentic_user"
        assert await credential.token() == "agentic-token"

    @pytest.mark.asyncio
    async def test_reads_as_the_agentic_user_without_a_blueprint_id(self):
        recipient = Account(id="bot-1", agentic_app_id="agentic-app-1", agentic_user_id="agentic-user-1")
        credential, get_agentic = _selector(
            recipient=recipient,
            agentic_user_turn=True,
            agentic_token=FakeToken("agentic-token"),
        )

        assert credential is not None
        assert credential.actor == "agentic_user"
        assert await credential.token() == "agentic-token"
        get_agentic.assert_awaited_once_with(recipient)

    @pytest.mark.parametrize(
        "recipient",
        [
            pytest.param(
                Account(id="bot-1", agentic_app_blueprint_id="blueprint-1", agentic_app_id="agentic-app-1"),
                id="an agentic app instance with no user",
            ),
            pytest.param(Account(id="bot-1", agentic_app_blueprint_id="blueprint-1"), id="a blueprint alone"),
            pytest.param(
                Account(id="bot-1", agentic_app_blueprint_id="blueprint-1", agentic_app_id="", agentic_user_id=""),
                id="empty IDs",
            ),
        ],
    )
    def test_builds_none_for_an_agentic_app_instance_or_a_blueprint_alone(self, recipient: Account):
        # Neither token reads as this identity: it has no Graph token of its own, and the app's token sees a different
        # set of files.
        credential, get_agentic = _selector(recipient=recipient, agentic_token=FakeToken("agentic-token"))

        assert credential is None
        get_agentic.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("recipient", "missing"),
        [
            pytest.param(
                Account(id="bot-1", agentic_user_id="agentic-user-1"),
                "agentic app ID",
                id="no agentic app ID",
            ),
            pytest.param(
                Account(id="bot-1", role="agenticUser", agentic_app_id="agentic-app-1"),
                "agentic user ID",
                id="the role alone, with no agentic user ID",
            ),
            pytest.param(
                Account(id="bot-1", role="agenticUser", agentic_app_blueprint_id="blueprint-1"),
                "agentic app ID or agentic user ID",
                id="the role alone, with neither ID",
            ),
        ],
    )
    async def test_gives_an_agentic_users_turn_without_its_ids_a_credential_with_no_token(
        self, recipient: Account, missing: str
    ):
        # Not `None`: with no credential the turn would be read as a bot turn, and the file fetched with the bot's own
        # credential. An agentic user's credential that cannot resolve a token keeps it on the Graph route instead.
        credential, get_agentic = _selector(
            recipient=recipient,
            agentic_user_turn=True,
            agentic_token=FakeToken("agentic-token"),
        )

        assert credential is not None
        assert credential.actor == "agentic_user"
        with pytest.raises(UnexpectedActivityError, match=f"^agentic user recipient has no {missing}$"):
            await credential.token()
        get_agentic.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reports_no_token_rather_than_raising_when_the_agentic_user_has_none(self):
        # Surfaces downstream as a typed `no_graph_credential` failure before any HTTP call is made.
        credential, _ = _selector(recipient=AGENTIC_USER, agentic_user_turn=True)

        assert credential is not None
        assert await credential.token() is None

    @pytest.mark.asyncio
    async def test_passes_the_recipient_through_unchanged(self):
        credential, get_agentic = _selector(
            recipient=AGENTIC_USER,
            agentic_user_turn=True,
            agentic_token=FakeToken("agentic-token"),
        )

        assert credential is not None
        await credential.token()

        get_agentic.assert_awaited_once_with(AGENTIC_USER)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("base_url_root", ["https://graph.microsoft.us", None])
    async def test_carries_the_graph_host_root(self, base_url_root: Optional[str]):
        # Keeping the token and its destination on one object removes the failure mode where a new code path wires one
        # through and forgets the other.
        credential, _ = _selector(recipient=AGENTIC_USER, agentic_user_turn=True, base_url_root=base_url_root)

        assert credential is not None
        assert credential.base_url_root == base_url_root

    @pytest.mark.asyncio
    async def test_acquires_no_token_until_one_is_asked_for(self):
        # A turn that never touches files should never pay for a token.
        _, get_agentic = _selector(
            recipient=AGENTIC_USER,
            agentic_user_turn=True,
            agentic_token=FakeToken("agentic-token"),
        )

        get_agentic.assert_not_awaited()


class TestSelectSharePointCredential:
    SCOPE = "https://contoso.sharepoint.com/.default"

    def test_builds_none_on_an_agentic_users_turn_so_the_bots_token_is_never_sent(self):
        get_sharepoint_token = AsyncMock(return_value=FakeToken("sp-token"))
        get_agentic_sharepoint_token = AsyncMock(return_value=FakeToken("agentic-sp-token"))

        credential = select_sharepoint_credential(
            channel_id="msteams",
            recipient=AGENTIC_USER,
            agentic_user_turn=True,
            tenant_id="tenant-1",
            get_sharepoint_token=get_sharepoint_token,
            get_agentic_sharepoint_token=get_agentic_sharepoint_token,
        )

        assert credential is None
        get_sharepoint_token.assert_not_awaited()
        get_agentic_sharepoint_token.assert_not_awaited()

    def test_builds_none_on_an_agentic_users_turn_whose_recipient_has_no_agentic_ids(self):
        get_sharepoint_token = AsyncMock(return_value=FakeToken("sp-token"))

        credential = select_sharepoint_credential(
            channel_id="msteams",
            recipient=Account(id="bot-1", role="agenticUser"),
            agentic_user_turn=True,
            tenant_id="tenant-1",
            get_sharepoint_token=get_sharepoint_token,
            get_agentic_sharepoint_token=AsyncMock(return_value=None),
        )

        assert credential is None
        get_sharepoint_token.assert_not_awaited()

    @pytest.mark.parametrize(
        "ids",
        [
            pytest.param({"agentic_user_id": "agentic-user-1"}, id="agentic user ID only"),
            pytest.param({"agentic_app_blueprint_id": "blueprint-1"}, id="blueprint ID only"),
            pytest.param({"role": "agenticAppInstance"}, id="agentic app instance role without an agentic app ID"),
        ],
    )
    def test_builds_none_for_a_recipient_with_no_agentic_app_id_even_off_an_agentic_users_turn(self, ids: dict):
        get_sharepoint_token = AsyncMock(return_value=FakeToken("sp-token"))
        get_agentic_sharepoint_token = AsyncMock(return_value=FakeToken("agentic-sp-token"))

        credential = select_sharepoint_credential(
            channel_id="msteams",
            recipient=Account(id="bot-1", **ids),
            agentic_user_turn=False,
            tenant_id="tenant-1",
            get_sharepoint_token=get_sharepoint_token,
            get_agentic_sharepoint_token=get_agentic_sharepoint_token,
        )

        assert credential is None
        get_sharepoint_token.assert_not_awaited()
        get_agentic_sharepoint_token.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", [None, "agenticAppInstance", "AGENTICAPPINSTANCE"])
    async def test_gives_an_agentic_app_instance_its_own_token_never_the_bots(self, role: Optional[str]):
        get_sharepoint_token = AsyncMock(return_value=FakeToken("sp-token"))
        get_agentic_sharepoint_token = AsyncMock(return_value=FakeToken("agentic-sp-token"))

        credential = select_sharepoint_credential(
            channel_id="msteams",
            recipient=Account(id="bot-1", role=role, agentic_app_id="agentic-app-1"),
            agentic_user_turn=False,
            tenant_id="tenant-1",
            get_sharepoint_token=get_sharepoint_token,
            credential_kind="certificate",
            get_agentic_sharepoint_token=get_agentic_sharepoint_token,
        )

        assert credential is not None
        assert credential.kind == "agentic_app"
        assert credential.conversation_tenant_id == "tenant-1"
        get_agentic_sharepoint_token.assert_not_awaited()
        assert await credential.token(self.SCOPE, "file-tenant") == "agentic-sp-token"
        get_agentic_sharepoint_token.assert_awaited_once_with(self.SCOPE, "agentic-app-1", "file-tenant")
        get_sharepoint_token.assert_not_awaited()

    def test_builds_none_for_an_agentic_app_instance_off_teams(self):
        get_agentic_sharepoint_token = AsyncMock(return_value=FakeToken("agentic-sp-token"))

        credential = select_sharepoint_credential(
            channel_id="webchat",
            recipient=Account(id="bot-1", role="agenticAppInstance", agentic_app_id="agentic-app-1"),
            agentic_user_turn=False,
            tenant_id="tenant-1",
            get_sharepoint_token=AsyncMock(return_value=FakeToken("sp-token")),
            get_agentic_sharepoint_token=get_agentic_sharepoint_token,
        )

        assert credential is None
        get_agentic_sharepoint_token.assert_not_awaited()

    @pytest.mark.parametrize("channel_id", ["webchat", "directline", "msteamsx", "", None])
    def test_builds_none_off_teams_because_the_sender_controls_the_attachment(self, channel_id):
        get_sharepoint_token = AsyncMock(return_value=FakeToken("sp-token"))

        credential = select_sharepoint_credential(
            channel_id=channel_id,
            recipient=None,
            agentic_user_turn=False,
            tenant_id="tenant-1",
            get_sharepoint_token=get_sharepoint_token,
            get_agentic_sharepoint_token=AsyncMock(return_value=None),
        )

        assert credential is None
        get_sharepoint_token.assert_not_awaited()

    def test_builds_one_on_a_teams_sub_channel(self):
        credential = select_sharepoint_credential(
            channel_id="msteams:COPILOT",
            recipient=None,
            agentic_user_turn=False,
            tenant_id="tenant-1",
            get_sharepoint_token=AsyncMock(return_value=FakeToken("sp-token")),
            get_agentic_sharepoint_token=AsyncMock(return_value=None),
        )

        assert credential is not None

    @pytest.mark.asyncio
    async def test_carries_the_conversation_tenant_and_acquires_the_sharepoint_token_only_when_asked(self):
        get_sharepoint_token = AsyncMock(return_value=FakeToken("sp-token"))

        credential = select_sharepoint_credential(
            channel_id="msteams",
            recipient=None,
            agentic_user_turn=False,
            tenant_id="tenant-42",
            get_sharepoint_token=get_sharepoint_token,
            get_agentic_sharepoint_token=AsyncMock(return_value=None),
        )

        assert credential is not None
        assert credential.conversation_tenant_id == "tenant-42"
        get_sharepoint_token.assert_not_awaited()
        assert await credential.token(self.SCOPE, "file-tenant") == "sp-token"
        get_sharepoint_token.assert_awaited_once_with(self.SCOPE, "file-tenant")

    @pytest.mark.asyncio
    async def test_reports_no_token_when_the_app_has_none(self):
        credential = select_sharepoint_credential(
            channel_id="msteams",
            recipient=None,
            agentic_user_turn=False,
            tenant_id=None,
            get_sharepoint_token=AsyncMock(return_value=None),
            get_agentic_sharepoint_token=AsyncMock(return_value=None),
        )

        assert credential is not None
        assert await credential.token(self.SCOPE, "tenant-1") is None


class TestSelectInlineImageCredential:
    @pytest.mark.asyncio
    async def test_reads_as_the_app_without_an_agentic_identity_and_as_the_agentic_user_with_one(self):
        as_app = select_inline_image_credential(agentic_identity=None, service_url=None, get_token=lambda: "bot-token")
        as_agentic = select_inline_image_credential(
            agentic_identity=AGENTIC, service_url=None, get_token=lambda: "bot-token"
        )

        assert as_app.actor == "app"
        assert as_agentic.actor == "agentic_user"

    @pytest.mark.asyncio
    async def test_resolves_a_string_a_string_like_value_and_a_token_factory(self):
        async def factory() -> str:
            return "factory"

        from_string = select_inline_image_credential(agentic_identity=None, service_url=None, get_token=lambda: "plain")
        from_string_like = select_inline_image_credential(
            agentic_identity=None, service_url=None, get_token=lambda: FakeToken("string-like")
        )
        from_factory = select_inline_image_credential(
            agentic_identity=None, service_url=None, get_token=lambda: factory
        )

        assert await from_string.token() == "plain"
        assert await from_string_like.token() == "string-like"
        assert await from_factory.token() == "factory"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", [None, "  ", ""])
    async def test_reports_no_token_for_an_absent_or_blank_source(self, source: Optional[str]):
        credential = select_inline_image_credential(agentic_identity=None, service_url=None, get_token=lambda: source)

        assert await credential.token() is None

    @pytest.mark.asyncio
    async def test_carries_the_service_url_it_was_given_as_the_allowed_destination(self):
        credential = select_inline_image_credential(
            agentic_identity=None,
            service_url="https://smba.trafficmanager.net/amer/",
            get_token=lambda: "bot-token",
        )

        assert credential.service_url == "https://smba.trafficmanager.net/amer/"

    @pytest.mark.asyncio
    async def test_reads_the_token_source_at_fetch_time_rather_than_when_built(self):
        current = "first"
        credential = select_inline_image_credential(agentic_identity=None, service_url=None, get_token=lambda: current)

        current = "second"

        assert await credential.token() == "second"

    @pytest.mark.asyncio
    async def test_acquires_no_token_until_one_is_asked_for(self):
        # A turn that never downloads an inline image should never pay for a token.
        get_token = Mock(return_value="bot-token")

        select_inline_image_credential(agentic_identity=None, service_url=None, get_token=get_token)

        get_token.assert_not_called()
