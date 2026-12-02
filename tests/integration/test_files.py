"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# Integration tests for inbound file downloads over a real network.
#
# These check what unit tests can't: that a download's byte fetch and its error mapping hold against a live Microsoft
# endpoint. The URLs aren't Teams download URLs, because no automated route mints one. Graph stands in. Most of these
# send no token. Their URLs that should be sent carry a pre-authorized URL's query parameter only because, without a
# SharePoint token, the download helper sends nothing else. Graph ignores it. The expiry tests send a fake token
# instead, whose audience is SharePoint's so the helper sends it, and which Graph rejects. These must never be described
# as end-to-end file receive. Manual end-to-end testing is still the only evidence for that.
#
# The client secret tests run a bot turn through a real app whose `token` option returns fake tokens for SharePoint.
# They check that a SharePoint token issued for a client secret is never sent, and that one issued for a certificate is.
#
# Unlike the rest of this suite, these need no real credentials or env file.

import base64
import json
import time
from dataclasses import dataclass
from typing import Optional, Union

import httpx2
import pytest
from microsoft_teams.api import (
    FILE_DOWNLOAD_INFO_CONTENT_TYPE,
    Account,
    Attachment,
    ConversationAccount,
    JsonWebToken,
    MessageActivity,
)
from microsoft_teams.apps import ActivityContext, ActivityEvent, App
from microsoft_teams.apps.events import CoreActivity
from microsoft_teams.apps.files import (
    FileAccessError,
    FileDownloadError,
    FileError,
    FilesAccessor,
    FileSharePointTokenError,
    FileUrlExpiredError,
    IncomingFile,
)
from microsoft_teams.apps.files.download import FileFetchTarget, SharePointCredential, open_file_stream

# Public and unauthenticated, and returns real bytes with a real content type. Stands in for a download URL that
# serves the file.
PUBLIC_BYTES_URL = "https://graph.microsoft.com/v1.0/$metadata?tempauth=not-a-real-tempauth"

# Needs a token, so a request without one gets a real 401 from a live Microsoft service. Stands in for a pre-authorized
# URL that's refused. Its expiry can't be read, so it isn't known to have expired.
UNAUTHORIZED_URL = "https://graph.microsoft.com/v1.0/me?tempauth=not-a-real-tempauth"

# An API version Graph doesn't have, so a request gets a real 404 with a JSON error body.
NOT_FOUND_URL = "https://graph.microsoft.com/v9.9/$metadata?tempauth=not-a-real-tempauth"

# Isn't pre-authorized, so without a SharePoint credential the helper must stop before sending it. The `.invalid` host
# never resolves, so a request that was sent would fail with the HTTP client's connection error instead.
NOT_PRE_AUTHORIZED_URL = "https://files.invalid/personal/report.docx"

# Needs a token and isn't pre-authorized, so the helper sends it only with a SharePoint token. Graph rejects the
# fake token with a real 401 and a JSON error code. Stands in for a download URL that needs the bot's token.
NEEDS_TOKEN_URL = "https://graph.microsoft.com/v1.0/me"

# SharePoint's app ID. The helper sends only a token with this audience, so the fake tokens carry it.
SHAREPOINT_APP_ID = "00000003-0000-0ff1-ce00-000000000000"

# The service URL a bot turn arrives on. The handlers send nothing, and the `.invalid` host never resolves.
TURN_SERVICE_URL = "https://service.invalid/teams"

# What the app reads from the environment to build its credentials and token manager. A developer's own, such as a
# managed identity or a certificate, would give the app a different SharePoint credential from its `token` option.
APP_CREDENTIAL_SETTINGS = (
    "CLIENT_ID",
    "CLIENT_SECRET",
    "TENANT_ID",
    "MANAGED_IDENTITY_CLIENT_ID",
    "CLIENT_CERTIFICATE_PATH",
    "CLIENT_CERTIFICATE_BASE64",
    "CLIENT_CERTIFICATE_PASSWORD",
    "SEND_X5C",
    "CLOUD",
)


def _unsigned_jwt(claims: dict[str, Union[str, int]]) -> str:
    """A fake JWT that carries `claims`. The app reads only the claims, so the signature is filler."""
    segments = [{"alg": "RS256", "typ": "JWT"}, claims]
    encoded = [base64.urlsafe_b64encode(json.dumps(segment).encode()).rstrip(b"=").decode() for segment in segments]
    return ".".join([*encoded, "c2ln"])


def _expiry_in(seconds_from_now: int) -> str:
    """A pre-authorized grant whose expiry is `seconds_from_now` away."""
    claims = {"exp": int(time.time()) + seconds_from_now}
    claims_segment = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"x.{claims_segment}.x"


def _expired_unauthorized_url() -> str:
    """`UNAUTHORIZED_URL` with a pre-authorized grant that expired an hour ago. Stands in for an expired URL."""
    return f"https://graph.microsoft.com/v1.0/me?tempauth={_expiry_in(-60 * 60)}"


async def _download_with_placeholder_token(download_url: str) -> Exception:
    """
    Open `download_url` on a bot turn's personal message with a fake SharePoint token, and return what it raised.
    """
    requests: list[tuple[str, str]] = []

    async def placeholder_token(scope: str, tenant_id: str) -> Optional[str]:
        requests.append((scope, tenant_id))
        return _unsigned_jwt({"aud": SHAREPOINT_APP_ID, "tid": tenant_id, "exp": int(time.time()) + 3600})

    # Whether each request carried an `Authorization` header. Only its presence is kept, never the value.
    authorized: list[bool] = []

    async def record(request: httpx2.Request) -> None:
        authorized.append("authorization" in request.headers)

    target = FileFetchTarget(scope="personal", download_url=download_url, tenant_id="tenant-id")

    async with httpx2.AsyncClient(event_hooks={"request": [record]}) as client:
        with pytest.raises((FileAccessError, FileUrlExpiredError)) as caught:
            async with open_file_stream(
                target, client=client, sharepoint_credential=SharePointCredential(token=placeholder_token)
            ):
                pass

    assert requests == [("https://graph.microsoft.com/.default", "tenant-id")]
    # A pre-authorized URL gets the same refusal without a token, so check the token was sent.
    assert authorized[:1] == [True]
    return caught.value


async def _personal_file(download_url: str) -> IncomingFile:
    """The one file on a bot turn's personal message, read by a bot with no SharePoint credential."""
    activity = MessageActivity(
        id="activity-id",
        from_=Account(id="user-id"),
        recipient=Account(id="bot-id"),
        conversation=ConversationAccount(id="conversation-id", conversation_type="personal"),
        attachments=[
            Attachment(
                content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
                name="report.xml",
                content={"downloadUrl": download_url, "uniqueId": "unique-id", "fileType": "xml"},
            )
        ],
    )

    async def no_token(scope: str, tenant: str) -> Optional[str]:
        return None

    files = await FilesAccessor(
        activity, sharepoint_credential=SharePointCredential(token=no_token, kind="none")
    ).list()

    assert len(files) == 1
    return files[0]


class TestFiles:
    """Tests for downloading a personal file's download URL on a bot turn."""

    @pytest.mark.asyncio
    async def test_downloads_real_bytes_from_a_pre_authorized_url_without_a_token(self):
        """A pre-authorized URL is sent without a token and returns the live response's bytes and content type."""
        file = await _personal_file(PUBLIC_BYTES_URL)

        downloaded = await file.download()

        assert len(downloaded.bytes) > 0
        assert downloaded.source_url == PUBLIC_BYTES_URL
        # From the live response's header, which also carries a charset parameter.
        assert downloaded.content_type.lower().startswith("application/xml")

    @pytest.mark.asyncio
    async def test_maps_a_real_401_on_an_expired_pre_authorized_url_onto_file_url_expired(self):
        """
        A live 401 on a pre-authorized URL that has expired raises `FileUrlExpiredError`, not an HTML login page handed
        back as the file.
        """
        file = await _personal_file(_expired_unauthorized_url())

        with pytest.raises(FileUrlExpiredError) as caught:
            await file.download()

        assert caught.value.reason == "first_fetch"

    @pytest.mark.asyncio
    async def test_maps_a_real_401_on_a_pre_authorized_url_not_known_to_be_valid_onto_file_url_expired(self):
        """
        A live 401 on a pre-authorized URL whose expiry can't be read, sent with no token, raises
        `FileUrlExpiredError`: the URL's own grant is all that authorized it.
        """
        file = await _personal_file(UNAUTHORIZED_URL)

        with pytest.raises(FileUrlExpiredError) as caught:
            await file.download()

        assert caught.value.reason == "first_fetch"

    @pytest.mark.asyncio
    async def test_reports_reread_when_a_prior_fetch_succeeded(self):
        """Same live 401, opposite reason: the caller's re-fetch state chooses the reason, not the response."""
        target = FileFetchTarget(scope="personal", download_url=_expired_unauthorized_url())

        with pytest.raises(FileUrlExpiredError) as caught:
            async with open_file_stream(target, prior_fetch_succeeded=True):
                pass

        assert caught.value.reason == "reread"

    @pytest.mark.asyncio
    async def test_maps_a_real_404_onto_file_download_error(self):
        """A live 404 raises `FileDownloadError` with the error code from the live JSON body."""
        file = await _personal_file(NOT_FOUND_URL)

        with pytest.raises(FileDownloadError) as caught:
            await file.download()

        assert caught.value.reason == "not_found"
        assert caught.value.status == 404
        assert caught.value.error_code == "ResourceNotFound"
        # What these statuses raised before, so an existing `except RuntimeError` still catches it, and an existing
        # `except FileError` still doesn't.
        assert isinstance(caught.value, RuntimeError)
        assert not isinstance(caught.value, FileError)

    @pytest.mark.asyncio
    async def test_stops_without_sending_a_url_that_isnt_pre_authorized_when_there_is_no_sharepoint_credential(self):
        """A URL that isn't pre-authorized needs a SharePoint token, so with no credential nothing is sent."""
        file = await _personal_file(NOT_PRE_AUTHORIZED_URL)

        with pytest.raises(FileSharePointTokenError) as caught:
            await file.download()

        assert caught.value.reason == "no_credential"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "download_url",
        [f"{NEEDS_TOKEN_URL}?tempauth={_expiry_in(60 * 60)}", NEEDS_TOKEN_URL],
        ids=["url_expiring_in_an_hour", "no_expiry"],
    )
    async def test_maps_a_real_401_on_a_url_not_known_to_have_expired_onto_file_access_error(self, download_url: str):
        """
        A live 401 on a URL that expires in an hour, or has no expiry, raises `FileAccessError` as the app, not
        `FileUrlExpiredError`, because the URL isn't known to have expired. The error code comes from the live JSON
        body.
        """
        error = await _download_with_placeholder_token(download_url)

        assert isinstance(error, FileAccessError)
        assert error.actor == "app"
        assert error.status == 401
        assert error.error_code == "InvalidAuthenticationToken"

    @pytest.mark.asyncio
    async def test_maps_a_real_401_on_a_url_past_its_expiry_onto_file_url_expired(self):
        """A live 401 on a URL that's past its expiry raises `FileUrlExpiredError`."""
        error = await _download_with_placeholder_token(f"{NEEDS_TOKEN_URL}?tempauth={_expiry_in(-60 * 60)}")

        assert isinstance(error, FileUrlExpiredError)
        assert error.reason == "first_fetch"


@pytest.fixture
def without_app_credential_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clears the app's credential settings from the environment for one test. `monkeypatch` restores them after."""
    for name in APP_CREDENTIAL_SETTINGS:
        monkeypatch.delenv(name, raising=False)


@dataclass
class _Outcome:
    """What a bot turn's handler saw. Simple values only, so a failed assertion can't print a URL or a token."""

    listed: int = 0
    byte_count: Optional[int] = None
    error_type: Optional[type[Exception]] = None
    reason: Optional[str] = None


def _bot_turn(download_url: str) -> CoreActivity:
    """A bot turn's personal message that carries one file, built the way the app's HTTP route builds it."""
    return CoreActivity.model_validate(
        {
            "type": "message",
            "id": "activity-id",
            "channelId": "msteams",
            "serviceUrl": TURN_SERVICE_URL,
            "from": {"id": "user-id"},
            # No agentic IDs, so this is a bot turn.
            "recipient": {"id": "bot-id", "name": "Bot"},
            # Without a tenant, the helper would stop for that reason instead.
            "conversation": {"id": "conversation-id", "conversationType": "personal", "tenantId": "tenant-id"},
            "channelData": {"tenant": {"id": "tenant-id"}},
            "attachments": [
                {
                    "contentType": FILE_DOWNLOAD_INFO_CONTENT_TYPE,
                    "name": "report.xml",
                    "content": {"downloadUrl": download_url, "uniqueId": "unique-id", "fileType": "xml"},
                }
            ],
        }
    )


async def _download_on_a_bot_turn(
    download_url: str, appidacr: str
) -> tuple[_Outcome, list[tuple[Union[str, list[str]], Optional[str]]]]:
    """
    Runs a bot turn that carries `download_url` through a real app whose token function returns SharePoint tokens with
    the given `appidacr`: `"1"` for a client secret, or `"2"` for a certificate. Returns what the handler saw, and each
    scope and tenant the token function was asked for.
    """
    requests: list[tuple[Union[str, list[str]], Optional[str]]] = []

    async def token(scope: Union[str, list[str]], tenant_id: Optional[str]) -> str:
        requests.append((scope, tenant_id))
        expiry = int(time.time()) + 3600
        return _unsigned_jwt({"aud": SHAREPOINT_APP_ID, "appidacr": appidacr, "tid": "tenant-id", "exp": expiry})

    app = App(client_id="client-id", tenant_id="tenant-id", token=token)
    outcome = _Outcome()

    async def download_the_file(ctx: ActivityContext[MessageActivity]) -> None:
        files = await ctx.files.list()
        outcome.listed = len(files)
        if len(files) != 1:
            return

        try:
            downloaded = await files[0].download()
        except Exception as err:
            outcome.error_type = type(err)
            if isinstance(err, (FileSharePointTokenError, FileUrlExpiredError, FileDownloadError)):
                outcome.reason = err.reason
            return

        outcome.byte_count = len(downloaded.bytes)

    app.on_message(download_the_file)

    # A fake inbound token. The app's HTTP route validates the real one before it makes this call.
    activity_token = JsonWebToken(value=_unsigned_jwt({"serviceurl": TURN_SERVICE_URL, "tid": "tenant-id"}))
    event = ActivityEvent(body=_bot_turn(download_url), token=activity_token)
    await app.activity_processor.process_activity(app.plugins, event)
    return outcome, requests


@pytest.mark.usefixtures("without_app_credential_settings")
class TestFilesClientSecretToken:
    """Tests that a real app never sends a SharePoint token issued for a client secret on a bot turn."""

    @pytest.mark.asyncio
    async def test_fetches_a_pre_authorized_url_without_a_token_issued_for_a_client_secret(self):
        """A pre-authorized URL is fetched without a token when the token function returns one for a client secret."""
        outcome, requests = await _download_on_a_bot_turn(PUBLIC_BYTES_URL, appidacr="1")

        assert outcome.error_type is None
        assert outcome.listed == 1
        # Graph answers 401 to this URL when a token is sent, so bytes show that none was.
        assert outcome.byte_count is not None and outcome.byte_count > 0
        # The token was asked for, then held back because it was issued for a client secret.
        assert requests == [("https://graph.microsoft.com/.default", "tenant-id")]

    @pytest.mark.asyncio
    async def test_stops_a_url_that_isnt_pre_authorized_when_the_token_was_issued_for_a_client_secret(self):
        """A URL that isn't pre-authorized isn't sent when the token function returns one for a client secret."""
        outcome, requests = await _download_on_a_bot_turn(NOT_PRE_AUTHORIZED_URL, appidacr="1")

        assert outcome.listed == 1
        # A request that was sent would fail with the HTTP client's connection error instead.
        assert outcome.error_type is FileSharePointTokenError
        assert outcome.reason == "client_secret_token"
        assert requests == [("https://files.invalid/.default", "tenant-id")]

    @pytest.mark.asyncio
    async def test_sends_a_token_issued_for_a_certificate_with_a_pre_authorized_url(self):
        """
        A token issued for a certificate is sent, and Graph's 401 maps onto `FileAccessError`, since the URL's expiry
        can't be read.
        """
        outcome, requests = await _download_on_a_bot_turn(PUBLIC_BYTES_URL, appidacr="2")

        assert outcome.listed == 1
        # Graph answers 401 to any token on this URL, so the first test would catch a token being sent.
        assert outcome.error_type is FileAccessError
        assert requests == [("https://graph.microsoft.com/.default", "tenant-id")]
