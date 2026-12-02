"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from typing import Optional

from ..custom_base_model import CustomBaseModel

FILE_DOWNLOAD_INFO_CONTENT_TYPE = "application/vnd.microsoft.teams.file.download.info"
"""
Content type of an inbound uploaded-file attachment.
Its `content` is a `FileDownloadInfo` describing a file fetchable from a short-lived download URL.
"""


class FileDownloadInfo(CustomBaseModel):
    """
    The content of a `file.download.info` attachment, describing an uploaded file received in a personal (1:1) chat.
    The file is fetched from the short-lived `download_url`, used as is. The URL may require the bot's app-only
    SharePoint token, acquired in `tenant_id`.
    """

    download_url: Optional[str] = None
    "Short-lived URL the file can be fetched from, used as is. It may require the bot's app-only SharePoint token for "
    "the URL's host, sent in the `Authorization` header."

    tenant_id: Optional[str] = None
    "The tenant to acquire the bot's SharePoint token in when fetching `download_url`. When absent, the SDK uses the "
    "conversation's tenant."

    unique_id: Optional[str] = None
    "The ODSP/OneDrive identifier for the file. Useful for correlation, dedup and logging, but not for retrieval: a "
    "Graph fetch resolves bytes from the attachment's `content_url` through `/shares`, and this value arrives as a "
    "GUID, which is a SharePoint `listItemUniqueId` shape rather than a Graph `driveItem.id`."

    file_type: Optional[str] = None
    "Type of file (extension, e.g. `pdf`, `docx`)."

    etag: Optional[str] = None
    """
    A server-assigned version tag identifying this version of the file's contents, for detecting whether the file
    changed between reads. Read-only; populated when Teams provides it with the file.
    """
