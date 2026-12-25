"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import base64
import json
import math
import re
import time
from typing import Any, Literal, Optional, cast
from urllib.parse import parse_qsl, urlsplit

PRE_AUTHORIZED_PARAM = "tempauth"
"""The query parameter with a pre-authorized URL's grant."""

DownloadUrlExpiry = Literal["expired", "fresh", "unknown"]
"""
What a download URL's access grant says about its expiry.
- `expired`: its expiry has passed.
- `fresh`: its expiry hasn't passed yet.
- `unknown`: the URL has no grant, or its expiry can't be read.
"""


def download_url_expiry(url: str, now: Optional[float] = None) -> DownloadUrlExpiry:
    """
    Read the expiry of a download URL's access grant, by the bot's clock. `now` is in seconds since the epoch.

    Only called after SharePoint refused the URL, to tell an expired URL from a refused one. Never before sending,
    because the bot's clock and SharePoint's can differ.
    """
    try:
        params = parse_qsl(urlsplit(url).query, keep_blank_values=True)
    except ValueError:
        return "unknown"

    value = next((value for key, value in params if key.lower() == PRE_AUTHORIZED_PARAM), None)
    if value is None:
        return "unknown"

    claims = _grant_claims(value)
    exp = _claim_seconds(claims.get("exp")) if claims is not None else None
    if exp is None:
        return "unknown"

    current = time.time() if now is None else now
    return "fresh" if exp > current else "expired"


def _grant_claims(value: str) -> Optional[dict[str, Any]]:
    """
    Reads `exp` from the first dot-separated segment that decodes to a JSON object with an `exp` claim. Anything
    unexpected reads as `unknown`.
    """
    # Query parsing turns a `+` into a space, so it's put back before decoding.
    for segment in value.replace(" ", "+").split("."):
        # Either base64 alphabet, with or without padding.
        normalized = segment.replace("+", "-").replace("/", "_")
        try:
            claims: Any = json.loads(base64.urlsafe_b64decode(normalized + "=" * (-len(normalized) % 4)))
        except (ValueError, RecursionError):
            # Not a JSON segment, or nested too deeply to be claims.
            continue

        if isinstance(claims, dict) and "exp" in claims:
            return cast(dict[str, Any], claims)

    return None


def _claim_seconds(value: object) -> Optional[float]:
    """A claim time in seconds, from a finite number or a digit-only string."""
    # A JSON `true` parses as a Python `bool`, which is an `int`, but it isn't a time.
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            seconds = float(value)
        except OverflowError:
            # An integer too large for a float isn't a time either.
            return None
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        # Too many digits parse as infinity.
        seconds = float(value)
    else:
        return None
    return seconds if math.isfinite(seconds) else None
