"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

import asyncio
import base64
import json
import logging
import time
from contextlib import contextmanager
from typing import Any, AsyncIterator, Generator, List, Optional
from unittest.mock import AsyncMock

import httpx2
import pytest
from microsoft_teams.apps.diagnostics._constants import APP_SPAN_NAMES
from microsoft_teams.apps.files.download import (
    ClientSecretSharePointTokenError,
    FileFetchTarget,
    SharePointCredential,
    open_file_stream,
)
from microsoft_teams.apps.files.errors import (
    FileAccessError,
    FileDownloadError,
    FileError,
    FileSharePointTokenError,
    FileUrlExpiredError,
)
from opentelemetry.trace import SpanKind

DOWNLOAD_URL = "https://contoso.sharepoint.com/personal/a/_layouts/15/download.aspx?UniqueId=1"
# Only a pre-authorized URL is sent without a SharePoint token.
PRE_AUTHORIZED_URL = f"{DOWNLOAD_URL}&tempauth=not-a-real-tempauth"
SCOPE = "https://contoso.sharepoint.com/.default"
SHAREPOINT_APP_ID = "00000003-0000-0ff1-ce00-000000000000"


def _jwt(claims: dict[str, Any]) -> str:
    """A JWT-shaped token with the given claims. Only its claims are read, so it isn't signed."""
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.sig"


SP_TOKEN = _jwt({"aud": SHAREPOINT_APP_ID})
SENT = f"Bearer {SP_TOKEN}"
LOGGER = "microsoft_teams.apps.files.download"
NO_TOKEN_DEBUG = "no SharePoint token, so the pre-authorized download URL is sent without one"


class RecordingSpan:
    def __init__(self, name: str, options: dict[str, Any]):
        self.name = name
        self.options = options
        self.attributes: dict[str, Any] = {}

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def set_attributes(self, attributes: dict[str, Any]) -> None:
        self.attributes.update(attributes)


class RecordingTracer:
    def __init__(self):
        self.spans: list[RecordingSpan] = []

    @contextmanager
    def start_as_current_span(self, name: str, **kwargs: Any) -> Generator[RecordingSpan, None, None]:
        span = RecordingSpan(name, kwargs)
        self.spans.append(span)
        yield span


@pytest.fixture(autouse=True)
def tracer(monkeypatch: pytest.MonkeyPatch) -> RecordingTracer:
    recording = RecordingTracer()
    monkeypatch.setattr("microsoft_teams.apps.files.download.get_tracer", lambda: recording)
    return recording


@pytest.fixture(autouse=True)
def recorded_exceptions(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    calls: List[Any] = []
    monkeypatch.setattr("microsoft_teams.apps.files.download.record_exception", lambda *args: calls.append(args))
    return calls


def _auth_outbound(tracer: RecordingTracer) -> RecordingSpan:
    """The span the token request opens inside the download's own span."""
    assert [span.name for span in tracer.spans] == [APP_SPAN_NAMES.files_download, APP_SPAN_NAMES.auth_outbound]
    return tracer.spans[1]


class _Recorder:
    """Records every request the dispatcher makes, so the request count and each request's header are observable."""

    def __init__(self, status: int = 200) -> None:
        self._status = status
        self.calls: List[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(request)
        if self._status == 200:
            return httpx2.Response(200, content=b"bytes", headers={"content-type": "application/pdf"})
        return httpx2.Response(self._status)

    @property
    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler))

    def auth_of(self, index: int) -> Optional[str]:
        return self.calls[index].headers.get("Authorization")


class _RedirectRecorder:
    """Serves a 302 to `location` on the first call and bytes on the second, recording both hops."""

    def __init__(self, location: str) -> None:
        self._location = location
        self.calls: List[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(request)
        if len(self.calls) == 1:
            return httpx2.Response(302, headers={"location": self._location})
        return httpx2.Response(200, content=b"bytes", headers={"content-type": "application/pdf"})

    @property
    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler))

    def auth_of(self, index: int) -> Optional[str]:
        return self.calls[index].headers.get("Authorization")


def _target(tenant_id: Optional[str] = None, download_url: str = DOWNLOAD_URL) -> FileFetchTarget:
    return FileFetchTarget(scope="personal", download_url=download_url, tenant_id=tenant_id)


def _credential(token: Optional[str] = SP_TOKEN) -> SharePointCredential:
    return SharePointCredential(token=AsyncMock(return_value=token))


MINUTE = 60
HOUR = 60 * MINUTE
# A 401 like this: HTML, with no error code.
HTML_401 = "<html>401 UNAUTHORIZED</html>"
SERVICE_MESSAGE = "The caller can't read /personal/a/Documents/file.txt."


def _url_expiring_in(seconds_from_now: int, base: str = DOWNLOAD_URL) -> str:
    """`base` with a pre-authorized grant whose expiry is `seconds_from_now` away."""
    claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + seconds_from_now}).encode()).decode()
    return f"{base}&tempauth=x.{claims.rstrip('=')}.x"


def _json_error(code: str) -> str:
    return json.dumps({"error": {"code": code, "message": SERVICE_MESSAGE}})


class _Body(httpx2.AsyncByteStream):
    """A response body that records whether it was read and whether it was closed."""

    def __init__(self, text: str) -> None:
        self._content = text.encode()
        self.read = False
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.read = True
        yield self._content

    async def aclose(self) -> None:
        self.closed = True


class _StalledBody(_Body):
    """A JSON error body that sends its first bytes and then never finishes."""

    def __init__(self) -> None:
        super().__init__("")
        self.stalled = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.read = True
        yield b'{"error":{"code":"itemNotFound"'
        self.stalled.set()
        await asyncio.Event().wait()


class _Responder:
    """Answers every request with `status`, `headers` and `body`, and records each request."""

    def __init__(self, status: int, headers: Optional[dict[str, str]] = None, body: str = HTML_401) -> None:
        self._status = status
        self._headers = {"content-type": "text/html", **(headers or {})}
        self.body = _Body(body)
        self.calls: List[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(request)
        return httpx2.Response(self._status, headers=self._headers, stream=self.body)

    @property
    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler))


async def _download_error(
    responder: _Responder, url: str = DOWNLOAD_URL, *, prior_fetch_succeeded: bool = False, token: bool = True
) -> Exception:
    """Download `url` from `responder`, with a SharePoint token unless `token` is false, and return its error."""
    with pytest.raises(Exception) as err:
        async with open_file_stream(
            _target("file-tenant", url),
            client=responder.client,
            sharepoint_credential=_credential() if token else SharePointCredential(token=AsyncMock(), kind="none"),
            prior_fetch_succeeded=prior_fetch_succeeded,
        ):
            pass
    return err.value


def _download_span(tracer: RecordingTracer) -> RecordingSpan:
    assert tracer.spans[0].name == APP_SPAN_NAMES.files_download
    return tracer.spans[0]


class TestSharePointToken:
    async def test_sends_the_bots_app_only_token_scoped_to_the_urls_origin_in_the_attachments_tenant(self, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        rec = _Recorder()
        token = AsyncMock(return_value=SP_TOKEN)
        credential = SharePointCredential(token=token, conversation_tenant_id="conversation-tenant")

        async with open_file_stream(_target("file-tenant"), client=rec.client, sharepoint_credential=credential):
            pass

        token.assert_awaited_once_with(SCOPE, "file-tenant")
        assert [str(call.url) for call in rec.calls] == [DOWNLOAD_URL]
        assert rec.auth_of(0) == SENT
        assert f"sending an app-only SharePoint token for '{SCOPE}'" in caplog.messages

    @pytest.mark.parametrize(
        "download_url,scope",
        [
            ("https://Contoso.SharePoint.com:443/personal/a/file.txt", "https://contoso.sharepoint.com/.default"),
            ("https://contoso.sharepoint.com:8443/personal/a/file.txt", "https://contoso.sharepoint.com:8443/.default"),
        ],
    )
    async def test_scopes_the_token_to_the_urls_origin(self, download_url: str, scope: str):
        rec = _Recorder()
        token = AsyncMock(return_value=SP_TOKEN)

        async with open_file_stream(
            _target("file-tenant", download_url), client=rec.client, sharepoint_credential=SharePointCredential(token)
        ):
            pass

        token.assert_awaited_once_with(scope, "file-tenant")

    async def test_records_the_acquisition_as_an_app_only_auth_outbound_client_span_inside_the_downloads_span(
        self, tracer, recorded_exceptions
    ):
        rec = _Recorder()
        credential = SharePointCredential(token=AsyncMock(return_value=SP_TOKEN), kind="certificate")

        async with open_file_stream(_target("file-tenant"), client=rec.client, sharepoint_credential=credential):
            pass

        span = _auth_outbound(tracer)
        assert span.options == {
            "kind": SpanKind.CLIENT,
            "attributes": {
                "auth.flow": "app_only",
                "auth.credential.use": "sharepoint",
                "auth.credential.kind": "certificate",
                "auth.scope": SCOPE,
                "auth.tenant.source": "attachment",
            },
            "record_exception": False,
            "set_status_on_exception": False,
        }
        assert span.attributes == {"auth.token.result": "acquired"}
        assert recorded_exceptions == []

    @pytest.mark.parametrize("tenant_id", [None, ""])
    async def test_uses_the_conversation_tenant_when_the_attachment_has_none(self, tenant_id, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        rec = _Recorder()
        token = AsyncMock(return_value=SP_TOKEN)
        credential = SharePointCredential(token=token, conversation_tenant_id="conversation-tenant")

        async with open_file_stream(_target(tenant_id), client=rec.client, sharepoint_credential=credential):
            pass

        token.assert_awaited_once_with(SCOPE, "conversation-tenant")
        assert rec.auth_of(0) == SENT
        assert (
            "no tenantId on the file attachment; using the conversation tenant 'conversation-tenant'" in caplog.messages
        )

    async def test_sends_a_pre_authorized_url_without_a_token_when_no_tenant_is_known(self, tracer, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        rec = _Recorder()
        token = AsyncMock(return_value=SP_TOKEN)

        async with open_file_stream(
            _target(None, PRE_AUTHORIZED_URL), client=rec.client, sharepoint_credential=SharePointCredential(token)
        ):
            pass

        token.assert_not_awaited()
        assert [span.name for span in tracer.spans] == [APP_SPAN_NAMES.files_download]
        assert [str(call.url) for call in rec.calls] == [PRE_AUTHORIZED_URL]
        assert rec.auth_of(0) is None
        assert (
            "no tenantId on the file attachment or the conversation, so no SharePoint token was requested"
            in caplog.messages
        )
        assert NO_TOKEN_DEBUG in caplog.messages

    async def test_sends_a_pre_authorized_url_without_a_token_when_acquisition_fails(
        self, tracer, recorded_exceptions, caplog
    ):
        # As it does for a bot with no service principal in the tenant.
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        rec = _Recorder()
        failure = Exception("AADSTS7000229: The client application is missing service principal in the tenant.")
        credential = SharePointCredential(token=AsyncMock(side_effect=failure))

        async with open_file_stream(
            _target("file-tenant", PRE_AUTHORIZED_URL), client=rec.client, sharepoint_credential=credential
        ) as opened:
            assert opened.source_url == PRE_AUTHORIZED_URL

        assert len(rec.calls) == 1
        assert rec.auth_of(0) is None
        # The token manager warns once; each download only logs at debug.
        assert (LOGGER, logging.DEBUG, f"could not acquire a SharePoint token: {failure}") in caplog.record_tuples
        assert NO_TOKEN_DEBUG in caplog.messages
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
        span = _auth_outbound(tracer)
        assert span.attributes == {"auth.token.result": "failed", "auth.error.code": "AADSTS7000229"}
        assert recorded_exceptions == [(span, failure)]

    @pytest.mark.parametrize("value", [None, ""])
    async def test_sends_a_pre_authorized_url_without_a_token_when_the_provider_returns_none(self, value, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        rec = _Recorder()

        async with open_file_stream(
            _target("file-tenant", PRE_AUTHORIZED_URL), client=rec.client, sharepoint_credential=_credential(value)
        ):
            pass

        assert len(rec.calls) == 1
        assert rec.auth_of(0) is None
        assert "no SharePoint token was returned" in caplog.messages
        assert NO_TOKEN_DEBUG in caplog.messages

    async def test_sends_a_pre_authorized_url_without_a_token_issued_for_a_client_secret(
        self, tracer, recorded_exceptions, caplog
    ):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        rec = _Recorder()
        credential = SharePointCredential(token=AsyncMock(side_effect=ClientSecretSharePointTokenError()))

        async with open_file_stream(
            _target("file-tenant", PRE_AUTHORIZED_URL), client=rec.client, sharepoint_credential=credential
        ):
            pass

        assert [str(call.url) for call in rec.calls] == [PRE_AUTHORIZED_URL]
        assert rec.auth_of(0) is None
        assert "the SharePoint token was issued for a client secret, so it isn't sent" in caplog.messages
        # The token manager warns once; each download only logs at debug.
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert _auth_outbound(tracer).attributes == {"auth.token.result": "none"}
        assert recorded_exceptions == []
        assert _download_span(tracer).attributes["files.download.no_token_reason"] == "client_secret_token"

    async def test_sends_a_pre_authorized_url_without_a_token_when_the_bot_has_no_sharepoint_credential(self):
        rec = _Recorder()

        async with open_file_stream(_target("file-tenant", PRE_AUTHORIZED_URL), client=rec.client):
            pass

        assert [str(call.url) for call in rec.calls] == [PRE_AUTHORIZED_URL]
        assert rec.auth_of(0) is None

    async def test_sends_a_pre_authorized_url_whose_parameter_is_in_another_case_without_a_token(self, tracer):
        rec = _Recorder()
        url = f"{DOWNLOAD_URL}&TempAuth=not-a-real-tempauth"

        async with open_file_stream(_target("file-tenant", url), client=rec.client):
            pass

        assert [str(call.url) for call in rec.calls] == [url]
        assert rec.auth_of(0) is None
        attributes = _download_span(tracer).attributes
        assert (attributes["files.download.url.pre_authorized"], attributes["files.download.stopped"]) == (True, False)

    async def test_does_not_send_the_request_when_cancelled_while_the_token_is_acquired(self):
        rec = _Recorder()
        started = asyncio.Event()

        async def token(scope: str, tenant_id: str) -> Optional[str]:
            started.set()
            await asyncio.Event().wait()
            return SP_TOKEN

        async def download() -> None:
            async with open_file_stream(
                _target("file-tenant"), client=rec.client, sharepoint_credential=SharePointCredential(token)
            ):
                pass

        task = asyncio.create_task(download())
        await started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert rec.calls == []

    @pytest.mark.parametrize("status", [401, 403])
    async def test_raises_file_url_expired_without_retrying_even_though_a_token_was_sent(self, status: int):
        rec = _Recorder(status)
        target = _target("file-tenant", _url_expiring_in(-HOUR))

        with pytest.raises(FileUrlExpiredError) as err:
            async with open_file_stream(target, client=rec.client, sharepoint_credential=_credential()):
                pass

        assert err.value.reason == "first_fetch"
        assert len(rec.calls) == 1
        assert rec.auth_of(0) == SENT


class TestAUrlThatIsntPreAuthorizedWithNoToken:
    """Only a pre-authorized URL is sent without a SharePoint token. Any other is stopped before the request."""

    @pytest.mark.parametrize(
        "make_credential,tenant_id,reason,fails",
        [
            pytest.param(lambda failure: None, "file-tenant", "agentic_identity", False, id="an agentic turn"),
            pytest.param(lambda failure: None, "file-tenant", "no_credential", False, id="no credential is given"),
            pytest.param(
                lambda failure: SharePointCredential(token=AsyncMock(return_value=SP_TOKEN), kind="none"),
                "file-tenant",
                "no_credential",
                False,
                id="the SharePoint credential is none",
            ),
            pytest.param(
                lambda failure: SharePointCredential(token=AsyncMock(return_value=SP_TOKEN)),
                None,
                "no_tenant",
                False,
                id="neither the attachment nor the conversation has a tenant",
            ),
            pytest.param(
                lambda failure: SharePointCredential(token=AsyncMock(side_effect=failure)),
                "file-tenant",
                "credential_failed",
                True,
                id="the token request fails",
            ),
            pytest.param(
                lambda failure: SharePointCredential(token=AsyncMock(return_value=None)),
                "file-tenant",
                "credential_failed",
                False,
                id="the token request returns nothing",
            ),
            pytest.param(
                lambda failure: SharePointCredential(token=AsyncMock(side_effect=ClientSecretSharePointTokenError())),
                "file-tenant",
                "client_secret_token",
                False,
                id="the token was issued for a client secret",
            ),
        ],
    )
    async def test_is_stopped_without_a_request_when(self, make_credential, tenant_id, reason, fails):
        rec = _Recorder()
        failure = Exception("AADSTS7000229: The client application is missing service principal in the tenant.")

        with pytest.raises(FileSharePointTokenError) as err:
            async with open_file_stream(
                _target(tenant_id),
                client=rec.client,
                sharepoint_credential=make_credential(failure),
                agentic_turn=reason == "agentic_identity",
            ):
                pass

        assert err.value.reason == reason
        assert err.value.__cause__ is (failure if fails else None)
        assert rec.calls == []

    async def test_is_stopped_with_a_file_error_off_teams(self, tracer):
        rec = _Recorder()

        with pytest.raises(FileError) as err:
            async with open_file_stream(_target("file-tenant"), client=rec.client, teams_turn=False):
                pass

        assert rec.calls == []
        # Not a problem with the bot's credential, so not `FileSharePointTokenError`.
        assert type(err.value) is FileError
        assert str(err.value) == (
            "cannot download file: the turn isn't from Teams, so the bot's SharePoint token wasn't sent, and only "
            "pre-authorized download URLs are fetched without one. No request was sent. On any other channel the "
            "sender controls the attachment, so the bot's token could be sent to any SharePoint file the bot can read."
        )
        attributes = _download_span(tracer).attributes
        assert attributes["files.download.no_token_reason"] == "not_teams"
        assert (attributes["files.download.token"], attributes["files.download.stopped"]) == ("not_sent", True)

    async def test_is_stopped_without_a_request_when_the_url_cant_be_parsed(self):
        rec = _Recorder()

        with pytest.raises(FileSharePointTokenError) as err:
            async with open_file_stream(
                _target("file-tenant", "https://[bad/x"),
                client=rec.client,
                sharepoint_credential=SharePointCredential(token=AsyncMock(), kind="none"),
            ):
                pass

        assert err.value.reason == "no_credential"
        assert rec.calls == []

    @pytest.mark.parametrize(
        "credential,expected",
        [
            pytest.param(
                SharePointCredential(token=AsyncMock(), kind="none"),
                "cannot download file: the bot has no credential for file downloads, and only "
                "pre-authorized download URLs are fetched without a SharePoint token, so no request was sent. "
                "SharePoint doesn't support tokens issued for a client secret for file downloads. Configure a "
                "certificate, a federated identity credential or a managed identity for the bot.",
                id="no credential",
            ),
            pytest.param(
                None,
                "cannot download file: this turn is from an agentic identity, which never sends the bot's SharePoint "
                "token, and only pre-authorized download URLs are fetched without one, so no request was sent.",
                id="an agentic turn",
            ),
        ],
    )
    async def test_says_why_theres_no_token_and_what_to_configure_never_the_url_or_the_tenant(
        self, credential, expected
    ):
        rec = _Recorder()

        with pytest.raises(FileSharePointTokenError) as err:
            async with open_file_stream(
                _target("file-tenant"),
                client=rec.client,
                sharepoint_credential=credential,
                agentic_turn=credential is None,
            ):
                pass

        message = str(err.value)
        assert message == expected
        assert "contoso" not in message
        assert "file-tenant" not in message

    async def test_keeps_the_exception_the_caller_was_handling_as_its_context(self):
        # The stop isn't chained to anything when there was no failure, so it shouldn't hide what the caller was
        # already handling either.
        rec = _Recorder()
        handled = ValueError("the caller's own error")

        with pytest.raises(FileSharePointTokenError) as err:
            try:
                raise handled
            except ValueError:
                async with open_file_stream(_target("file-tenant"), client=rec.client):
                    pass

        assert err.value.__cause__ is None
        assert err.value.__context__ is handled
        assert not err.value.__suppress_context__

    async def test_is_stopped_when_the_pre_authorized_parameter_is_in_its_path_rather_than_its_query(self):
        rec = _Recorder()
        url = "https://contoso.sharepoint.com/personal/a/tempauth=abc/file.txt"

        with pytest.raises(FileSharePointTokenError):
            async with open_file_stream(_target("file-tenant", url), client=rec.client):
                pass

        assert rec.calls == []


class TestAStatusThatIsntASuccess:
    """
    A `401` or `403` is told apart by the URL's expiry: passed is `FileUrlExpiredError`. With a
    token sent, not yet passed or unreadable is SharePoint refusing the app, a `FileAccessError`. With no token sent,
    only a grant that hasn't passed is a `FileAccessError`. Every other status is a `FileDownloadError`.
    """

    @pytest.mark.parametrize(
        "status,seconds",
        [
            pytest.param(401, HOUR, id="401, an hour away"),
            pytest.param(403, HOUR, id="403, an hour away"),
        ],
    )
    async def test_is_refused_when_the_url_hasnt_expired(self, tracer, status: int, seconds: int):
        responder = _Responder(status)

        error = await _download_error(responder, _url_expiring_in(seconds))

        assert type(error) is FileAccessError
        assert (error.status, error.actor, error.error_code, error.details) == (status, "app", None, None)
        assert str(error) == (
            f"cannot download file: SharePoint refused the request as the app (status {status}). The download URL "
            "hasn't expired, so sending the file again likely won't help."
        )
        assert len(responder.calls) == 1
        assert responder.calls[0].headers.get("Authorization") == SENT
        # SharePoint's HTML carries no code, so it's closed unread.
        assert (responder.body.read, responder.body.closed) == (False, True)
        attributes = _download_span(tracer).attributes
        assert attributes["files.download.url.expired"] == "false"
        assert attributes["files.download.error_reason"] == "refused"
        assert "files.download.error_code" not in attributes

    @pytest.mark.parametrize(
        "seconds", [pytest.param(-HOUR, id="an hour ago"), pytest.param(-MINUTE, id="a minute ago")]
    )
    async def test_is_expired_when_the_url_has_expired(self, tracer, seconds: int):
        responder = _Responder(401)

        error = await _download_error(responder, _url_expiring_in(seconds))

        assert isinstance(error, FileUrlExpiredError)
        assert error.reason == "first_fetch"
        assert len(responder.calls) == 1
        attributes = _download_span(tracer).attributes
        assert attributes["files.download.url.expired"] == "true"
        assert attributes["files.download.error_reason"] == "expired"

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param(DOWNLOAD_URL, id="no expiry"),
            pytest.param(f"{DOWNLOAD_URL}&tempauth=not.a.real.grant", id="an expiry that can't be read"),
        ],
    )
    async def test_is_refused_rather_than_expired_when_the_urls_expiry_cant_be_read(self, tracer, url: str):
        error = await _download_error(_Responder(403), url)

        assert type(error) is FileAccessError
        assert (error.status, error.actor) == (403, "app")
        assert str(error) == (
            "cannot download file: SharePoint refused the request as the app (status 403). The download URL's expiry "
            "couldn't be read, so it isn't known to have expired. If the file wasn't sent recently, it may have to be "
            "sent again."
        )
        attributes = _download_span(tracer).attributes
        assert attributes["files.download.url.expired"] == "unknown"
        assert attributes["files.download.error_reason"] == "refused"

    @pytest.mark.parametrize(
        "status,url,error_type,expired,reason",
        [
            pytest.param(401, _url_expiring_in(-HOUR), FileUrlExpiredError, "true", "expired", id="401, expired"),
            pytest.param(
                403,
                _url_expiring_in(HOUR),
                FileAccessError,
                "false",
                "refused",
                id="403, an hour away",
            ),
            pytest.param(401, _url_expiring_in(HOUR), FileAccessError, "false", "refused", id="401, an hour away"),
            pytest.param(403, PRE_AUTHORIZED_URL, FileAccessError, "unknown", "refused", id="403, no readable expiry"),
        ],
    )
    async def test_reads_a_pre_authorized_urls_own_expiry(
        self, tracer, status: int, url: str, error_type: type[Exception], expired: str, reason: str
    ):
        error = await _download_error(_Responder(status), url)

        assert type(error) is error_type
        attributes = _download_span(tracer).attributes
        assert attributes["files.download.url.pre_authorized"] is True
        assert attributes["files.download.url.expired"] == expired
        assert attributes["files.download.error_reason"] == reason

    @pytest.mark.parametrize(
        "url,error_type,expired,reason",
        [
            pytest.param(_url_expiring_in(-HOUR), FileUrlExpiredError, "true", "expired", id="expired"),
            pytest.param(PRE_AUTHORIZED_URL, FileUrlExpiredError, "unknown", "expired", id="no readable expiry"),
            pytest.param(_url_expiring_in(HOUR), FileAccessError, "false", "refused", id="an hour away"),
        ],
    )
    @pytest.mark.parametrize("status", [401, 403])
    async def test_is_expired_unless_the_grant_is_still_valid_when_no_token_was_sent(
        self, tracer, status: int, url: str, error_type: type[Exception], expired: str, reason: str
    ):
        responder = _Responder(status)

        error = await _download_error(responder, url, token=False)

        assert type(error) is error_type
        assert responder.calls[0].headers.get("Authorization") is None
        attributes = _download_span(tracer).attributes
        assert attributes["files.download.url.expired"] == expired
        assert attributes["files.download.error_reason"] == reason

    async def test_keeps_the_reread_reason_for_an_expired_url(self):
        error = await _download_error(_Responder(401), _url_expiring_in(-HOUR), prior_fetch_succeeded=True)

        assert isinstance(error, FileUrlExpiredError)
        assert error.reason == "reread"

    @pytest.mark.parametrize(
        "status,retry_after,reason",
        [
            (404, None, "not_found"),
            (404, "30", "not_found"),
            (429, None, "throttled"),
            (429, "30", "throttled"),
            (503, "30", "throttled"),
            (503, "Wed, 11 Nov 2026 12:00:00 GMT", "throttled"),
            (503, None, "failed"),
            (500, None, "failed"),
            (502, "30", "failed"),
            (400, None, "failed"),
            (409, None, "failed"),
        ],
    )
    async def test_carries_the_status_and_retry_after(self, tracer, status: int, retry_after: Optional[str], reason):
        responder = _Responder(status, {"retry-after": retry_after} if retry_after else None)

        error = await _download_error(responder, _url_expiring_in(HOUR))

        assert isinstance(error, FileDownloadError)
        # Still the RuntimeError the release raised for these statuses, and still not a `FileError`.
        assert isinstance(error, RuntimeError) and not isinstance(error, FileError)
        assert (error.reason, error.status, error.retry_after, error.error_code) == (reason, status, retry_after, None)
        assert len(responder.calls) == 1
        assert (responder.body.read, responder.body.closed) == (False, True)
        attributes = _download_span(tracer).attributes
        assert attributes["http.response.status_code"] == status
        assert attributes["files.download.error_reason"] == reason
        # The URL's expiry is read only after a 401 or 403.
        assert "files.download.url.expired" not in attributes

    async def test_says_when_to_retry_a_throttled_request(self):
        error = await _download_error(_Responder(429, {"retry-after": "30"}))

        assert str(error) == "cannot download file: the request was throttled (status 429). Retry after 30 seconds."

    @pytest.mark.parametrize(
        "status,content_type,code,error_type",
        [
            (401, "application/json; charset=utf-8", "unauthenticated", FileAccessError),
            (404, "application/json;odata=verbose", "itemNotFound", FileDownloadError),
        ],
    )
    async def test_keeps_sharepoints_error_code_but_not_its_message(
        self, tracer, status, content_type, code, error_type
    ):
        responder = _Responder(status, {"content-type": content_type}, _json_error(code))

        error = await _download_error(responder, _url_expiring_in(HOUR))

        assert type(error) is error_type
        assert error.error_code == code
        assert f"(status {status}, code {code})" in str(error)
        assert SERVICE_MESSAGE not in str(error)
        assert (responder.body.read, responder.body.closed) == (True, True)
        assert _download_span(tracer).attributes["files.download.error_code"] == code

    async def test_reads_no_code_from_json_that_isnt_an_error(self, tracer):
        responder = _Responder(404, {"content-type": "application/json"}, "[1, 2, 3]")

        error = await _download_error(responder)

        assert isinstance(error, FileDownloadError)
        assert error.error_code is None
        assert (
            str(error) == "cannot download file: the file wasn't found (status 404). It may have been deleted or moved."
        )
        assert "files.download.error_code" not in _download_span(tracer).attributes

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param('{"error":{"code":"itemNotFound"', id="isn't valid JSON"),
            pytest.param(
                json.dumps({"error": {"code": "itemNotFound"}, "pad": "x" * 3000}),
                id="runs past the 2048 bytes the SDK reads",
            ),
        ],
    )
    async def test_reads_no_code_and_still_raises_by_the_status_when_a_json_body(self, tracer, body: str):
        responder = _Responder(404, {"content-type": "application/json"}, body)

        error = await _download_error(responder)

        assert isinstance(error, FileDownloadError)
        assert (error.reason, error.status, error.error_code) == ("not_found", 404, None)
        assert responder.body.read
        attributes = _download_span(tracer).attributes
        assert "files.download.error_code" not in attributes
        assert attributes["files.download.error_reason"] == "not_found"

    async def test_stops_waiting_on_a_json_body_that_stalls_and_raises_by_the_status(self, tracer, monkeypatch):
        monkeypatch.setattr("microsoft_teams.apps.files.download._ERROR_BODY_TIMEOUT_SECONDS", 0.05)
        responder = _Responder(404, {"content-type": "application/json"})
        responder.body = _StalledBody()

        error = await asyncio.wait_for(_download_error(responder), 5)

        assert isinstance(error, FileDownloadError)
        assert (error.reason, error.status, error.error_code) == ("not_found", 404, None)
        assert responder.body.closed
        assert _download_span(tracer).attributes["files.download.error_reason"] == "not_found"

    async def test_raises_the_callers_cancellation_while_a_stalled_json_body_is_read(self):
        responder = _Responder(404, {"content-type": "application/json"})
        body = responder.body = _StalledBody()

        task = asyncio.create_task(_download_error(responder))
        await body.stalled.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert body.closed


class TestSharePointTokenAcrossRedirects:
    """
    Storage can answer with a 302 to the host that holds the bytes. httpx2 builds each next request and drops
    `Authorization` when the redirect leaves the origin, so the SharePoint token never reaches another host. These pin
    that rather than trusting it.
    """

    @pytest.mark.parametrize(
        "location",
        [
            "https://files.contoso.sharepoint.com/blob/1",
            "https://contoso.sharepoint.com:8443/blob/1",
            "https://storage.example/blob/1",
        ],
    )
    async def test_drops_the_token_on_a_redirect_to_another_origin(self, location: str):
        rec = _RedirectRecorder(location)

        async with open_file_stream(_target("file-tenant"), client=rec.client, sharepoint_credential=_credential()):
            pass

        assert len(rec.calls) == 2
        assert rec.auth_of(0) == SENT
        assert rec.auth_of(1) is None

    async def test_keeps_the_token_on_a_redirect_that_stays_on_the_same_origin(self):
        # Without this the test above would also pass if the header were dropped on every redirect.
        rec = _RedirectRecorder("https://contoso.sharepoint.com/blob/1")

        async with open_file_stream(_target("file-tenant"), client=rec.client, sharepoint_credential=_credential()):
            pass

        assert len(rec.calls) == 2
        assert rec.auth_of(1) == SENT


class TestATokenThatIsntForSharePoint:
    """The token is requested for the URL's origin, so it's only sent when its audience is SharePoint."""

    GRAPH_URL = "https://graph.microsoft.com/v1.0/me/drive/root/content"

    async def test_isnt_sent_and_the_download_is_stopped_without_a_request(self, tracer, recorded_exceptions, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        rec = _Recorder()
        token = AsyncMock(return_value=_jwt({"aud": "https://graph.microsoft.com"}))

        with pytest.raises(FileError) as err:
            async with open_file_stream(
                _target("file-tenant", self.GRAPH_URL),
                client=rec.client,
                sharepoint_credential=SharePointCredential(token),
            ):
                pass

        token.assert_awaited_once_with("https://graph.microsoft.com/.default", "file-tenant")
        assert rec.calls == []
        # Not a problem with the bot's credential, so not `FileSharePointTokenError`.
        assert type(err.value) is FileError
        assert err.value.__cause__ is None
        assert str(err.value) == (
            "cannot download file: the download URL isn't on SharePoint or OneDrive, so the bot's SharePoint token "
            "wasn't sent, and only pre-authorized download URLs are fetched without one. No request was sent. Teams "
            "file attachments are always on SharePoint or OneDrive, so check where this attachment came from."
        )
        assert "graph.microsoft.com" not in str(err.value)
        auth_span = _auth_outbound(tracer)
        assert auth_span.attributes == {"auth.token.result": "none"}
        # Only the download span records the error. Not having a SharePoint token isn't a failure to get one.
        assert [span for span, *_ in recorded_exceptions] == [_download_span(tracer)]
        attributes = _download_span(tracer).attributes
        assert attributes["files.download.no_token_reason"] == "not_sharepoint"
        assert (attributes["files.download.token"], attributes["files.download.stopped"]) == ("not_sent", True)

    async def test_isnt_sent_with_a_pre_authorized_url_which_is_fetched_without_it(self):
        rec = _Recorder()
        url = f"{self.GRAPH_URL}?tempauth=not-a-real-tempauth"
        token = AsyncMock(return_value=_jwt({"aud": "https://graph.microsoft.com"}))

        async with open_file_stream(
            _target("file-tenant", url), client=rec.client, sharepoint_credential=SharePointCredential(token)
        ):
            pass

        assert [str(call.url) for call in rec.calls] == [url]
        assert rec.auth_of(0) is None

    @pytest.mark.parametrize(
        "audience",
        [
            SHAREPOINT_APP_ID,
            SHAREPOINT_APP_ID.upper(),
            f"{SHAREPOINT_APP_ID}/files.contoso.example@file-tenant",
        ],
    )
    async def test_is_sent_on_any_host_when_its_audience_is_sharepoint(self, audience: str):
        # A host the SDK doesn't know, as a custom domain or another cloud's SharePoint would be.
        rec = _Recorder()
        token = _jwt({"aud": audience})
        url = "https://files.contoso.example/personal/a/_layouts/15/download.aspx?UniqueId=1"

        async with open_file_stream(
            _target("file-tenant", url), client=rec.client, sharepoint_credential=_credential(token)
        ):
            pass

        assert rec.auth_of(0) == f"Bearer {token}"

    @pytest.mark.parametrize("audience", ["https://contoso.sharepoint.com", "https://CONTOSO.sharepoint.com/"])
    async def test_is_sent_when_its_audience_is_a_sharepoint_url(self, audience: str):
        # Entra can set the audience to the URL that was requested instead of SharePoint's app ID.
        rec = _Recorder()
        token = _jwt({"aud": audience})

        async with open_file_stream(
            _target("file-tenant"), client=rec.client, sharepoint_credential=_credential(token)
        ):
            pass

        assert rec.auth_of(0) == f"Bearer {token}"

    @pytest.mark.parametrize(
        "token",
        [
            pytest.param("not-a-jwt", id="not a JWT"),
            pytest.param("e30.!!!.sig", id="claims that can't be decoded"),
            pytest.param(_jwt({"roles": []}), id="no audience"),
            pytest.param("e30.WyJhdWQiXQ.sig", id="claims that aren't an object"),
        ],
    )
    async def test_that_cant_be_read_isnt_sent_and_says_why(self, token: str, tracer, recorded_exceptions):
        rec = _Recorder()

        with pytest.raises(FileSharePointTokenError) as err:
            async with open_file_stream(
                _target("file-tenant"), client=rec.client, sharepoint_credential=_credential(token)
            ):
                pass

        assert rec.calls == []
        assert err.value.reason == "credential_failed"
        assert (
            str(err.value.__cause__)
            == "the SharePoint token couldn't be read, so it couldn't be checked before sending"
        )
        span = _auth_outbound(tracer)
        assert span.attributes == {"auth.token.result": "failed"}
        assert recorded_exceptions[0] == (span, err.value.__cause__)
