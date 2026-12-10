"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from typing import Literal, Protocol

from .streamer import StreamerProtocol

StreamPlacement = Literal["thread", "match_level"]
"""Where a context-created stream is placed.

``thread`` starts a thread under an eligible top-level chat message or stays in the existing thread.
``match_level`` stays at the inbound chat message's level.
Both values stay in the inbound message's thread in a channel.

This API is in preview and may change in the future.
Diagnostic: ExperimentalTeamsThreading
"""


class ContextStreamerProtocol(StreamerProtocol, Protocol):
    """The context's default stream and factory for independent streams.

    Inherited operations, getters, and callbacks describe only the default stream.

    This API is in preview and may change in the future.
    Diagnostic: ExperimentalTeamsThreading
    """

    @property
    def timed_out(self) -> bool:
        """Whether the default stream reached the Teams service's streaming timeout."""
        ...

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
        ...
