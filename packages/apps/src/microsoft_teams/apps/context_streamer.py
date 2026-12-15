"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from typing import Awaitable, Callable, Optional, Union

from microsoft_teams.api import MessageActivityInput, SentActivity, TextFormat, TypingActivityInput
from microsoft_teams.common import experimental
from typing_extensions import deprecated

from .plugins.context_streamer import ContextStreamerProtocol, StreamPlacement
from .plugins.streamer import StreamerProtocol


class ContextStreamer(ContextStreamerProtocol):
    """Delegate default stream operations and create independent caller-managed streams."""

    def __init__(self, stream: StreamerProtocol, create_stream: Callable[[StreamPlacement], StreamerProtocol]) -> None:
        self._stream = stream
        self._create_stream = create_stream
        self._stream_created_handler: Optional[Callable[[StreamerProtocol], None]] = None

    @experimental("ExperimentalTeamsThreading")
    def create(self, *, placement: StreamPlacement = "thread") -> StreamerProtocol:
        """Create a separate caller-managed stream without changing the default stream.

        Placement defaults to ``thread`` and does not read the app's reply mode.
        Created streams are not automatically closed when the handler returns.
        Await the created stream's ``close()`` to finalize its response and surface close failures.
        A started response that is not closed is left to the Teams service's streaming timeout.
        Each stream retains its own callbacks; successful sends also notify app outgoing activity listeners.

        Args:
            placement: Where to place the created stream.

        Returns:
            An independent stream whose finalization is managed by the caller.

        Raises:
            ValueError: If the supplied placement is unsupported.

        This API is in preview and may change in the future.
        Diagnostic: ExperimentalTeamsThreading
        """
        if placement not in ("thread", "match_level"):
            raise ValueError(f"Unsupported stream placement: {placement}")
        stream = self._create_stream(placement)
        if self._stream_created_handler is not None:
            self._stream_created_handler(stream)
        return stream

    def _on_stream_created(self, handler: Callable[[StreamerProtocol], None]) -> None:
        """Attach the app's child subscription hook."""
        self._stream_created_handler = handler

    @property
    @deprecated("canceled is deprecated. Teams no longer supports stopping a stream.")
    def canceled(self) -> bool:
        """Read the transport's deprecated cancellation flag."""
        fget = getattr(getattr(type(self._stream), "canceled", None), "fget", None)
        inner = getattr(fget, "__wrapped__", None)
        return inner(self._stream) if inner is not None else self._stream.canceled  # pyright: ignore[reportDeprecated]

    @property
    def timed_out(self) -> bool:
        """Whether the default stream reached the Teams service's streaming timeout."""
        return getattr(self._stream, "timed_out", False)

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
        """
        Send informative updates before emitting (ex. "Thinking...").

        Args:
            text: The status text to send.
            text_format: Format of ``text`` (ex. ``'extendedmarkdown'``). Omit or pass
                ``None`` to use the Teams default (``'markdown'``).
        """
        self._stream.update(text, text_format)

    def clear_text(self) -> None:
        """Discard the transport's accumulated text."""
        self._stream.clear_text()

    async def close(self) -> Optional[SentActivity]:
        """Await transport finalization, preserving its result and exceptions."""
        return await self._stream.close()
