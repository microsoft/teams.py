"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

import logging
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
from microsoft_teams.apps.files import FileActor, FileCredentialError, FilesAccessor
from microsoft_teams.apps.files.download import GraphCredential
from microsoft_teams.apps.files_credential import select_files_credential

CONTENT_URL = "https://contoso.sharepoint.com/personal/a/Documents/report.pdf"
DOWNLOAD_URL = "https://contoso.sharepoint.com/personal/a/_layouts/15/download.aspx?UniqueId=1&tempauth=abc"


def _agentic_attachment(
    *,
    name: Optional[str] = "report.pdf",
    content_url: Optional[str] = CONTENT_URL,
    content: Optional[dict] = None,
) -> Attachment:
    """
    An attachment shaped the way the platform sends one to an Agentic User: a browsable `content_url`, and no
    `download_url` anywhere in `content`.
    """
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


class TestFilesAccessorWithNoDownloadUrl:
    @pytest.mark.asyncio
    async def test_surfaces_a_content_url_only_attachment_as_a_file(self):
        # An Agentic User's attachment carries a `content_url` and no `download_url`, so a mapper that requires
        # `download_url` returns an empty `list()` for every file in every scope.
        files = await FilesAccessor(_activity([_agentic_attachment()])).list()

        assert len(files) == 1
        assert files[0].name == "report.pdf"
        assert files[0].content_url == CONTENT_URL
        assert files[0].unique_id == "odsp-unique-id"
        assert files[0].extension == "pdf"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["groupChat", "channel"])
    async def test_skips_a_content_url_only_attachment_outside_personal_scope_on_a_turn_with_no_credential(
        self, scope: str
    ):
        # An agent in a group chat does receive these. Without an agentic user credential the dispatcher refuses them
        # outside `personal`, so surfacing one would put a handle in `list()` that then fails at `download()` with the
        # scope error.
        files = await FilesAccessor(_activity([_agentic_attachment()], scope)).list()

        assert files == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["groupChat", "channel"])
    async def test_surfaces_a_content_url_only_attachment_in_group_chat_and_channel_on_an_agentic_user_turn(
        self, scope: str
    ):
        # An @mentioned agent receives these outside `personal`, and Graph reads them as the agent's own identity.
        accessor = FilesAccessor(_activity([_agentic_attachment()], scope), credential=_credential("agentic_user"))
        files = await accessor.list()

        assert len(files) == 1
        assert files[0].scope == scope
        assert files[0].content_url == CONTENT_URL

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["groupChat", "channel"])
    async def test_skips_a_content_url_only_attachment_in_group_chat_and_channel_on_an_app_turn(self, scope: str):
        # The platform delivers files outside `personal` only to an agentic user, so an app identity keeps the scope
        # gate.
        accessor = FilesAccessor(_activity([_agentic_attachment()], scope), credential=_credential("app"))

        assert await accessor.list() == []

    @pytest.mark.asyncio
    async def test_skips_a_content_url_only_attachment_in_a_scope_it_does_not_recognize_even_for_an_agentic_user(self):
        # A conversation type the SDK has not seen stays closed, whoever the actor is.
        accessor = FilesAccessor(_activity([_agentic_attachment()], "meeting"), credential=_credential("agentic_user"))

        assert await accessor.list() == []

    @pytest.mark.asyncio
    async def test_still_surfaces_a_download_url_attachment_outside_personal_scope(self):
        # The scope condition rides on the content_url branch only, so `list()` still surfaces a pre-authorized
        # `download_url` outside `personal`, and `download()` raises the scope error. The platform delivers no
        # `download_url` there today, so this pins a defensive path.
        attachment = _agentic_attachment(
            content={"downloadUrl": "https://download.example/r.pdf?tempauth=abc", "fileType": "pdf"}
        )

        files = await FilesAccessor(_activity([attachment], "groupChat")).list()

        assert len(files) == 1

    @pytest.mark.asyncio
    async def test_skips_an_attachment_with_neither_url(self):
        attachment = _agentic_attachment(content_url=None, content={"fileType": "pdf"})

        files = await FilesAccessor(_activity([attachment])).list()

        assert files == []

    @pytest.mark.asyncio
    async def test_skips_an_attachment_with_no_name(self):
        files = await FilesAccessor(_activity([_agentic_attachment(name=None)])).list()

        assert files == []

    @pytest.mark.asyncio
    async def test_does_not_drop_the_rest_of_the_list_when_one_entry_is_unusable(self):
        files = await FilesAccessor(
            _activity([_agentic_attachment(content_url=None, content={}), _agentic_attachment()])
        ).list()

        assert len(files) == 1

    @pytest.mark.asyncio
    async def test_keeps_the_preauth_route_when_a_metadata_field_is_wrong_typed(self):
        # `unique_id` and `file_type` are metadata. Rejecting the whole `content` over one of them drops the
        # `download_url` beside it, and the file then routes through Graph and fails on a bot holding no Graph
        # credential, reporting a consent problem for what is really bad data.
        # Asserted in a group chat on a turn with no credential, where the Graph route is closed: a file surfaced here
        # can only have reached the list on its `download_url`.
        attachment = _agentic_attachment(
            content={"downloadUrl": "https://download.example/tempauth=abc", "uniqueId": 42, "fileType": 7}
        )

        files = await FilesAccessor(_activity([attachment], "groupChat")).list()

        assert len(files) == 1
        # Dropped one at a time rather than taken at face value, which would fail later in the sharing-url encoder.
        assert files[0].unique_id is None
        assert files[0].extension is None

    @pytest.mark.asyncio
    async def test_drops_only_the_wrong_typed_field(self):
        attachment = _agentic_attachment(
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
    async def test_does_not_open_the_graph_route_when_the_download_url_is_wrong_typed(self):
        # On a turn that isn't an agentic user's, a declared `download_url` the SDK could not use is a broken
        # attachment, not the agentic shape, so no route applies in any scope. Falling to Graph here would resolve a
        # payload already judged malformed, and would do it on whichever identity the turn happens to carry.
        attachment = _agentic_attachment(content={"downloadUrl": 42, "uniqueId": "odsp-unique-id", "fileType": "pdf"})

        assert await FilesAccessor(_activity([attachment], "groupChat")).list() == []
        assert await FilesAccessor(_activity([attachment])).list() == []

    @pytest.mark.asyncio
    async def test_opens_the_graph_route_for_content_that_declares_no_download_url(self):
        # The agentic shape itself, which is the one case the route exists for.
        assert len(await FilesAccessor(_activity([_agentic_attachment()])).list()) == 1


class TestFilesAccessorOnAnAgenticUsersTurnWithADownloadUrl:
    @pytest.mark.asyncio
    async def test_surfaces_an_attachment_whose_download_url_is_wrong_typed_on_an_agentic_user_turn(self):
        attachment = _agentic_attachment(content={"downloadUrl": 42, "uniqueId": "odsp-unique-id", "fileType": "pdf"})
        accessor = FilesAccessor(_activity([attachment], "groupChat"), credential=_credential("agentic_user"))

        files = await accessor.list()

        assert len(files) == 1
        assert files[0].content_url == CONTENT_URL

    @pytest.mark.asyncio
    async def test_skips_an_attachment_with_only_a_download_url_on_an_agentic_user_turn_which_download_could_not_open(
        self,
    ):
        attachment = _agentic_attachment(content_url=None, content={"downloadUrl": DOWNLOAD_URL, "fileType": "pdf"})
        accessor = FilesAccessor(_activity([attachment]), credential=_credential("agentic_user"))

        assert await accessor.list() == []

    @pytest.mark.asyncio
    async def test_logs_that_it_has_no_content_url_when_skipping_one_on_an_agentic_user_turn(self, caplog):
        attachment = _agentic_attachment(content_url=None, content={"downloadUrl": DOWNLOAD_URL, "fileType": "pdf"})
        accessor = FilesAccessor(_activity([attachment]), credential=_credential("agentic_user"))

        with caplog.at_level(logging.DEBUG, logger="microsoft_teams.apps.files.files_accessor"):
            await accessor.list()

        assert [r.getMessage() for r in caplog.records] == [
            "skipping file.download.info attachment at index 0; it has no content URL"
        ]

    @pytest.mark.asyncio
    async def test_skips_an_attachment_carrying_a_download_url_in_a_scope_an_agentic_user_turn_does_not_support(self):
        attachment = _agentic_attachment(content={"downloadUrl": DOWNLOAD_URL, "fileType": "pdf"})
        accessor = FilesAccessor(_activity([attachment], "meeting"), credential=_credential("agentic_user"))

        assert await accessor.list() == []


class TestFilesAccessorOnAnAgenticAppInstanceTurn:
    @pytest.mark.asyncio
    async def test_lists_an_attachment_with_only_a_download_url_as_on_2_2_2(self):
        async def resolve() -> Optional[str]:
            return "token"

        credential = GraphCredential(actor="agentic_user", token=resolve, agentic_app_instance=True)
        attachment = _agentic_attachment(content_url=None, content={"downloadUrl": DOWNLOAD_URL, "fileType": "pdf"})

        files = await FilesAccessor(_activity([attachment]), credential=credential).list()

        assert len(files) == 1
        assert files[0].name == "report.pdf"


def _recipient_credential(recipient: Account) -> GraphCredential:
    async def no_token() -> None:
        return None

    async def no_agentic_token(_identity: object) -> None:
        return None

    return select_files_credential(
        recipient=recipient,
        graph_base_url_root=None,
        get_app_graph_token=no_token,
        get_agentic_graph_token=no_agentic_token,
    )


class TestFilesAccessorForARoleOnlyAgenticUserRecipient:
    @pytest.mark.asyncio
    async def test_lists_attachments_the_same_as_for_an_agentic_user_id(self):
        attachments = [
            _agentic_attachment(name="both.pdf", content={"downloadUrl": DOWNLOAD_URL, "fileType": "pdf"}),
            _agentic_attachment(name="download.pdf", content_url=None, content={"downloadUrl": DOWNLOAD_URL}),
            _agentic_attachment(name="content.pdf"),
        ]
        role_only = _recipient_credential(Account(id="agent-id", role="agenticUser"))
        with_id = _recipient_credential(
            Account(id="agent-id", agentic_app_id="agentic-app-1", agentic_user_id="agentic-user-1")
        )

        role_only_names = [f.name for f in await FilesAccessor(_activity(attachments), credential=role_only).list()]
        with_id_names = [f.name for f in await FilesAccessor(_activity(attachments), credential=with_id).list()]

        assert role_only_names == with_id_names == ["both.pdf", "content.pdf"]

    @pytest.mark.asyncio
    async def test_fails_with_a_credential_error_before_any_request(self):
        calls: list[httpx2.Request] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            calls.append(request)
            return httpx2.Response(200, content=b"bytes")

        attachment = _agentic_attachment(content={"downloadUrl": DOWNLOAD_URL, "fileType": "pdf"})
        accessor = FilesAccessor(
            _activity([attachment]),
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
            credential=_recipient_credential(Account(id="agent-id", role="agenticUser")),
        )
        files = await accessor.list()

        with pytest.raises(FileCredentialError) as err:
            await files[0].download()

        assert err.value.cause == "agentic user recipient has no agentic app ID or agentic user ID"
        assert calls == []
