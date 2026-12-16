"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# Integration tests for which route a file is read through, decided by whether the turn is an agentic user's, against
# live Graph. These mirror the .NET SDK's `FilesGraphIntegrationTests`.
#
# On an agentic user's turn, the file is read through Graph via its `contentUrl` in personal, group chat and channel
# scope, and a bot card's download URL is left unread. A file with no `contentUrl` is refused before any request. An
# agentic user's turn missing its IDs fails before any request rather than reading as the bot. An agentic app instance
# with no user gets no Graph credential. On any other turn, a file with no download URL is not listed and nothing is
# sent. The turns through a real app use the app's credentials and read through public Graph, so they are skipped when
# `TEST_GRAPH_BASEURL` names another.
#
# On a bot's turn with no SharePoint credential, the file's real SharePoint download URL is read without a token. When
# SharePoint refuses that URL, the error follows its expiry, and a bad request is a failed download. These read the
# download URL Graph gives for the file, which carries a pre-authorized grant. It isn't one Teams sent.
#
# The file is one the setup writes to the agentic user's own drive, or the one `TEST_FILE_CONTENT_URL` names. It isn't
# a Teams attachment, because no automated route mints one. These must never be described as end-to-end file receive.
# Manual end-to-end testing is still the only evidence for that.
#
# They need an agentic user in the environment or the env file, as `.env.example` shows, and are skipped without one.
# When the setup can't get a file to read, each test is skipped with the reason.

import asyncio
import base64
import json
import logging
import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Optional, cast
from urllib.parse import quote, urlsplit

import httpx2
import pytest
from dotenv import load_dotenv
from microsoft_teams.api import (
    FILE_DOWNLOAD_INFO_CONTENT_TYPE,
    Account,
    ClientCredentials,
    JsonWebToken,
    MessageActivity,
    TokenProtocol,
)
from microsoft_teams.api.auth.cloud_environment import PUBLIC
from microsoft_teams.apps import ActivityContext, ActivityEvent, App
from microsoft_teams.apps.events import CoreActivity
from microsoft_teams.apps.files import FileAccessError, FileCredentialError
from microsoft_teams.apps.files.download import (
    FileFetchTarget,
    GraphCredential,
    OpenedFileStream,
    SharePointCredential,
    open_file_stream,
)
from microsoft_teams.apps.files.graph_share import build_drive_item_content_url
from microsoft_teams.apps.files_credential import is_agentic_user_turn, select_files_credential
from microsoft_teams.apps.token_manager import TokenManager
from microsoft_teams.common.http import ClientOptions, Interceptor, InterceptorRequestContext


def _load_env_file() -> None:
    """Loads the env file the rest of this suite uses, as `conftest.py` does. Variables already set win."""
    test_dir = os.path.dirname(os.path.abspath(__file__))
    for env_file in [".env.botid-prod", ".env"]:
        env_path = os.path.join(test_dir, env_file)
        if os.path.exists(env_path):
            load_dotenv(env_path)
            break


_load_env_file()

# The app's credentials and the agentic user to read as, under the names `conftest.py` uses.
CLIENT_ID = os.environ.get("AZURE_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("AZURE_CLIENT_SECRET", "")
TENANT_ID = os.environ.get("AZURE_TENANT_ID", "")
AGENTIC_APP_ID = os.environ.get("TEST_AGENTIC_APP_ID", "")
AGENTIC_USER_ID = os.environ.get("TEST_AGENTIC_USER_ID", "")

# Optional. A file already shared with the agentic user, so the setup needs no write permission to make one.
PRE_PROVISIONED_CONTENT_URL = os.environ.get("TEST_FILE_CONTENT_URL", "")

# Optional. The drive the setup writes its file to. Defaults to the agentic user's own drive.
DRIVE_ID_SETTING = os.environ.get("TEST_GRAPH_DRIVE_ID", "")

# Graph's host, for the helper and the setup alike.
GRAPH_ROOT = (os.environ.get("TEST_GRAPH_BASEURL") or "https://graph.microsoft.com").rstrip("/")

# The service URL a turn through a real app arrives on. The handlers send nothing, and the `.invalid` host never
# resolves.
TURN_SERVICE_URL = "https://service.invalid/teams"

# There's no fallback to an app-only token. An agentic user's turn reads only as the agentic user, so a run as the app
# wouldn't test the agentic route.
pytestmark = pytest.mark.skipif(
    not all([CLIENT_ID, CLIENT_SECRET, TENANT_ID, AGENTIC_APP_ID, AGENTIC_USER_ID]),
    reason="no agentic user is configured. Set AZURE_CLIENT_ID, AZURE_CLIENT_SECRET, AZURE_TENANT_ID, "
    "TEST_AGENTIC_APP_ID and TEST_AGENTIC_USER_ID",
)

_log = logging.getLogger(__name__)


@dataclass
class _Setup:
    """What the setup found. When there's no file to read, `unavailable_reason` says why."""

    prepared: bool = False
    unavailable_reason: Optional[str] = None
    # The token manager the app would use, which gets the agentic user's tokens.
    tokens: Optional[TokenManager] = field(default=None, repr=False)
    # Kept out of the repr, so a failed assertion can't print it.
    token: Optional[str] = field(default=None, repr=False)
    permissions: list[str] = field(default_factory=list[str])
    # The file's browsable URL, which an attachment carries as `contentUrl`.
    content_url: Optional[str] = None
    # Where the file came from.
    provenance: Optional[str] = None
    # The bytes the setup wrote, when it wrote the file.
    seeded_bytes: Optional[bytes] = None
    seeded_drive_id: Optional[str] = None
    seeded_item_id: Optional[str] = None


_setup = _Setup()


def _message_of(err: BaseException) -> str:
    """An exception's type and text. Some, such as a timeout, have no text of their own."""
    text = str(err)
    return f"{type(err).__name__}: {text}" if text else type(err).__name__


def _guid() -> str:
    """A random hex id, the shape the .NET tests use, so a stray file from any SDK matches the same name pattern."""
    return uuid.uuid4().hex


def _permissions_of(token: str) -> list[str]:
    """
    The permissions a token carries: its `roles`, and its `scp` split on spaces. An agentic user's token is
    delegated, so its permissions are in `scp`. Read here rather than with the SDK's code, so the setup doesn't
    depend on the code under test. An unreadable token carries none.
    """
    segments = token.split(".")
    if len(segments) < 2:
        return []

    try:
        payload = segments[1] + "=" * (-len(segments[1]) % 4)
        parsed = json.loads(base64.urlsafe_b64decode(payload))
    except ValueError:
        return []

    if not isinstance(parsed, dict):
        return []

    claims = cast(dict[str, Any], parsed)
    permissions: list[str] = []

    roles = claims.get("roles")
    if isinstance(roles, list):
        permissions.extend(role for role in cast(list[Any], roles) if isinstance(role, str) and role)

    scopes = claims.get("scp")
    if isinstance(scopes, str):
        permissions.extend(scopes.split())

    return permissions


def _can_read_files(permission: str) -> bool:
    """Whether a permission can read a file."""
    return re.match(r"(files|sites)\.", permission, re.IGNORECASE) is not None


def _can_write_files(permission: str) -> bool:
    """Whether a permission can write a file to a drive, which the setup needs to make one."""
    return (
        re.match(r"(files|sites)\.readwrite", permission, re.IGNORECASE) is not None
        or re.fullmatch(r"sites\.(fullcontrol|manage)\.all", permission, re.IGNORECASE) is not None
    )


def _sharing_token(url: str) -> str:
    """
    Graph's sharing token for `url`: `u!` and the URL's base64url, without padding. Written from Graph's
    documentation rather than taken from the helper, so the setup doesn't depend on the code under test.
    """
    return "u!" + base64.urlsafe_b64encode(url.encode("utf-8")).rstrip(b"=").decode("ascii")


async def _graph(client: httpx2.AsyncClient, method: str, path: str, text: Optional[str] = None) -> httpx2.Response:
    """A Graph call as the agentic user. Its errors are the caller's to handle."""
    headers = {"Authorization": f"Bearer {_setup.token}"}
    if text is not None:
        headers["Content-Type"] = "text/plain"
    return await client.request(method, f"{GRAPH_ROOT}{path}", content=text, headers=headers)


def _body_of(response: httpx2.Response) -> str:
    """The start of a response's body, for a reason that says what Graph answered."""
    body = response.text
    return f"{body[:512]}…" if len(body) > 512 else body


async def _prepare() -> None:
    """
    Gets the agentic user's Graph token, then a file to read, once for all the tests. Never raises. It records why it
    couldn't, so each test can say so.
    """
    if _setup.prepared:
        return

    _setup.prepared = True
    tokens = TokenManager(ClientCredentials(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, tenant_id=TENANT_ID))
    _setup.tokens = tokens

    try:
        # The scope the app asks for, so the token carries whatever the blueprint holds.
        token = await tokens.get_agentic_user_token(
            f"{GRAPH_ROOT}/.default", AGENTIC_APP_ID, AGENTIC_USER_ID, TENANT_ID
        )
    except Exception as err:
        _setup.unavailable_reason = f"could not get the agentic user's Graph token: {_message_of(err)}"
        return

    _setup.token = str(token) if token else None

    if not _setup.token:
        _setup.unavailable_reason = "the agentic user's Graph token came back empty"
        return

    _setup.permissions = _permissions_of(_setup.token)

    if not any(_can_read_files(permission) for permission in _setup.permissions):
        # A token can arrive carrying nothing that reads a file, as when the blueprint has no Graph file permission.
        # Naming the permissions it has says which is missing.
        if _setup.permissions:
            _setup.unavailable_reason = (
                "the agentic user's Graph token carries no Files.* or Sites.* permission "
                f"(has: {', '.join(_setup.permissions)})"
            )
        else:
            _setup.unavailable_reason = (
                "the agentic user's Graph token carries no permissions, so none is consented on the blueprint"
            )
        return

    async with httpx2.AsyncClient(timeout=30.0) as client:
        await _resolve_file(client)


async def _resolve_file(client: httpx2.AsyncClient) -> None:
    """
    Finds a file to read. A file named by `TEST_FILE_CONTENT_URL` comes first, because writing one needs a
    permission the helper doesn't, and a token that holds it can't show the read permission alone is enough.
    """
    if PRE_PROVISIONED_CONTENT_URL:
        parts = urlsplit(PRE_PROVISIONED_CONTENT_URL)
        if not parts.scheme or not parts.netloc:
            _setup.unavailable_reason = f"TEST_FILE_CONTENT_URL is not an absolute URL: '{PRE_PROVISIONED_CONTENT_URL}'"
            return

        _setup.content_url = PRE_PROVISIONED_CONTENT_URL
        _setup.provenance = "pre-provisioned (TEST_FILE_CONTENT_URL)"
        await _wait_until_resolvable(client, PRE_PROVISIONED_CONTENT_URL)
        return

    if not any(_can_write_files(permission) for permission in _setup.permissions):
        _setup.unavailable_reason = (
            "no TEST_FILE_CONTENT_URL is set and the agentic user's token carries no write permission, so the setup "
            "can't write a file to the agentic user's own drive. Either consent Files.ReadWrite.All on the blueprint, "
            "or set TEST_FILE_CONTENT_URL to the webUrl of a file already shared with the agentic user."
        )
        return

    await _seed_file(client)


async def _seed_file(client: httpx2.AsyncClient) -> None:
    """
    Writes a small file the tests own, which `delete_written_file` deletes.

    Its name has a space and a non-ASCII character on purpose. They make the file's `webUrl` percent-encoded, which
    is where the sharing token the helper builds could differ from the URL Teams sends. A unit test can't show that,
    because it checks the helper's encoding against its own expectation rather than against Graph.
    """
    try:
        drive_id = DRIVE_ID_SETTING

        if not drive_id:
            # The agentic user's own drive, so it can write and read the file as itself. A file anywhere else would
            # have to be shared with it first.
            drive = await _graph(client, "GET", "/v1.0/me/drive")
            if not drive.is_success:
                _setup.unavailable_reason = (
                    f"could not find the agentic user's own drive to write to: {drive.status_code} {_body_of(drive)}"
                )
                return

            drive_id = drive.json()["id"]

        text = f"teams-sdk integration seed {_guid()}\n"
        encoded_name = quote(f"teams-sdk integration {_guid()} caf\u00e9.txt", safe="")
        response = await _graph(client, "PUT", f"/v1.0/drives/{drive_id}/root:/{encoded_name}:/content", text)

        if not response.is_success:
            _setup.unavailable_reason = f"could not write a file: {response.status_code} {_body_of(response)}"
            return

        item = response.json()
        _setup.seeded_bytes = text.encode("utf-8")
        _setup.seeded_drive_id = drive_id
        _setup.seeded_item_id = item["id"]
        _setup.content_url = item["webUrl"]
        _setup.provenance = f"written by the setup to drive {drive_id}"

        await _wait_until_resolvable(client, item["webUrl"])
    except Exception as err:
        _setup.unavailable_reason = f"writing a file threw: {_message_of(err)}"


async def _wait_until_resolvable(client: httpx2.AsyncClient, content_url: str) -> None:
    """
    Waits until the file resolves through `/shares`, so a failure means the helper's fetch failed rather than that
    SharePoint hadn't caught up. This reads the file's metadata, not its bytes, so it doesn't do what the tests
    check.
    """
    path = f"/v1.0/shares/{_sharing_token(content_url)}/driveItem"

    try:
        for _ in range(5):
            response = await _graph(client, "GET", path)
            if response.is_success:
                return

            # Only a 404 is worth waiting out. A 401 or 403 is a permission problem that waiting won't fix.
            if response.status_code != 404:
                _setup.unavailable_reason = (
                    f"the file did not resolve through /shares: {response.status_code} {_body_of(response)}"
                )
                return

            await asyncio.sleep(2)

        _setup.unavailable_reason = "the file never resolved through /shares within 10 seconds"
    except Exception as err:
        _setup.unavailable_reason = f"resolving the file through /shares threw: {_message_of(err)}"


@pytest.fixture(scope="module", autouse=True)
def delete_written_file() -> Iterator[None]:
    """Deletes the file the setup wrote, after the last test. Never raises, so a stray file can't hide a test result."""
    yield

    if not _setup.seeded_drive_id or not _setup.seeded_item_id:
        return

    try:
        with httpx2.Client(timeout=30.0) as client:
            response = client.delete(
                f"{GRAPH_ROOT}/v1.0/drives/{_setup.seeded_drive_id}/items/{_setup.seeded_item_id}",
                headers={"Authorization": f"Bearer {_setup.token}"},
            )
        # The fixed name prefix makes a stray file easy to find if this ever stops working.
        _log.info("cleanup of the written file: %s", response.status_code)
    except Exception as err:
        _log.warning("cleanup of the written file threw: %s", _message_of(err))


def _require_file() -> str:
    """
    The URL of the file to read, or a skip that says why there's none. Logs the token's permissions and where the
    file came from, so a pass is clear about which grant made it work.
    """
    if _setup.unavailable_reason or not _setup.content_url:
        pytest.skip(_setup.unavailable_reason or "no file was found")

    _log.info("token permissions: %s", ", ".join(_setup.permissions))
    _log.info("file: %s", _setup.provenance)
    return _setup.content_url


@dataclass
class _Requests:
    """The agentic user's Graph token requests a selected credential made."""

    agentic: int = 0


def _selected_credential(recipient: Account) -> tuple[Optional[GraphCredential], _Requests]:
    """The Graph credential the app selects for `recipient`, with the token requests the app makes. Records each one."""
    requests = _Requests()

    # What the app's `_get_agentic_graph_token` does: the agentic user's token, or none without both IDs.
    async def get_agentic_graph_token(agentic: Account) -> Optional[TokenProtocol]:
        requests.agentic += 1
        if not agentic.agentic_app_id or not agentic.agentic_user_id or _setup.tokens is None:
            return None

        return await _setup.tokens.get_agentic_user_token(
            f"{GRAPH_ROOT}/.default", agentic.agentic_app_id, agentic.agentic_user_id, agentic.tenant_id or TENANT_ID
        )

    credential = select_files_credential(
        recipient=recipient,
        agentic_user_turn=is_agentic_user_turn(recipient),
        graph_base_url_root=GRAPH_ROOT,
        get_agentic_graph_token=get_agentic_graph_token,
    )
    return credential, requests


def _agentic_credential() -> tuple[GraphCredential, _Requests]:
    """The credential the app selects for the agentic user's turn."""
    credential, requests = _selected_credential(
        Account(id="agentic-user", agentic_app_id=AGENTIC_APP_ID, agentic_user_id=AGENTIC_USER_ID)
    )

    # Without a credential of its own, the agentic user reads nothing, and every test here would fail for that reason.
    assert credential is not None
    assert credential.actor == "agentic_user"
    return credential, requests


class _RecordingSharePointCredential:
    """A SharePoint credential that records each request. An agentic user's turn must never use it."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.credential = SharePointCredential(token=self._token)

    async def _token(self, scope: str, tenant_id: str) -> Optional[str]:
        self.requests.append((scope, tenant_id))
        return "not-a-real-token"


async def _drain(opened: OpenedFileStream) -> bytes:
    """Reads the whole body, as the unit tests read a stream."""
    return b"".join([chunk async for chunk in opened.chunks])


async def _real_download_url(content_url: str) -> str:
    """The file's download URL from Graph: a real SharePoint URL with a pre-authorized grant."""
    async with httpx2.AsyncClient(timeout=30.0) as client:
        response = await _graph(client, "GET", f"/v1.0/shares/{_sharing_token(content_url)}/driveItem")
    assert response.is_success, f"could not get the file's download URL: {response.status_code}"
    url = response.json().get("@microsoft.graph.downloadUrl")
    assert isinstance(url, str) and url, "Graph gave the file no download URL"
    return url


def _require_public_graph() -> None:
    """Skips a test that runs a turn through a real app, unless `TEST_GRAPH_BASEURL` is public Graph or unset."""
    if GRAPH_ROOT != "https://graph.microsoft.com":
        reason = "the app reads through public Graph, and TEST_GRAPH_BASEURL names another"
        _log.info("skipping: %s", reason)
        pytest.skip(reason)


class _RecordingInterceptor(Interceptor):
    """Records the host of each request the app's HTTP client sends, and how many were Graph `/shares` reads."""

    def __init__(self) -> None:
        self.hosts: list[str] = []
        self.share_reads = 0

    def request(self, ctx: InterceptorRequestContext) -> None:
        self.hosts.append(ctx.request.url.host)
        if ctx.request.url.host == "graph.microsoft.com" and ctx.request.url.path.startswith("/v1.0/shares/"):
            self.share_reads += 1


def _unsigned_jwt(claims: dict[str, str]) -> str:
    """A fake JWT that carries `claims`. The app reads only the claims, so the signature is filler."""
    segments = [{"alg": "RS256", "typ": "JWT"}, claims]
    encoded = [base64.urlsafe_b64encode(json.dumps(segment).encode()).rstrip(b"=").decode() for segment in segments]
    return ".".join([*encoded, "c2ln"])


@dataclass
class _TurnOutcome:
    """What a turn's handler saw. Simple values only, so a failed assertion can't print a URL or a token."""

    listed: int = 0
    byte_count: Optional[int] = None
    read_through_shares: Optional[bool] = None
    read_content_url: Optional[bool] = None
    share_reads: int = 0
    matches_seeded_bytes: Optional[bool] = None
    error_type: Optional[type[Exception]] = None
    actor: Optional[str] = None
    status: Optional[int] = None


async def _run_turn(
    content_url: str, recipient: dict[str, str], content: dict[str, str]
) -> tuple[_TurnOutcome, list[str]]:
    """
    Runs a personal message that carries the file at `content_url` through a real app with the app's
    credentials. `recipient` adds the agentic IDs, and `content` adds to the file's content. Returns what the handler
    saw, and the host of each request the app sent.
    """
    recorder = _RecordingInterceptor()
    app = App(
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        tenant_id=TENANT_ID,
        cloud=PUBLIC,
        client=ClientOptions(interceptors=[recorder]),
    )
    outcome = _TurnOutcome()

    async def read_the_file(ctx: ActivityContext[MessageActivity]) -> None:
        files = await ctx.files.list()
        outcome.listed = len(files)
        if len(files) != 1:
            return

        try:
            downloaded = await files[0].download()
        except Exception as err:
            outcome.error_type = type(err)
            if isinstance(err, (FileAccessError, FileCredentialError)):
                outcome.actor = err.actor
            if isinstance(err, FileAccessError):
                outcome.status = err.status
            return

        outcome.byte_count = len(downloaded.bytes)
        outcome.read_through_shares = "/v1.0/shares/u!" in downloaded.source_url
        outcome.read_content_url = downloaded.source_url == build_drive_item_content_url(content_url, GRAPH_ROOT)
        if _setup.seeded_bytes is not None:
            outcome.matches_seeded_bytes = downloaded.bytes == _setup.seeded_bytes

    app.on_message(read_the_file)

    turn = CoreActivity.model_validate(
        {
            "type": "message",
            "id": "activity-id",
            "channelId": "msteams",
            "serviceUrl": TURN_SERVICE_URL,
            "from": {"id": "user-id"},
            "recipient": {"id": "agent-id", "name": "Agent", **recipient},
            "conversation": {"id": "conversation-id", "conversationType": "personal", "tenantId": TENANT_ID},
            "channelData": {"tenant": {"id": TENANT_ID}},
            "attachments": [
                {
                    "contentType": FILE_DOWNLOAD_INFO_CONTENT_TYPE,
                    "contentUrl": content_url,
                    "name": "file.txt",
                    "content": {"uniqueId": "unique-id", "fileType": "txt", **content},
                }
            ],
        }
    )
    # A fake inbound token. The app's HTTP route validates the real one before it makes this call.
    activity_token = JsonWebToken(value=_unsigned_jwt({"serviceurl": TURN_SERVICE_URL, "tid": TENANT_ID}))
    await app.activity_processor.process_activity(app.plugins, ActivityEvent(body=turn, token=activity_token))
    outcome.share_reads = recorder.share_reads
    return outcome, recorder.hosts


class TestFilesAgentic:
    """Tests for which route a file is read through, on an agentic user's turn and on any other turn."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel"], ids=["personal", "group_chat", "channel"])
    async def test_reads_through_graph_in_every_scope(self, scope: str):
        """
        An agentic user's turn reads the file through Graph in personal, group chat and channel scope, and never asks
        for the bot's SharePoint token.
        """
        await _prepare()
        content_url = _require_file()
        graph_credential, requests = _agentic_credential()
        sharepoint_credential = _RecordingSharePointCredential()

        # The target names a tenant, so it's read as a bot's file card and its download URL is left unread.
        # This one answers 401, so the read would fail if it were requested.
        download_url = f"{GRAPH_ROOT}/v1.0/me?tempauth=not-a-real-tempauth"
        target = FileFetchTarget(scope=scope, download_url=download_url, content_url=content_url, tenant_id=TENANT_ID)

        async with open_file_stream(
            target, credential=graph_credential, sharepoint_credential=sharepoint_credential.credential
        ) as opened:
            downloaded = await _drain(opened)

        assert len(downloaded) > 0
        assert "/v1.0/shares/u!" in opened.source_url
        assert requests == _Requests(agentic=1)
        # The bot's SharePoint token is never requested on an agentic user's turn.
        assert sharepoint_credential.requests == []

        _log.info(
            "an agentic user's turn in %s read %d bytes through Graph",
            scope,
            len(downloaded),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel"], ids=["personal", "group_chat", "channel"])
    async def test_refuses_a_file_with_no_content_url_on_an_agentic_users_turn_before_any_request(self, scope: str):
        """An agentic user's turn reads only through Graph, so a file with no content URL fails with one error."""
        await _prepare()
        graph_credential, requests = _agentic_credential()

        urls: list[str] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            urls.append(str(request.url))
            return httpx2.Response(500)

        target = FileFetchTarget(scope=scope, download_url="https://files.invalid/never-fetched.txt")

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            with pytest.raises(RuntimeError, match="no content URL is available"):
                async with open_file_stream(target, client=client, credential=graph_credential):
                    pass

        assert urls == []
        assert requests == _Requests()

    @pytest.mark.asyncio
    async def test_gives_an_agentic_app_instance_with_no_user_no_credential_and_never_reads_through_graph(self):
        """
        An agentic app instance with no user gets no Graph credential, and a file with no download URL is not read.
        """
        await _prepare()
        content_url = _require_file()

        # The same agentic app instance acting as itself, with no user. Only an agentic user reads through Graph, and
        # the app's token would read as a different identity.
        credential, requests = _selected_credential(
            Account(id="agentic-app-instance", agentic_app_blueprint_id=CLIENT_ID, agentic_app_id=AGENTIC_APP_ID)
        )
        assert credential is None

        urls: list[str] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            urls.append(str(request.url))
            return httpx2.Response(500)

        # The file the agentic user reads in the tests above, with no download URL.
        target = FileFetchTarget(scope="personal", content_url=content_url)

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            with pytest.raises(RuntimeError, match="no download URL is available"):
                async with open_file_stream(target, client=client, credential=credential):
                    pass

        assert urls == []
        assert requests == _Requests()

    @pytest.mark.asyncio
    async def test_reads_the_file_through_ctx_files_on_an_agentic_users_turn(self):
        """On an agentic user's turn, a real app reads the file through Graph."""
        _require_public_graph()
        await _prepare()
        content_url = _require_file()

        # Graph can't resolve this sharing link, so the read falls back to the `contentUrl`.
        outcome, hosts = await _run_turn(
            content_url,
            recipient={
                "agenticAppBlueprintId": CLIENT_ID,
                "agenticAppId": AGENTIC_APP_ID,
                "agenticUserId": AGENTIC_USER_ID,
                "tenantId": TENANT_ID,
            },
            content={"downloadUrl": "https://files.invalid/never-fetched.txt"},
        )

        assert outcome.error_type is None
        assert outcome.listed == 1
        assert outcome.byte_count is not None and outcome.byte_count > 0
        assert outcome.read_through_shares is True
        if _setup.seeded_bytes is not None:
            # Only when the setup wrote the file. It shows the app read this file, which a 200 alone doesn't.
            assert outcome.matches_seeded_bytes is True

        # The link read, then the `contentUrl` read; the source is the `contentUrl` read's, not the link's.
        assert outcome.share_reads == 2
        assert outcome.read_content_url is True
        assert "files.invalid" not in hosts

        _log.info("an agentic user's turn through a real app read %d bytes through Graph", outcome.byte_count)

    @pytest.mark.asyncio
    async def test_fails_closed_on_an_agentic_users_turn_missing_its_ids(self):
        """An agentic user's turn with no agentic app ID fails before any request, rather than reading as the bot."""
        _require_public_graph()
        await _prepare()
        content_url = _require_file()

        # The agentic user ID marks the turn, but its token also needs the agentic app ID.
        outcome, hosts = await _run_turn(
            content_url,
            recipient={"agenticUserId": AGENTIC_USER_ID, "tenantId": TENANT_ID},
            content={"downloadUrl": "https://files.invalid/never-fetched.txt"},
        )

        assert outcome.listed == 1
        assert outcome.error_type is FileCredentialError
        assert outcome.actor == "agentic_user"
        requests_sent = len(hosts)
        assert requests_sent == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "recipient",
        [
            pytest.param({}, id="a bot"),
            pytest.param(
                {"agenticAppBlueprintId": CLIENT_ID, "agenticAppId": AGENTIC_APP_ID, "tenantId": TENANT_ID},
                id="an agentic app instance with no user",
            ),
        ],
    )
    async def test_does_not_list_a_file_with_no_download_url_on_any_other_turn(self, recipient: dict[str, str]):
        """On a turn that isn't an agentic user's, a real app reads files only from their download URL."""
        _require_public_graph()
        await _prepare()
        content_url = _require_file()

        # The file has no `downloadUrl`, only the content URL an agentic user would read through Graph.
        outcome, hosts = await _run_turn(content_url, recipient=recipient, content={})

        assert outcome.listed == 0
        requests_sent = len(hosts)
        assert requests_sent == 0

    @pytest.mark.asyncio
    async def test_reads_a_real_download_url_on_a_bot_turn_without_a_token(self):
        """A bot turn with no SharePoint credential reads the file's real pre-authorized download URL."""
        await _prepare()
        download_url = await _real_download_url(_require_file())
        target = FileFetchTarget(scope="personal", download_url=download_url, tenant_id=TENANT_ID)

        async with open_file_stream(target) as opened:
            downloaded = await _drain(opened)

        assert len(downloaded) > 0
        if _setup.seeded_bytes is not None:
            assert downloaded == _setup.seeded_bytes
