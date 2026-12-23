"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import asyncio
from typing import Awaitable, Callable, Literal, Optional, Protocol, Union

from httpx2 import HTTPStatusError
from microsoft_teams.api import MessageActivityInput, SentActivity, TextFormat, TypingActivityInput
from typing_extensions import deprecated

StreamerEvent = Literal["chunk", "close"]


@deprecated("StreamCancelledError is deprecated. Teams no longer supports stopping a stream. ")
class StreamCancelledError(asyncio.CancelledError):
    """Deprecated exception; no longer raised for streaming operations."""

    pass


class TerminalStreamError(Exception):
    """Base class for terminal stream errors that should not be retried."""


class StreamTimedOutError(TerminalStreamError):
    """The stream hit its timeout.

    This also covers the Plan-completion case: the buffered final payload still contains a
    ``PlanInfoEntity``, so the normal streamed message PUT fallback is invalid. Callers
    must switch to the Plan completion flow instead of retrying the same stream close.
    """


class StreamNotAllowedError(TerminalStreamError):
    """Raised when streaming is not allowed for this user or bot."""


class PlanConflictStreamError(HTTPStatusError):
    """Teams rejected the Plan lifecycle with a 409 ``PlanConflict``.

    This is a service conflict, not a stream timeout. The caller should not retry the same
    stream-close path; it should treat the Plan state as conflicted and resolve the Plan
    lifecycle explicitly.
    """


class StreamerProtocol(Protocol):
    """Component that can send streamed chunks of an activity."""

    @property
    @deprecated("canceled is deprecated. Teams no longer supports stopping a stream.")
    def canceled(self) -> bool:
        """Deprecated read-only flag; SDK streams always return False."""
        ...

    @property
    def closed(self) -> bool:
        """Whether the current streamed message has been finalized."""
        ...

    @property
    def count(self) -> int:
        """The total number of chunks queued to be sent."""
        ...

    @property
    def sequence(self) -> int:
        """
        The sequence number, representing the number of stream activities sent.

        Several chunks can be aggregated into one stream activity
        due to differences in Api rate limits.
        """
        ...

    def on_chunk(self, handler: Callable[[SentActivity], Awaitable[None]]) -> None:
        """
        Register a handler for chunk events.

        Args:
            handler: Async function that will be called for each chunk activity
        """
        ...

    def on_close(self, handler: Callable[[SentActivity], Awaitable[None]]) -> None:
        """
        Register a handler for stream close events.

        Args:
            handler: Async function that will be called each time the stream closes
        """
        ...

    def emit(self, activity: Union[MessageActivityInput, TypingActivityInput, str]) -> None:
        """
        Emit an activity chunk.
        """
        ...

    def update(self, text: str, text_format: Optional[TextFormat] = None) -> None:
        """
        Send informative updates before emitting (ex. "Thinking...").

        Args:
            text: The status text to send.
            text_format: Format of ``text`` (ex. ``'extendedmarkdown'``). Omit or pass
                ``None`` to use the Teams default (``'markdown'``).
        """
        ...

    def clear_text(self) -> None:
        """
        Discard any text accumulated so far so the final activity is card-only.
        """
        ...

    async def close(self) -> Optional[SentActivity]:
        """
        Finalize the current streamed response.

        HTTP 400 or 403 rejections, or a 409 PlanConflict response, stop further start attempts.
        Recognized streaming-timeout responses retain their existing recovery behavior.
        For other failures, such as network errors or HTTP 404, 429, or 5xx responses, buffered content is kept.
        The next emit() or update() retries the buffered response.
        If a failure remains before a stream ID exists, close() makes one final start attempt using the retry policy.
        Overlapping close calls share that final start attempt and any in-flight final send.
        An HTTP 400 is never retried. A retried final that Teams reports as already completed succeeds.
        If a failed start prevents delivery of a card-only final, the raised error includes a delivery note.
        If that attempt fails, close() raises the latest error.
        At the 30-second deadline, close() raises a recorded start failure or otherwise returns None.
        The deadline does not cancel the in-flight request.
        If no failure is recorded by then, close() stops.
        A failure recorded later is retried by the next emit() or update() with the buffered response.
        Reporting a failed start discards its buffered content.
        Subsequent closes neither resend nor raise that failure.
        If the start request was still pending when close() reported its failure, a later success is not finalized.
        That message is left to the Teams service's streaming timeout.
        The next emit() or update() starts a fresh response.

        Calling close() again does nothing until the next emit() or update().
        Emitting or updating after close starts a new streamed response using the same stream instance.
        """
        ...
