"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

import asyncio
import base64
import gc
import ipaddress
import json
import logging
import re
import ssl
import time
import weakref
from typing import AsyncIterator, List, Optional
from unittest.mock import AsyncMock

import httpx2
import pytest
from microsoft_teams.apps.files.download import (
    FileFetchTarget,
    GraphCredential,
    SharePointCredential,
    UnexpectedActivityError,
    collect_stream,
    open_file_stream,
)
from microsoft_teams.apps.files.errors import (
    FileAccessError,
    FileActor,
    FileCredentialError,
    FileDownloadError,
    FileScopeNotSupportedError,
    FileUrlExpiredError,
)
from microsoft_teams.apps.files.graph_share import encode_sharing_url

CONTENT_URL = "https://contoso.sharepoint.com/personal/a/Documents/report.pdf"
# Only a pre-authorized URL is sent without a SharePoint token.
DOWNLOAD_URL = (
    "https://contoso.sharepoint.com/personal/a/_layouts/15/download.aspx?UniqueId=1&tempauth=not-a-real-tempauth"
)


def _jwt(claims: dict) -> str:
    """Build a decodable JWT carrying the given claims. Only the payload segment is ever read."""

    def seg(obj: dict) -> str:
        raw = base64.urlsafe_b64encode(json.dumps(obj).encode()).decode()
        return raw.rstrip("=")

    return f"{seg({'alg': 'RS256'})}.{seg(claims)}.sig"


SHAREPOINT_TOKEN = _jwt({"aud": "00000003-0000-0ff1-ce00-000000000000"})


def _expired_download_url() -> str:
    """A pre-authorized URL whose grant expired an hour ago."""
    claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) - 3600}).encode()).decode().rstrip("=")
    return DOWNLOAD_URL.replace("not-a-real-tempauth", f"x.{claims}.x")


APP_JWT = _jwt({"roles": ["Files.Read.All"]})
AGENTIC_JWT = _jwt({"scp": "profile openid Files.Read.All"})


class _Recorder:
    """Records every request the dispatcher makes, so a route's request count is observable rather than inferred."""

    def __init__(self, statuses: List[int], error_body: Optional[str] = None) -> None:
        self._statuses = statuses
        self._error_body = error_body
        self._i = 0
        self.calls: List[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(request)
        status = self._statuses[min(self._i, len(self._statuses) - 1)]
        self._i += 1
        if status == 200:
            return httpx2.Response(200, content=b"bytes", headers={"content-type": "application/pdf"})
        if self._error_body is not None:
            return httpx2.Response(status, content=self._error_body.encode())
        return httpx2.Response(status, json={"error": {"code": "err"}})

    @property
    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler))

    def client_with(self, **kwargs: object) -> httpx2.AsyncClient:
        """A client carrying extra configuration, so a test can prove the SDK strips what the client would add."""
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler), **kwargs)  # type: ignore[arg-type]

    def auth_of(self, index: int) -> Optional[str]:
        return self.calls[index].headers.get("Authorization")


def _resolve_to(token: Optional[str]):
    async def resolve() -> Optional[str]:
        return token

    return resolve


def _credential(actor: FileActor = "app", token: Optional[str] = APP_JWT) -> GraphCredential:
    async def resolve() -> Optional[str]:
        return token

    return GraphCredential(actor=actor, token=resolve)


def _target(**over) -> FileFetchTarget:
    return FileFetchTarget(scope=over.pop("scope", "personal"), **over)


class TestGraphSharePath:
    @pytest.mark.asyncio
    async def test_resolves_bytes_through_shares_when_no_download_url_is_present(self):
        rec = _Recorder([200])

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", AGENTIC_JWT)
        ) as opened:
            assert opened.content_type == "application/pdf"

        assert len(rec.calls) == 1
        assert f"/shares/{encode_sharing_url(CONTENT_URL)}/driveItem/content" in str(rec.calls[0].url)

    @pytest.mark.asyncio
    async def test_never_sends_the_graph_token_to_the_download_url(self):
        # This URL points at file storage, so the Graph token must not ride along.
        rec = _Recorder([200])

        async with open_file_stream(
            _target(download_url=DOWNLOAD_URL, content_url=CONTENT_URL), client=rec.client, credential=_credential()
        ):
            pass

        assert str(rec.calls[0].url) == DOWNLOAD_URL
        assert rec.auth_of(0) is None

    @pytest.mark.asyncio
    async def test_uses_the_agentic_credential_when_one_is_supplied(self):
        rec = _Recorder([200])

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", AGENTIC_JWT)
        ):
            pass

        assert rec.auth_of(0) == f"Bearer {AGENTIC_JWT}"

    @pytest.mark.asyncio
    async def test_carries_the_acquisition_failure_as_details_when_the_credential_raises(self):
        # An acquisition that raised and an identity with no permissions both arrive here as "no token", but the
        # fixes differ: one is a transient or configuration fault, the other is a consent problem. The canned
        # guidance names consent, so without the cause a transient Entra failure reads as a permissions problem.
        rec = _Recorder([200])

        async def raises() -> Optional[str]:
            raise RuntimeError("AADSTS7000215: Invalid client secret provided.")

        throwing = GraphCredential(actor="agentic_user", token=raises)

        with pytest.raises(FileCredentialError) as err:
            async with open_file_stream(_target(content_url=CONTENT_URL), client=rec.client, credential=throwing):
                pass

        assert err.value.actor == "agentic_user"
        assert err.value.cause == "AADSTS7000215: Invalid client secret provided."
        assert str(err.value) == (
            "cannot fetch file bytes through Graph: the agentic user's token could not be acquired "
            "(AADSTS7000215: Invalid client secret provided.)"
        )
        assert (err.value.__cause__, err.value.__context__) == (None, None)
        assert len(rec.calls) == 0

    @pytest.mark.asyncio
    async def test_says_the_token_could_not_be_acquired_when_the_failure_has_no_message(self):
        rec = _Recorder([200])

        async def times_out() -> Optional[str]:
            raise TimeoutError()

        with pytest.raises(FileCredentialError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL),
                client=rec.client,
                credential=GraphCredential(actor="agentic_user", token=times_out),
            ):
                pass

        assert str(err.value) == "cannot fetch file bytes through Graph: the agentic user's token could not be acquired"
        assert len(rec.calls) == 0

    @pytest.mark.asyncio
    async def test_reports_an_unexpected_activity_before_a_token_that_could_not_be_acquired(self):
        rec = _Recorder([200])

        async def unexpected() -> Optional[str]:
            raise UnexpectedActivityError("agentic user recipient has no agentic user ID")

        with pytest.raises(FileCredentialError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL),
                client=rec.client,
                credential=GraphCredential(actor="agentic_user", token=unexpected),
            ):
                pass

        assert str(err.value) == (
            "cannot fetch file bytes through Graph: unexpected activity: agentic user recipient has no agentic user ID"
        )
        assert len(rec.calls) == 0

    @pytest.mark.asyncio
    async def test_reports_no_graph_credential_for_a_token_with_no_roles_or_scopes(self):
        # Verified against real Graph: such a token returns 401 generalException, indistinguishable on the wire from
        # a genuine denial but with a completely different fix.
        rec = _Recorder([200])
        roleless = _jwt({"aud": "https://graph.microsoft.com", "roles": []})

        with pytest.raises(FileCredentialError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", roleless)
            ):
                pass

        assert err.value.actor == "agentic_user"
        assert "no usable Graph permissions" in str(err.value)
        assert err.value.cause is None
        assert len(rec.calls) == 0

    @pytest.mark.asyncio
    async def test_reports_no_graph_credential_for_a_token_whose_scopes_are_all_non_file(self):
        # The case `.default` creates and an emptiness check misses. A blueprint consented to unrelated Graph
        # permissions returns a POPULATED scp with nothing file-capable in it, so "carries any permission at all"
        # passes and the developer gets a late 403 that is indistinguishable from "not shared with you".
        rec = _Recorder([200])
        unrelated = _jwt({"scp": "profile openid email Mail.Send Chat.ReadWrite User.Read.All"})

        with pytest.raises(FileCredentialError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL),
                client=rec.client,
                credential=_credential("agentic_user", unrelated),
            ):
                pass

        assert err.value.actor == "agentic_user"
        assert len(rec.calls) == 0

    @pytest.mark.asyncio
    async def test_proceeds_when_a_delegated_token_carries_a_file_capable_scope(self):
        # The shape the live blueprint issues: `.default` returns eleven scopes, of which only
        # Files.ReadWrite.All and Sites.Read.All are file-capable.
        rec = _Recorder([200])
        capable = _jwt({"scp": "profile openid email Mail.Send Files.ReadWrite.All Sites.Read.All"})

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", capable)
        ):
            pass

        assert len(rec.calls) == 1

    @pytest.mark.asyncio
    async def test_leaves_an_app_with_unrelated_graph_consent_on_its_existing_expiry_error(self):
        # The regression this guards: every app now carries an app credential, so merely resolving a token is not
        # evidence the app opted into file access. A bot that consented to, say, User.Read.All for its own reasons
        # must not be pulled onto the Graph path and handed a different error type than it has always seen.
        rec = _Recorder([401])
        unrelated = _credential(token=_jwt({"roles": ["User.Read.All"]}))

        with pytest.raises(FileUrlExpiredError):
            async with open_file_stream(
                _target(download_url=_expired_download_url(), content_url=CONTENT_URL),
                client=rec.client,
                credential=unrelated,
            ):
                pass

        # One call, not two: nothing is attempted after the URL lapses.
        assert len(rec.calls) == 1

    @pytest.mark.asyncio
    async def test_keeps_what_the_service_actually_said_on_a_denial(self):
        # A `403` covers an unconsented scope, a never-shared file and a missing drive item alike,
        # because the SDK cannot tell them apart. The service can, and says so in prose, so dropping
        # that text would destroy the only signal that distinguishes them.
        rec = _Recorder(
            [403],
            error_body='{"error":{"code":"accessDenied","message":"The caller does not have permission"}}',
        )

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        assert err.value.status == 403
        assert err.value.details == "accessDenied: The caller does not have permission"
        assert "service said: accessDenied: The caller does not have permission" in str(err.value)

    @pytest.mark.asyncio
    async def test_falls_back_to_raw_text_when_the_service_does_not_reply_with_a_graph_envelope(self):
        # A 401 can come from the edge as HTML rather than Graph JSON, so the parser must not assume an envelope.
        rec = _Recorder([401], error_body="<html><body>Access Denied</body></html>")

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        assert err.value.details == "<html><body>Access Denied</body></html>"

    @pytest.mark.asyncio
    async def test_points_each_actor_at_the_remedy_that_actually_applies_to_it(self):
        # An agentic user gets Graph scopes from inheritable permissions or a direct grant, so its error links the docs.
        rec = _Recorder([200])

        with pytest.raises(FileCredentialError) as agentic_err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL),
                client=rec.client,
                credential=_credential("agentic_user", None),
            ):
                pass

        assert "learn.microsoft.com/entra/agent-id" in str(agentic_err.value)

    @pytest.mark.asyncio
    async def test_fails_open_on_a_token_that_is_not_a_decodable_jwt(self):
        # An unexpected token shape must not block a fetch that might have worked.
        rec = _Recorder([200])

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", "not-a-jwt")
        ):
            pass

        assert len(rec.calls) == 1

    @pytest.mark.asyncio
    async def test_maps_403_to_an_access_failure_naming_the_actor(self):
        rec = _Recorder([403])

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        assert err.value.status == 403
        assert err.value.actor == "agentic_user"

    @pytest.mark.asyncio
    async def test_carries_the_service_message_on_a_status_other_than_401_or_403(self):
        # An identity with no provisioned drive is the case that makes this matter, because Graph answers the drive
        # lookup rather than the sharing token and the message is the only tell.
        rec = _Recorder(
            [404],
            error_body='{"error": {"code": "ResourceNotFound", "message": "Unable to retrieve user\'s mysite URL."}}',
        )

        with pytest.raises(FileDownloadError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        assert (err.value.reason, err.value.status, err.value.error_code) == ("not_found", 404, "ResourceNotFound")
        assert err.value.details == "ResourceNotFound: Unable to retrieve user's mysite URL."
        assert str(err.value).endswith("(service said: ResourceNotFound: Unable to retrieve user's mysite URL.)")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status,retry_after,reason",
        [
            (404, None, "not_found"),
            (429, None, "throttled"),
            (503, "30", "throttled"),
            (503, None, "failed"),
            (500, None, "failed"),
            (400, None, "failed"),
            (409, None, "failed"),
        ],
    )
    async def test_raises_file_download_error_for_a_status_other_than_401_or_403(
        self, status: int, retry_after: Optional[str], reason: str
    ):
        def respond(request: httpx2.Request) -> httpx2.Response:
            headers = {"retry-after": retry_after} if retry_after else {}
            return httpx2.Response(
                status, json={"error": {"code": "someCode", "message": "Graph said so."}}, headers=headers
            )

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

        with pytest.raises(FileDownloadError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        error = err.value
        assert (error.reason, error.status, error.error_code, error.retry_after) == (
            reason,
            status,
            "someCode",
            retry_after,
        )
        assert error.details == "someCode: Graph said so."

    @pytest.mark.asyncio
    async def test_reads_the_code_and_the_details_from_an_error_body_that_can_be_read_once(self):
        async def body() -> AsyncIterator[bytes]:
            yield b'{"error": {"code": "itemNotFound", "message": "The item is gone."}}'

        def respond(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(404, headers={"content-type": "application/json"}, content=body())

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

        with pytest.raises(FileDownloadError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        assert (err.value.error_code, err.value.details) == ("itemNotFound", "itemNotFound: The item is gone.")

    @pytest.mark.asyncio
    async def test_keeps_a_non_json_error_body_as_the_details_with_no_error_code(self):
        rec = _Recorder([502], error_body="Bad gateway")

        with pytest.raises(FileDownloadError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        assert (err.value.reason, err.value.status, err.value.details) == ("failed", 502, "Bad gateway")
        assert err.value.error_code is None


class TestGraphRouteOutsidePersonalScope:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["groupChat", "channel"])
    async def test_opens_for_an_agentic_user_in_group_chat_and_channel_as_one_shares_read_carrying_the_agent_token(
        self, scope: str
    ):
        rec = _Recorder([200])

        async with open_file_stream(
            _target(scope=scope, content_url=CONTENT_URL),
            client=rec.client,
            credential=_credential("agentic_user", AGENTIC_JWT),
        ) as opened:
            assert opened.content_type == "application/pdf"

        assert len(rec.calls) == 1
        assert f"/shares/{encode_sharing_url(CONTENT_URL)}/driveItem/content" in str(rec.calls[0].url)
        assert AGENTIC_JWT in str(rec.auth_of(0))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["groupChat", "channel"])
    async def test_stays_closed_to_an_app_credential_before_any_request(self, scope: str):
        rec = _Recorder([200])

        with pytest.raises(FileScopeNotSupportedError) as err:
            async with open_file_stream(
                _target(scope=scope, content_url=CONTENT_URL), client=rec.client, credential=_credential("app", APP_JWT)
            ):
                pass

        assert err.value.scope == scope
        assert len(rec.calls) == 0

    @pytest.mark.asyncio
    async def test_reports_the_scope_not_a_missing_credential_when_no_credential_exists(self):
        rec = _Recorder([200])

        with pytest.raises(FileScopeNotSupportedError):
            async with open_file_stream(_target(scope="groupChat", content_url=CONTENT_URL), client=rec.client):
                pass

        assert len(rec.calls) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("content_url", [CONTENT_URL, None])
    async def test_stays_closed_in_a_scope_it_does_not_recognize_even_for_an_agentic_user(
        self, content_url: Optional[str]
    ):
        rec = _Recorder([200])

        with pytest.raises(FileScopeNotSupportedError) as err:
            async with open_file_stream(
                _target(scope="meeting", content_url=content_url),
                client=rec.client,
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert err.value.scope == "meeting"
        assert len(rec.calls) == 0


class TestExpiredUrl:
    @pytest.mark.asyncio
    async def test_an_expired_url_is_terminal(self):
        rec = _Recorder([401])

        with pytest.raises(FileUrlExpiredError):
            async with open_file_stream(
                _target(download_url=_expired_download_url()), client=rec.client, credential=_credential()
            ):
                pass

    @pytest.mark.asyncio
    async def test_raises_file_url_expired_when_the_app_never_adopted_graph(self):
        # The realistic shape of an existing bot: it has credentials and a content_url. What it lacks is a consented
        # Graph permission. Reporting access-denied would name a consent
        # this app never asked for and stop matching any existing `except FileUrlExpiredError`.
        rec = _Recorder([401])

        with pytest.raises(FileUrlExpiredError):
            async with open_file_stream(
                _target(download_url=_expired_download_url(), content_url=CONTENT_URL),
                client=rec.client,
                credential=_credential(token=None),
            ):
                pass

        assert len(rec.calls) == 1

    @pytest.mark.asyncio
    async def test_raises_file_url_expired_when_acquiring_the_token_fails_outright(self):
        # An Entra or network failure during acquisition must not overwrite the more specific error the caller
        # already holds.
        rec = _Recorder([401])
        broken = AsyncMock(side_effect=RuntimeError("AADSTS50034: tenant unreachable"))

        with pytest.raises(FileUrlExpiredError):
            async with open_file_stream(
                _target(download_url=_expired_download_url(), content_url=CONTENT_URL),
                client=rec.client,
                sharepoint_credential=SharePointCredential(token=broken, conversation_tenant_id="tenant-1"),
            ):
                pass

        broken.assert_awaited_once()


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

    def client(self, **kwargs: object) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler), **kwargs)  # type: ignore[arg-type]

    def auth_of(self, index: int) -> Optional[str]:
        return self.calls[index].headers.get("Authorization")


class _AlwaysRedirectRecorder:
    """Serves a 302 to a fresh https location on every call, recording each hop."""

    def __init__(self) -> None:
        self.calls: List[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(request)
        return httpx2.Response(302, headers={"location": f"https://storage.example/hop/{len(self.calls)}"})

    def client(self, **kwargs: object) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler), **kwargs)  # type: ignore[arg-type]


class TestRedirects:
    """
    Graph answers `/shares/.../content` with a 302 to ODSP storage and httpx2 follows it inside one call, so the
    bearer's survival across that hop is decided by httpx2 rather than by anything the SDK writes. These pin it.
    """

    @pytest.mark.asyncio
    async def test_does_not_forward_the_bearer_to_the_storage_host(self):
        rec = _RedirectRecorder("https://contoso.sharepoint.com/blob/1")

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=rec.client(), credential=_credential("agentic_user", AGENTIC_JWT)
        ):
            pass

        assert len(rec.calls) == 2
        assert rec.auth_of(0) == f"Bearer {AGENTIC_JWT}"
        assert rec.auth_of(1) is None

    @pytest.mark.asyncio
    async def test_keeps_the_prefer_header_on_the_hop_to_the_storage_host(self):
        rec = _RedirectRecorder("https://contoso.sharepoint.com/blob/1")

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=rec.client(), credential=_credential("agentic_user", AGENTIC_JWT)
        ):
            pass

        assert len(rec.calls) == 2
        assert rec.calls[1].headers.get_list("prefer") == ["redeemSharingLink, useGraphUrl"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "label,location",
        [
            ("a subdomain of the original host", "https://files.graph.microsoft.com/blob/1"),
            ("another port on the original host", "https://graph.microsoft.com:8443/blob/1"),
        ],
    )
    async def test_drops_the_bearer_on_a_redirect_to(self, label: str, location: str):
        # A subdomain and a port change are both a different origin, and neither is as obviously foreign as a
        # SharePoint host. Node's redirect follower keeps `Authorization` on a subdomain hop, so TypeScript strips
        # it by hand; httpx drops it on any host or port change, and this pins that rather than trusting it.
        rec = _RedirectRecorder(location)

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=rec.client(), credential=_credential("agentic_user", AGENTIC_JWT)
        ):
            pass

        assert len(rec.calls) == 2
        assert rec.auth_of(1) is None

    @pytest.mark.asyncio
    async def test_drops_a_lowercase_authorization_default_on_a_cross_origin_redirect(self):
        # A caller's own default header can arrive in any casing, so the drop cannot be keyed on the exact spelling
        # the SDK happens to write.
        rec = _RedirectRecorder("https://files.graph.microsoft.com/blob/1")
        client = rec.client(headers={"authorization": "Bearer caller-default"})

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=client, credential=_credential("agentic_user", AGENTIC_JWT)
        ):
            pass

        assert len(rec.calls) == 2
        assert rec.auth_of(1) is None

    @pytest.mark.asyncio
    async def test_the_preauth_path_follows_a_redirect(self):
        # httpx2 defaults follow_redirects to False, so the pre-authorized path has to opt in explicitly. TypeScript
        # (fetch, which defaults to "follow") and .NET (HttpClientHandler.AllowAutoRedirect, which defaults to true)
        # both follow without being asked, and this path used to be the one place across the three SDKs that did not.
        # Losing the flag does not hand the caller a redirect body: a 302 is not 2xx, so it would fall through to the
        # error arm and raise `FileDownloadError` with reason `failed`, which reads like a server fault rather than a
        # missing client option.
        #
        # Nothing is withheld across the hop on purpose here, unlike the cross-origin bearer case above: this request
        # carries no Authorization header at all, because no SharePoint credential is supplied.
        rec = _RedirectRecorder("https://contoso.sharepoint.com/blob/1")

        async with open_file_stream(
            _target(download_url=DOWNLOAD_URL), client=rec.client(), credential=_credential()
        ) as opened:
            body = b"".join([chunk async for chunk in opened.chunks])

        assert body == b"bytes"

        # Two hops, not one: the redirect was followed rather than surfacing as an error.
        assert len(rec.calls) == 2

    @pytest.mark.asyncio
    async def test_still_sends_the_bearer_when_the_redirect_stays_on_the_same_origin(self):
        # Without this the assertion above would also pass if the header were dropped unconditionally, which would
        # prove nothing about cross-origin behaviour.
        rec = _RedirectRecorder("https://graph.microsoft.com/v1.0/drives/d/items/i/content")

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=rec.client(), credential=_credential("agentic_user", AGENTIC_JWT)
        ):
            pass

        assert len(rec.calls) == 2
        assert rec.auth_of(1) == f"Bearer {AGENTIC_JWT}"

    @pytest.mark.asyncio
    async def test_keeps_the_bearer_and_prefer_on_a_real_same_host_hop(self, tmp_path):
        # MockTransport bypasses httpx2's own redirect request building, so this one sends real HTTPS requests.
        cert, key = _self_signed_localhost(tmp_path)
        heads: List[bytes] = []

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            head = await reader.readuntil(b"\r\n\r\n")
            heads.append(head)
            if b"/v1.0/shares/" in head:
                writer.write(
                    b"HTTP/1.1 302 Found\r\nLocation: /v1.0/drives/b!1/items/01/content\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nbytes")
            await writer.drain()
            writer.close()

        server_tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        server_tls.load_cert_chain(cert, key)
        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=server_tls)
        port = server.sockets[0].getsockname()[1]
        credential = GraphCredential(
            actor="agentic_user", token=_resolve_to(AGENTIC_JWT), base_url_root=f"https://127.0.0.1:{port}"
        )

        try:
            async with httpx2.AsyncClient(verify=ssl.create_default_context(cafile=cert)) as client:
                async with open_file_stream(
                    _target(content_url=CONTENT_URL), client=client, credential=credential
                ) as opened:
                    body = await collect_stream(opened.chunks)
        finally:
            server.close()
            await server.wait_closed()

        assert body == b"bytes"
        assert [head.split(b" ")[1].split(b"/")[2] for head in heads] == [b"shares", b"drives"]
        for head in heads:
            lines = [line.lower() for line in head.split(b"\r\n")]
            assert f"authorization: bearer {AGENTIC_JWT}".lower().encode() in lines
            assert b"prefer: redeemsharinglink, usegraphurl" in lines


class TestSharedClientCredentials:
    @pytest.mark.asyncio
    async def test_strips_a_client_default_authorization_on_the_preauth_path(self):
        # The shared bot client carries default headers, so suppressing only the per-request token would still send
        # the bot's credential to third-party storage. Asserting against a client that has none proves nothing.
        rec = _Recorder([200])

        async with open_file_stream(
            _target(download_url=DOWNLOAD_URL, content_url=CONTENT_URL),
            client=rec.client_with(headers={"Authorization": "Bearer shared-client-secret"}),
            credential=_credential(),
        ):
            pass

        assert rec.auth_of(0) is None


class TestSovereignHost:
    @pytest.mark.asyncio
    async def test_requests_the_configured_graph_host_rather_than_the_public_one(self):
        # The builder is unit-tested elsewhere; this pins that the configured root actually reaches the wire.
        rec = _Recorder([200])
        credential = GraphCredential(
            actor="agentic_user", token=_resolve_to(AGENTIC_JWT), base_url_root="https://graph.microsoft.us"
        )

        async with open_file_stream(_target(content_url=CONTENT_URL), client=rec.client, credential=credential):
            pass

        assert str(rec.calls[0].url).startswith("https://graph.microsoft.us/")
        assert "graph.microsoft.com" not in str(rec.calls[0].url)


LINK = "https://contoso-my.sharepoint.com/:b:/g/personal/a/EaBcDeF?e=xYz12"
REDACTED_SOURCE_URL = "https://graph.microsoft.com/v1.0/shares/u!redacted/driveItem/content"
SHAREPOINT_HOP = "https://contoso.sharepoint.com/personal/a/_layouts/15/download.aspx?UniqueId=1&tempauth=hop-marker"


def _shares_url(sharing_url: str, root: str = "https://graph.microsoft.com") -> str:
    return f"{root}/v1.0/shares/{encode_sharing_url(sharing_url)}/driveItem/content"


class TestAgenticUsersTurn:
    """
    An agentic user's turn reads a file as that user, through Graph by its sharing link or its `content_url`, and never
    requests the bot's SharePoint token, even when given one.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel"])
    async def test_reads_the_file_through_graph_as_the_agentic_user_with_no_sharepoint_token(self, scope: str):
        rec = _Recorder([200])
        sharepoint_token = AsyncMock(return_value=SHAREPOINT_TOKEN)

        async with open_file_stream(
            _target(scope=scope, download_url=LINK, content_url=CONTENT_URL),
            client=rec.client,
            credential=_credential("agentic_user", AGENTIC_JWT),
            sharepoint_credential=SharePointCredential(token=sharepoint_token, conversation_tenant_id="tenant-1"),
        ) as opened:
            assert opened.source_url == REDACTED_SOURCE_URL

        assert len(rec.calls) == 1
        assert str(rec.calls[0].url) == _shares_url(LINK)
        assert AGENTIC_JWT in str(rec.auth_of(0))
        assert rec.calls[0].headers.get_list("prefer") == ["redeemSharingLink, useGraphUrl"]
        sharepoint_token.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel"])
    @pytest.mark.parametrize("download_url", [DOWNLOAD_URL, None])
    async def test_refuses_a_file_with_no_content_url_before_any_request(self, scope: str, download_url: Optional[str]):
        # One error in every scope the route is open in. The `download_url` is never used instead.
        rec = _Recorder([200])
        sharepoint_token = AsyncMock(return_value=SHAREPOINT_TOKEN)

        with pytest.raises(RuntimeError) as err:
            async with open_file_stream(
                _target(scope=scope, download_url=download_url),
                client=rec.client,
                credential=_credential("agentic_user", AGENTIC_JWT),
                sharepoint_credential=SharePointCredential(token=sharepoint_token, conversation_tenant_id="tenant-1"),
            ):
                pass

        assert type(err.value) is RuntimeError
        assert str(err.value) == "cannot download file: no content URL is available"
        assert len(rec.calls) == 0
        sharepoint_token.assert_not_called()


class TestBotTurnWithADownloadUrl:
    @pytest.mark.asyncio
    async def test_reads_a_personal_file_from_the_download_url_with_the_sharepoint_token_not_through_graph(self):
        rec = _Recorder([200])
        sharepoint_token = AsyncMock(return_value=SHAREPOINT_TOKEN)

        async with open_file_stream(
            _target(download_url=DOWNLOAD_URL, content_url=CONTENT_URL),
            client=rec.client,
            credential=_credential(),
            sharepoint_credential=SharePointCredential(token=sharepoint_token, conversation_tenant_id="tenant-1"),
        ):
            pass

        assert len(rec.calls) == 1
        assert str(rec.calls[0].url) == DOWNLOAD_URL
        assert rec.auth_of(0) == f"Bearer {SHAREPOINT_TOKEN}"
        assert rec.calls[0].headers.get_list("prefer") == []
        sharepoint_token.assert_awaited_once()


class TestBotTurnWithOnlyAContentUrl:
    """Any turn that isn't an agentic user's reads a personal file from its `download_url`, never through Graph."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("actor", [None, "app"])
    async def test_refuses_a_personal_file_with_no_download_url_before_any_request(self, actor: Optional[FileActor]):
        rec = _Recorder([200])
        credential = _credential(actor, APP_JWT) if actor else None
        sharepoint_token = AsyncMock(return_value=SHAREPOINT_TOKEN)

        with pytest.raises(RuntimeError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL),
                client=rec.client,
                credential=credential,
                sharepoint_credential=SharePointCredential(token=sharepoint_token),
            ):
                pass

        assert type(err.value) is RuntimeError
        assert str(err.value) == "cannot download file: no download URL is available"
        assert len(rec.calls) == 0
        sharepoint_token.assert_not_awaited()


class TestErrorBodyBounding:
    @pytest.mark.asyncio
    async def test_reads_at_most_the_limit_rather_than_buffering_the_whole_error_body(self):
        # The bound has to apply to what is READ, not only to the message that comes out. A service can answer a
        # failed download with an arbitrarily large body, and this runs on a stream the SDK never sized.
        served = 0

        async def body():
            nonlocal served
            for _ in range(64):
                served += 4096
                yield b"x" * 4096

        def handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(403, content=body())

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        assert err.value.status == 403
        assert served <= 4096 * 2, f"read {served} bytes for a bounded diagnostic"
        assert err.value.details is not None
        assert len(err.value.details) <= 2048 + 3


class TestStatusIsNotCollapsed:
    """A 401 and a 403 have different remedies, so the status is carried rather than folded into one reason."""

    @pytest.mark.asyncio
    async def test_keeps_401_distinguishable_from_403(self):
        rec = _Recorder([401])

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        assert err.value.status == 401
        assert "rejected" in str(err.value)
        assert "never have been shared" not in str(err.value)


class TestRedirectSafety:
    """
    Storage answers with a 302 to the host actually holding the bytes, so redirects must be followed. They must not
    be followed down to plaintext, which would put the file on the wire in the clear.
    """

    @pytest.mark.asyncio
    async def test_refuses_a_redirect_that_downgrades_to_plaintext_http(self):
        rec = _RedirectRecorder("http://storage.example/bytes")

        with pytest.raises(RuntimeError, match="must use https"):
            async with open_file_stream(_target(download_url=DOWNLOAD_URL), client=rec.client()):
                pass

        # The downgraded hop must never be requested, not merely discarded after the fact.
        assert len(rec.calls) == 1

    @pytest.mark.asyncio
    async def test_follows_a_redirect_that_stays_on_https(self):
        # The ordinary storage 302. The guard cannot simply refuse every redirect.
        rec = _RedirectRecorder("https://storage.example/bytes")

        async with open_file_stream(_target(download_url=DOWNLOAD_URL), client=rec.client()) as opened:
            chunks = [chunk async for chunk in opened.chunks]

        assert b"".join(chunks) == b"bytes"
        assert len(rec.calls) == 2

    @pytest.mark.asyncio
    async def test_stops_at_the_clients_redirect_ceiling(self):
        rec = _AlwaysRedirectRecorder()
        client = rec.client()

        with pytest.raises(RuntimeError, match="too many redirects"):
            async with open_file_stream(_target(download_url=DOWNLOAD_URL), client=client):
                pass

        # httpx2's default, which is the ceiling a caller gets when they configure nothing.
        assert client.max_redirects == 20
        assert len(rec.calls) == 1 + client.max_redirects

    @pytest.mark.asyncio
    async def test_honours_a_ceiling_the_caller_configured(self):
        # Without this the assertion above would also pass against a hardcoded 20.
        rec = _AlwaysRedirectRecorder()
        client = rec.client(max_redirects=2)

        with pytest.raises(RuntimeError, match="too many redirects"):
            async with open_file_stream(_target(download_url=DOWNLOAD_URL), client=client):
                pass

        assert len(rec.calls) == 3

    @pytest.mark.asyncio
    async def test_reads_the_file_reached_on_the_last_allowed_redirect(self):
        rec = _RedirectRecorder("https://storage.example/bytes")

        async with open_file_stream(_target(download_url=DOWNLOAD_URL), client=rec.client(max_redirects=1)) as opened:
            chunks = [chunk async for chunk in opened.chunks]

        assert b"".join(chunks) == b"bytes"
        assert len(rec.calls) == 2

    @pytest.mark.asyncio
    async def test_reads_a_file_served_directly_when_no_redirects_are_allowed(self):
        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _: httpx2.Response(200, content=b"bytes")), max_redirects=0
        )

        async with open_file_stream(_target(download_url=DOWNLOAD_URL), client=client) as opened:
            chunks = [chunk async for chunk in opened.chunks]

        assert b"".join(chunks) == b"bytes"


HOP_URL = "https://contoso-my.sharepoint.com/_layouts/15/download.aspx?tempauth=hop-marker"
OTHER_URL = "https://example.com/other"


def _route_with_a_graph_hop(request: httpx2.Request) -> httpx2.Response:
    """Graph answers with a 302 to `HOP_URL`; every other host answers with bytes."""
    if request.url.host == "graph.microsoft.com":
        return httpx2.Response(302, headers={"location": HOP_URL})
    return httpx2.Response(200, content=b"bytes")


@pytest.fixture
def http_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    # Set on the loggers themselves: the SDK's `Client` sets the `httpx2` level, so the root level alone can leave
    # these records uncaptured.
    for name in ("httpx2", "httpcore2"):
        caplog.set_level(logging.DEBUG, logger=name)
    return caplog


def _http_log_text(caplog: pytest.LogCaptureFixture) -> str:
    records = [r for r in caplog.records if r.name == "httpx2" or r.name.startswith("httpcore2")]
    return "\n".join(f"{r.getMessage()} {r.args!r}" for r in records)


class TestFileRequestLogs:
    @pytest.mark.asyncio
    async def test_drops_the_agentic_user_reads_records_including_its_redirect(self, http_logs):
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(_route_with_a_graph_hop))

        await client.get(OTHER_URL)
        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=client, credential=_credential("agentic_user", AGENTIC_JWT)
        ):
            pass

        logged = _http_log_text(http_logs)
        assert OTHER_URL in logged
        assert "graph.microsoft.com" not in logged
        assert encode_sharing_url(CONTENT_URL) not in logged
        assert "hop-marker" not in logged

    @pytest.mark.asyncio
    async def test_drops_the_records_of_a_download_url_read(self, http_logs):
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(_route_with_a_graph_hop))

        await client.get(OTHER_URL)
        async with open_file_stream(_target(download_url=DOWNLOAD_URL), client=client, credential=_credential()):
            pass

        logged = _http_log_text(http_logs)
        assert OTHER_URL in logged
        assert "download.aspx" not in logged

    @pytest.mark.asyncio
    async def test_keeps_logging_requests_made_before_during_and_after_a_file_read(self, http_logs):
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(_route_with_a_graph_hop))

        await client.get("https://example.com/before")
        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=client, credential=_credential("agentic_user", AGENTIC_JWT)
        ):
            await client.get("https://example.com/inside")
        await client.get("https://example.com/after")

        logged = _http_log_text(http_logs)
        for path in ("/before", "/inside", "/after"):
            assert f"https://example.com{path}" in logged

    @pytest.mark.asyncio
    async def test_keeps_logging_a_request_another_task_makes_while_a_file_request_is_in_flight(self, http_logs):
        arrived = asyncio.Event()
        release = asyncio.Event()

        async def route(request: httpx2.Request) -> httpx2.Response:
            if request.url.host == "graph.microsoft.com":
                arrived.set()
                await release.wait()
            return httpx2.Response(200, content=b"bytes")

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(route))

        async def read() -> None:
            async with open_file_stream(
                _target(content_url=CONTENT_URL), client=client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass

        reading = asyncio.create_task(read())
        await arrived.wait()
        await client.get(OTHER_URL)
        release.set()
        await reading

        logged = _http_log_text(http_logs)
        assert OTHER_URL in logged
        assert "graph.microsoft.com" not in logged

    @pytest.mark.asyncio
    async def test_drops_the_httpcore2_records_that_carry_a_redirects_location(self, http_logs):
        # MockTransport bypasses httpcore2, so this one sends real requests to a local server.
        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            head = await reader.readuntil(b"\r\n\r\n")
            marker = b"core-marker" if b"/driveItem/" in head else b"control-marker"
            writer.write(
                b"HTTP/1.1 302 Found\r\nLocation: https://127.0.0.1:1/hop?tempauth="
                + marker
                + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        credential = GraphCredential(
            actor="agentic_user", token=_resolve_to(AGENTIC_JWT), base_url_root=f"http://127.0.0.1:{port}"
        )

        try:
            async with httpx2.AsyncClient() as client:
                await client.get(f"http://127.0.0.1:{port}/other")
                with pytest.raises(httpx2.ConnectError):
                    async with open_file_stream(_target(content_url=CONTENT_URL), client=client, credential=credential):
                        pass
                await client.get(f"http://127.0.0.1:{port}/after")
        finally:
            server.close()
            await server.wait_closed()

        core_records = [r for r in http_logs.records if r.name.startswith("httpcore2.http")]
        assert any("control-marker" in r.getMessage() for r in core_records)
        logged = _http_log_text(http_logs)
        assert f"http://127.0.0.1:{port}/after" in logged
        assert "core-marker" not in logged
        assert encode_sharing_url(CONTENT_URL) not in logged

    @pytest.mark.asyncio
    async def test_keeps_logging_tasks_and_threads_an_interceptor_starts_during_a_file_request(self, http_logs):
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(_route_with_a_graph_hop))
        started: List["asyncio.Task[None]"] = []

        async def later() -> None:
            await client.get("https://example.com/from-a-task")

        async def hook(request: httpx2.Request) -> None:
            if request.url.host == "graph.microsoft.com":
                started.append(asyncio.create_task(later()))
                await asyncio.to_thread(logging.getLogger("httpx2").info, "from-a-thread")

        client.event_hooks["request"] = [hook]

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=client, credential=_credential("agentic_user", AGENTIC_JWT)
        ):
            pass
        await started[0]

        logged = _http_log_text(http_logs)
        assert "https://example.com/from-a-task" in logged
        assert "from-a-thread" in logged
        assert "graph.microsoft.com" not in logged

    @pytest.mark.asyncio
    async def test_drops_the_records_of_two_file_reads_in_flight_at_once(self, http_logs):
        # The first read to start finishes first, while the second is still being sent.
        second_arrived = asyncio.Event()
        first_done = asyncio.Event()
        arrivals: List[str] = []

        async def route(request: httpx2.Request) -> httpx2.Response:
            arrivals.append(str(request.url))
            if len(arrivals) == 1:
                await second_arrived.wait()
            else:
                second_arrived.set()
                await first_done.wait()
            return httpx2.Response(200, content=b"bytes")

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(route))

        async def read(content_url: str, done: Optional[asyncio.Event] = None) -> None:
            async with open_file_stream(
                _target(content_url=content_url), client=client, credential=_credential("agentic_user", AGENTIC_JWT)
            ):
                pass
            if done is not None:
                done.set()

        await asyncio.gather(read(CONTENT_URL, first_done), read(CONTENT_URL.replace("report", "other")))
        await client.get(OTHER_URL)

        logged = _http_log_text(http_logs)
        assert OTHER_URL in logged
        assert "graph.microsoft.com" not in logged

    @pytest.mark.asyncio
    async def test_releases_the_sending_task_while_a_task_started_during_its_send_still_runs(self):
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(_route_with_a_graph_hop))
        release = asyncio.Event()
        started: List["asyncio.Task[None]"] = []

        async def worker() -> None:
            await release.wait()

        async def hook(request: httpx2.Request) -> None:
            if not started:
                started.append(asyncio.create_task(worker()))

        client.event_hooks["request"] = [hook]

        async def handler() -> None:
            async with open_file_stream(_target(download_url=DOWNLOAD_URL), client=client, credential=_credential()):
                pass

        task = asyncio.create_task(handler())
        await asyncio.wait({task})
        sending = weakref.ref(task)
        del task
        gc.collect()

        assert not started[0].done()
        assert sending() is None
        release.set()
        await started[0]


class TestReadingTheSharingLink:
    @pytest.mark.asyncio
    async def test_reads_the_content_url_and_reports_its_address_when_there_is_no_link(self):
        rec = _Recorder([200])

        async with open_file_stream(
            _target(content_url=CONTENT_URL), client=rec.client, credential=_credential("agentic_user", AGENTIC_JWT)
        ) as opened:
            assert opened.source_url == _shares_url(CONTENT_URL)

        assert [str(call.url) for call in rec.calls] == [_shares_url(CONTENT_URL)]

    @pytest.mark.asyncio
    async def test_redacts_the_link_under_a_graph_root_with_a_trailing_slash(self):
        rec = _Recorder([200])
        credential = GraphCredential(
            actor="agentic_user", token=_resolve_to(AGENTIC_JWT), base_url_root="https://graph.microsoft.us/"
        )

        async with open_file_stream(
            _target(download_url=LINK, content_url=CONTENT_URL), client=rec.client, credential=credential
        ) as opened:
            assert opened.source_url == "https://graph.microsoft.us/v1.0/shares/u!redacted/driveItem/content"

        assert str(rec.calls[0].url) == _shares_url(LINK, "https://graph.microsoft.us")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("download_url", [LINK, None], ids=["link", "content-url"])
    async def test_says_the_redirect_was_refused_when_sharepoint_answers_401_after_graphs_redirect(
        self, download_url: Optional[str]
    ):
        def respond(request: httpx2.Request) -> httpx2.Response:
            if request.url.host == "graph.microsoft.com":
                return httpx2.Response(302, headers={"location": SHAREPOINT_HOP})
            return httpx2.Response(401, json={"error": {"code": "unauthenticated", "message": "SharePoint said no."}})

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(download_url=download_url, content_url=CONTENT_URL),
                client=client,
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert (type(err.value), err.value.status, err.value.error_code) == (FileAccessError, 401, "unauthenticated")
        assert err.value.details == "unauthenticated: SharePoint said no."
        assert str(err.value) == (
            "cannot fetch file bytes through Graph: the redirect to SharePoint was refused for the agentic user. The "
            "tenant may have turned off pre-authenticated download URLs (service said: unauthenticated: SharePoint "
            "said no.)"
        )
        assert "hop-marker" not in str(err.value)
        assert encode_sharing_url(LINK) not in str(err.value)

    @pytest.mark.asyncio
    async def test_keeps_the_403_wording_when_sharepoint_answers_403_after_graphs_redirect(self):
        def respond(request: httpx2.Request) -> httpx2.Response:
            if request.url.host == "graph.microsoft.com":
                return httpx2.Response(302, headers={"location": SHAREPOINT_HOP})
            return httpx2.Response(403, text="SharePoint said no.")

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(download_url=LINK, content_url=CONTENT_URL),
                client=client,
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert err.value.status == 403
        assert "redirect to SharePoint" not in str(err.value)

    @pytest.mark.asyncio
    async def test_keeps_the_permissions_wording_when_a_redirect_on_graphs_own_host_answers_401(self):
        calls: List[httpx2.Request] = []

        def respond(request: httpx2.Request) -> httpx2.Response:
            calls.append(request)
            if len(calls) == 1:
                return httpx2.Response(302, headers={"location": "https://GRAPH.microsoft.com:443/v1.0/drives/d/i"})
            return httpx2.Response(401, text="Graph said no.")

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(download_url=LINK, content_url=CONTENT_URL),
                client=client,
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert len(calls) == 2
        assert err.value.status == 401
        assert "redirect to SharePoint" not in str(err.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [401, 403])
    async def test_keeps_graphs_error_code_from_a_body_that_can_be_read_once(self, status: int):
        async def body() -> AsyncIterator[bytes]:
            yield b'{"error": {"code": "accessDenied", "message": "Not shared."}}'

        def respond(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(status, headers={"content-type": "application/json"}, content=body())

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(download_url=LINK, content_url=CONTENT_URL),
                client=client,
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert (err.value.status, err.value.error_code, err.value.details) == (
            status,
            "accessDenied",
            "accessDenied: Not shared.",
        )

    @pytest.mark.asyncio
    async def test_keeps_the_permissions_wording_when_graph_itself_answers_401(self):
        rec = _Recorder([401])

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(download_url=LINK, content_url=CONTENT_URL),
                client=rec.client,
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert err.value.status == 401
        assert "redirect to SharePoint" not in str(err.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("download_url", [LINK, None], ids=["link", "content-url"])
    async def test_reads_the_file_after_graph_redirects_to_sharepoint(self, download_url: Optional[str]):
        rec = _RedirectRecorder(SHAREPOINT_HOP)

        async with open_file_stream(
            _target(download_url=download_url, content_url=CONTENT_URL),
            client=rec.client(),
            credential=_credential("agentic_user", AGENTIC_JWT),
        ) as opened:
            body = b"".join([chunk async for chunk in opened.chunks])
            source_url = opened.source_url

        assert body == b"bytes"
        assert len(rec.calls) == 2
        assert rec.auth_of(1) is None
        assert rec.calls[1].headers.get_list("prefer") == ["redeemSharingLink, useGraphUrl"]
        assert source_url == (REDACTED_SOURCE_URL if download_url else _shares_url(CONTENT_URL))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("download_url", [LINK, None], ids=["link", "content-url"])
    async def test_reads_the_file_when_graph_answers_without_a_redirect(self, download_url: Optional[str]):
        rec = _Recorder([200])

        async with open_file_stream(
            _target(download_url=download_url, content_url=CONTENT_URL),
            client=rec.client,
            credential=_credential("agentic_user", AGENTIC_JWT),
        ) as opened:
            body = b"".join([chunk async for chunk in opened.chunks])
            source_url = opened.source_url

        assert body == b"bytes"
        assert len(rec.calls) == 1
        assert source_url == (REDACTED_SOURCE_URL if download_url else _shares_url(CONTENT_URL))


def _link_then_content_url(link: httpx2.Response, content_url: "httpx2.Response | Exception"):
    """A transport that answers the link read with `link` and the `content_url` read with `content_url`."""
    calls: List[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        if encode_sharing_url(LINK) in str(request.url):
            return link
        if isinstance(content_url, Exception):
            raise content_url
        return content_url

    return httpx2.AsyncClient(transport=httpx2.MockTransport(respond)), calls


def _self_signed_localhost(directory) -> tuple[str, str]:
    """A self-signed certificate for 127.0.0.1, written to `directory`, and its key."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return str(cert_path), str(key_path)


def _graph_error(status: int, code: str, message: str = "Graph said no.") -> httpx2.Response:
    return httpx2.Response(status, json={"error": {"code": code, "message": message}})


async def _read_link(client: httpx2.AsyncClient) -> str:
    async with open_file_stream(
        _target(download_url=LINK, content_url=CONTENT_URL),
        client=client,
        credential=_credential("agentic_user", AGENTIC_JWT),
    ) as opened:
        await collect_stream(opened.chunks)
        return opened.source_url


class TestReadingABotsFileCardWithATempauthLink:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "download_url",
        [
            "https://contoso.sharepoint.com/download.aspx?UniqueId=abc&tempauth=v1.abc",
            "https://contoso.sharepoint.com/download.aspx?TempAuth=v1.abc",
            "https://contoso.sharepoint.com/download.aspx?tempauth",
        ],
        ids=["tempauth", "TempAuth", "bare tempauth"],
    )
    async def test_reads_the_content_url_when_the_download_url_has_a_tempauth_parameter(
        self, download_url: str, caplog: pytest.LogCaptureFixture
    ):
        calls: List[httpx2.Request] = []

        def respond(request: httpx2.Request) -> httpx2.Response:
            calls.append(request)
            return httpx2.Response(200, content=b"bytes")

        async with open_file_stream(
            _target(download_url=download_url, content_url=CONTENT_URL),
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
            credential=_credential("agentic_user", AGENTIC_JWT),
        ) as opened:
            await collect_stream(opened.chunks)

        assert [str(call.url) for call in calls] == [_shares_url(CONTENT_URL)]
        assert opened.source_url == _shares_url(CONTENT_URL)
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "link",
        [
            "https://contoso-my.sharepoint.com/:b:/g/personal/a/tempauth/EaBcDeF",
            "https://contoso-my.sharepoint.com/:b:/g/personal/a/EaBcDeF#tempauth=v1",
            "https://contoso-my.sharepoint.com/:b:/g/personal/a/EaBcDeF?x=tempauth",
        ],
        ids=["in its path", "in its fragment", "as a value"],
    )
    async def test_reads_the_link_when_tempauth_is_not_a_query_key(self, link: str, caplog: pytest.LogCaptureFixture):
        calls: List[httpx2.Request] = []

        def respond(request: httpx2.Request) -> httpx2.Response:
            calls.append(request)
            return httpx2.Response(200, content=b"bytes")

        async with open_file_stream(
            _target(download_url=link, content_url=CONTENT_URL),
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
            credential=_credential("agentic_user", AGENTIC_JWT),
        ) as opened:
            await collect_stream(opened.chunks)

        assert [str(call.url) for call in calls] == [_shares_url(link)]
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []


class TestFallingBackToTheContentUrl:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status,code", [(400, "invalidRequest"), (403, "accessDenied"), (404, "itemNotFound")])
    async def test_reads_the_content_url_once_after_a_failed_link_read_and_warns_once(
        self, status: int, code: str, caplog: pytest.LogCaptureFixture
    ):
        client, calls = _link_then_content_url(_graph_error(status, code), httpx2.Response(200, content=b"bytes"))

        source_url = await _read_link(client)

        assert [str(call.url) for call in calls] == [_shares_url(LINK), _shares_url(CONTENT_URL)]
        assert calls[1].headers.get_list("prefer") == ["redeemSharingLink, useGraphUrl"]
        assert source_url == _shares_url(CONTENT_URL)
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert warnings == [
            f"the file's sharing link couldn't be read (status {status}, code {code}), so the SDK is reading its "
            "content_url on the developer's behalf"
        ]
        assert LINK not in warnings[0] and CONTENT_URL not in warnings[0] and "u!" not in warnings[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status,error_type", [(400, FileDownloadError), (403, FileAccessError), (404, FileDownloadError)]
    )
    async def test_raises_the_content_url_error_with_the_link_error_as_its_cause_when_both_fail(
        self, status: int, error_type: type
    ):
        client, _ = _link_then_content_url(
            _graph_error(status, "linkCode"), _graph_error(403, "accessDenied", "Graph says 403.")
        )

        with pytest.raises(FileAccessError) as err:
            await _read_link(client)

        assert (err.value.status, err.value.details) == (403, "accessDenied: Graph says 403.")
        assert str(err.value).endswith(
            "(service said: accessDenied: Graph says 403.). The file's sharing link was also tried and failed "
            f"(status {status}, code linkCode); see __cause__."
        )
        assert isinstance(err.value.__cause__, error_type)
        assert (err.value.__cause__.status, err.value.__cause__.error_code) == (status, "linkCode")

    @pytest.mark.asyncio
    async def test_adds_no_second_period_when_the_content_url_error_ends_a_sentence(self):
        client, _ = _link_then_content_url(_graph_error(403, "linkCode"), httpx2.Response(404))

        with pytest.raises(FileDownloadError) as err:
            await _read_link(client)

        assert str(err.value).endswith(
            "It may have been deleted or moved. The file's sharing link was also tried and failed "
            "(status 403, code linkCode); see __cause__."
        )

    @pytest.mark.asyncio
    async def test_keeps_the_content_url_errors_own_type_and_retry_advice(self):
        throttled = httpx2.Response(
            429, headers={"retry-after": "30"}, json={"error": {"code": "activityLimitReached", "message": "Slow."}}
        )
        client, _ = _link_then_content_url(_graph_error(404, "itemNotFound"), throttled)

        with pytest.raises(FileDownloadError) as err:
            await _read_link(client)

        assert (err.value.reason, err.value.status, err.value.retry_after) == ("throttled", 429, "30")
        assert isinstance(err.value.__cause__, FileDownloadError)
        assert (err.value.__cause__.reason, err.value.__cause__.status) == ("not_found", 404)

    @pytest.mark.asyncio
    async def test_leaves_the_code_out_of_the_suffix_when_the_link_read_had_none(self):
        client, _ = _link_then_content_url(httpx2.Response(403, text="no"), _graph_error(403, "accessDenied"))

        with pytest.raises(FileAccessError) as err:
            await _read_link(client)

        assert str(err.value).endswith("The file's sharing link was also tried and failed (status 403); see __cause__.")

    @pytest.mark.asyncio
    async def test_raises_the_fallbacks_token_failure_unchanged(self):
        client, calls = _link_then_content_url(
            _graph_error(403, "accessDenied"), httpx2.Response(200, content=b"bytes")
        )
        tokens = iter([AGENTIC_JWT])

        async def first_token_only() -> Optional[str]:
            token = next(tokens, None)
            if token is None:
                raise RuntimeError("AADSTS700016: no such app")
            return token

        with pytest.raises(FileCredentialError) as err:
            async with open_file_stream(
                _target(download_url=LINK, content_url=CONTENT_URL),
                client=client,
                credential=GraphCredential(actor="agentic_user", token=first_token_only),
            ):
                pass

        assert str(err.value) == (
            "cannot fetch file bytes through Graph: the agentic user's token could not be acquired "
            "(AADSTS700016: no such app)"
        )
        assert err.value.__cause__ is None
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_raises_the_content_url_reads_own_error_unchanged_when_it_gets_no_response(self):
        failure = httpx2.ConnectError("unreachable")
        client, _ = _link_then_content_url(_graph_error(403, "accessDenied"), failure)

        with pytest.raises(httpx2.ConnectError) as err:
            await _read_link(client)

        assert err.value is failure
        assert str(err.value) == "unreachable"
        assert err.value.__cause__ is None

    @pytest.mark.asyncio
    async def test_raises_the_content_url_reads_own_error_unchanged_when_it_is_refused_a_redirect(self):
        refused = httpx2.Response(302, headers={"location": "http://contoso.sharepoint.com/report.pdf"})
        client, _ = _link_then_content_url(_graph_error(403, "accessDenied"), refused)

        with pytest.raises(RuntimeError) as err:
            await _read_link(client)

        assert str(err.value) == (
            "cannot download file: a redirect destination must use https, got 'http://contoso.sharepoint.com'. "
            "The file's bytes would cross that hop in the clear."
        )
        assert err.value.__cause__ is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "link",
        [
            _graph_error(401, "unauthenticated"),
            _graph_error(429, "activityLimitReached"),
            _graph_error(500, "generalException"),
            _graph_error(409, "conflict"),
        ],
        ids=["401", "429", "500", "409"],
    )
    async def test_does_not_fall_back_on_another_link_failure(
        self, link: httpx2.Response, caplog: pytest.LogCaptureFixture
    ):
        client, calls = _link_then_content_url(link, httpx2.Response(200, content=b"bytes"))

        with pytest.raises((FileAccessError, FileDownloadError)):
            await _read_link(client)

        assert len(calls) == 1
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []

    @pytest.mark.asyncio
    async def test_does_not_fall_back_when_the_link_read_gets_no_response(self, caplog: pytest.LogCaptureFixture):
        def respond(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("unreachable")

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

        with pytest.raises(httpx2.ConnectError):
            await _read_link(client)

        assert [r for r in caplog.records if r.levelname == "WARNING"] == []

    @pytest.mark.asyncio
    async def test_surfaces_a_cancel_while_the_links_error_body_is_read_without_falling_back(
        self, caplog: pytest.LogCaptureFixture
    ):
        reading = asyncio.Event()
        calls: List[httpx2.Request] = []

        async def stalled() -> AsyncIterator[bytes]:
            reading.set()
            await asyncio.Event().wait()
            yield b""

        def respond(request: httpx2.Request) -> httpx2.Response:
            calls.append(request)
            return httpx2.Response(403, headers={"content-type": "application/json"}, content=stalled())

        task = asyncio.create_task(_read_link(httpx2.AsyncClient(transport=httpx2.MockTransport(respond))))
        await reading.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(calls) == 1
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []

    @pytest.mark.asyncio
    async def test_surfaces_a_cancel_during_the_content_url_read_as_itself(self):
        in_fallback = asyncio.Event()

        async def respond(request: httpx2.Request) -> httpx2.Response:
            if encode_sharing_url(LINK) in str(request.url):
                return _graph_error(403, "accessDenied")
            in_fallback.set()
            await asyncio.Event().wait()
            return httpx2.Response(200)

        task = asyncio.create_task(_read_link(httpx2.AsyncClient(transport=httpx2.MockTransport(respond))))
        await asyncio.wait_for(in_fallback.wait(), 5)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_releases_the_link_response_before_the_content_url_request(self):
        closed: List[bool] = []

        class _Body(httpx2.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                while True:
                    yield b"x" * 1024

            async def aclose(self) -> None:
                closed.append(True)

        def respond(request: httpx2.Request) -> httpx2.Response:
            if encode_sharing_url(LINK) in str(request.url):
                return httpx2.Response(403, headers={"content-type": "application/json"}, stream=_Body())
            assert closed == [True]
            return httpx2.Response(200, content=b"bytes")

        await _read_link(httpx2.AsyncClient(transport=httpx2.MockTransport(respond)))
        assert closed == [True]


class TestGraphsTextOnAnAgenticUserRead:
    LINK_PATH = "https://contoso-my.sharepoint.com/:b:/g/personal/a/EaBcDeF"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "message",
        [
            f"The Web application at {LINK} could not be found.",
            f"The Web application at {LINK_PATH} could not be found.",
            f"The Web application at {LINK_PATH.replace('contoso-my.sharepoint.com', 'CONTOSO-MY.SHAREPOINT.COM')} "
            "could not be found.",
            f"The Web application at {LINK_PATH.replace('.com/', '.com:443/')}/ could not be found.",
            f"The Web application at {LINK_PATH.replace('/', chr(92) + '/')} could not be found.",
            f"The share {encode_sharing_url(LINK)} could not be found.",
            f"{'x' * 1940} The Web application at {LINK} could not be found.",
        ],
        ids=[
            "the link",
            "the link without its query",
            "the link with its host in upper case",
            "the link with a port and a trailing slash",
            "the link with escaped slashes",
            "the encoded link",
            "the link cut off where the text was truncated",
        ],
    )
    async def test_replaces_the_link_in_the_details_and_the_message(self, message: str):
        client, _ = _link_then_content_url(
            _graph_error(404, "itemNotFound", message), _graph_error(404, "itemNotFound")
        )

        with pytest.raises(FileDownloadError) as err:
            await _read_link(client)

        cause = err.value.__cause__
        assert isinstance(cause, FileDownloadError)
        for text in (cause.details or "", str(cause), str(err.value)):
            assert not re.search(r"EaBcDeF|xYz12|personal", text, re.IGNORECASE)
            assert encode_sharing_url(LINK) not in text
        assert "redacted" in (cause.details or "")

    @pytest.mark.asyncio
    async def test_replaces_the_link_in_a_403s_details_too(self):
        client, _ = _link_then_content_url(
            _graph_error(403, "itemNotFound", f"The Web application at {LINK} could not be found."),
            _graph_error(403, "accessDenied", "Access denied"),
        )

        with pytest.raises(FileAccessError) as err:
            await _read_link(client)

        cause = err.value.__cause__
        assert isinstance(cause, FileAccessError)
        assert cause.details == "itemNotFound: The Web application at redacted could not be found."

    @pytest.mark.asyncio
    async def test_replaces_the_content_url_in_a_content_url_reads_text(self):
        message = f"The Web application at {CONTENT_URL} could not be found."
        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _: _graph_error(404, "itemNotFound", message))
        )

        with pytest.raises(FileDownloadError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL),
                client=client,
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert err.value.details == "itemNotFound: The Web application at redacted could not be found."
        assert "report.pdf" not in str(err.value)

    @pytest.mark.asyncio
    async def test_replaces_the_content_url_in_a_refused_content_url_reads_text(self):
        message = f"The Web application at {CONTENT_URL} could not be found."
        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _: _graph_error(403, "accessDenied", message))
        )

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL),
                client=client,
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert err.value.details == "accessDenied: The Web application at redacted could not be found."

    @pytest.mark.asyncio
    async def test_replaces_a_content_url_with_an_apostrophe_as_graph_echoes_it(self):
        content_url = "https://contoso.sharepoint.com/personal/a/Documents/Bob's Q4 plan.docx"
        message = (
            "The Web application at https://contoso.sharepoint.com/personal/a/Documents/Bob's%20Q4%20plan.docx could "
            "not be found."
        )
        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _: _graph_error(403, "accessDenied", message))
        )

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(content_url=content_url),
                client=client,
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert err.value.details == "accessDenied: The Web application at redacted could not be found."

    @pytest.mark.asyncio
    async def test_replaces_the_address_of_the_host_graph_redirected_to(self):
        hop = "https://contoso-files.sharepoint.com/_layouts/15/download.aspx?UniqueId=1&tempauth=v1.secret"

        def respond(request: httpx2.Request) -> httpx2.Response:
            if request.url.host == "graph.microsoft.com":
                return httpx2.Response(302, headers={"location": hop})
            return _graph_error(401, "unauthenticated", f"The request to {hop} was refused.")

        with pytest.raises(FileAccessError) as err:
            async with open_file_stream(
                _target(content_url=CONTENT_URL),
                client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass

        assert err.value.details == "unauthenticated: The request to redacted was refused."
        assert "v1.secret" not in str(err.value)

    @pytest.mark.asyncio
    async def test_replaces_the_content_url_in_the_fallbacks_text(self):
        client, _ = _link_then_content_url(
            _graph_error(404, "itemNotFound"),
            _graph_error(404, "itemNotFound", f"The Web application at {CONTENT_URL} could not be found."),
        )

        with pytest.raises(FileDownloadError) as err:
            await _read_link(client)

        assert err.value.details == "itemNotFound: The Web application at redacted could not be found."
        assert "report.pdf" not in str(err.value)

    @pytest.mark.asyncio
    async def test_falls_back_when_the_link_has_no_host_it_can_read(self, caplog: pytest.LogCaptureFixture):
        link = "https://[bad/x"
        calls: List[httpx2.Request] = []

        def respond(request: httpx2.Request) -> httpx2.Response:
            calls.append(request)
            if encode_sharing_url(link) in str(request.url):
                return _graph_error(400, "invalidRequest", f"The share {encode_sharing_url(link)} is not valid.")
            return httpx2.Response(200, content=b"bytes")

        async with open_file_stream(
            _target(download_url=link, content_url=CONTENT_URL),
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
            credential=_credential("agentic_user", AGENTIC_JWT),
        ) as opened:
            assert await collect_stream(opened.chunks) == b"bytes"

        assert len(calls) == 2
        assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1

    @staticmethod
    async def _link_read_error(link: str, message: str) -> Exception:
        """The link read's error when Graph answers it 404 with `message`, and the `content_url` read 404 too."""

        def respond(request: httpx2.Request) -> httpx2.Response:
            if encode_sharing_url(link) in str(request.url):
                return _graph_error(404, "itemNotFound", message)
            return _graph_error(404, "itemNotFound")

        with pytest.raises(FileDownloadError) as err:
            async with open_file_stream(
                _target(download_url=link, content_url=CONTENT_URL),
                client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
                credential=_credential("agentic_user", AGENTIC_JWT),
            ):
                pass
        assert isinstance(err.value.__cause__, FileDownloadError)
        return err.value.__cause__

    @pytest.mark.asyncio
    async def test_replaces_every_copy_of_the_link_and_its_encoded_form(self):
        encoded = encode_sharing_url(LINK)
        cause = await self._link_read_error(LINK, f"{LINK} and {LINK} or {encoded} and {encoded} here.")

        assert cause.details == "itemNotFound: redacted and redacted or redacted and redacted here."

    @pytest.mark.asyncio
    async def test_replaces_a_host_with_regex_characters_but_not_a_lookalike(self):
        link = "https://a(b).com/x/EaBcDeF"
        cause = await self._link_read_error(link, f"Not at {link} but try https://ab.com/keep.")

        assert cause.details == "itemNotFound: Not at redacted but try https://ab.com/keep."

    @pytest.mark.asyncio
    async def test_replaces_an_ipv6_host(self):
        link = "https://[::1]/x/EaBcDeF"
        cause = await self._link_read_error(link, f"The Web application at {link} could not be found.")

        assert cause.details == "itemNotFound: The Web application at redacted could not be found."

    @pytest.mark.asyncio
    async def test_keeps_the_text_and_the_typed_error_when_the_link_has_no_host(self):
        cause = await self._link_read_error(
            "https://", f"The share https:// ({encode_sharing_url('https://')}) is invalid."
        )

        assert cause.details == "itemNotFound: The share https:// (redacted) is invalid."

    @pytest.mark.asyncio
    async def test_replaces_only_the_encoded_link_when_the_link_cannot_be_parsed(self):
        link = "https://[bad/x"
        cause = await self._link_read_error(link, f"The share {link} ({encode_sharing_url(link)}) is invalid.")

        assert cause.details == f"itemNotFound: The share {link} (redacted) is invalid."
