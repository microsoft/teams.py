"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import logging
from time import perf_counter
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, TypeGuard, Union, cast

from microsoft_teams.api import (
    Account,
    ActivityBase,
    ActivityTypeAdapter,
    ApiClient,
    ApiClientSettings,
    ConversationReference,
    InvokeResponse,
    SentActivity,
    TokenProtocol,
    UnrecognizedActivity,
    is_invoke_response,
)
from microsoft_teams.api.activities import Activity as ValidatedActivity
from microsoft_teams.api.activities.invoke_activity import InvokeActivity as InvokeActivityBase
from microsoft_teams.api.auth.cloud_environment import PUBLIC, CloudEnvironment
from microsoft_teams.api.clients.user.params import GetUserTokenParams
from microsoft_teams.common import Client, LocalStorage, Storage
from opentelemetry.trace import Span
from pydantic import ValidationError

if TYPE_CHECKING:
    from .app_events import EventManager

from .diagnostics._baggage import Agent365BaggageOptions, agent365_baggage
from .diagnostics._constants import APP_ATTRIBUTE_NAMES, APP_HANDLER_DISPATCHES, APP_SPAN_NAMES
from .diagnostics._helpers import (
    get_tracer,
    record_activity_received,
    record_exception,
    record_handler_dispatched,
    record_handler_duration,
    record_handler_failure,
    record_handler_unmatched,
    record_turn_duration,
)
from .events import ActivityEvent, ActivityResponseEvent, ActivitySentEvent, ErrorEvent
from .files_credential import (
    is_agentic_user_turn,
    select_files_credential,
    select_inline_image_credential,
    select_sharepoint_credential,
)
from .oauth_flow import OAuthFlowRegistry
from .plan import Plan
from .plugins import PluginActivityEvent, PluginBase
from .routing.activity_context import ActivityContext, ReplyMode
from .routing.router import ActivityHandler, ActivityRouter
from .state import TurnStateLoader
from .token_provider import AppTokenProvider
from .utils import extract_tenant_id

logger = logging.getLogger(__name__)


def _is_agent365_baggage_options(
    value: Agent365BaggageOptions | bool | None,
) -> TypeGuard[Agent365BaggageOptions]:
    return isinstance(value, dict)


class ActivityProcessor:
    """Provides activity processing functionality with middleware chain support."""

    def __init__(
        self,
        router: ActivityRouter,
        id: Optional[str],
        storage: Union[Storage[str, Any], LocalStorage[Any]],
        default_connection_name: str,
        http_client: Client,
        token_provider: AppTokenProvider,
        get_app_graph_token: Callable[[Optional[str]], Awaitable[Optional[TokenProtocol]]],
        get_agentic_graph_token: Callable[[Account, Optional[str]], Awaitable[Optional[TokenProtocol]]],
        api_client_settings: Optional[ApiClientSettings],
        cloud: CloudEnvironment = PUBLIC,
        graph_base_url_root: Optional[str] = None,
        fetch_user_token: bool = True,
        agent365_baggage_options: Agent365BaggageOptions | bool | None = None,
        state_loader: Optional[TurnStateLoader] = None,
        oauth_registry: Optional[OAuthFlowRegistry] = None,
        reply_mode: ReplyMode = "combined",
        *,
        # Gets the bot's app-only SharePoint token, never with a client secret.
        # Returns None when the app has no other credential.
        get_sharepoint_token: Callable[[str, Optional[str]], Awaitable[Optional[TokenProtocol]]],
        # Gets an agentic app instance's own app-only SharePoint token, as
        # get_agentic_sharepoint_token(scope, agentic_app_id, tenant).
        get_agentic_sharepoint_token: Callable[[str, str, str], Awaitable[Optional[TokenProtocol]]],
        # The kind of credential get_sharepoint_token uses, for telemetry.
        get_sharepoint_credential_kind: Optional[Callable[[], str]] = None,
    ) -> None:
        self.router = router
        self.id = id
        self.storage = storage
        self.default_connection_name = default_connection_name
        self.http_client = http_client
        self.token_provider = token_provider
        self.get_app_graph_token = get_app_graph_token
        self.get_agentic_graph_token = get_agentic_graph_token
        self.get_sharepoint_token = get_sharepoint_token
        self.get_sharepoint_credential_kind = get_sharepoint_credential_kind
        self.get_agentic_sharepoint_token = get_agentic_sharepoint_token
        self.api_client_settings = api_client_settings
        self.cloud = cloud
        self.graph_base_url_root = graph_base_url_root
        self.fetch_user_token = fetch_user_token
        self.agent365_baggage_options = agent365_baggage_options
        self.state_loader = state_loader
        self.oauth_registry = oauth_registry
        self.reply_mode: ReplyMode = reply_mode

        # This will be set after the EventManager is initialized due to
        # a circular dependency
        self.event_manager: Optional["EventManager"] = None

    async def _build_context(
        self,
        activity: ActivityBase,
        token: TokenProtocol,
        plugins: List[PluginBase],
    ) -> ActivityContext[ActivityBase]:
        """Build the context object for activity processing.

        Args:
            activity: The validated Activity object

        Returns:
            Context object for middleware chain execution
        """

        service_url = activity.service_url or token.service_url
        conversation_ref = ConversationReference(
            service_url=service_url,
            activity_id=activity.id,
            bot=activity.recipient,
            channel_id=activity.channel_id,
            conversation=activity.conversation,
            locale=activity.locale,
            user=activity.from_,
        )
        api_client = ApiClient(
            service_url,
            self.http_client,
            self.api_client_settings,
            cloud=self.cloud,
            token_provider=self.token_provider,
            agentic_identity=activity.recipient.agentic_identity,
        )

        # Check if user is signed in.
        # Skipped unless configured (see App fetch_user_token / OAuth auto-detection) to avoid
        # a wasted user-token request on every activity when the app never reads ctx.user_graph.
        is_signed_in = False
        user_token: Optional[str] = None
        if self.fetch_user_token:
            try:
                user_token_res = await api_client.users.get_token(
                    GetUserTokenParams(
                        channel_id=activity.channel_id,
                        user_id=activity.from_.id,
                        connection_name=self.default_connection_name,
                    )
                )

                user_token = user_token_res.token
                is_signed_in = True
            except Exception:
                # User token not available
                logger.debug("No user token available")
                pass

        tenant_id = extract_tenant_id(activity)

        # Resolved at fetch time rather than eagerly, so a turn that never touches files pays nothing for it.
        #
        # An Agentic User reads as itself. An app-only token sees what the app may read tenant-wide, a different set
        # from what was shared with the agentic user, so it would 403 on exactly the files the agentic user was given.
        # Without its agentic app ID and agentic user ID it gets no token, never the app's. Any other turn gets no Graph
        # credential.
        agentic_user_turn = is_agentic_user_turn(activity.recipient)
        files_credential = select_files_credential(
            recipient=activity.recipient,
            agentic_user_turn=agentic_user_turn,
            graph_base_url_root=self.graph_base_url_root,
            get_agentic_graph_token=lambda recipient: self.get_agentic_graph_token(recipient, tenant_id),
        )

        # Inline images are read with the turn's Bot API token, not Graph.
        files_bot_api_credential = select_inline_image_credential(
            agentic_identity=activity.recipient.agentic_identity,
            service_url=activity.service_url,
            get_token=lambda: api_client.http.token,
        )

        # On a Teams turn, a personal file's download URL is sent the bot's SharePoint token on a bot's turn, or the
        # agentic app instance's own on an agentic app instance's turn. An agentic user's turn gets none.
        files_sharepoint_credential = select_sharepoint_credential(
            channel_id=activity.channel_id,
            recipient=activity.recipient,
            agentic_user_turn=agentic_user_turn,
            tenant_id=tenant_id,
            get_sharepoint_token=lambda scope, tenant: self.get_sharepoint_token(scope, tenant),
            credential_kind=self.get_sharepoint_credential_kind() if self.get_sharepoint_credential_kind else None,
            get_agentic_sharepoint_token=self.get_agentic_sharepoint_token,
        )

        activityCtx = ActivityContext(
            activity,
            self.id or "",
            self.storage,
            api_client,
            user_token,
            conversation_ref,
            is_signed_in,
            self.default_connection_name,
            app_token=lambda: self.get_app_graph_token(tenant_id),
            cloud=self.cloud,
            oauth_connection_names=list(self.oauth_registry) if self.oauth_registry is not None else None,
            files_credential=files_credential,
            files_bot_api_credential=files_bot_api_credential,
            reply_mode=self.reply_mode,
            files_sharepoint_credential=files_sharepoint_credential,
        )

        async def handle_sent(event: ActivitySentEvent) -> None:
            if not self.event_manager:
                raise ValueError("EventManager was not initialized properly")

            logger.debug("Calling on_activity_sent for plugins")
            await self.event_manager.on_activity_sent(event, plugins=plugins)

        activityCtx._sent_handlers.append(handle_sent)  # pyright: ignore[reportPrivateUsage]

        plan_attached = False
        get_plan = activityCtx.plan

        def updated_plan() -> Plan:
            nonlocal plan_attached
            plan = get_plan()
            if not plan_attached:
                ref = activityCtx.conversation_ref.model_copy(deep=True)

                async def handle_plan(activity: SentActivity) -> None:
                    if not self.event_manager:
                        raise ValueError("EventManager was not initialized properly")
                    await self.event_manager.on_activity_sent(
                        ActivitySentEvent(activity=activity, conversation_ref=ref.model_copy(deep=True)),
                        plugins=plugins,
                    )

                plan.events.on("sent", handle_plan)
                plan_attached = True
            return plan

        activityCtx.plan = updated_plan

        async def handle_chunk(chunk_activity: SentActivity):
            if self.event_manager:
                await self.event_manager.on_activity_sent(
                    ActivitySentEvent(activity=chunk_activity, conversation_ref=conversation_ref),
                    plugins=plugins,
                )

        async def handle_close(close_activity: SentActivity):
            if self.event_manager:
                await self.event_manager.on_activity_sent(
                    ActivitySentEvent(activity=close_activity, conversation_ref=conversation_ref),
                    plugins=plugins,
                )

        activityCtx.stream.on_chunk(handle_chunk)
        activityCtx.stream.on_close(handle_close)

        return activityCtx

    async def process_activity(self, plugins: List[PluginBase], event: ActivityEvent) -> InvokeResponse[Any]:
        activity_dict = event.body.model_dump(by_alias=True, exclude_none=True)
        activity = _validate_activity(activity_dict)
        options = self.agent365_baggage_options
        if _is_agent365_baggage_options(options):
            with agent365_baggage(
                activity,
                include=options.get("include"),
                operation_source=options.get("operation_source"),
                channel_link=options.get("channel_link"),
                additional_baggage=options.get("additional_baggage"),
            ):
                return await self._trace_activity(plugins, event, activity)

        if options is False:
            return await self._trace_activity(plugins, event, activity)

        with agent365_baggage(activity):
            return await self._trace_activity(plugins, event, activity)

    async def _trace_activity(
        self,
        plugins: List[PluginBase],
        event: ActivityEvent,
        activity: ValidatedActivity,
    ) -> InvokeResponse[Any]:
        activity_type = activity.type
        record_activity_received(activity_type)

        with get_tracer().start_as_current_span(
            APP_SPAN_NAMES.turn,
            record_exception=False,
            set_status_on_exception=False,
        ) as turn_span:
            self._set_turn_span_attributes(turn_span, activity)
            turn_started_at = perf_counter()
            try:
                response = await self._process_activity_core(plugins, event, activity)
            except Exception as error:
                record_exception(turn_span, error)
                raise
            finally:
                record_turn_duration((perf_counter() - turn_started_at) * 1000, activity_type)

        return response

    async def _process_activity_core(
        self, plugins: List[PluginBase], event: ActivityEvent, activity: ValidatedActivity
    ) -> InvokeResponse[Any]:
        activityCtx = await self._build_context(activity, event.token, plugins)

        logger.debug(f"Received activity: {activityCtx.activity}")

        # Get registered handlers for this activity type
        handlers = self.router.select_handlers(activityCtx.activity)

        def create_route(plugin: PluginBase) -> ActivityHandler:
            async def route(ctx: ActivityContext[ActivityBase]) -> Optional[Any]:
                await plugin.on_activity(
                    PluginActivityEvent(
                        activity=activity,
                        token=event.token,
                        conversation_ref=activityCtx.conversation_ref,
                    )
                )
                await ctx.next()

            return route

        plugin_routes = [
            create_route(plugin)
            for plugin in plugins
            if hasattr(plugin, "on_activity_event") and callable(plugin.on_activity)
        ]
        handlers = plugin_routes + handlers

        response: InvokeResponse[Any]

        if not handlers:
            record_handler_unmatched(activity.type, self._invoke_name(activity))

        if not self.event_manager:
            raise ValueError("EventManager was not initialized properly")

        processing_completed = False
        try:
            await self._load_turn_state(activityCtx, activity)

            # If no registered handlers, middleware_result is set to None
            middleware_result = await self.execute_middleware_chain(activityCtx, handlers)

            await activityCtx.stream.close()

            if is_invoke_response(middleware_result):
                response = cast(InvokeResponse[Any], middleware_result)
            else:
                response = InvokeResponse[Any](status=200, body=middleware_result)
            processing_completed = True
        except Exception as error:
            await self.event_manager.on_error(ErrorEvent(error=error, activity=activity), plugins)
            raise
        finally:
            try:
                await self._persist_turn_state(activityCtx)
            except Exception as error:
                try:
                    await self.event_manager.on_error(ErrorEvent(error=error, activity=activity), plugins)
                except Exception:
                    logger.exception("Error handler failed while reporting state persistence failure")
                if processing_completed:
                    raise

        try:
            await self.event_manager.on_activity_response(
                ActivityResponseEvent(
                    activity=activity,
                    response=response,
                    conversation_ref=activityCtx.conversation_ref,
                ),
                plugins=plugins,
            )
        except Exception as error:
            await self.event_manager.on_error(ErrorEvent(error=error, activity=activity), plugins)
            raise

        logger.debug("Completed processing activity")

        return response

    async def _load_turn_state(self, ctx: ActivityContext[ActivityBase], activity: ValidatedActivity) -> None:
        """Load per-turn state onto ``ctx.state`` when state is enabled.

        Loads both the conversation scope and the user scope (keyed by the
        activity's ``from`` identity). A no-op when state is disabled, leaving
        ``ctx.state`` as ``None``.
        """
        if self.state_loader is None:
            return
        ctx.state = await self.state_loader.load(activity.conversation.id, activity.from_.id or None)

    async def _persist_turn_state(self, ctx: ActivityContext[ActivityBase]) -> None:
        """Save dirty scopes and seal state at the end of the turn.

        Runs in a ``finally`` so dirty state is persisted even when the handler
        raised. Sealing makes any post-turn access raise, guarding against use of
        per-turn state in background work.
        """
        container = ctx.state
        if self.state_loader is None or container is None:
            return
        try:
            await self.state_loader.save(container)
        finally:
            container.seal()

    def _activity_attributes(self, activity: ActivityBase) -> dict[str, str]:
        attributes = {
            APP_ATTRIBUTE_NAMES.activity_type: activity.type,
            APP_ATTRIBUTE_NAMES.activity_id: activity.id,
            APP_ATTRIBUTE_NAMES.conversation_id: activity.conversation.id,
            APP_ATTRIBUTE_NAMES.channel_id: activity.channel_id,
            APP_ATTRIBUTE_NAMES.bot_id: activity.recipient.id,
        }
        if activity.service_url:
            attributes[APP_ATTRIBUTE_NAMES.service_url] = activity.service_url
        return attributes

    def _handler_dispatch(self, activity: ActivityBase) -> str:
        if isinstance(activity, InvokeActivityBase):
            return APP_HANDLER_DISPATCHES.invoke
        return APP_HANDLER_DISPATCHES.type

    def _handler_type(self, activity: ActivityBase) -> str:
        if isinstance(activity, InvokeActivityBase):
            return activity.name
        return activity.type

    def _invoke_name(self, activity: ActivityBase) -> str | None:
        if isinstance(activity, InvokeActivityBase):
            return activity.name
        return None

    def _set_turn_span_attributes(self, span: Span, activity: ActivityBase) -> None:
        for key, value in self._activity_attributes(activity).items():
            span.set_attribute(key, value)

    async def execute_middleware_chain(
        self, ctx: ActivityContext[ActivityBase], handlers: List[ActivityHandler]
    ) -> Optional[Dict[str, Any]]:
        """Execute the middleware chain for activity handlers.

        Args:
            ctx: Context object for the activity
            handlers: List of activity handlers to execute

        Returns:
            Final response from handlers, if any
        """
        if len(handlers) == 0:
            return None

        # Track the final response
        response = None

        # Create the middleware chain
        async def create_next(index: int) -> Callable[[], Any]:
            async def next_handler():
                nonlocal response
                if index < len(handlers):
                    # Set up next handler for current context
                    if index + 1 < len(handlers):
                        ctx.set_next(await create_next(index + 1))
                    else:
                        # No-op async function for last handler
                        async def noop():
                            pass

                        ctx.set_next(noop)

                    # Execute current handler and capture return value
                    result = await self._execute_handler(ctx, handlers[index])

                    # Update the response iff response hasn't already been received
                    if result is not None:
                        response = result

            return next_handler

        # Start the chain
        first_handler = await create_next(0)
        await first_handler()

        return response

    async def _execute_handler(self, ctx: ActivityContext[ActivityBase], handler: ActivityHandler) -> Optional[Any]:
        handler_type = self._handler_type(ctx.activity)
        handler_dispatch = self._handler_dispatch(ctx.activity)
        attributes = {
            APP_ATTRIBUTE_NAMES.handler_type: handler_type,
            APP_ATTRIBUTE_NAMES.handler_dispatch: handler_dispatch,
        }
        record_handler_dispatched(handler_type, handler_dispatch)
        started_at = perf_counter()
        with get_tracer().start_as_current_span(
            APP_SPAN_NAMES.handler,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            for key, value in attributes.items():
                span.set_attribute(key, value)
            try:
                return await handler(ctx)
            except Exception as exception:
                record_exception(span, exception)
                record_handler_failure(handler_type, handler_dispatch)
                raise
            finally:
                record_handler_duration((perf_counter() - started_at) * 1000, handler_type, handler_dispatch)


def _validate_activity(activity_dict: dict[str, Any]) -> Any:
    """
    Validate an inbound activity into its typed model.

    Teams can send activity types, actions and names the SDK has no model for yet (for example `endOfConversation`,
    `trace`, `handoff`, or an unlisted event or invoke name). Those fail only on the discriminator, so they are
    validated as the generic activity model instead, and still reach `on_activity` rather than failing the request.
    They become an `UnrecognizedActivity`, which reaches `on_activity` and middleware but no typed route.

    An activity that fails for any other reason, such as a missing required field or a discriminator (`type`,
    `name`, `action`, `valueType`) that isn't a string, still raises.
    """
    try:
        return ActivityTypeAdapter.validate_python(activity_dict)
    except ValidationError as error:
        if not any(detail["type"] == "union_tag_invalid" for detail in error.errors()):
            raise
        if not _has_string_discriminators(activity_dict):
            raise
        return UnrecognizedActivity.model_validate(activity_dict)


_DISCRIMINATOR_KEYS = ("type", "name", "action", "valueType")


def _has_string_discriminators(activity_dict: dict[str, Any]) -> bool:
    """Whether `type` is a string and each other discriminator, when present, is one too."""
    if not isinstance(activity_dict.get("type"), str):
        return False
    return all(isinstance(activity_dict[key], str) for key in _DISCRIMINATOR_KEYS[1:] if key in activity_dict)
