"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from typing import Awaitable, Callable, Optional, Union

from microsoft_teams.api import MessageActivityInput, SentActivity, TextFormat, TypingActivityInput
from typing_extensions import deprecated

from .plugins.streamer import StreamerProtocol


class ContextStreamer(StreamerProtocol):
    """Delegate the context's default stream operations to its underlying transport."""

    def __init__(self, stream: StreamerProtocol) -> None:
        self._stream = stream

    @property
    @deprecated("canceled is deprecated. Teams no longer supports stopping a stream.", category=None)
    def canceled(self) -> bool:
        """Read the transport's deprecated cancellation flag."""
        return self._stream.canceled  # pyright: ignore[reportDeprecated]

    @property
    def closed(self) -> bool:
        """Whether the transport's current streamed message has been finalized."""
        return self._stream.closed

    @property
    def count(self) -> int:
        """The number of chunks currently queued by the transport."""
        return self._stream.count

    @property
    def sequence(self) -> int:
        """The transport's current stream sequence number."""
        return self._stream.sequence

    def on_chunk(self, handler: Callable[[SentActivity], Awaitable[None]]) -> None:
        """Register the original handler on the transport's chunk events."""
        self._stream.on_chunk(handler)

    def on_close(self, handler: Callable[[SentActivity], Awaitable[None]]) -> None:
        """Register the original handler on the transport's close events."""
        self._stream.on_close(handler)

    def emit(self, activity: Union[MessageActivityInput, TypingActivityInput, str]) -> None:
        """Queue the activity on the transport without copying it."""
        self._stream.emit(activity)

    def update(self, text: str, text_format: Optional[TextFormat] = None) -> None:
        """Send a status update through the transport with the supplied text format."""
        self._stream.update(text, text_format)

    def clear_text(self) -> None:
        """Discard the transport's accumulated text."""
        self._stream.clear_text()

    async def close(self) -> Optional[SentActivity]:
        """Await transport finalization, preserving its result and exceptions."""
        return await self._stream.close()
