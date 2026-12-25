"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from .context_streamer import ContextStreamerProtocol, StreamPlacement
from .metadata import DependencyMetadata, EventMetadata, Plugin, PluginOptions, get_metadata
from .plugin_activity_event import PluginActivityEvent
from .plugin_activity_response_event import PluginActivityResponseEvent
from .plugin_activity_sent_event import PluginActivitySentEvent
from .plugin_base import PluginBase
from .plugin_error_event import PluginErrorEvent
from .plugin_start_event import PluginStartEvent
from .streamer import (
    StreamCancelledError,  # pyright: ignore[reportDeprecated]
    StreamNotAllowedError,
    StreamTimedOutError,
    TerminalStreamError,
)

__all__ = [
    "ContextStreamerProtocol",
    "StreamPlacement",
    "PluginBase",
    "TerminalStreamError",
    "StreamTimedOutError",
    "StreamNotAllowedError",
    "StreamCancelledError",
    "PluginActivityEvent",
    "PluginActivityResponseEvent",
    "PluginActivitySentEvent",
    "PluginErrorEvent",
    "PluginStartEvent",
    "plugin_base",
    "get_metadata",
    "PluginOptions",
    "DependencyMetadata",
    "EventMetadata",
    "Plugin",
]
