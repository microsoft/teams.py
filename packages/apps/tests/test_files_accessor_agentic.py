"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

from typing import Optional

import httpx2
import pytest
from microsoft_teams.api import (
    FILE_DOWNLOAD_INFO_CONTENT_TYPE,
    Account,
    Attachment,
    ConversationAccount,
    MessageActivity,
)
from microsoft_teams.apps.files import FileActor, FilesAccessor
from microsoft_teams.apps.files.download import GraphCredential
from microsoft_teams.apps.files.graph_share import encode_sharing_url

CONTENT_URL = "https://contoso.sharepoint.com/personal/a/Documents/report.pdf"


def _content_url_attachment(
    *,
    name: Optional[str] = "report.pdf",
    content_url: Optional[str] = CONTENT_URL,
    content: Optional[dict] = None,
) -> Attachment:
    """An attachment with a browsable `content_url` and no `download_url` anywhere in `content`."""
    return Attachment(
        content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
        content_url=content_url,
        name=name,
        content={"uniqueId": "odsp-unique-id", "fileType": "pdf"} if content is None else content,
    )


def _activity(attachments: list[Attachment], conversation_type: str = "personal") -> MessageActivity:
    return MessageActivity(
        id="activity-id",
        from_=Account(id="user-id"),
        recipient=Account(id="bot-id"),
        conversation=ConversationAccount(id="conversation-id", conversation_type=conversation_type),
        attachments=attachments,
    )


def _credential(actor: FileActor) -> GraphCredential:
    async def resolve() -> Optional[str]:
        return "token"

    return GraphCredential(actor=actor, token=resolve)


class TestFilesAccessorOnABotTurn:
    # Any turn that isn't an agentic user's reads a file from its `download_url`, so a file without one is not listed.

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel"])
    @pytest.mark.parametrize("actor", [None, "app"])
    async def test_skips_a_file_with_only_a_content_url(self, scope: str, actor: Optional[FileActor]):
        credential = _credential(actor) if actor else None
        accessor = FilesAccessor(_activity([_content_url_attachment()], scope), credential=credential)

        assert await accessor.list() == []

    @pytest.mark.asyncio
    async def test_still_surfaces_a_download_url_attachment_outside_personal_scope(self):
        # The scope check is applied at `download()`, so `list()` still surfaces a `download_url` outside `personal`,
        # and `download()` raises the scope error. A `download_url` isn't expected there, so this pins a defensive path.
        attachment = _content_url_attachment(
            content={"downloadUrl": "https://download.example/r.pdf?tempauth=abc", "fileType": "pdf"}
        )

        files = await FilesAccessor(_activity([attachment], "groupChat")).list()

        assert len(files) == 1

    @pytest.mark.asyncio
    async def test_skips_an_attachment_with_neither_url(self):
        attachment = _content_url_attachment(content_url=None, content={"fileType": "pdf"})

        files = await FilesAccessor(_activity([attachment])).list()

        assert files == []

    @pytest.mark.asyncio
    async def test_skips_an_attachment_with_no_name(self):
        attachment = _content_url_attachment(name=None, content={"downloadUrl": "https://download.example/r.pdf"})

        files = await FilesAccessor(_activity([attachment])).list()

        assert files == []

    @pytest.mark.asyncio
    async def test_does_not_drop_the_rest_of_the_list_when_one_entry_is_unusable(self):
        files = await FilesAccessor(
            _activity(
                [
                    _content_url_attachment(content_url=None, content={}),
                    _content_url_attachment(content={"downloadUrl": "https://download.example/r.pdf"}),
                ]
            )
        ).list()

        assert len(files) == 1

    @pytest.mark.asyncio
    async def test_keeps_the_download_url_when_a_metadata_field_is_wrong_typed(self):
        # `unique_id` and `file_type` are metadata. Rejecting the whole `content` over one of them would drop the
        # `download_url` beside it, and with it the file.
        attachment = _content_url_attachment(
            content={"downloadUrl": "https://download.example/tempauth=abc", "uniqueId": 42, "fileType": 7}
        )

        files = await FilesAccessor(_activity([attachment], "groupChat")).list()

        assert len(files) == 1
        # Dropped one at a time rather than taken at face value, which would fail later in the sharing-url encoder.
        assert files[0].unique_id is None
        assert files[0].extension is None

    @pytest.mark.asyncio
    async def test_drops_only_the_wrong_typed_field(self):
        attachment = _content_url_attachment(
            content={
                "downloadUrl": "https://download.example/tempauth=abc",
                "uniqueId": "odsp-unique-id",
                "fileType": 7,
            }
        )

        files = await FilesAccessor(_activity([attachment], "groupChat")).list()

        assert len(files) == 1
        assert files[0].unique_id == "odsp-unique-id"
        assert files[0].extension is None

    @pytest.mark.asyncio
    async def test_skips_a_file_whose_download_url_is_wrong_typed(self):
        attachment = _content_url_attachment(
            content={"downloadUrl": 42, "uniqueId": "odsp-unique-id", "fileType": "pdf"}
        )

        assert await FilesAccessor(_activity([attachment], "groupChat")).list() == []
        assert await FilesAccessor(_activity([attachment])).list() == []


# Only a pre-authorized URL is sent without a SharePoint token.
DOWNLOAD_URL = (
    "https://contoso.sharepoint.com/personal/a/_layouts/15/download.aspx?UniqueId=1&tempauth=not-a-real-tempauth"
)


def _recording_client() -> tuple[httpx2.AsyncClient, list[str]]:
    """A client that records the URL of every request, so which route `download()` took is observable."""
    urls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        urls.append(str(request.url))
        return httpx2.Response(200, content=b"bytes", headers={"content-type": "application/pdf"})

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), urls


def _attachment_with_download_url(*, content_url: Optional[str] = CONTENT_URL) -> Attachment:
    """An attachment carrying both a `download_url` and a `content_url`."""
    return _content_url_attachment(
        content_url=content_url,
        content={"downloadUrl": DOWNLOAD_URL, "uniqueId": "odsp-unique-id", "fileType": "pdf"},
    )


LINK = "https://contoso-my.sharepoint.com/:b:/g/personal/a/EaBcDeF?e=xYz12"


def _shares_url(sharing_url: str) -> str:
    return f"https://graph.microsoft.com/v1.0/shares/{encode_sharing_url(sharing_url)}/driveItem/content"


async def _urls_read_for(content: dict, scope: str = "personal") -> list[str]:
    """Download the one listed file on an agentic user's turn and return the URLs requested."""
    client, urls = _recording_client()
    attachment = _content_url_attachment(content={"uniqueId": "odsp-unique-id", "fileType": "pdf", **content})
    accessor = FilesAccessor(_activity([attachment], scope), client=client, credential=_credential("agentic_user"))
    files = await accessor.list()
    assert len(files) == 1
    await files[0].download()
    return urls


class TestFilesAccessorOnAnAgenticUserTurn:
    # An agentic user's turn reads files through Graph, via the sharing link in `downloadUrl` when there is one,
    # otherwise via `content_url`.

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel"])
    async def test_lists_it_and_download_reads_it_through_its_sharing_link(self, scope: str):
        assert await _urls_read_for({"downloadUrl": LINK}, scope) == [_shares_url(LINK)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "download_url",
        ["", "   ", "\t\n", "http://contoso-my.sharepoint.com/x", "/relative/link", f"\u00a0{LINK}", "https:/x"],
        ids=["empty", "spaces", "tab-newline", "http", "relative", "non-breaking-space", "one-slash"],
    )
    async def test_reads_the_content_url_when_the_download_url_is_not_an_https_link(self, download_url: str):
        assert await _urls_read_for({"downloadUrl": download_url}) == [_shares_url(CONTENT_URL)]

    @pytest.mark.asyncio
    async def test_reads_the_trimmed_link_when_it_is_padded_with_ascii_whitespace(self):
        assert await _urls_read_for({"downloadUrl": f" \t{LINK} \n"}) == [_shares_url(LINK)]

    @pytest.mark.asyncio
    async def test_reads_a_bare_https_prefix_as_a_link(self):
        assert await _urls_read_for({"downloadUrl": "https://"}) == [_shares_url("https://")]

    @pytest.mark.asyncio
    async def test_reads_a_link_whose_scheme_is_uppercase(self):
        upper = LINK.replace("https://", "HTTPS://")
        assert await _urls_read_for({"downloadUrl": upper}) == [_shares_url(upper)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel"])
    @pytest.mark.parametrize("tenant_id", ["tenant-1", "\u00a0"], ids=["tenant", "non-breaking-space"])
    async def test_reads_the_content_url_when_the_card_has_a_tenant(self, tenant_id: str, scope: str, caplog):
        urls = await _urls_read_for({"downloadUrl": LINK, "tenantId": tenant_id}, scope)

        assert urls == [_shares_url(CONTENT_URL)]
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tenant_id", ["", " \t", "\v\f\n\r"], ids=["empty", "space-tab", "other-ascii"])
    async def test_reads_the_link_when_the_cards_tenant_is_empty_after_trimming(self, tenant_id: str):
        assert await _urls_read_for({"downloadUrl": LINK, "tenantId": tenant_id}) == [_shares_url(LINK)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel"])
    async def test_lists_a_file_with_only_a_content_url(self, scope: str):
        accessor = FilesAccessor(_activity([_content_url_attachment()], scope), credential=_credential("agentic_user"))

        files = await accessor.list()

        assert len(files) == 1
        assert files[0].scope == scope
        assert files[0].content_url == CONTENT_URL
        assert files[0].unique_id == "odsp-unique-id"
        assert files[0].extension == "pdf"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel"])
    async def test_skips_a_file_with_no_content_url(self, scope: str):
        attachment = _attachment_with_download_url(content_url=None)
        accessor = FilesAccessor(_activity([attachment], scope), credential=_credential("agentic_user"))

        assert await accessor.list() == []

    @pytest.mark.asyncio
    async def test_still_skips_content_that_failed_to_parse(self):
        attachment = Attachment(
            content_type=FILE_DOWNLOAD_INFO_CONTENT_TYPE,
            content_url=CONTENT_URL,
            name="report.pdf",
            content="not-an-object",
        )
        accessor = FilesAccessor(_activity([attachment]), credential=_credential("agentic_user"))

        assert await accessor.list() == []

    @pytest.mark.asyncio
    async def test_still_skips_a_scope_it_does_not_recognize(self):
        accessor = FilesAccessor(
            _activity([_attachment_with_download_url()], "meeting"), credential=_credential("agentic_user")
        )

        assert await accessor.list() == []


class TestFilesAccessorOnAnAppTurnWithADownloadUrl:
    # The bot's own turn reads a personal file from its `download_url`, never through Graph.

    @pytest.mark.asyncio
    async def test_lists_a_personal_file_and_download_reads_it_from_the_download_url(self):
        client, urls = _recording_client()
        accessor = FilesAccessor(
            _activity([_attachment_with_download_url()]), client=client, credential=_credential("app")
        )

        files = await accessor.list()
        assert len(files) == 1

        await files[0].download()
        assert urls == [DOWNLOAD_URL]


class TestFilesAccessorOnAnAgenticAppInstanceTurn:
    # Only an agentic user reads through Graph. An agentic app instance gets no Graph credential, so its turn takes the
    # `download_url`, as any turn with no Graph credential does.

    @pytest.mark.asyncio
    async def test_lists_a_personal_file_and_download_reads_it_from_the_download_url(self):
        client, urls = _recording_client()
        activity = _activity([_attachment_with_download_url()])
        activity.recipient = Account(
            id="bot-id", agentic_app_id="agentic-app-id", agentic_app_blueprint_id="agentic-app-blueprint-id"
        )
        accessor = FilesAccessor(activity, client=client, credential=None)

        files = await accessor.list()
        assert len(files) == 1

        await files[0].download()
        assert urls == [DOWNLOAD_URL]
