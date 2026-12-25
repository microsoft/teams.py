"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import asyncio
import base64
import binascii
import json
import logging
import re
import weakref
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, Optional, Union, assert_never, cast
from urllib.parse import parse_qsl, urlsplit

import httpx2
from microsoft_teams.api import Account, ConversationType
from microsoft_teams.common.http.client_token import Token, resolve_token
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from opentelemetry.util.types import AttributeValue

from ..auth._sharepoint import ClientSecretSharePointTokenError, is_sharepoint_scope
from ..diagnostics._constants import (
    APP_ATTRIBUTE_NAMES,
    APP_AUTH_CREDENTIAL_KINDS,
    APP_AUTH_CREDENTIAL_USES,
    APP_AUTH_FLOWS,
    APP_AUTH_TENANT_SOURCES,
    APP_AUTH_TOKEN_RESULTS,
    APP_FILES_DOWNLOAD_ERROR_REASONS,
    APP_FILES_DOWNLOAD_NO_TOKEN_REASONS,
    APP_FILES_DOWNLOAD_ROUTES,
    APP_FILES_DOWNLOAD_TOKENS,
    APP_FILES_DOWNLOAD_URL_EXPIRED,
    APP_SPAN_NAMES,
)
from ..diagnostics._helpers import (
    entra_error_code_of,
    get_tracer,
    record_exception,
    record_files_download_request,
)
from .download_url_expiry import PRE_AUTHORIZED_PARAM, DownloadUrlExpiry, download_url_expiry
from .errors import (
    FileAccessError,
    FileActor,
    FileCredentialError,
    FileDownloadError,
    FileDownloadReason,
    FileScopeNotSupportedError,
    FileSharePointTokenError,
    FileSharePointTokenReason,
    FileUrlExpiredError,
    InlineImageAccessError,
    InlineImageTransformationError,
)
from .graph_share import build_drive_item_content_url, encode_sharing_url
from .types import AttachmentStyle

logger = logging.getLogger(__name__)


def _sharepoint_token_error(
    reason: FileSharePointTokenReason, detail: Optional[str] = None
) -> FileSharePointTokenError:
    """
    Build a `FileSharePointTokenError` whose message says more than its reason's default: for `unexpected_activity`,
    what was unexpected, and for `no_credential`, why there's no credential. Kept private so the constructor stays
    `FileSharePointTokenError(reason)`.

    Never the URL, the tenant or a token, for the same reason as `_sharepoint_token_message` in `errors.py`.
    """
    error = FileSharePointTokenError(reason)
    if detail:
        prefix = (
            "cannot download file: unexpected activity" if reason == "unexpected_activity" else "cannot download file"
        )
        error.args = (f"{prefix}: {detail}",)
    return error


# How much of an error body to keep. Enough for a Graph error envelope, small enough to never matter.
_ERROR_BODY_LIMIT = 2048

# How long an error body is waited on, in seconds. It only refines the error, so a host that sends the status and then
# stalls the body must not hold the failure back.
_ERROR_BODY_TIMEOUT_SECONDS = 5.0

# A JSON content type, including `+json` types and SharePoint's `application/json;odata=…`.
_JSON_CONTENT_TYPE = re.compile(r"[/+]json\b", re.IGNORECASE)

# Trims ASCII whitespace only: space, tab, line feed, vertical tab, form feed and carriage return.
_ASCII_WHITESPACE = " \t\n\v\f\r"

# The `Prefer` value sent on every Graph read on an agentic user's turn.
# `redeemSharingLink` asks Graph to redeem a sharing link for the agentic user.
# `useGraphUrl` asks Graph to keep the download on a Graph address rather than redirecting to SharePoint, where the
# tenant supports it.
# Redeeming adds the agentic user to the file's access list.
# Graph ignores either value where it does not apply.
_AGENTIC_USER_GRAPH_PREFER = "redeemSharingLink, useGraphUrl"

# A weak reference to the task sending a file request and its redirects, while it sends.
_sending_file_request: ContextVar[Optional["weakref.ref[asyncio.Task[Any]]"]] = ContextVar(
    "_sending_file_request", default=None
)


class _FileRequestLogFilter(logging.Filter):
    """
    Drops the records the `httpx2`, `httpcore2.http11` and `httpcore2.http2` loggers write in the task sending a file
    request, while it sends.
    Records from other tasks, including tasks and threads started during the send, pass through.
    A request an interceptor makes inline in the sending task is dropped too.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        sender = _sending_file_request.get()
        if sender is None:
            return True
        try:
            task = sender()
            return task is None or task is not asyncio.current_task()
        except RuntimeError:
            # A thread with no running event loop, such as one started with `asyncio.to_thread`.
            return True


# A logger's filter sees only the records that logger creates, so each of these loggers gets one.
_FILE_REQUEST_LOG_FILTER = _FileRequestLogFilter()
for _logger_name in ("httpx2", "httpcore2.http11", "httpcore2.http2"):
    logging.getLogger(_logger_name).addFilter(_FILE_REQUEST_LOG_FILTER)


@dataclass
class FileFetchTarget:
    """The minimal file description the download dispatcher needs to open a byte stream."""

    scope: ConversationType
    """Conversation scope."""

    download_url: Optional[str] = None
    """
    The attachment's download URL: on a bot's turn, a personal file's short-lived download URL; on an agentic user's
    turn, the file's sharing link when it is one, read through Graph.
    """

    content_url: Optional[str] = None
    """
    Browsable URL to the item in OneDrive/SharePoint.
    Required on an agentic user's turn: it's read through Graph when there's no sharing link, and after a link read
    that fails with 400, 403 or 404.
    """

    content_type: Optional[str] = None
    """MIME type reported by the incoming file, used as a fallback when the response omits one."""

    attachment_style: AttachmentStyle = "file"
    """
    How the file was attached; see `AttachmentStyle`.
    An `inlineImage` is read from `content_url` with the Bot API credential, in any scope.
    Defaults to `file`.
    """

    tenant_id: Optional[str] = None
    """
    The tenant to acquire the SharePoint token for `download_url` in, from the attachment. When absent,
    `SharePointCredential.conversation_tenant_id` is used.
    On an agentic user's turn, a card that names a tenant is a bot's file card.
    """


@dataclass
class GraphCredential:
    """
    Supplies a bearer token for Graph, and names the identity it belongs to.

    Resolved at fetch time rather than stored on the file handle, so a handle stays inert and a token is never
    acquired before it is needed. Returning `None` for the token means no credential is available, which surfaces as
    a `FileCredentialError` before any request is made.

    `base_url_root` is carried here so a new code path cannot wire the token through and forget its destination.
    """

    actor: FileActor
    """Which identity this credential belongs to."""

    token: Callable[[], Awaitable[Optional[str]]]
    """Resolves the bearer token, or `None` when no credential is available."""

    base_url_root: Optional[str] = None
    """Graph host root, e.g. `https://graph.microsoft.com`. The API version is appended at the point of use."""


class UnexpectedActivityError(Exception):
    """
    Raised by `GraphCredential.token` when the activity isn't one Teams sends, so no token was requested. The message
    says how. Reading a file then raises a `FileCredentialError` that says so, instead of the guidance for missing
    permissions. Internal.
    """


@dataclass
class BotApiCredential:
    """
    The Bot API token for reading inline images, and the identity it belongs to.

    It is the turn's API client token, so an agentic identity reads as itself.
    Resolved at fetch time, so a turn that never downloads an inline image never acquires one.
    """

    actor: FileActor
    """Which identity this credential belongs to."""

    token: Token
    """Resolves the bearer token, or `None` when no credential is available."""

    service_url: Optional[str] = None
    """
    The activity's `service_url`, the base the turn's replies are sent to.

    Carried with the token so the token is never sent without its allowed destination.
    An inline image under a different URL is refused before the token is resolved.
    When absent, every inline image is refused.
    """


@dataclass
class SharePointCredential:
    """
    Supplies an app-only SharePoint token for a personal file's `download_url`: the bot's on a bot's turn, or the
    agentic app instance's own on an agentic app instance's turn.

    Never built for an agentic user's turn. Resolved at fetch time, so a turn that never downloads a file never acquires
    one.
    """

    token: Callable[[str, str], Awaitable[Optional[str]]]
    """
    Acquires an app-only token for a scope in a tenant, as `token(scope, tenant_id)`. `None` means no token.

    Raises `ClientSecretSharePointTokenError` when the token it got was issued for a client secret.
    """

    conversation_tenant_id: Optional[str] = None
    """The conversation's tenant, used when the attachment carries no `tenant_id`."""

    kind: Optional[str] = None
    """
    The kind of credential the token comes from, as reported in telemetry. `none` means no token is ever
    available.
    """


_SINGLE_DOT_SEGMENTS = frozenset({".", "%2e"})
_DOUBLE_DOT_SEGMENTS = frozenset({"..", ".%2e", "%2e.", "%2e%2e"})

_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


def _resolve_dot_segments(path: str) -> str:
    """
    Resolve `.` and `..` segments in a URL path.

    `urlsplit` keeps them verbatim, so a path such as `/amer/../evil` would otherwise compare as being under `/amer`.

    A percent-encoded dot counts as a dot, following the URL standard, so `%2e%2e` climbs out just as `..` does.
    `%2f` is left alone, so a segment such as `..%2f..%2f` stays literal.
    """
    resolved: list[str] = []

    for segment in path.lstrip("/").split("/"):
        folded = segment.lower()
        if folded in _SINGLE_DOT_SEGMENTS:
            continue
        if folded in _DOUBLE_DOT_SEGMENTS:
            if resolved:
                resolved.pop()
            continue
        resolved.append(segment)

    return "/" + "/".join(resolved)


def is_under_service_url(url: str, service_url: Optional[str]) -> bool:
    """
    Whether `url` is under `service_url`: both https, the same origin, and a path starting with the service URL's
    path.

    Both are parsed first, and their dot segments are resolved, so a path cannot climb out of the service URL's path.
    The scheme and host compare case-insensitively.
    The path compares case-sensitively, apart from the hex digits of percent-escapes, which mean the same in any case.
    """
    if not service_url:
        return False

    try:
        target = urlsplit(url)
        base = urlsplit(service_url)
        origins_match = (target.scheme.lower(), target.hostname, target.port) == (
            base.scheme.lower(),
            base.hostname,
            base.port,
        )
    except ValueError:
        return False

    if base.scheme.lower() != "https" or not origins_match:
        return False

    # Normalizes to exactly one trailing `/` so a path such as `/amer` cannot match `/americas`.
    base_path = _normalize_percent_escapes(_resolve_dot_segments(base.path).rstrip("/") + "/")
    return _normalize_percent_escapes(_resolve_dot_segments(target.path)).startswith(base_path)


def _normalize_percent_escapes(path: str) -> str:
    """Uppercase the hex digits of each percent-escape, leaving every other character as it is."""
    return _PERCENT_ESCAPE.sub(lambda match: match.group(0).upper(), path)


@dataclass
class OpenedFileStream:
    """A freshly opened, single-consumption byte stream plus the metadata resolved while opening it."""

    chunks: AsyncIterator[bytes]
    """The raw response body stream. Uncapped; the caller bounds it."""

    source_url: str
    """
    The URL the bytes were fetched from.
    On an agentic user's turn, when the file is read through its sharing link, the encoded link in the URL is replaced
    by `u!redacted`.
    """

    content_type: str
    """MIME type resolved from the response, falling back to the incoming file's."""


def is_agentic_user_scope(scope: ConversationType) -> bool:
    """
    Whether an agentic user's file in this scope may be read through Graph: `personal`, `groupChat` and `channel`.

    Shared by the attachment mapper and the download dispatcher so the two cannot drift: a file `list()` surfaces on an
    agentic user's turn is always one `download()` will open. Any other scope stays closed.
    """
    return scope in ("personal", "groupChat", "channel")


def is_agentic_turn(recipient: Optional[Account]) -> bool:
    """
    Whether the inbound activity's recipient is an agentic app instance or an agentic user: its role is
    `agenticUser` or `agenticAppInstance` (in any letter case), or it has an agentic app ID, agentic user ID or
    agentic app blueprint ID. Such a recipient never uses the bot's SharePoint token.
    """
    if recipient is None:
        return False

    return (recipient.role or "").lower() in ("agenticuser", "agenticappinstance") or bool(
        recipient.agentic_app_id or recipient.agentic_user_id or recipient.agentic_app_blueprint_id
    )


def is_teams_turn(channel_id: Optional[str]) -> bool:
    """
    Whether the inbound activity is from Teams, including a Teams sub-channel such as `msteams:COPILOT`. Only a Teams
    turn uses the bot's SharePoint token. On any other channel the sender controls the attachment, so the bot's token
    could be sent to any SharePoint file the bot can read.
    """
    return bool(channel_id) and str(channel_id).split(":", 1)[0] == "msteams"


@asynccontextmanager
async def open_file_stream(
    target: FileFetchTarget,
    *,
    prior_fetch_succeeded: bool = False,
    client: Optional[httpx2.AsyncClient] = None,
    credential: Optional[GraphCredential] = None,
    bot_api_credential: Optional[BotApiCredential] = None,
    sharepoint_credential: Optional[SharePointCredential] = None,
    agentic_turn: bool = False,
    teams_turn: bool = True,
) -> AsyncGenerator[OpenedFileStream]:
    """
    Open a byte stream for an inbound file, so every scope's receive path extends this one place rather than branching
    in callers.

    On an agentic user's turn, a file is read as that user through Graph, by its sharing link when the card has one and
    otherwise by its `content_url`, in `personal`, `groupChat` and `channel`.
    Reading a file through its sharing link adds the agentic user to the people the link gives access to, with the
    access the link grants (which can include edit), until the file's owner removes it.
    On any other turn, a `personal` file is read from its `download_url`. Everything else raises
    `FileScopeNotSupportedError`.

    `credential` is the identity used to read the file through Graph. On an agentic user's turn the file is always read
    this way.

    `sharepoint_credential` is used for a personal file's `download_url` on a bot's or an agentic app instance's turn.
    When absent, only a pre-authorized download URL is fetched, without a token, and any other URL fails without a
    request. An agentic user's turn has none, and the bot's token is never sent for an agentic app instance or an
    agentic user.

    `agentic_turn` says the recipient is an agentic app instance or an agentic user (see `is_agentic_turn`), and
    `teams_turn` says the activity is from Teams (see `is_teams_turn`). They only change the error raised when there's
    no `sharepoint_credential`.
    """
    # Inline images live on the Bot API, so neither file route nor its scope restriction applies.
    if target.attachment_style == "inlineImage":
        async with _open_inline_image_stream(target, client=client, credential=bot_api_credential) as opened:
            yield opened
        return

    if credential is not None and credential.actor == "agentic_user":
        async with _open_agentic_file_stream(target, client=client, credential=credential) as opened:
            yield opened
        return

    if target.scope == "personal":
        async with _open_personal_file_stream(
            target,
            prior_fetch_succeeded=prior_fetch_succeeded,
            client=client,
            sharepoint_credential=sharepoint_credential,
            agentic_turn=agentic_turn,
            teams_turn=teams_turn,
        ) as opened:
            yield opened
        return

    raise FileScopeNotSupportedError(target.scope)


@asynccontextmanager
async def _open_agentic_file_stream(
    target: FileFetchTarget,
    *,
    client: Optional[httpx2.AsyncClient],
    credential: GraphCredential,
) -> AsyncGenerator[OpenedFileStream]:
    """
    Read a file on an agentic user's turn, through Graph by its sharing link or its `content_url`, as the agentic user.
    The bot's SharePoint token is never requested or sent.
    """
    if not is_agentic_user_scope(target.scope):
        raise FileScopeNotSupportedError(target.scope)

    if not target.content_url:
        raise RuntimeError("cannot download file: no content URL is available")

    # The sharing link an agentic user's file is read by: the card's trimmed `download_url`, when it starts with
    # `https://` in any letter case.
    # A bot's file card has none: one that names a tenant, or whose `download_url` has a `tempauth` parameter.
    # Its file is read by `content_url`.
    tenant_id = (target.tenant_id or "").strip(_ASCII_WHITESPACE)
    link = (target.download_url or "").strip(_ASCII_WHITESPACE)
    is_link = not tenant_id and link.lower().startswith("https://") and not _is_pre_authorized_url(link)

    content_url = target.content_url

    async with AsyncExitStack() as stack:
        with get_tracer().start_as_current_span(
            APP_SPAN_NAMES.files_download,
            kind=SpanKind.INTERNAL,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            # The span describes the read that produced the result.
            outcome: dict[str, AttributeValue] = {}

            async def read(sharing_url: str, route: str) -> OpenedFileStream:
                attributes: dict[str, AttributeValue] = {APP_ATTRIBUTE_NAMES.files_download_route: route}
                span_attributes: dict[str, AttributeValue] = {}
                try:
                    return await stack.enter_async_context(
                        _open_graph_file_stream(
                            target,
                            sharing_url,
                            client=client,
                            credential=credential,
                            route=route,
                            attributes=attributes,
                            span_attributes=span_attributes,
                        )
                    )
                finally:
                    outcome.clear()
                    outcome.update(attributes)
                    outcome.update(span_attributes)

            try:
                if is_link:
                    opened = await _read_link_falling_back_to_content_url(read, link, content_url, outcome)
                else:
                    opened = await read(content_url, APP_FILES_DOWNLOAD_ROUTES.content_url)
            except BaseException:
                # Set without a description; the span records the route, status, error reason and error code.
                span.set_status(Status(StatusCode.ERROR))
                raise
            finally:
                span.set_attributes(outcome)

        # The span ends here, so it covers the request but not the caller reading the bytes.
        yield opened


async def _read_link_falling_back_to_content_url(
    read: Callable[[str, str], Awaitable[OpenedFileStream]],
    link: str,
    content_url: str,
    outcome: dict[str, AttributeValue],
) -> OpenedFileStream:
    """
    Read a file by its sharing link, and when the link read gets a 400, 403 or 404, by its `content_url` once.

    When both reads fail with a status, the `content_url` read's error is raised, with the link read's error as its
    cause.
    """
    try:
        return await read(link, APP_FILES_DOWNLOAD_ROUTES.link)
    except (FileAccessError, FileDownloadError) as error:
        # Only a 403, or a 400 or 404, falls back to `content_url`.
        if not (error.status == 403 if isinstance(error, FileAccessError) else error.status in (400, 404)):
            raise
        link_error = error

    # Read outside the `except` block, so the `content_url` read's error doesn't chain to the link error twice.
    answer = (
        f"status {link_error.status}, code {link_error.error_code}"
        if link_error.error_code
        else f"status {link_error.status}"
    )
    logger.warning(
        f"the file's sharing link couldn't be read ({answer}), so the SDK is reading its content_url on the "
        "developer's behalf"
    )
    try:
        return await read(content_url, APP_FILES_DOWNLOAD_ROUTES.fallback)
    except (FileAccessError, FileDownloadError) as content_url_error:
        message = content_url_error.args[0]
        separator = " " if message.endswith(".") else ". "
        content_url_error.args = (
            f"{message}{separator}The file's sharing link was also tried and failed ({answer}); see __cause__.",
        )
        raise content_url_error from link_error
    finally:
        outcome[APP_ATTRIBUTE_NAMES.files_download_link_status] = link_error.status


async def _send_following_https_redirects(http: httpx2.AsyncClient, request: httpx2.Request) -> httpx2.Response:
    """
    Send a streaming request, following redirects only while they stay on HTTPS.

    Storage answers with a 302 to the host actually holding the bytes, so redirects have to be followed. They must
    not be followed *down* to plaintext: an `https` to `http` hop would put the file on the wire in the clear.
    `follow_redirects=True` would take that hop silently, so the walk is done here instead, one hop at a time.

    Each next request is built by httpx2 rather than by hand, which keeps its own header rules, including dropping
    `Authorization` when the redirect leaves the origin.

    httpx2 applies `max_redirects` only when it follows redirects itself, so the ceiling is read off the client
    here. A caller who sets their own limit keeps it.

    While it runs, the records the `httpx2`, `httpcore2.http11` and `httpcore2.http2` loggers write in this task are
    dropped.
    See `_FileRequestLogFilter`.
    """
    task = asyncio.current_task()
    token = _sending_file_request.set(weakref.ref(task) if task else None)
    try:
        response = await http.send(request, stream=True, follow_redirects=False)

        for _ in range(http.max_redirects):
            if not response.is_redirect or response.next_request is None:
                return response

            next_request = response.next_request
            if next_request.url.scheme != "https":
                await response.aclose()
                raise RuntimeError(
                    "cannot download file: a redirect destination must use https, got "
                    f"'{next_request.url.scheme}://{next_request.url.host}'. "
                    "The file's bytes would cross that hop in the clear."
                )

            await response.aclose()
            response = await http.send(next_request, stream=True, follow_redirects=False)

        if not response.is_redirect or response.next_request is None:
            return response

        await response.aclose()
        raise RuntimeError("cannot download file: too many redirects")
    finally:
        _sending_file_request.reset(token)


@asynccontextmanager
async def _open_personal_file_stream(
    target: FileFetchTarget,
    *,
    prior_fetch_succeeded: bool,
    client: Optional[httpx2.AsyncClient],
    sharepoint_credential: Optional[SharePointCredential],
    agentic_turn: bool,
    teams_turn: bool,
) -> AsyncGenerator[OpenedFileStream]:
    url = target.download_url

    if not url:
        raise RuntimeError("cannot download file: no download URL is available")

    if not url.lower().startswith("https://"):
        raise RuntimeError("cannot download file: download URL must use https")

    owns_client = client is None
    http = client or httpx2.AsyncClient()

    try:
        with get_tracer().start_as_current_span(
            APP_SPAN_NAMES.files_download,
            kind=SpanKind.INTERNAL,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                response = await _fetch_personal_file(
                    http,
                    url,
                    target,
                    span,
                    prior_fetch_succeeded=prior_fetch_succeeded,
                    sharepoint_credential=sharepoint_credential,
                    agentic_turn=agentic_turn,
                    teams_turn=teams_turn,
                )
            except BaseException as err:
                # A cancelled download is recorded as an error too, as any other exception is.
                record_exception(span, err)
                raise

        # The span ends here, so it covers the request but not the caller reading the bytes.
        try:
            content_type = response.headers.get("content-type") or target.content_type or "application/octet-stream"
            yield OpenedFileStream(chunks=response.aiter_bytes(), source_url=url, content_type=content_type)
        finally:
            await response.aclose()
    finally:
        if owns_client:
            await http.aclose()


async def _fetch_personal_file(
    http: httpx2.AsyncClient,
    url: str,
    target: FileFetchTarget,
    span: Span,
    *,
    prior_fetch_succeeded: bool,
    sharepoint_credential: Optional[SharePointCredential],
    agentic_turn: bool,
    teams_turn: bool,
) -> httpx2.Response:
    """
    Fetch a personal file's `download_url`, with an app-only SharePoint token when one can be acquired (the bot's, or
    an agentic app instance's own), and record on `span` whether a token was sent and the response's status.

    Without a token, only a pre-authorized URL is sent. Any other URL raises `FileSharePointTokenError` without a
    request, because SharePoint would reject it. A response whose status isn't a success raises `FileUrlExpiredError`,
    `FileAccessError` or `FileDownloadError`.

    Returns the response, still streaming, only when it succeeded. The caller closes it.
    """
    bearer, no_token_reason, failure, detail = await _try_resolve_sharepoint_token(
        url, target, sharepoint_credential, agentic_turn=agentic_turn, teams_turn=teams_turn
    )
    credential_kind = sharepoint_credential.kind if sharepoint_credential else APP_AUTH_CREDENTIAL_KINDS.none
    pre_authorized = _is_pre_authorized_url(url)
    stopped = not bearer and not pre_authorized

    # Low-cardinality only, since the counter shares them. Never the URL, which can carry a credential of its own.
    attributes: dict[str, AttributeValue] = {
        APP_ATTRIBUTE_NAMES.files_download_token: (
            APP_FILES_DOWNLOAD_TOKENS.sent if bearer else APP_FILES_DOWNLOAD_TOKENS.not_sent
        ),
        APP_ATTRIBUTE_NAMES.files_download_url_pre_authorized: pre_authorized,
        APP_ATTRIBUTE_NAMES.files_download_stopped: stopped,
    }
    if no_token_reason:
        attributes[APP_ATTRIBUTE_NAMES.files_download_no_token_reason] = _no_token_reason_attribute(no_token_reason)
    if credential_kind:
        attributes[APP_ATTRIBUTE_NAMES.auth_credential_kind] = credential_kind
    span.set_attributes(attributes)

    if stopped:
        # Only a pre-authorized URL works without a token. SharePoint would reject any other with a 401 that doesn't say
        # why, so the request isn't sent and the error says why instead.
        record_files_download_request(attributes)
        stop_error = _sharepoint_token_error(no_token_reason or "credential_failed", detail)
        if failure is not None:
            raise stop_error from failure
        raise stop_error

    if not bearer:
        logger.debug("no SharePoint token, so the pre-authorized download URL is sent without one")

    # Send only the bot's SharePoint token, or nothing. The shared client is configured with the bot's default
    # headers, so strip `Authorization` off this request rather than assuming the client carries none; otherwise
    # the client's own token would be sent to file storage.
    request = http.build_request("GET", url)
    request.headers.pop("Authorization", None)
    if bearer:
        request.headers["Authorization"] = f"Bearer {bearer}"

    try:
        # Redirects are followed, because without it a storage 302 never resolves: it isn't 2xx, so it would fall
        # through to the error arm below and raise `FileDownloadError` with reason `failed`.
        # They are followed one hop at a time so a downgrade to plaintext can be refused.
        response = await _send_following_https_redirects(http, request)
    except BaseException as error:
        # Counted when the request fails, and also when the caller is cancelled while it's in flight, with which one
        # it was. The error itself is raised unchanged.
        attributes[APP_ATTRIBUTE_NAMES.files_download_error_reason] = (
            APP_FILES_DOWNLOAD_ERROR_REASONS.cancelled
            if isinstance(error, asyncio.CancelledError)
            else APP_FILES_DOWNLOAD_ERROR_REASONS.network
        )
        span.set_attributes(attributes)
        record_files_download_request(attributes)
        raise

    attributes[APP_ATTRIBUTE_NAMES.http_response_status_code] = response.status_code
    span.set_attribute(APP_ATTRIBUTE_NAMES.http_response_status_code, response.status_code)

    if response.is_success:
        record_files_download_request(attributes)
        return response

    # Classified before the request is counted, so the counter gets the error reason too. The request was sent, so
    # it's counted even when the caller is cancelled while the error body is read.
    try:
        error = await _download_url_error(
            url, response, attributes, span, token_sent=bool(bearer), prior_fetch_succeeded=prior_fetch_succeeded
        )
    finally:
        record_files_download_request(attributes)
        await response.aclose()
    raise error


def _download_url_refused_error(
    status: int, error_code: Optional[str], expiry: Literal["fresh", "unknown"]
) -> FileAccessError:
    """
    The error for SharePoint refusing the bot's request for a download URL that isn't known to have expired.

    Never the URL or the response body: telemetry records this message on the download span.
    """
    answer = f"status {status}, code {error_code}" if error_code else f"status {status}"
    if expiry == "fresh":
        why = "The download URL hasn't expired, so sending the file again likely won't help."
    else:
        why = (
            "The download URL's expiry couldn't be read, so it isn't known to have expired. If the file wasn't sent "
            "recently, it may have to be sent again."
        )
    return FileAccessError(
        status,
        "app",
        error_code=error_code,
        message=f"cannot download file: SharePoint refused the request for the app ({answer}). {why}",
    )


async def _download_url_error(
    url: str,
    response: httpx2.Response,
    attributes: dict[str, AttributeValue],
    span: Span,
    *,
    token_sent: bool,
    prior_fetch_succeeded: bool,
) -> Union[FileUrlExpiredError, FileAccessError, FileDownloadError]:
    """
    The error for a `download_url` request whose status isn't a success, with why recorded on `span` and in
    `attributes`, which the requests counter shares.

    On a `401` or `403`, the URL's expiry tells an expired URL from a request SharePoint refused. With no token sent,
    the URL's own grant is all that authorized it, so it raises `FileUrlExpiredError` unless the grant is still valid.
    With a token sent, it raises `FileUrlExpiredError` only when the grant has expired. Otherwise it raises
    `FileAccessError` as the app. The expiry is read only after the refusal. Never before sending, because the bot's
    clock and SharePoint's can differ.
    """
    # Only a small JSON body's error code is kept, never the body. Any other body, such as SharePoint's HTML 401,
    # carries no code and is closed unread.
    error_code: Optional[str] = None
    if _is_json_content_type(response.headers.get("content-type")):
        error_code = _extract_service_error_code(await _read_error_body(response))

    if error_code:
        # On the span only, because the counter's attributes have to stay low-cardinality.
        span.set_attribute(APP_ATTRIBUTE_NAMES.files_download_error_code, error_code)

    error: Union[FileUrlExpiredError, FileAccessError, FileDownloadError]
    if response.status_code in (401, 403):
        expiry = download_url_expiry(url)
        attributes[APP_ATTRIBUTE_NAMES.files_download_url_expired] = _url_expired_attribute(expiry)

        # An expired URL is terminal. The SDK doesn't fall back to another identity on the developer's behalf, so the
        # file has to be sent again.
        if expiry == "expired" or (not token_sent and expiry == "unknown"):
            error = FileUrlExpiredError("reread" if prior_fetch_succeeded else "first_fetch")
            error_reason = APP_FILES_DOWNLOAD_ERROR_REASONS.expired
        else:
            error = _download_url_refused_error(response.status_code, error_code, expiry)
            error_reason = APP_FILES_DOWNLOAD_ERROR_REASONS.refused
    else:
        retry_after = _retry_after_of(response)
        reason = _download_reason_of(response.status_code, retry_after)
        error = FileDownloadError(reason, response.status_code, error_code=error_code, retry_after=retry_after)
        error_reason = _download_reason_attribute(reason)

    attributes[APP_ATTRIBUTE_NAMES.files_download_error_reason] = error_reason
    span.set_attributes(attributes)
    return error


def _download_reason_of(status: int, retry_after: Optional[str]) -> FileDownloadReason:
    """
    Why a request whose status isn't a success failed, for any status but a `401` or `403` on a download URL or an
    agentic user's Graph read.
    """
    if status == 404:
        return "not_found"

    # A 503 with Retry-After asks the caller to back off, as a 429 does. Without it, it's an outage.
    if status == 429 or (status == 503 and retry_after):
        return "throttled"

    return "failed"


def _download_reason_attribute(reason: FileDownloadReason) -> str:
    """
    The `files.download.error_reason` value for a reason. Exhaustive, so a new reason fails type checking here rather
    than going unrecorded.
    """
    if reason == "not_found":
        return APP_FILES_DOWNLOAD_ERROR_REASONS.not_found
    if reason == "throttled":
        return APP_FILES_DOWNLOAD_ERROR_REASONS.throttled
    if reason == "failed":
        return APP_FILES_DOWNLOAD_ERROR_REASONS.failed
    assert_never(reason)


def _url_expired_attribute(expiry: DownloadUrlExpiry) -> str:
    """The `files.download.url.expired` value for the URL's expiry. Exhaustive, as above."""
    if expiry == "expired":
        return APP_FILES_DOWNLOAD_URL_EXPIRED.expired
    if expiry == "fresh":
        return APP_FILES_DOWNLOAD_URL_EXPIRED.fresh
    if expiry == "unknown":
        return APP_FILES_DOWNLOAD_URL_EXPIRED.unknown
    assert_never(expiry)


def _retry_after_of(response: httpx2.Response) -> Optional[str]:
    """The `Retry-After` header's value, or `None` when it's absent or blank."""
    return response.headers.get("retry-after", "").strip() or None


def _is_json_content_type(content_type: Optional[str]) -> bool:
    """Whether a response's content type is JSON, including `+json` types and SharePoint's `;odata=` parameters."""
    return bool(content_type and _JSON_CONTENT_TYPE.search(content_type))


@asynccontextmanager
async def _open_graph_file_stream(
    target: FileFetchTarget,
    sharing_url: str,
    *,
    client: Optional[httpx2.AsyncClient],
    credential: Optional[GraphCredential],
    route: str,
    attributes: dict[str, AttributeValue],
    span_attributes: dict[str, AttributeValue],
) -> AsyncGenerator[OpenedFileStream]:
    """
    Fetch bytes by resolving the item through Graph's `/shares` endpoint.

    Unlike a personal pre-authorized `download_url`, which is fetched without a token when none can be acquired, this is
    an ordinary authenticated Graph call and fails without a bearer token.

    `route` says which read this is: the `link` route reads the attachment's sharing link, any other its `content_url`.
    The request is counted with `attributes`; the service's error code goes in `span_attributes`, which only the span
    records.
    """
    actor = credential.actor if credential else None
    token: Optional[str] = None
    token_error: Optional[FileCredentialError] = None
    if credential is not None:
        try:
            token = await credential.token()
        except Exception as err:  # noqa: BLE001 - any acquisition failure surfaces as a FileCredentialError
            failure = str(err)
            logger.debug(f"could not acquire a Graph token: {failure}")
            token_error = FileCredentialError(actor, failure)
            if isinstance(err, UnexpectedActivityError):
                token_error.args = (f"cannot fetch file bytes through Graph: unexpected activity: {failure}",)
            else:
                reason = "cannot fetch file bytes through Graph: the agentic user's token could not be acquired"
                token_error.args = (f"{reason} ({failure})" if failure else reason,)
    if token_error is not None:
        raise token_error

    # Detectable before any HTTP call, so a missing consent names itself instead of arriving as an opaque Graph 401.
    if not token or _carries_no_graph_permissions(token):
        raise FileCredentialError(actor)

    base_url_root = (credential.base_url_root if credential else None) or "https://graph.microsoft.com"
    url = build_drive_item_content_url(sharing_url, base_url_root)
    is_link = route == APP_FILES_DOWNLOAD_ROUTES.link
    source_url = url.replace(encode_sharing_url(sharing_url), "u!redacted") if is_link else url
    logger.debug(f"resolving bytes through Graph /shares as '{actor}'")

    owns_client = client is None
    http = client or httpx2.AsyncClient()

    try:
        # Authentication belongs to the branch, never the downloader: each path sends its own token, or none, and
        # this one requires the Graph token.
        request = http.build_request(
            "GET", url, headers={"Authorization": f"Bearer {token}", "Prefer": _AGENTIC_USER_GRAPH_PREFER}
        )
        try:
            response = await _send_following_https_redirects(http, request)
        except BaseException as error:
            attributes[APP_ATTRIBUTE_NAMES.files_download_error_reason] = (
                APP_FILES_DOWNLOAD_ERROR_REASONS.cancelled
                if isinstance(error, asyncio.CancelledError)
                else APP_FILES_DOWNLOAD_ERROR_REASONS.network
            )
            record_files_download_request(attributes)
            raise

        attributes[APP_ATTRIBUTE_NAMES.http_response_status_code] = response.status_code

        try:
            # Counted once the status is known, also when the caller is cancelled while the error body is read.
            try:
                if response.status_code in (401, 403):
                    # An unconsented scope, a file never shared with this identity, and a drive item that does not
                    # exist are all 403, differing only in message text. The SDK cannot branch on that, but the
                    # developer can read it, so it is carried rather than dropped.
                    body = await _read_error_body(response)
                    details = _service_text_of(body, sharing_url, str(response.url))
                    error_code = _graph_error_code_of(body)
                    attributes[APP_ATTRIBUTE_NAMES.files_download_error_reason] = (
                        APP_FILES_DOWNLOAD_ERROR_REASONS.refused
                    )
                    if error_code:
                        span_attributes[APP_ATTRIBUTE_NAMES.files_download_error_code] = error_code
                    if response.status_code == 401 and _origin_of(str(response.url)) != _origin_of(url):
                        # Graph redirected the read, and the host it redirected to refused it.
                        raise FileAccessError(
                            401,
                            actor,
                            details,
                            error_code=error_code,
                            message=(
                                "cannot fetch file bytes through Graph: the redirect to SharePoint was refused for the "
                                "agentic user. The tenant may have turned off pre-authenticated download URLs"
                            ),
                        )
                    raise FileAccessError(response.status_code, actor, details, error_code=error_code)

                if not response.is_success:
                    # An unexpected status here is often diagnosable only from the service message, so Graph's own text
                    # is carried as the 401/403 arm does.
                    body = await _read_error_body(response)
                    retry_after = _retry_after_of(response)
                    reason = _download_reason_of(response.status_code, retry_after)
                    error_code = _graph_error_code_of(body)
                    attributes[APP_ATTRIBUTE_NAMES.files_download_error_reason] = _download_reason_attribute(reason)
                    if error_code:
                        span_attributes[APP_ATTRIBUTE_NAMES.files_download_error_code] = error_code
                    raise FileDownloadError(
                        reason,
                        response.status_code,
                        error_code=error_code,
                        retry_after=retry_after,
                        details=_service_text_of(body, sharing_url, str(response.url)),
                    )
            finally:
                record_files_download_request(attributes)

            content_type = response.headers.get("content-type") or target.content_type or "application/octet-stream"
            yield OpenedFileStream(chunks=response.aiter_bytes(), source_url=source_url, content_type=content_type)
        finally:
            await response.aclose()
    finally:
        if owns_client:
            await http.aclose()


@asynccontextmanager
async def _open_inline_image_stream(
    target: FileFetchTarget,
    *,
    client: Optional[httpx2.AsyncClient],
    credential: Optional[BotApiCredential],
) -> AsyncGenerator[OpenedFileStream]:
    """
    Fetch an inline image's bytes from the Bot API with the turn's Bot API token.

    The token is sent only to a URL under `service_url`.
    """
    url = target.content_url

    if not url:
        raise RuntimeError("cannot download inline image: no content URL is available")

    if not url.lower().startswith("https://"):
        raise RuntimeError("cannot download inline image: content URL must use https")

    if credential is None:
        raise RuntimeError("cannot download inline image: no Bot API token is available")

    if not is_under_service_url(url, credential.service_url):
        raise RuntimeError("cannot download inline image: content URL is not under the activity's service URL")

    actor = credential.actor
    token = (await resolve_token(credential.token)) or ""

    # `resolve_token` passes a blank value through, and a blank bearer token is no token at all.
    if not token.strip():
        raise RuntimeError("cannot download inline image: no Bot API token is available")

    logger.debug(f"reading inline image bytes from the Bot API as '{actor}'")

    owns_client = client is None
    http = client or httpx2.AsyncClient()

    try:
        request = http.build_request("GET", url, headers={"Authorization": f"Bearer {token}"})
        response = await _send_following_https_redirects(http, request)

        try:
            if response.status_code == 415:
                body = await _read_error_body(response)
                raise InlineImageTransformationError(
                    response.status_code,
                    actor,
                    _extract_service_error(body),
                    _extract_service_error_code(body),
                )

            if response.status_code in (401, 403):
                raise InlineImageAccessError(response.status_code, actor, await _read_service_error(response))

            if not response.is_success:
                details = await _read_service_error(response)
                message = (
                    f"failed to download inline image as '{actor}': {response.status_code} {response.reason_phrase}"
                ).strip()
                raise RuntimeError(f"{message} ({details})" if details else message)

            content_type = response.headers.get("content-type") or target.content_type or "application/octet-stream"
            yield OpenedFileStream(chunks=response.aiter_bytes(), source_url=url, content_type=content_type)
        finally:
            await response.aclose()
    finally:
        if owns_client:
            await http.aclose()


async def _read_service_error(response: httpx2.Response) -> Optional[str]:
    """Pull the human-readable part out of a service error body, falling back to the raw text."""
    return _extract_service_error(await _read_error_body(response))


async def _read_error_body(response: httpx2.Response) -> Optional[str]:
    """
    Read an error response's text, once.

    Reads at most `_ERROR_BODY_LIMIT` bytes rather than buffering the whole body: this runs on a stream the SDK does
    not size, and the text only ever lands in an exception message. A body large enough to be cut off will not parse
    as JSON, which is fine, because the raw fallback is what a body that shape deserves anyway. A stream can be
    consumed only once, so a caller that wants both the message and the code parses this one string twice. A body
    that isn't complete within `_ERROR_BODY_TIMEOUT_SECONDS` reads as `None`, so the error is raised by its status.
    """
    try:
        collected = bytearray()
        async with asyncio.timeout(_ERROR_BODY_TIMEOUT_SECONDS):
            async for chunk in response.aiter_bytes():
                # Trimmed as it arrives rather than after the loop: extending by a whole chunk and checking afterwards
                # lets one large chunk decide the buffer, and the host returning the error is not one the SDK controls.
                collected.extend(chunk[: _ERROR_BODY_LIMIT - len(collected)])
                if len(collected) >= _ERROR_BODY_LIMIT:
                    break
        return bytes(collected).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - diagnostics must never mask the error being raised, a timeout included
        return None


def _extract_service_error(raw: Optional[str]) -> Optional[str]:
    """
    The human-readable part of a Graph error envelope, falling back to the raw text.

    Graph replies `{"error": {"code", "message"}}`, but a 401 can also come from the edge as HTML, so this must not
    assume JSON.
    """
    if not raw:
        return None

    try:
        envelope: Any = json.loads(raw)
        error = cast(dict[str, Any], envelope).get("error") if isinstance(envelope, dict) else None
        if isinstance(error, dict):
            fields = cast(dict[str, Any], error)
            parts = [str(fields[k]) for k in ("code", "message") if fields.get(k)]
            if parts:
                return _truncate(": ".join(parts))
    except ValueError:
        pass  # Not JSON. The raw text is still better than nothing.

    return _truncate(raw)


def _service_text_of(raw: Optional[str], read_url: str, answered_url: str) -> Optional[str]:
    """
    The service's text from an error body.
    Any address on the read URL's host or on the host that answered, and any encoded sharing link, are replaced by
    `redacted`.
    """
    text = _extract_service_error(raw)
    if not text:
        return text

    redacted = re.sub(r"u![A-Za-z0-9_-]+", "redacted", text)
    for url in (read_url, answered_url):
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        if not host:
            continue
        if ":" in host:
            host = f"[{host}]"
        # A slash may arrive JSON-escaped when the body was too long to parse.
        address = re.compile(rf"https?:\\?/\\?/{re.escape(host)}[^\s\"<>]*", re.IGNORECASE)
        redacted = address.sub("redacted", redacted)
    return redacted


_GRAPH_ERROR_CODE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _graph_error_code_of(raw: Optional[str]) -> Optional[str]:
    """The `error.code` from a Graph error envelope when it is an identifier, such as `accessDenied`, or `None`."""
    code = _extract_service_error_code(raw)
    return code if code and _GRAPH_ERROR_CODE.fullmatch(code) else None


def _extract_service_error_code(raw: Optional[str]) -> Optional[str]:
    """The `error.code` from a JSON error envelope, or `None` when the body is not one."""
    if not raw:
        return None

    try:
        envelope: Any = json.loads(raw)
    except ValueError:
        return None

    error = cast(dict[str, Any], envelope).get("error") if isinstance(envelope, dict) else None
    code = cast(dict[str, Any], error).get("code") if isinstance(error, dict) else None
    return code.strip() if isinstance(code, str) and code.strip() else None


def _truncate(text: str) -> Optional[str]:
    collapsed = " ".join(text.split())
    if not collapsed:
        return None
    return collapsed[:_ERROR_BODY_LIMIT] + "..." if len(collapsed) > _ERROR_BODY_LIMIT else collapsed


_NO_CREDENTIAL_PASSED = "no SharePoint credential was passed"
_DETAIL_OFF_TEAMS = "not from Teams"
_DETAIL_OFF_SHAREPOINT = "the download URL isn't on SharePoint or OneDrive"
_DETAIL_MISSING_TENANT = "no tenant ID"
_DETAIL_NO_AGENTIC_APP_ID = "agentic recipient has no agentic app ID"

_SharePointTokenResult = tuple[Optional[str], Optional[FileSharePointTokenReason], Optional[Exception], Optional[str]]
"""The token or None, the reason there's none, the failure when there was one, and the message detail."""


async def _try_resolve_sharepoint_token(
    url: str,
    target: FileFetchTarget,
    sharepoint_credential: Optional[SharePointCredential],
    *,
    agentic_turn: bool,
    teams_turn: bool,
) -> _SharePointTokenResult:
    """
    Resolve the app-only SharePoint token for a personal file's `download_url`, without raising. Returns the
    token, or None, the reason there's none, the failure when there was one, and a detail for the error message.

    The token is scoped to the URL's origin and acquired in the attachment's tenant, or the conversation's when the
    attachment has none. When no token can be acquired, for example because the bot has no service principal in that
    tenant, this returns why, so the caller can decide whether to send the request.
    """
    if sharepoint_credential is None:
        if not teams_turn:
            return None, "unexpected_activity", None, _DETAIL_OFF_TEAMS
        if agentic_turn:
            return None, "unexpected_activity", None, _DETAIL_NO_AGENTIC_APP_ID
        return None, "no_credential", None, _NO_CREDENTIAL_PASSED

    if sharepoint_credential.kind == APP_AUTH_CREDENTIAL_KINDS.none:
        return None, "no_credential", None, None

    tenant_id = target.tenant_id or sharepoint_credential.conversation_tenant_id

    if not tenant_id:
        logger.debug("no tenantId on the file attachment or the conversation, so no SharePoint token was requested")
        return None, "unexpected_activity", None, _DETAIL_MISSING_TENANT
    if not target.tenant_id:
        logger.debug(f"no tenantId on the file attachment; using the conversation tenant '{tenant_id}'")

    scope = f"{_origin_of(url)}/.default"
    attributes: dict[str, AttributeValue] = {
        APP_ATTRIBUTE_NAMES.auth_flow: APP_AUTH_FLOWS.app_only,
        APP_ATTRIBUTE_NAMES.auth_credential_use: APP_AUTH_CREDENTIAL_USES.sharepoint,
        APP_ATTRIBUTE_NAMES.auth_scope: scope,
        APP_ATTRIBUTE_NAMES.auth_tenant_source: (
            APP_AUTH_TENANT_SOURCES.attachment if target.tenant_id else APP_AUTH_TENANT_SOURCES.conversation
        ),
    }
    if sharepoint_credential.kind:
        attributes[APP_ATTRIBUTE_NAMES.auth_credential_kind] = sharepoint_credential.kind

    with get_tracer().start_as_current_span(
        APP_SPAN_NAMES.auth_outbound,
        kind=SpanKind.CLIENT,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            token = await sharepoint_credential.token(scope, tenant_id)
        except ClientSecretSharePointTokenError:
            # Not a failure to get a token: the credential gave one issued for a client secret, and it warned once
            # already.
            span.set_attribute(APP_ATTRIBUTE_NAMES.auth_token_result, APP_AUTH_TOKEN_RESULTS.none)
            logger.debug("the SharePoint token was issued for a client secret, so it isn't sent")
            return None, "client_secret_token", None, None
        except Exception as err:  # noqa: BLE001 - any acquisition failure degrades to "no token", by design
            span.set_attribute(APP_ATTRIBUTE_NAMES.auth_token_result, APP_AUTH_TOKEN_RESULTS.failed)
            error_code = entra_error_code_of(err)
            if error_code:
                span.set_attribute(APP_ATTRIBUTE_NAMES.auth_error_code, error_code)
            record_exception(span, err)
            logger.debug(f"could not acquire a SharePoint token: {err}")
            return None, "credential_failed", err, None

        if not token:
            span.set_attribute(APP_ATTRIBUTE_NAMES.auth_token_result, APP_AUTH_TOKEN_RESULTS.none)
            logger.debug("no SharePoint token was returned")
            return None, "credential_failed", RuntimeError("the token request returned no token"), None

        # The scope comes from the URL, and Entra also issues tokens for hosts that aren't SharePoint, such as Graph.
        # Checking the token's audience rather than the host covers every SharePoint and OneDrive host, including ones
        # this SDK doesn't know about.
        is_sharepoint = _is_sharepoint_token(token)
        if is_sharepoint is None:
            span.set_attribute(APP_ATTRIBUTE_NAMES.auth_token_result, APP_AUTH_TOKEN_RESULTS.failed)
            unreadable = ValueError("the SharePoint token couldn't be read, so it couldn't be checked before sending")
            record_exception(span, unreadable)
            logger.debug("the SharePoint token couldn't be read, so it isn't sent")
            return None, "credential_failed", unreadable, None
        if not is_sharepoint:
            span.set_attribute(APP_ATTRIBUTE_NAMES.auth_token_result, APP_AUTH_TOKEN_RESULTS.none)
            logger.debug("the download URL isn't on SharePoint or OneDrive, so the token acquired for it isn't sent")
            return None, "unexpected_activity", None, _DETAIL_OFF_SHAREPOINT

        span.set_attribute(APP_ATTRIBUTE_NAMES.auth_token_result, APP_AUTH_TOKEN_RESULTS.acquired)
        logger.debug(f"sending an app-only SharePoint token for '{scope}'")
        return token, None, None, None


def _no_token_reason_attribute(reason: FileSharePointTokenReason) -> str:
    """
    The `files.download.no_token_reason` value for a reason. Exhaustive, so a new reason fails type checking here
    rather than going unrecorded.
    """
    if reason == "no_credential":
        return APP_FILES_DOWNLOAD_NO_TOKEN_REASONS.no_credential
    if reason == "credential_failed":
        return APP_FILES_DOWNLOAD_NO_TOKEN_REASONS.credential_failed
    if reason == "client_secret_token":
        return APP_FILES_DOWNLOAD_NO_TOKEN_REASONS.client_secret_token
    if reason == "unexpected_activity":
        return APP_FILES_DOWNLOAD_NO_TOKEN_REASONS.unexpected_activity
    assert_never(reason)


def _is_sharepoint_token(token: str) -> Optional[bool]:
    """
    Whether a token was issued for SharePoint, read from its `aud` claim without verifying it, or `None` when the
    token can't be read.

    Entra sets the audience to SharePoint's app ID, alone or followed by `/` and the host, or to the URL that was
    requested. A URL counts only on a known SharePoint host, because Entra also sets URL audiences for other services,
    such as `https://graph.microsoft.com`. Not verified, because this only decides whether to send the token, and
    SharePoint verifies it.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, binascii.Error, UnicodeDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    audience = cast(dict[str, Any], claims).get("aud")
    if not isinstance(audience, str):
        return None
    return is_sharepoint_scope(audience)


def _origin_of(url: str) -> str:
    """The URL's `scheme://host[:port]`, lowercased, with the scheme's default port dropped."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    host = f"[{host}]" if ":" in host else host
    port = parts.port

    if port is None or port == {"http": 80, "https": 443}.get(scheme):
        return f"{scheme}://{host}"

    return f"{scheme}://{host}:{port}"


def _is_pre_authorized_url(url: str) -> bool:
    """Whether a download URL has a `tempauth` query parameter, read from its query."""
    try:
        query = urlsplit(url).query
    except ValueError:
        return False
    return any(key.lower() == PRE_AUTHORIZED_PARAM for key, _ in parse_qsl(query, keep_blank_values=True))


def _permissions_of(token: str) -> Optional[list[str]]:
    """
    The permissions a token carries, as a flat list, or `None` when the token is not a decodable JWT.

    An app-only token lists application permissions in `roles`; a delegated or agentic-user token lists scopes in
    `scp`, space-delimited and absent entirely when there are none. `None` and `[]` mean different things and both
    callers depend on the difference: undecodable is "cannot tell", empty is "decoded, and there is nothing there".
    Both fail open on `None` rather than blocking a fetch that might have worked.
    """
    try:
        payload = token.split(".")[1]
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        parsed = json.loads(decoded)

        # A JWT payload is an object by definition, but the wire is untrusted: a decodable token whose payload is a
        # list, string or null must read as "cannot tell" rather than raising out of a function documented to fail open.
        if not isinstance(parsed, dict):
            return None

        claims = cast(dict[str, Any], parsed)
        roles_claim = claims.get("roles")
        roles = [r for r in cast(list[Any], roles_claim) if isinstance(r, str)] if isinstance(roles_claim, list) else []
        scp = claims.get("scp")
        scopes = scp.split() if isinstance(scp, str) else []
        return roles + scopes
    except (IndexError, ValueError, binascii.Error, UnicodeDecodeError):
        return None


def _carries_no_graph_permissions(token: str) -> bool:
    """
    Detect a credential that cannot reach a drive item, before spending a request to find out.

    Real Graph answers such a token with a `401 generalException` or a `403`, indistinguishable on the wire from a
    genuine denial but fixed in the identity's consented permissions rather than in file sharing.

    The predicate is "carries no file-capable permission", not "carries none at all". Emptiness was sufficient while
    the app rung was the concern, because an app registration with no Graph permissions really does return
    `roles: []`. It is not sufficient for an Agentic User under `.default`, where a blueprint consented to unrelated
    scopes such as `Mail.Send` returns a populated `scp` that passes an emptiness check and then fails late as an
    ambiguous 403.

    Any `Files.*` or `Sites.*` permission is admitted, deliberately generously. `Sites.Selected` is a known false
    positive: it starts with `Sites.` but grants nothing until an admin allowlists specific sites. A false positive
    degrades to the previous behaviour of calling Graph and reporting what it says, which is the safe direction.

    Fails open on an undecodable token, which proceeds to the call rather than blocking a fetch that might have
    worked.
    """
    permissions = _permissions_of(token)
    if permissions is None:
        return False
    return not any(p.lower().startswith(("files.", "sites.")) for p in permissions)


async def collect_stream(chunks: AsyncIterator[bytes]) -> bytes:
    """Read a byte stream to completion into a single `bytes` object."""
    buffer = bytearray()

    async for chunk in chunks:
        buffer.extend(chunk)

    return bytes(buffer)
