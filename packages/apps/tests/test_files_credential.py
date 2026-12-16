"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

from typing import Optional
from unittest.mock import AsyncMock, Mock

import pytest
from microsoft_teams.api import Account, AgenticIdentity
from microsoft_teams.apps.files_credential import select_files_credential, select_inline_image_credential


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


def _recipient(identity: Optional[AgenticIdentity]) -> Optional[Account]:
    if identity is None:
        return None

    return Account(
        id="agent-id",
        agentic_app_blueprint_id=identity.agentic_app_blueprint_id,
        agentic_app_id=identity.agentic_app_id,
        agentic_user_id=identity.agentic_user_id,
        tenant_id=identity.tenant_id,
    )


def _selector(
    *,
    agentic_identity: Optional[AgenticIdentity] = None,
    recipient: Optional[Account] = None,
    app_token: Optional[FakeToken] = None,
    agentic_token: Optional[FakeToken] = None,
    base_url_root: Optional[str] = None,
):
    get_app = AsyncMock(return_value=app_token)
    get_agentic = AsyncMock(return_value=agentic_token)
    credential = select_files_credential(
        recipient=recipient or _recipient(agentic_identity),
        graph_base_url_root=base_url_root,
        get_app_graph_token=get_app,
        get_agentic_graph_token=get_agentic,
    )
    return credential, get_app, get_agentic


class TestSelectFilesCredential:
    @pytest.mark.asyncio
    async def test_reads_as_the_app_when_there_is_no_agentic_identity(self):
        credential, _, _ = _selector(app_token=FakeToken("app-token"), agentic_token=FakeToken("agentic-token"))

        assert credential.actor == "app"
        assert await credential.token() == "app-token"

    @pytest.mark.asyncio
    async def test_reads_as_the_agentic_user_when_an_agentic_identity_is_present(self):
        # Every other file test supplies a credential directly, so they would all pass even if this branch were
        # inverted, and the failure would look like a consent problem rather than a wrong-identity one.
        credential, _, _ = _selector(
            agentic_identity=AGENTIC,
            app_token=FakeToken("app-token"),
            agentic_token=FakeToken("agentic-token"),
        )

        assert credential.actor == "agentic_user"
        assert await credential.token() == "agentic-token"

    @pytest.mark.asyncio
    async def test_never_falls_back_to_the_app_token_for_an_agentic_identity(self):
        # An app token sees a different set than what was shared with the agent, so a silent fallback would 403 on
        # exactly the agent's own files.
        credential, get_app, _ = _selector(agentic_identity=AGENTIC, app_token=FakeToken("app-token"))

        assert await credential.token() is None
        get_app.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_passes_the_agentic_identity_through_unchanged(self):
        credential, _, get_agentic = _selector(agentic_identity=AGENTIC, agentic_token=FakeToken("agentic-token"))

        await credential.token()

        get_agentic.assert_awaited_once_with(AGENTIC)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agentic_user_id", [None, ""])
    async def test_marks_an_agentic_identity_with_no_agentic_user_id_as_an_agentic_app_instance(
        self, agentic_user_id: Optional[str]
    ):
        instance = AgenticIdentity(
            agentic_app_blueprint_id="blueprint-1", agentic_app_id="agentic-app-1", agentic_user_id=agentic_user_id
        )

        credential, _, _ = _selector(agentic_identity=instance)

        assert credential.actor == "agentic_user"
        assert credential.agentic_app_instance is True

    @pytest.mark.asyncio
    async def test_marks_an_agentic_recipient_whose_role_is_not_agentic_user_as_an_agentic_app_instance(self):
        recipient = Account(
            id="agent-id",
            role="agenticAppInstance",
            agentic_app_blueprint_id="blueprint-1",
            agentic_app_id="agentic-app-1",
        )

        credential, _, _ = _selector(recipient=recipient)

        assert credential.actor == "agentic_user"
        assert credential.agentic_app_instance is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["agenticUser", "AGENTICUSER", "agenticuser"])
    async def test_reads_as_the_agentic_user_for_a_recipient_whose_role_is_agentic_user_in_any_letter_case(
        self, role: str
    ):
        recipient = Account(id="agent-id", role=role, agentic_app_id="agentic-app-1")

        credential, get_app, _ = _selector(recipient=recipient, app_token=FakeToken("app-token"))

        assert credential.actor == "agentic_user"
        assert credential.agentic_app_instance is False
        with pytest.raises(RuntimeError, match="agentic user recipient has no agentic user ID"):
            await credential.token()
        get_app.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reads_as_the_agentic_user_for_a_recipient_with_an_agentic_user_id_and_no_blueprint_id(self):
        recipient = Account(id="agent-id", agentic_app_id="agentic-app-1", agentic_user_id="agentic-user-1")

        credential, _, get_agentic = _selector(recipient=recipient, agentic_token=FakeToken("agentic-token"))

        assert credential.actor == "agentic_user"
        assert credential.agentic_app_instance is False
        assert await credential.token() == "agentic-token"
        get_agentic.assert_awaited_once_with(
            AgenticIdentity(
                agentic_app_blueprint_id="", agentic_app_id="agentic-app-1", agentic_user_id="agentic-user-1"
            )
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "agentic_app_id,agentic_user_id,missing",
        [
            (None, None, "agentic app ID or agentic user ID"),
            ("agentic-app-1", None, "agentic user ID"),
            (None, "agentic-user-1", "agentic app ID"),
        ],
    )
    async def test_raises_naming_the_missing_ids_for_an_agentic_user_recipient_without_them(
        self, agentic_app_id: Optional[str], agentic_user_id: Optional[str], missing: str
    ):
        recipient = Account(
            id="agent-id", role="agenticUser", agentic_app_id=agentic_app_id, agentic_user_id=agentic_user_id
        )

        credential, get_app, get_agentic = _selector(recipient=recipient, app_token=FakeToken("app-token"))

        assert credential.actor == "agentic_user"
        assert credential.agentic_app_instance is False
        with pytest.raises(RuntimeError) as err:
            await credential.token()
        assert str(err.value) == f"agentic user recipient has no {missing}"
        get_app.assert_not_awaited()
        get_agentic.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_does_not_mark_an_agentic_identity_with_an_agentic_user_id_as_an_agentic_app_instance(self):
        credential, _, _ = _selector(agentic_identity=AGENTIC)

        assert credential.agentic_app_instance is False

    @pytest.mark.asyncio
    async def test_carries_the_graph_host_root_for_both_actors(self):
        # Keeping the token and its destination on one object removes the failure mode where a new code path wires one
        # through and forgets the other.
        app_credential, _, _ = _selector(base_url_root="https://graph.microsoft.us")
        agentic_credential, _, _ = _selector(agentic_identity=AGENTIC, base_url_root="https://graph.microsoft.us")

        assert app_credential.base_url_root == "https://graph.microsoft.us"
        assert agentic_credential.base_url_root == "https://graph.microsoft.us"

    @pytest.mark.asyncio
    async def test_leaves_the_host_root_unset_when_the_cloud_supplies_none(self):
        credential, _, _ = _selector(app_token=FakeToken("app-token"))

        assert credential.base_url_root is None

    @pytest.mark.asyncio
    async def test_acquires_no_token_until_one_is_asked_for(self):
        # A turn that never touches files should never pay for a token.
        _, get_app, get_agentic = _selector(app_token=FakeToken("app-token"))
        _, get_app2, get_agentic2 = _selector(agentic_identity=AGENTIC, agentic_token=FakeToken("agentic-token"))

        get_app.assert_not_awaited()
        get_agentic.assert_not_awaited()
        get_app2.assert_not_awaited()
        get_agentic2.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reports_no_token_rather_than_raising_when_the_app_has_no_credentials(self):
        # Surfaces downstream as a typed `no_graph_credential` failure before any HTTP call is made.
        credential, _, _ = _selector()

        assert await credential.token() is None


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
