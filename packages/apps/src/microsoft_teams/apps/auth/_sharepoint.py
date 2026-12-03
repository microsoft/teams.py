"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.

What the token manager and the file download helpers share about SharePoint tokens, kept here so neither imports the
other.
"""

from urllib.parse import urlsplit

SHAREPOINT_RESOURCE_ID = "00000003-0000-0ff1-ce00-000000000000"
SHAREPOINT_HOST_SUFFIXES = (
    ".sharepoint.com",
    ".sharepoint.us",
    ".sharepoint-mil.us",
    ".sharepoint.cn",
)


def is_sharepoint_scope(scope: str) -> bool:
    """
    Whether a scope asks for a SharePoint token: SharePoint's resource ID, optionally after ``api://``,
    or an http(s) URL on a SharePoint host, such as ``https://contoso.sharepoint.com/.default``.
    """
    resource = scope.lower().removeprefix("api://")
    if resource.startswith(SHAREPOINT_RESOURCE_ID):
        rest = resource[len(SHAREPOINT_RESOURCE_ID) :]
        if rest == "" or rest.startswith("/"):
            return True

    try:
        url = urlsplit(scope)
        host = url.hostname
    except ValueError:
        return False
    if url.scheme not in ("http", "https") or not host:
        return False
    return host.removesuffix(".").endswith(SHAREPOINT_HOST_SUFFIXES)


class ClientSecretSharePointTokenError(Exception):
    """
    Raised by `SharePointCredential.token` when the token it got was issued for a client secret. SharePoint doesn't
    support these for file downloads, so the token isn't sent, and only a pre-authorized download URL is fetched.
    Internal.
    """

    def __init__(self) -> None:
        super().__init__(
            "the SharePoint token was issued for a client secret, which SharePoint doesn't support for file downloads, "
            "so it isn't sent"
        )
