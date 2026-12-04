"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import sys
from typing import Any, Awaitable, Callable, List, Optional

from microsoft_teams.api.models import ActivityBase

from .activity_context import ActivityContext
from .activity_route_configs import RouteSelector

# Type alias for activity handlers
ActivityHandler = Callable[[ActivityContext[ActivityBase]], Awaitable[Optional[Any]]]

MIDDLEWARE_PRIORITY = sys.maxsize
"""Priority of handlers that run before every route handler, such as ``App.use`` middleware."""


class ActivityRouter:
    """Routes incoming activities to registered handlers using selector functions."""

    def __init__(self):
        self._routes: List[tuple[RouteSelector, ActivityHandler, int]] = []

    def add_handler(self, selector: RouteSelector, handler: ActivityHandler, priority: int = 0) -> None:
        """
        Add a handler for a specific activity configuration.

        Args:
            selector: Function that returns True for the activities this handler handles.
            handler: The async function to call when the selector matches.
            priority: Matching handlers run from the highest priority to the lowest, and in
                registration order within the same priority. Route handlers use the
                ``ActivityConfig.priority`` of their route.
        """
        self._routes.append((selector, handler, priority))

    def select_handlers(self, activity: ActivityBase) -> List[ActivityHandler]:
        """Select all handlers that match the given activity, highest priority first."""
        matching_routes = [(priority, handler) for selector, handler, priority in self._routes if selector(activity)]
        # sorted() is stable, so handlers with the same priority keep their registration order
        return [handler for _, handler in sorted(matching_routes, key=lambda route: -route[0])]
