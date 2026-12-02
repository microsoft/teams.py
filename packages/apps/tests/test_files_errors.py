"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

import copy
import pickle
from typing import Callable, Optional

import pytest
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
        assert (error.error_code, error.retry_after) == (None, None)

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

        assert "The error's `__cause__` has the reason." in message
        assert "no service principal in the file's tenant" in message
        assert (
            "certificate, federated identity credential or managed identity is missing, expired or doesn't match"
            in message
        )

    @pytest.mark.parametrize(
        "reason", ["no_credential", "agentic_identity", "credential_failed", "no_tenant", "client_secret_token"]
    )
    def test_says_no_request_was_sent(self, reason: FileSharePointTokenReason):
        assert "no request was sent" in str(FileSharePointTokenError(reason)).lower()

    def test_points_a_client_secrets_token_at_a_supported_credential(self):
        message = str(FileSharePointTokenError("client_secret_token"))

        assert "issued for a client secret" in message
        assert "Configure a certificate, a federated identity credential or a managed identity" in message

    def test_doesnt_ask_for_a_credential_on_an_agentic_turn(self):
        message = str(FileSharePointTokenError("agentic_identity"))

        assert "agentic identity" in message
        assert "Configure" not in message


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
            FileSharePointTokenError("client_secret_token"),
            FileDownloadError("throttled", 429, error_code="tooManyRequests", retry_after="120"),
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
