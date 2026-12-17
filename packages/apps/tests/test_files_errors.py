"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

import copy
import pickle
from typing import Callable, Optional

import pytest
from microsoft_teams.apps.files.download import _sharepoint_token_error
from microsoft_teams.apps.files.errors import (
    FileAccessError,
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


class TestDownloadErrorGuidance:
    @pytest.mark.parametrize(
        "reason,status,retry_after,message",
        [
            (
                "not_found",
                404,
                None,
                "cannot download file: the file wasn't found (status 404). It may have been deleted or moved.",
            ),
            ("throttled", 429, None, "cannot download file: the request was throttled (status 429). Retry later."),
            (
                "throttled",
                503,
                "120",
                "cannot download file: the request was throttled (status 503). Retry after 120 seconds.",
            ),
            (
                "throttled",
                429,
                "Wed, 21 Oct 2026 07:28:00 GMT",
                "cannot download file: the request was throttled (status 429). Retry after Wed, 21 Oct 2026 07:28:00 "
                "GMT.",
            ),
            ("failed", 500, None, "cannot download file: the request failed (status 500)."),
        ],
    )
    def test_says_what_it_means(
        self, reason: FileDownloadReason, status: int, retry_after: Optional[str], message: str
    ):
        assert str(FileDownloadError(reason, status, retry_after=retry_after)) == message

    def test_needs_no_options(self):
        error = FileDownloadError("failed", 500)

        assert (error.reason, error.status) == ("failed", 500)
        assert (error.error_code, error.retry_after, error.details) == (None, None, None)
        assert "service said" not in str(error)

    def test_appends_the_services_text_when_given(self):
        error = FileDownloadError("not_found", 404, error_code="itemNotFound", details="itemNotFound: gone")

        assert error.details == "itemNotFound: gone"
        assert str(error) == (
            "cannot download file: the file wasn't found (status 404, code itemNotFound). It may have been deleted or "
            "moved. (service said: itemNotFound: gone)"
        )

    def test_is_the_runtime_error_these_statuses_raised_before_and_not_a_file_error(self):
        # A service failure wasn't a `FileError` before, so an `except FileError` mustn't start catching it.
        with pytest.raises(RuntimeError) as err:
            raise FileDownloadError("failed", 500)

        assert not isinstance(err.value, FileError)


class TestAccessErrorGuidance:
    def test_keeps_its_graph_message(self):
        assert str(FileAccessError(403, "agentic_user", "accessDenied: no access")) == (
            "cannot fetch file bytes through Graph: access was denied for the agentic user. The required scope may not "
            "be consented, the file may never have been shared with that identity, or the drive item may not exist "
            "(service said: accessDenied: no access)"
        )
        assert FileAccessError(401).error_code is None


class TestSharePointTokenGuidance:
    def test_points_a_failed_token_request_at_its_cause_and_common_causes(self):
        message = str(FileSharePointTokenError("credential_failed"))

        assert "couldn't get a SharePoint token" in message
        assert "__cause__" in message

    @pytest.mark.parametrize(
        "reason", ["no_credential", "credential_failed", "client_secret_token", "unexpected_activity"]
    )
    def test_says_the_file_cant_be_downloaded(self, reason: FileSharePointTokenReason):
        assert str(FileSharePointTokenError(reason)).startswith("cannot download file: ")

    def test_says_a_client_secrets_token_isnt_accepted(self):
        message = str(FileSharePointTokenError("client_secret_token"))

        assert "client-secret token" in message
        assert "doesn't accept" in message

    def test_says_an_unexpected_activity_without_a_detail(self):
        assert str(FileSharePointTokenError("unexpected_activity")) == "cannot download file: unexpected activity"


class TestExpiredUrlGuidance:
    def test_first_fetch_states_the_url_cannot_be_renewed_and_offers_no_remedy(self):
        message = str(FileUrlExpiredError("first_fetch"))

        assert "not available via the SDK" not in message
        assert "Files.Read.All" not in message
        assert "Graph" not in message
        assert "sent again" in message

    def test_reread_still_points_at_reusing_the_downloaded_file(self):
        message = str(FileUrlExpiredError("reread"))

        assert "DownloadedFile" in message
        assert "Files.Read.All" not in message


class TestErrorsSurvivePicklingAndCopying:
    # A process pool hands an error back by pickling it, and each of these takes more than the message to build.
    @pytest.mark.parametrize(
        "error",
        [
            FileUrlExpiredError("first_fetch"),
            _sharepoint_token_error("unexpected_activity", "no tenant ID"),
            FileDownloadError("throttled", 429, error_code="tooManyRequests", retry_after="120", details="said so"),
            FileScopeNotSupportedError("groupChat"),
            FileCredentialError("agentic_user", "token request failed"),
            FileAccessError(403, "app", "accessDenied: no access"),
            FileAccessError(401, "app", error_code="unauthenticated", message="refused"),
            InlineImageTransformationError(415, "app", "unsupported format", "TransformationFailed"),
            InlineImageAccessError(401, "agentic_user", "unauthorized"),
        ],
        ids=lambda error: type(error).__name__,
    )
    @pytest.mark.parametrize(
        "round_trip",
        [lambda error: pickle.loads(pickle.dumps(error)), copy.copy, copy.deepcopy],
        ids=["pickle", "copy", "deepcopy"],
    )
    def test_keeps_the_type_message_and_fields(
        self, error: Exception, round_trip: Callable[[Exception], Exception]
    ) -> None:
        rebuilt = round_trip(error)

        assert type(rebuilt) is type(error)
        assert str(rebuilt) == str(error)
        assert rebuilt.args == error.args
        assert vars(rebuilt) == vars(error)

    def test_reads_no_details_on_a_download_error_pickled_without_them(self) -> None:
        error = FileDownloadError("throttled", 429)
        del error.__dict__["details"]

        assert pickle.loads(pickle.dumps(error)).details is None
