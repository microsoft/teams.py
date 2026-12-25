"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from .downloaded_file import DownloadedFile
from .errors import (
    FileAccessError,
    FileActor,
    FileCredentialError,
    FileDownloadError,
    FileDownloadReason,
    FileError,
    FileScopeNotSupportedError,
    FileSharePointTokenError,
    FileSharePointTokenReason,
    FileUrlExpiredError,
    InlineImageAccessError,
    InlineImageTransformationError,
)
from .files_accessor import FilesAccessor
from .incoming_file import IncomingFile
from .types import AttachmentStyle, FileSource

__all__ = [
    "FileSource",
    "AttachmentStyle",
    "FileActor",
    "FileError",
    "FileAccessError",
    "FileCredentialError",
    "FileDownloadError",
    "FileDownloadReason",
    "FileScopeNotSupportedError",
    "FileSharePointTokenError",
    "FileSharePointTokenReason",
    "FileUrlExpiredError",
    "InlineImageAccessError",
    "InlineImageTransformationError",
    "DownloadedFile",
    "IncomingFile",
    "FilesAccessor",
]
