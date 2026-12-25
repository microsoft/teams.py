"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import base64
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from microsoft_teams.apps.files.download_url_expiry import download_url_expiry

NOW = int(datetime(2026, 11, 11, 12, 0, 0, tzinfo=timezone.utc).timestamp())
MINUTE = 60
DOWNLOAD_URL = "https://contoso.sharepoint.com/personal/a/_layouts/15/download.aspx?UniqueId=1"


def exp_in(seconds: int) -> int:
    """The `exp` claim for a time `seconds` from now."""
    return NOW + seconds


def encode(value: Any, *, standard: bool = False) -> str:
    """
    A grant segment: compact JSON, base64url without padding, or standard base64 with padding when `standard` is set.
    """
    raw = json.dumps(value, separators=(",", ":")).encode()
    return base64.b64encode(raw).decode() if standard else base64.urlsafe_b64encode(raw).decode().rstrip("=")


def grant(claims: Any, first: Optional[Any] = None) -> str:
    """A grant with the claims in its second segment, and `first` in its first when set."""
    return f"{'x' if first is None else encode(first)}.{encode(claims)}.x"


def url_with(value: str, name: str = "tempauth") -> str:
    return f"{DOWNLOAD_URL}&{name}={quote(value, safe='')}"


class TestDownloadUrlExpiry:
    @pytest.mark.parametrize(
        "offset,expected",
        [
            pytest.param(-60 * MINUTE, "expired", id="an hour ago"),
            pytest.param(0, "expired", id="now"),
            pytest.param(1, "fresh", id="1 second away"),
            pytest.param(60 * MINUTE, "fresh", id="an hour away"),
        ],
    )
    def test_reads_an_exp(self, offset: int, expected: str):
        assert download_url_expiry(url_with(grant({"exp": exp_in(offset)})), NOW) == expected

    def test_uses_the_current_time_when_none_is_given(self):
        exp = int(time.time()) + 3600

        assert download_url_expiry(url_with(grant({"exp": exp}))) == "fresh"

    @pytest.mark.parametrize("name", ["tempauth", "TEMPAUTH", "TempAuth"])
    def test_reads_the_grant_from_a_parameter_named(self, name: str):
        assert download_url_expiry(url_with(grant({"exp": exp_in(60 * MINUTE)}), name), NOW) == "fresh"

    @pytest.mark.parametrize(
        "offset,expected",
        [pytest.param(-60 * MINUTE, "expired", id="expired"), pytest.param(60 * MINUTE, "fresh", id="fresh")],
    )
    def test_reads_an_exp_held_as_a_digit_only_string(self, offset: int, expected: str):
        assert download_url_expiry(url_with(grant({"exp": str(exp_in(offset))})), NOW) == expected

    def test_reads_an_exp_held_as_a_fractional_number(self):
        assert download_url_expiry(url_with(grant({"exp": exp_in(60 * MINUTE) + 0.5})), NOW) == "fresh"

    def test_reads_a_negative_exp_as_expired(self):
        assert download_url_expiry(url_with(grant({"exp": -1})), NOW) == "expired"

    def test_reads_a_grant_with_a_trailing_segment(self):
        assert download_url_expiry(url_with(f"{grant({'exp': exp_in(60 * MINUTE)})}.more"), NOW) == "fresh"

    def test_skips_an_array_segment_and_uses_the_claims_after_it(self):
        assert download_url_expiry(url_with(grant({"exp": exp_in(60 * MINUTE)}, ["exp"])), NOW) == "fresh"

    def test_reads_the_exp_in_a_later_segment_when_an_earlier_one_has_none(self):
        assert download_url_expiry(url_with(grant({"exp": exp_in(-MINUTE)}, {})), NOW) == "expired"

    def test_skips_a_segment_nested_too_deeply_to_be_claims(self):
        deep = base64.urlsafe_b64encode(b"[" * 100_000 + b"]" * 100_000).decode()
        value = f"{deep}.{encode({'exp': exp_in(60 * MINUTE)})}.x"

        assert download_url_expiry(url_with(value), NOW) == "fresh"

    def test_reads_a_padded_standard_alphabet_segment_whose_plus_arrived_as_a_space(self):
        segment = encode({"exp": exp_in(60 * MINUTE), "pad": "~~~????"}, standard=True)
        # Left unencoded, as in a URL whose grant wasn't URL-encoded, so query parsing turns the `+` into a space.
        url = f"{DOWNLOAD_URL}&tempauth=x.{segment}.x"

        assert re.search(r"\+.*/.*=$", segment)
        assert " " in parse_qs(urlsplit(url).query)["tempauth"][0]
        assert download_url_expiry(url, NOW) == "fresh"

    @pytest.mark.parametrize(
        "exp",
        [
            pytest.param("tomorrow", id="a non-digit string"),
            pytest.param("-1", id="a negative number as a string"),
            pytest.param("1794402000.5", id="a decimal string"),
            pytest.param(None, id="null"),
            pytest.param({"seconds": 1794402000}, id="an object"),
            pytest.param(True, id="a boolean"),
            pytest.param(float("inf"), id="infinity"),
            pytest.param("9" * 400, id="a digit string too long for a float"),
            pytest.param(int("9" * 400), id="an integer too large for a float"),
        ],
    )
    def test_reads_an_exp_it_cant_use_as_unknown(self, exp: Any):
        assert download_url_expiry(url_with(grant({"exp": exp})), NOW) == "unknown"

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param(DOWNLOAD_URL, id="a URL with no grant"),
            pytest.param(f"{DOWNLOAD_URL}&tempauth=", id="an empty grant"),
            pytest.param(url_with(grant({"exp": NOW + 3600}), "other"), id="a grant in another parameter"),
            pytest.param(url_with("not.a.real.grant"), id="a grant with no JSON segment"),
            pytest.param(url_with(grant({})), id="a grant whose claims have no exp"),
            pytest.param("not a url", id="a value that isn't a URL"),
            pytest.param("https://[contoso/download.aspx?tempauth=a.b.c", id="a URL that can't be split"),
        ],
    )
    def test_reads_as_unknown(self, url: str):
        assert download_url_expiry(url, NOW) == "unknown"
