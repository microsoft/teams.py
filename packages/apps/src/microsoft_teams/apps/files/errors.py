"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import re
from typing import Any, Literal, Optional, assert_never

from microsoft_teams.api import ConversationType

FileUrlExpiredReason = Literal["first_fetch", "reread"]

FileActor = Literal["app", "agentic_user"]
"""
The identity a file fetch was attempted as. Reported on `FileCredentialError` and `FileAccessError` so a failure
names who was refused.
"""


class FileError(Exception):
    """
    Base class for the diagnosable failures on the inbound-file path: an expired URL, a download with no SharePoint
    token, a download URL that isn't on SharePoint or OneDrive, an unsupported scope, a missing Graph credential, a
    refused read, and an inline image that was refused or could not be converted.

    Lets a caller catch those with one `except` clause, so a new one can be added without callers changing. A
    transport or service failure, such as a Graph 5xx, is not one of these. A download URL's response with another
    error status raises `FileDownloadError`, which is a `RuntimeError`, a Graph read's or an inline image's raises a
    plain `RuntimeError`, and a network failure surfaces as the HTTP client's own error.
    """

    def __reduce__(self) -> tuple[Any, ...]:
        # The default rebuilds the error by calling its class with `args`, which holds only the message. A subclass
        # that takes a reason or a status then fails to unpickle or copy, and the others get a different message.
        return (_rebuild_file_error, (type(self), self.args), self.__dict__)


def _rebuild_file_error(cls: type[Exception], args: tuple[Any, ...]) -> Exception:
    """
    Rebuild a pickled or copied `FileError` or `FileDownloadError` without calling `__init__`. Its attributes are
    restored after this.
    """
    error = cls.__new__(cls)
    error.args = args
    return error


class FileUrlExpiredError(FileError):
    """
    Raised when an inbound file's short-lived download URL has expired and can no longer fetch bytes.

    A personal file's short-lived download URL is valid only briefly, and a fetch after it lapses gets a `401` or
    `403`. On a `401` or `403`, the SDK reads the URL's expiry after the refusal. When no SharePoint token was sent,
    this is raised unless the expiry is known not to have passed. When a token was sent, this is raised only when the
    expiry has passed. Otherwise `FileAccessError` with actor `app` is raised instead. A handler that
    downloads once (and does not keep the handle) should not hit this. A download that
    couldn't get a SharePoint token for a URL that needs one raises `FileSharePointTokenError` instead, without
    sending a request. `reason` distinguishes the two cases:
    - `first_fetch`: the first fetch was refused, so no bytes were retrieved. There is no recovery: the SDK does not
      retry with another identity or fall back to Graph with an app identity. The file has to be sent again.
    - `reread`: edge case. An earlier download succeeded, then a later re-fetch through the same handle lapsed. Avoid it
      by calling `download()` once and reusing the returned `DownloadedFile` rather than re-reading the handle.
    """

    reason: FileUrlExpiredReason
    """
    Lets callers branch without string-matching the message.
    `first_fetch`: no bytes were ever fetched.
    `reread`: the uncommon case, a previously successful handle re-fetched too late.
    """

    def __init__(self, reason: FileUrlExpiredReason, message: Optional[str] = None) -> None:
        if message is None:
            message = (
                "file download URL expired before any bytes were fetched. The URL is short-lived and cannot be "
                "renewed, so the file has to be sent again. Download on arrival rather than holding the handle."
                if reason == "first_fetch"
                else "file download URL expired before a repeat read; reuse a single DownloadedFile from one "
                "download() call instead of re-reading the handle"
            )
        super().__init__(message)
        self.reason = reason


FileSharePointTokenReason = Literal[
    "no_credential", "agentic_identity", "credential_failed", "no_tenant", "client_secret_token"
]
"""
Why a file download had no SharePoint token. See `FileSharePointTokenError`.
- `no_credential`: the bot has no credential for file downloads. SharePoint doesn't support tokens issued for
  a client secret for file downloads, so the bot needs a certificate, a federated identity credential or a managed
  identity.
- `agentic_identity`: the turn is from an agentic identity, which never uses the bot's SharePoint token, so only
  pre-authorized URLs can be read. An agentic user's turn never reads a download URL.
- `credential_failed`: the token request failed or returned no token. The failure, when there was one, is the
  error's `__cause__`. Common causes include, but aren't limited to: the bot's app has no service principal in the
  file's tenant, or its certificate, federated identity credential or managed identity is missing, expired or doesn't
  match.
- `no_tenant`: neither the file attachment nor the conversation has a tenant ID, so no token was requested.
- `client_secret_token`: the `token` function returned a token issued for a client secret. SharePoint doesn't support
  these for file downloads, so it isn't sent. Configure a certificate, a federated identity credential or a managed
  identity, and file downloads use it instead of the `token` function.
"""


class FileSharePointTokenError(FileError):
    """
    Raised when a file download couldn't get a SharePoint token and its download URL isn't pre-authorized. No
    request is sent.

    Only pre-authorized download URLs are fetched without a token. Any other download URL needs a token, so sending
    the file again won't help. Fix the cause in `reason` instead.
    """

    reason: FileSharePointTokenReason
    """Lets callers branch without string-matching the message. See `FileSharePointTokenReason`."""

    def __init__(self, reason: FileSharePointTokenReason) -> None:
        super().__init__(_sharepoint_token_message(reason))
        self.reason = reason


FileDownloadReason = Literal["not_found", "throttled", "failed"]
"""
Why a sent download request failed. See `FileDownloadError`.
- `not_found`: `404`. The file may have been deleted or moved.
- `throttled`: `429`, or `503` with a `Retry-After` header. `retry_after` holds the header's value when it was given.
- `failed`: any other status that isn't a success.
"""


class FileDownloadError(RuntimeError):
    """
    Raised when a request for a personal file's download URL was sent and got a status that isn't a success, other
    than a `401` or `403`, which raises `FileUrlExpiredError` or `FileAccessError`.

    A `RuntimeError`, which is what these statuses raised before, so an existing `except RuntimeError` still catches
    them. Like any other service failure, it isn't a `FileError`. Network failures aren't wrapped. They surface as the
    HTTP client's own error.
    """

    reason: FileDownloadReason
    """Lets callers branch without string-matching the message. See `FileDownloadReason`."""

    status: int
    """The response's HTTP status."""

    error_code: Optional[str]
    """The service's error code, from a JSON error body's `error.code`, when it had one."""

    retry_after: Optional[str]
    """The `Retry-After` header's value, either seconds or an HTTP date, when it was given."""

    def __init__(
        self,
        reason: FileDownloadReason,
        status: int,
        *,
        error_code: Optional[str] = None,
        retry_after: Optional[str] = None,
    ) -> None:
        super().__init__(_download_message(reason, status, error_code, retry_after))
        self.reason = reason
        self.status = status
        self.error_code = error_code
        self.retry_after = retry_after

    def __reduce__(self) -> tuple[Any, ...]:
        # Not a `FileError`, so it doesn't inherit that `__reduce__`, and needs it for the same reason.
        return (_rebuild_file_error, (type(self), self.args), self.__dict__)


class FileScopeNotSupportedError(FileError):
    """
    Raised when file bytes are requested for a conversation scope whose download path is not implemented.

    On a bot's turn, `personal` (1:1) files download from their `download_url`. On an agentic user's turn, files
    download through Graph in `personal`, `groupChat` and `channel`. Everything else raises.
    """

    scope: ConversationType
    """The conversation scope that is not yet fetchable."""

    def __init__(self, scope: ConversationType, message: Optional[str] = None) -> None:
        if message is None:
            message = f"downloading files from '{scope}' conversations is not supported via SDK at this time"
        super().__init__(message)
        self.scope = scope


class FileCredentialError(FileError):
    """
    Raised when no credential was available for the Graph call. Detectable before any HTTP request.

    Distinct from `FileUrlExpiredError`, which means the download URL's own expiry says it lapsed.
    This error means the Graph route was ruled out before the request, because no usable credential was available:
    either a token could not be acquired, or the one acquired carries no file-capable permission.
    """

    actor: Optional[FileActor]
    """The identity the fetch was attempted as, when one was selected. `None` when the failure preceded selection."""

    cause: Optional[str]
    """
    What went wrong while acquiring the token, when the attempt failed rather than simply returning nothing.

    An acquisition that raised and an identity with no permissions both arrive here as "no token", but the fixes
    differ: one is a transient or configuration fault, the other is a consent problem. Local to this process;
    contrast `FileAccessError.details`, which is the service's own words.
    """

    def __init__(self, actor: Optional[FileActor] = None, cause: Optional[str] = None) -> None:
        message = f"cannot fetch file bytes through Graph: {_no_credential_guidance(actor)}"
        if cause:
            message = f"{message} ({cause})"
        super().__init__(message)
        self.actor = actor
        self.cause = cause


class FileAccessError(FileError):
    """
    Raised when the identity used was refused by the storage service.

    Distinct from `FileUrlExpiredError`, which means the download URL's own expiry says it lapsed.
    This error means the request was made and the service refused it: either a read through Graph, or, with actor
    `app`, SharePoint refusing the bot's own request for a download URL that isn't known to have expired (with no token
    sent, one whose expiry is known to be ahead). Sending the file again likely won't help when the URL's expiry was
    read and is still ahead.
    """

    status: int
    """
    Lets callers branch without string-matching the message. `401` means the token itself was rejected; `403` means
    the identity lacks the grant, and the two have different remedies.
    """

    actor: Optional[FileActor]
    """The identity the fetch was attempted as, when one was selected. `None` when the failure preceded selection."""

    details: Optional[str]
    """
    What the storage service itself said, verbatim and truncated, when it said anything.

    A `403` covers an unconsented scope, a file the identity was never granted, and a drive item that does not exist,
    which are indistinguishable on the wire: Graph answers all three with `403`, because telling an unauthorized
    caller whether a resource exists would disclose it. That collapse is right for branching and wrong for diagnosis,
    so the original text is kept here rather than discarded.
    """

    error_code: Optional[str]
    """
    The service's error code, from a JSON error body's `error.code`. Set only when SharePoint refused a download URL
    and said one.
    """

    def __init__(
        self,
        status: int,
        actor: Optional[FileActor] = None,
        details: Optional[str] = None,
        *,
        error_code: Optional[str] = None,
        message: Optional[str] = None,
    ) -> None:
        if message is None:
            message = f"cannot fetch file bytes through Graph: {_access_guidance(status, actor)}"
        if details:
            message = f"{message} (service said: {details})"
        super().__init__(message)
        self.status = status
        self.actor = actor
        self.details = details
        self.error_code = error_code


class InlineImageTransformationError(FileError):
    """
    Raised when the Teams service could not convert an inline image for download, answering `415`.

    The same image sent as a file attachment downloads normally.
    """

    status: int
    """The HTTP status, `415`."""

    code: Optional[str]
    """The service's error code, such as `TransformationFailed`, when the response carried one."""

    details: Optional[str]
    """The service's message, verbatim and truncated, when present."""

    actor: Optional[FileActor]
    """The identity the fetch was attempted as."""

    def __init__(
        self,
        status: int,
        actor: Optional[FileActor] = None,
        details: Optional[str] = None,
        code: Optional[str] = None,
    ) -> None:
        reason = f"status {status}, code {code}" if code else f"status {status}"
        message = (
            f"cannot download inline image: the Teams service could not convert it for download ({reason}). "
            "Some image formats, such as BMP and AVIF, cannot be converted by the Teams service, so Teams shows a "
            "placeholder, and they cannot be downloaded. Ask the user to send the image as a file attachment instead"
        )
        if details:
            message = f"{message} (service said: {details})"
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details
        self.actor = actor


class InlineImageAccessError(FileError):
    """
    Raised when the Bot API refused the token presented for an inline image, answering `401` or `403`.

    Inline images are read with the same Bot API token the app uses to reply in that conversation (an agentic user
    token for agentic identities), not Graph, so this is distinct from `FileAccessError`.
    """

    status: int
    """`401` means the token itself was rejected; `403` means the identity is not allowed to read the image."""

    actor: Optional[FileActor]
    """The identity the fetch was attempted as."""

    details: Optional[str]
    """The service's message, verbatim and truncated, when present."""

    def __init__(
        self,
        status: int,
        actor: Optional[FileActor] = None,
        details: Optional[str] = None,
    ) -> None:
        message = f"cannot download inline image: {_inline_access_guidance(status, actor)}"
        if details:
            message = f"{message} (service said: {details})"
        super().__init__(message)
        self.status = status
        self.actor = actor
        self.details = details


def _inline_access_guidance(status: int, actor: Optional[FileActor]) -> str:
    """
    Say what an inline image refusal means, which depends on the status.

    A rejected token and a denied identity have different remedies.
    """
    as_who = _describe_actor(actor) if actor else "the identity used"
    if status == 401:
        return (
            f"the Bot API token presented for {as_who} was rejected (status 401). "
            "It may have expired, or been issued for the wrong audience or tenant"
        )
    if status == 403:
        return f"access was denied for {as_who} (status 403). The identity is not allowed to read the image"
    return f"the Bot API token presented for {as_who} was rejected with status {status}"


def _describe_actor(actor: FileActor) -> str:
    """
    Name the identity in prose. Exhaustive on purpose: a new `FileActor` must fail type checking here rather than
    silently inherit the app's wording, which would send that identity's failures to the wrong remedy.
    """
    if actor == "agentic_user":
        return "the agentic user"
    if actor == "app":
        return "the app"
    assert_never(actor)


def _no_credential_guidance(actor: Optional[FileActor]) -> str:
    """Where to go to fix a missing credential, which differs per identity. Exhaustive for the same reason."""
    if actor == "agentic_user":
        # Linked rather than described because the agent permission model is still moving, and stale instructions in
        # an error message are worse than none.
        return (
            "the agentic user has no usable Graph permissions. An agent identity gets Graph scopes from its "
            "blueprint's inheritable permissions or from a direct grant, and an administrator must consent to them. "
            "See https://learn.microsoft.com/entra/agent-id/concept-inheritable-permissions"
        )
    if actor == "app":
        # Graph file reads happen as the agentic user. Granting the app file permissions would make this succeed,
        # which is why the message says it may be used rather than that it cannot.
        return (
            "the app has no usable Graph credential for this file. Graph file retrieval is supported for Agentic "
            "Users, which read as their own identity; an app identity and/or user-delegated permissions may be "
            "used but are not supported via the SDK at this time"
        )
    # No identity was selected, so neither remedy above applies and naming one would send the reader somewhere wrong.
    return "no Graph credential was available, and no identity had been selected when the attempt was made"


def _access_guidance(status: int, actor: Optional[FileActor]) -> str:
    """
    Say what a refusal means, which depends on the status: a rejected token and an insufficient grant have different
    remedies.
    """
    as_who = _describe_actor(actor) if actor else "the identity used"

    if status == 401:
        return (
            f"the token presented for {as_who} was rejected. It may have expired, or been issued for the wrong "
            "audience or tenant"
        )
    if status == 403:
        return (
            f"access was denied for {as_who}. The required scope may not be consented, the file may never have been "
            "shared with that identity, or the drive item may not exist"
        )
    return f"the request for {as_who} was refused with status {status}"


def _sharepoint_token_message(reason: FileSharePointTokenReason) -> str:
    """
    Say why a download had no SharePoint token and what to fix. Exhaustive for the same reason as `_describe_actor`.

    Never the URL, the tenant or a token: telemetry records this message on the download span.
    """
    if reason == "no_credential":
        return (
            "cannot download file: the bot has no credential for file downloads, and only pre-authorized "
            "download URLs are fetched without a SharePoint token, so no request was sent. SharePoint doesn't support "
            "tokens issued for a client secret for file downloads. Configure a certificate, a federated identity "
            "credential or a managed identity for the bot."
        )
    if reason == "agentic_identity":
        return (
            "cannot download file: this turn is from an agentic identity, which never sends the bot's SharePoint "
            "token, and only pre-authorized download URLs are fetched without one, so no request was sent."
        )
    if reason == "credential_failed":
        return (
            "cannot download file: the bot couldn't get a SharePoint token, and only pre-authorized download URLs are "
            "fetched without one, so no request was sent. The error's `__cause__` has the reason. Common causes: the "
            "bot's app has no service principal in the file's tenant, or its certificate, federated identity "
            "credential or managed identity is missing, expired or doesn't match."
        )
    if reason == "no_tenant":
        return (
            "cannot download file: neither the file attachment nor the conversation has a tenant ID, so the bot "
            "couldn't request a SharePoint token, and only pre-authorized download URLs are fetched without one. No "
            "request was sent."
        )
    if reason == "client_secret_token":
        return (
            "cannot download file: the token function returned a SharePoint token issued for a client secret, which "
            "SharePoint doesn't support for file downloads, and only pre-authorized download URLs are fetched "
            "without a SharePoint token, so no request was sent. Configure a certificate, a federated identity "
            "credential or a managed identity for the bot. File downloads then use it instead of the token function."
        )
    assert_never(reason)


def _download_message(
    reason: FileDownloadReason,
    status: int,
    error_code: Optional[str],
    retry_after: Optional[str],
) -> str:
    """
    Say what a failed download request means. Exhaustive for the same reason as `_describe_actor`.

    Never the URL or the response body: telemetry records this message on the download span.
    """
    answer = f"status {status}, code {error_code}" if error_code else f"status {status}"
    prefix = "cannot download file"

    if reason == "not_found":
        return f"{prefix}: the file wasn't found ({answer}). It may have been deleted or moved."
    if reason == "throttled":
        return f"{prefix}: the request was throttled ({answer}). {_retry_after_guidance(retry_after)}"
    if reason == "failed":
        return f"{prefix}: the request failed ({answer})."
    assert_never(reason)


def _retry_after_guidance(retry_after: Optional[str]) -> str:
    """When to retry a throttled download, from its `Retry-After` value: seconds or an HTTP date."""
    if not retry_after:
        return "Retry later."
    if re.fullmatch(r"[0-9]+", retry_after):
        return f"Retry after {retry_after} seconds."
    return f"Retry after {retry_after}."
