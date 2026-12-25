"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

from typing import List, Optional
from unittest.mock import AsyncMock

import httpx2
import pytest
from microsoft_teams.api import (
    FILE_DOWNLOAD_INFO_CONTENT_TYPE,
    Account,
    Attachment,
    ConversationAccount,
    MessageActivity,
)
from microsoft_teams.api.activities.typing import TypingActivity
from microsoft_teams.apps.files import FilesAccessor, IncomingFile, download
from microsoft_teams.apps.files.download import GraphCredential, SharePointCredential
from microsoft_teams.apps.files.errors import FileSharePointTokenError, FileUrlExpiredError
from microsoft_teams.apps.files.graph_share import encode_sharing_url

# A JWT-shaped token for SharePoint. Only its `aud` claim is read.
SP_TOKEN = "e30.eyJhdWQiOiAiMDAwMDAwMDMtMDAwMC0wZmYxLWNlMDAtMDAwMDAwMDAwMDAwIn0.sig"


def _activity_with(attachments: List[Attachment], conversation_type: Optional[str] = "personal") -> MessageActivity:
    return MessageActivity(
        id="activity-id",
        from_=Account(id="user-id"),
        recipient=Account(id="bot-id"),
        conversation=ConversationAccount(id="conversation-id", conversation_type=conversation_type),
        attachments=attachments,
    )


async def test_maps_a_file_download_info_attachment_to_an_incoming_file() -> None:
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        content_url="https://contoso.sharepoint.com/report.pdf",
        name="report.pdf",
        content={
            "downloadUrl": "https://download.example/report.pdf?tempauth=abc",
            "uniqueId": "odsp-unique-id",
            "fileType": "pdf",
        },
    )

    files = await FilesAccessor(_activity_with([attachment])).list()

    assert len(files) == 1
    file = files[0]
    assert file.unique_id == "odsp-unique-id"
    assert file.name == "report.pdf"
    assert file.extension == "pdf"
    assert file.scope == "personal"
    assert file.source == "botActivity"
    assert file.content_url == "https://contoso.sharepoint.com/report.pdf"
    assert file.raw is attachment


async def test_ignores_attachments_that_are_not_uploaded_files() -> None:
    card = Attachment(content_type="application/vnd.microsoft.card.adaptive", content={})

    files = await FilesAccessor(_activity_with([card])).list()

    assert files == []


async def test_skips_a_malformed_file_download_info_missing_download_url() -> None:
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="broken.pdf",
        content={"uniqueId": "no-url"},
    )

    files = await FilesAccessor(_activity_with([attachment])).list()

    assert files == []


async def test_skips_a_file_download_info_whose_content_fails_validation() -> None:
    # `content` is a dict but the wire shape is wrong (downloadUrl is not a string), so
    # `FileDownloadInfo.model_validate` would raise. The accessor must skip it, not throw.
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="broken.pdf",
        content={"downloadUrl": {"not": "a string"}},
    )

    files = await FilesAccessor(_activity_with([attachment])).list()

    assert files == []


async def test_skips_a_file_download_info_missing_a_name() -> None:
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        content={"downloadUrl": "https://download.example/anon"},
    )

    files = await FilesAccessor(_activity_with([attachment])).list()

    assert files == []


async def test_maps_a_file_that_has_no_unique_id() -> None:
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="anon.pdf",
        content={"downloadUrl": "https://download.example/anon.pdf"},
    )

    files = await FilesAccessor(_activity_with([attachment])).list()

    file = files[0]
    assert file.name == "anon.pdf"
    assert file.unique_id is None


async def test_defaults_the_scope_to_personal_when_conversation_type_is_absent() -> None:
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="a.pdf",
        content={"downloadUrl": "https://download.example/a.pdf", "uniqueId": "a"},
    )

    files = await FilesAccessor(_activity_with([attachment], conversation_type=None)).list()

    assert files[0].scope == "personal"


async def test_returns_empty_list_when_the_activity_has_no_attachments() -> None:
    files = await FilesAccessor(_activity_with([])).list()

    assert files == []


async def test_returns_empty_list_when_the_attachments_field_is_absent() -> None:
    activity = MessageActivity(
        id="activity-id",
        from_=Account(id="user-id"),
        recipient=Account(id="bot-id"),
        conversation=ConversationAccount(id="conversation-id", conversation_type="personal"),
    )

    files = await FilesAccessor(activity).list()

    assert files == []


async def test_returns_empty_list_for_non_message_activities() -> None:
    typing = TypingActivity(
        id="activity-id",
        from_=Account(id="user-id"),
        recipient=Account(id="bot-id"),
        conversation=ConversationAccount(id="conversation-id", conversation_type="personal"),
    )

    files = await FilesAccessor(typing).list()

    assert files == []


async def test_first_returns_the_first_mapped_file_or_none() -> None:
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="a.pdf",
        content={"downloadUrl": "https://download.example/a.pdf", "uniqueId": "a"},
    )

    assert await FilesAccessor(_activity_with([attachment])).first() is not None
    assert await FilesAccessor(_activity_with([])).first() is None


async def test_threads_the_shared_client_into_every_mapped_file() -> None:
    """The injected client must reach the download path; otherwise each download builds its own connection pool."""
    calls: List[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(str(request.url))
        return httpx2.Response(200, content=b"shared", headers={"content-type": "text/plain"})

    shared = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="notes.txt",
        content={"downloadUrl": "https://download.example/notes.txt?tempauth=abc"},
    )

    try:
        files = await FilesAccessor(_activity_with([attachment]), shared).list()
        downloaded = await files[0].download()
    finally:
        await shared.aclose()

    # A file that fell back to its own client would never hit this transport.
    assert calls == ["https://download.example/notes.txt?tempauth=abc"]
    assert downloaded.text() == "shared"


async def test_threads_the_attachment_tenant_and_the_sharepoint_credential_through_to_the_request() -> None:
    requests: List[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, content=b"threaded", headers={"content-type": "text/plain"})

    shared = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    token = AsyncMock(return_value=SP_TOKEN)
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="report.pdf",
        content={
            "downloadUrl": "https://contoso.sharepoint.com/personal/a/_layouts/15/download.aspx?UniqueId=1",
            "tenantId": "file-tenant",
        },
    )
    credential = SharePointCredential(token=token, conversation_tenant_id="conversation-tenant")

    try:
        file = await FilesAccessor(_activity_with([attachment]), shared, sharepoint_credential=credential).first()
        assert file is not None
        downloaded = await file.download()
    finally:
        await shared.aclose()

    assert downloaded.text() == "threaded"
    token.assert_awaited_once_with("https://contoso.sharepoint.com/.default", "file-tenant")
    assert len(requests) == 1
    assert requests[0].headers.get("Authorization") == f"Bearer {SP_TOKEN}"


async def test_falls_back_to_a_private_client_when_none_is_injected() -> None:
    """Omitting the client must still download, through a private client the download path creates and then closes."""
    created: List[httpx2.AsyncClient] = []
    real_client_cls = httpx2.AsyncClient

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b"private", headers={"content-type": "text/plain"})

    def fake_client_cls(*_args: object, **_kwargs: object) -> httpx2.AsyncClient:
        client = real_client_cls(transport=httpx2.MockTransport(handler))
        created.append(client)
        return client

    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="notes.txt",
        content={"downloadUrl": "https://download.example/notes.txt?tempauth=abc"},
    )

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(download.httpx2, "AsyncClient", fake_client_cls)
        files = await FilesAccessor(_activity_with([attachment])).list()
        downloaded = await files[0].download()

    assert len(files) == 1
    assert downloaded.text() == "private"
    # The download path owns the client it created, so it must also close it rather than leak the pool.
    assert len(created) == 1
    assert created[0].is_closed


async def test_closes_a_private_client_even_when_the_download_fails() -> None:
    """
    The success path is pinned above. This pins the failure path, which is the one that actually matters here.

    Expiry and denial are the headline error modes for this feature, so a failed download is a common path rather
    than an edge. The close lives in a `finally`, and a regression that moved it inside the `try` would leak a client
    per failed download while leaving the success test green.
    """
    created: List[httpx2.AsyncClient] = []
    real_client_cls = httpx2.AsyncClient

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401)

    def fake_client_cls(*_args: object, **_kwargs: object) -> httpx2.AsyncClient:
        client = real_client_cls(transport=httpx2.MockTransport(handler))
        created.append(client)
        return client

    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="notes.txt",
        content={"downloadUrl": "https://download.example/notes.txt?tempauth=abc"},
    )

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(download.httpx2, "AsyncClient", fake_client_cls)
        files = await FilesAccessor(_activity_with([attachment])).list()

        with pytest.raises(FileUrlExpiredError):
            await files[0].download()

    assert len(created) == 1
    assert created[0].is_closed


async def test_does_not_forward_the_shared_clients_authorization_header() -> None:
    """
    The shared client carries the bot's default headers, and its `Authorization` is for the Bot API, so it must never
    reach file storage.
    """
    seen: List[Optional[str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers.get("authorization"))
        return httpx2.Response(200, content=b"ok", headers={"content-type": "text/plain"})

    shared = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler),
        headers={"Authorization": "Bearer super-secret-app-token", "User-Agent": "teams.py-test/1.0"},
    )
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="notes.txt",
        content={"downloadUrl": "https://download.example/notes.txt?tempauth=abc"},
    )

    try:
        files = await FilesAccessor(_activity_with([attachment]), shared).list()
        await files[0].download()
    finally:
        await shared.aclose()

    assert seen == [None]


async def test_preserves_the_shared_clients_other_default_headers() -> None:
    """Stripping `Authorization` must not cost us the rest of the client's configuration."""
    seen: List[Optional[str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers.get("user-agent"))
        return httpx2.Response(200, content=b"ok", headers={"content-type": "text/plain"})

    shared = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler),
        headers={"Authorization": "Bearer super-secret-app-token", "User-Agent": "teams.py-test/1.0"},
    )
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="notes.txt",
        content={"downloadUrl": "https://download.example/notes.txt?tempauth=abc"},
    )

    try:
        files = await FilesAccessor(_activity_with([attachment]), shared).list()
        await files[0].download()
    finally:
        await shared.aclose()

    assert seen == ["teams.py-test/1.0"]


async def test_downloads_a_group_chat_file_surfaced_for_an_agentic_user_through_graph_as_the_agent() -> None:
    """
    The accessor and the dispatcher share one scope check. This walks both, so a group chat file an agentic user's
    `list()` surfaces is shown to also download, through Graph and as the agent.
    """
    requests: List[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, content=b"agentic bytes", headers={"content-type": "text/plain"})

    async def resolve() -> Optional[str]:
        return "agent-token"

    shared = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    # Unencoded, spaces included, the way the platform delivers it.
    content_url = "https://contoso.sharepoint.com/personal/a/Documents/Microsoft Teams Chat Files/report.txt"
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        content_url=content_url,
        name="report.txt",
        content={"uniqueId": "odsp-unique-id", "fileType": "txt"},
    )
    credential = GraphCredential(actor="agentic_user", token=resolve)

    try:
        file = await FilesAccessor(_activity_with([attachment], "groupChat"), shared, credential).first()
        assert file is not None
        downloaded = await file.download()
    finally:
        await shared.aclose()

    assert downloaded.text() == "agentic bytes"
    assert len(requests) == 1
    assert f"/shares/{encode_sharing_url(content_url)}/driveItem/content" in str(requests[0].url)
    assert "agent-token" in str(requests[0].headers.get("authorization"))


class TestAdditivity:
    """
    `credential` was added as a trailing parameter with a default, so a caller compiled against the published
    signatures keeps working. Python has no compile step, so a removed or reordered parameter surfaces as a
    `TypeError` at call time rather than a build failure, which makes exercising those call shapes worth more here
    than in a statically checked language.
    """

    @pytest.mark.asyncio
    async def test_files_accessor_still_accepts_its_pre_credential_positional_shape(self):
        # A real client rather than `None`, because `None` is valid in either slot and so cannot detect a reorder.
        # `FilesAccessor.__init__` is not keyword-only, so the second positional must stay `client`.
        client = httpx2.AsyncClient()

        try:
            accessor = FilesAccessor(_activity_with([]), client)

            assert accessor._client is client  # pyright: ignore[reportPrivateUsage]
            assert await accessor.list() == []
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_files_accessor_still_accepts_activity_alone(self):
        assert await FilesAccessor(_activity_with([])).list() == []

    def test_incoming_file_still_constructs_without_a_credential(self):
        from microsoft_teams.apps.files import IncomingFile

        # Keyword-only (`*`), so ordering cannot break; what would break is dropping a name or making one required.
        file = IncomingFile(
            name="notes.txt",
            scope="personal",
            source="botActivity",
            download_url="https://download.example/notes.txt?tempauth=abc",
        )

        assert file.name == "notes.txt"
        assert file.content_url is None


@pytest.mark.parametrize(
    "recipient,reason",
    [
        pytest.param(Account(id="bot-id"), "no_credential", id="a bot turn"),
        pytest.param(
            Account(id="bot-id", role="agenticAppInstance"),
            "unexpected_activity",
            id="an agentic app instance with no agentic app ID",
        ),
    ],
)
async def test_built_directly_without_a_sharepoint_credential_says_why_from_the_turn(recipient, reason) -> None:
    attachment = Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        name="report.pdf",
        content={"downloadUrl": "https://contoso.sharepoint.com/report.pdf"},
    )
    activity = _activity_with([attachment])
    activity.recipient = recipient
    [file] = await FilesAccessor(activity).list()

    with pytest.raises(FileSharePointTokenError) as err:
        await file.download()

    assert err.value.reason == reason


async def test_an_incoming_file_built_directly_without_a_credential_on_a_bot_turn_has_no_credential() -> None:
    file = IncomingFile(
        name="report.pdf",
        scope="personal",
        source="botActivity",
        download_url="https://contoso.sharepoint.com/report.pdf",
    )

    with pytest.raises(FileSharePointTokenError) as err:
        await file.download()

    assert err.value.reason == "no_credential"
