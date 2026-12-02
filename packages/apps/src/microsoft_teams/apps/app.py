"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import asyncio
import importlib.metadata
import logging
import os
import warnings
from typing import TYPE_CHECKING, Any, Awaitable, Callable, List, Optional, TypeVar, Union, Unpack, cast, overload

from dependency_injector import providers
from dotenv import find_dotenv, load_dotenv
from microsoft_teams.api import (
    Account,
    ActivityBase,
    ActivityParams,
    AgenticIdentity,
    ApiClient,
    ClientCredentials,
    ConversationAccount,
    ConversationReference,
    Credentials,
    FederatedIdentityCredentials,
    ManagedIdentityCredentials,
    MessageActivityInput,
    SentActivity,
    TokenCredentials,
    TokenProtocol,
)
from microsoft_teams.api.auth.cloud_environment import PUBLIC
from microsoft_teams.api.auth.cloud_environment import from_name as cloud_from_name
from microsoft_teams.cards import AdaptiveCard
from microsoft_teams.common import Client, ClientOptions, EventEmitter, LocalStorage
from typing_extensions import deprecated

if TYPE_CHECKING:
    from msgraph.graph_service_client import GraphServiceClient

from .activity_send import send_or_update_activity
from .app_events import EventManager
from .app_oauth import OauthHandlers
from .app_plugins import PluginProcessor
from .app_process import ActivityProcessor
from .auth import TokenValidator
from .auth.remote_function_jwt_middleware import validate_remote_function_request
from .client_certificate import ClientCertificateCredentials
from .container import Container
from .contexts.function_context import FunctionContext
from .events import (
    ErrorEvent,
    EventType,
    StartEvent,
    StopEvent,
    get_event_type_from_signature,
    is_registered_event,
)
from .http import FastAPIAdapter
from .http.adapter import HttpRequest, HttpResponse
from .http.http_server import HttpServer
from .oauth_flow import DEFAULT_OAUTH_CARD_TEXT, DEFAULT_SIGN_IN_BUTTON_TEXT, OAuthFlow, OAuthFlowRegistry
from .options import AppOptions, InternalAppOptions
from .plugins import PluginBase, PluginStartEvent
from .routing import ActivityHandlerMixin, ActivityRouter
from .routing.activity_context import ActivityContext
from .socket_mode import SocketModeAdapter, SocketModeOptions
from .state import create_state_loader
from .token_manager import DEFAULT_TENANT_FOR_GRAPH_TOKEN, SharePointCredentials, TokenManager
from .token_provider import AppTokenProvider
from .utils import create_graph_client, derive_graph_base_url

version = importlib.metadata.version("microsoft-teams-apps")

F = TypeVar("F", bound=Callable[..., Any])
FCtx = TypeVar("FCtx", bound=Callable[[FunctionContext[Any]], Any])
load_dotenv(find_dotenv(usecwd=True))

USER_AGENT = f"teams.py[apps]/{version}"

logger = logging.getLogger(__name__)

_TWO_ARGUMENT_REPLY_DEPRECATION = (
    "The two-argument form `reply(conversation_id, activity)` is deprecated "
    "and will be removed in a future release. "
    "Use `send(conversation_id, activity)` for a top-level message, "
    "or `reply(conversation_id, message_id, activity)` to reply in a reply chain (thread)."
)


def _managed_identity_credentials(
    client_id: str, tenant_id: Optional[str], managed_identity_client_id: Optional[str]
) -> Union[ManagedIdentityCredentials, FederatedIdentityCredentials]:
    if managed_identity_client_id == "system":
        return FederatedIdentityCredentials(
            client_id=client_id,
            managed_identity_type="system",
            managed_identity_client_id=None,
            tenant_id=tenant_id,
        )

    if managed_identity_client_id and managed_identity_client_id != client_id:
        return FederatedIdentityCredentials(
            client_id=client_id,
            managed_identity_type="user",
            managed_identity_client_id=managed_identity_client_id,
            tenant_id=tenant_id,
        )

    return ManagedIdentityCredentials(client_id=managed_identity_client_id or client_id, tenant_id=tenant_id)


class App(ActivityHandlerMixin):
    """
    The main Teams application orchestrator.

    Manages plugins, tokens, and application lifecycle for Microsoft Teams apps.
    """

    def __init__(self, **options: Unpack[AppOptions]):
        self.options = InternalAppOptions.from_typeddict(options)

        # Resolve cloud environment from options or CLOUD env var
        cloud_env_name = os.getenv("CLOUD")
        self.cloud = self.options.cloud or (cloud_from_name(cloud_env_name) if cloud_env_name else PUBLIC)

        self.storage = self.options.storage or LocalStorage()

        self._state_loader = create_state_loader(self.options.state, self.storage)

        self.http_client = self._init_http_client()

        self._events = EventEmitter[EventType]()
        self._router = ActivityRouter()
        self._oauth_registry = OAuthFlowRegistry()

        self.credentials = self._init_credentials()

        self._token_manager = TokenManager(
            credentials=self.credentials,
            cloud=self.cloud,
            sharepoint_credentials=self._init_sharepoint_credentials(self.credentials),
        )
        self._token_manager.log_credentials()
        self._token_provider = AppTokenProvider(self._token_manager, self.cloud)

        self.container = Container()
        self.container.set_provider("storage", providers.Object(self.storage))

        service_url = (
            self.options.service_url or os.getenv("SERVICE_URL") or "https://smba.trafficmanager.net/teams"
        ).rstrip("/")

        self.api = ApiClient(
            service_url,
            self.http_client.clone(),
            self.options.api_client_settings,
            cloud=self.cloud,
            token_provider=self._token_provider,
        )

        plugins: List[PluginBase] = list(self.options.plugins)

        # Create HttpServer (not a plugin — owned directly by App)
        self._socket_mode = self._build_socket_mode()
        adapter = self._socket_mode or self.options.http_server_adapter or FastAPIAdapter()
        self.server = HttpServer(adapter, messaging_endpoint=self.options.messaging_endpoint)
        self.container.set_provider("HttpServer", providers.Object(self.server))

        self._port: Optional[int] = None
        self._initialized = False

        # initialize all event, activity, and plugin processors
        self.activity_processor = ActivityProcessor(
            self._router,
            self.id,
            self.storage,
            self.options.default_connection_name,
            self.http_client,
            self._token_provider,
            self._get_graph_token,
            self._get_agentic_graph_token,
            self.options.api_client_settings,
            self.cloud,
            derive_graph_base_url(self.cloud),
            fetch_user_token=self.options.fetch_user_token,
            agent365_baggage_options=self.options.telemetry.get("agent365") if self.options.telemetry else None,
            state_loader=self._state_loader,
            oauth_registry=self._oauth_registry,
            reply_mode=self.options.reply_mode,
            get_sharepoint_token=self._token_manager.get_sharepoint_token,
            get_sharepoint_credential_kind=lambda: self._token_manager.sharepoint_credential_kind,
        )
        self.event_manager = EventManager(self._events)
        self.activity_processor.event_manager = self.event_manager
        self._plugin_processor = PluginProcessor(
            self.container, self.event_manager, self._events, self.activity_processor
        )
        self.plugins = self._plugin_processor.initialize_plugins(plugins)

        # default event handlers
        oauth_handlers = OauthHandlers(
            default_connection_name=self.options.default_connection_name,
            event_emitter=self._events,
            oauth_registry=self._oauth_registry,
        )
        self.on_signin_token_exchange(oauth_handlers.sign_in_token_exchange)
        self.on_signin_verify_state(oauth_handlers.sign_in_verify_state)
        self.on_signin_failure(oauth_handlers.sign_in_failure)

        self.entra_token_validator: Optional[TokenValidator] = None
        if self.credentials and hasattr(self.credentials, "client_id"):
            self.entra_token_validator = TokenValidator.for_entra(
                self.credentials.client_id,
                self.credentials.tenant_id,
                application_id_uri=self.options.application_id_uri,
                cloud=self.cloud,
            )

    @property
    def port(self) -> Optional[int]:
        """Port the app is running on."""
        return self._port

    @property
    def events(self) -> EventEmitter[EventType]:
        """The event emitter instance used by the app."""
        return self._events

    @property
    def router(self) -> ActivityRouter:
        """The activity router instance."""
        return self._router

    @property
    def id(self) -> Optional[str]:
        """The app's ID from credentials."""
        if not self.credentials:
            return None
        return self.credentials.client_id

    @property
    def token_provider(self) -> AppTokenProvider:
        """Token source for resources the SDK does not call automatically."""
        return self._token_provider

    @property
    def socket_mode(self) -> Optional[SocketModeAdapter]:
        """The experimental Socket Mode adapter when enabled, else ``None``.

        Exposes ``status``, ``geo_statuses``, and ``events`` for observing the connection.
        Socket Mode is currently only available for new bots.
        This API is in preview and may change in the future; recommended only for development.
        Diagnostic: ExperimentalTeamsSocketMode
        """
        return self._socket_mode

    def _build_socket_mode(self) -> Optional[SocketModeAdapter]:
        """Resolve the ``socket_mode`` option into an adapter, or ``None`` when it is off."""
        option = self.options.socket_mode
        if option is None or option is False:
            return None

        if self.options.http_server_adapter is not None:
            raise ValueError(
                "socket_mode and http_server_adapter are mutually exclusive: Socket Mode replaces the "
                "inbound HTTP transport, so a custom server adapter would never receive activities."
            )

        if self.cloud != PUBLIC:
            raise ValueError(
                "Socket Mode is not supported in this cloud environment. Use the HTTP inbound transport instead."
            )

        return SocketModeAdapter(
            option if isinstance(option, SocketModeOptions) else SocketModeOptions(),
            process_activity=self._process_activity_event,
            get_app_token=self._get_bot_token,
            messaging_endpoint=self.options.messaging_endpoint,
            client_id=self.credentials.client_id if self.credentials else None,
            on_error=self._on_socket_mode_error,
        )

    def _on_socket_mode_error(self, error: Exception) -> None:
        self._events.emit("error", ErrorEvent(error, context={"method": "socket_mode"}))

    async def initialize(self) -> None:
        """
        Initialize the Teams application without starting the HTTP server.

        This method sets up credentials, token manager, activity sender, and plugins,
        allowing you to use app.send() for proactive messaging without running a server.
        """
        if self._initialized:
            logger.warning("App is already initialized")
            return

        self._token_manager.record_configured_credentials()

        try:
            # Initialize plugins first (they may register routes, e.g. BotBuilder's /api/messages)
            for plugin in self.plugins:
                self._plugin_processor.inject(plugin)
                if hasattr(plugin, "on_init") and callable(plugin.on_init):
                    await plugin.on_init()

            # Initialize HttpServer (JWT validation + messaging endpoint route)
            self.server.on_request = self._process_activity_event
            self.server.initialize(
                credentials=self.credentials,
                cloud=self.cloud,
                dangerously_allow_unauthenticated_requests=self.options.dangerously_allow_unauthenticated_requests,
            )

            self._initialized = True
            logger.info("Teams app initialized successfully")

        except Exception as error:
            logger.error(f"Failed to initialize app: {error}")
            self._events.emit("error", ErrorEvent(error, context={"method": "initialize"}))
            raise

    async def _process_activity_event(self, event: Any) -> Any:
        """Process an activity event through the app pipeline. Used as HttpServer.on_request callback."""
        await self.event_manager.on_activity(event)
        return await self.activity_processor.process_activity(self.plugins, event)

    async def start(self, port: Optional[int] = None) -> None:
        """
        Start the Teams application and begin serving HTTP requests.

        This method will block and keep the application running until stopped.
        This is the main entry point for running your Teams app.

        Args:
            port: Port to listen on (defaults to PORT env var or 3978)
        """
        self._port = port or int(os.getenv("PORT", "3978"))

        try:
            # Initialize the app if not already initialized
            if not self._initialized:
                await self.initialize()

            # Start plugins and HTTP server concurrently (both may block with serve())
            tasks: List[Awaitable[Any]] = []
            event = PluginStartEvent(port=self._port)
            for plugin in self.plugins:
                is_callable = hasattr(plugin, "on_start") and callable(plugin.on_start)
                if is_callable:
                    tasks.append(plugin.on_start(event))

            logger.info("Teams app started successfully")
            self._events.emit("start", StartEvent(port=self._port))

            tasks.append(self.server.adapter.start(self._port))
            await asyncio.gather(*tasks)

        except (asyncio.CancelledError, KeyboardInterrupt):
            logger.info("Teams app shutting down")
            try:
                await self._stop_plugins()
            finally:
                self._running = False
                self._events.emit("stop", StopEvent())

        except Exception as error:
            logger.error(f"Failed to start app: {error}")
            self._events.emit("error", ErrorEvent(error, context={"method": "start", "port": self._port}))
            raise

    async def stop(self) -> None:
        """Stop the Teams application."""
        try:
            # Stop HTTP server first
            await self.server.adapter.stop()

            # Stop all plugins
            for plugin in reversed(self.plugins):
                is_callable = hasattr(plugin, "on_stop") and callable(plugin.on_stop)
                if is_callable:
                    await plugin.on_stop()

            logger.info("Teams app stopped")
            self._events.emit("stop", StopEvent())

        except Exception as error:
            logger.error(f"Failed to stop app: {error}")
            self._events.emit("error", ErrorEvent(error, context={"method": "stop"}))
            raise

    async def send(
        self,
        conversation_id: str,
        activity: str | ActivityParams | AdaptiveCard,
        *,
        service_url: Optional[str] = None,
        agentic_identity: Optional[AgenticIdentity] = None,
    ) -> SentActivity:
        """Send an activity proactively to a conversation.

        Sends to the exact conversation ID provided.
        To reply in a reply chain (thread), use :meth:`reply`.
        """
        return await self._send_activity(
            conversation_id,
            activity,
            service_url=service_url,
            agentic_identity=agentic_identity,
        )

    async def _send_activity(
        self,
        conversation_id: str,
        activity: str | ActivityParams | AdaptiveCard,
        *,
        service_url: Optional[str] = None,
        agentic_identity: Optional[AgenticIdentity] = None,
        reply_chain_id: Optional[str] = None,
    ) -> SentActivity:
        if not self._initialized:
            raise ValueError("app not initialized - call app.initialize() or app.start() first")

        if self.id is None:
            raise ValueError("app credentials not configured")

        conversation_ref = ConversationReference(
            channel_id="msteams",
            service_url=service_url or self.api.service_url,
            bot=Account(id=self.id),
            conversation=ConversationAccount(id=conversation_id),
        )

        if isinstance(activity, str):
            activity = MessageActivityInput(text=activity)
        elif isinstance(activity, AdaptiveCard):
            activity = MessageActivityInput().add_card(activity)
        else:
            activity = activity

        return await send_or_update_activity(
            self.api,
            activity,
            conversation_ref,
            agentic_identity=agentic_identity,
            reply_chain_id=reply_chain_id,
        )

    def get_agentic_identity(
        self,
        agentic_app_id: Optional[str] = None,
        agentic_user_id: Optional[str] = None,
        *,
        tenant_id: Optional[str] = None,
        agentic_app_blueprint_id: Optional[str] = None,
    ) -> AgenticIdentity:
        """Get an AgenticIdentity for API calls.

        When ``agentic_app_blueprint_id`` is omitted, it defaults to the app's own
        client/app id (``self.id``).
        """
        resolved_tenant_id = tenant_id or (self.credentials.tenant_id if self.credentials else None)
        if resolved_tenant_id is None:
            raise ValueError("tenant_id is required to get an agentic identity")

        resolved_blueprint_id = agentic_app_blueprint_id or self.id
        if resolved_blueprint_id is None:
            raise ValueError("agentic_app_blueprint_id is required to get an agentic identity")
        return AgenticIdentity(
            agentic_app_blueprint_id=resolved_blueprint_id,
            agentic_app_id=agentic_app_id,
            agentic_user_id=agentic_user_id,
            tenant_id=resolved_tenant_id,
        )

    @overload
    async def reply(
        self,
        conversation_id: str,
        message_id: str,
        activity: str | ActivityParams | AdaptiveCard,
        *,
        service_url: Optional[str] = None,
        agentic_identity: Optional[AgenticIdentity] = None,
    ) -> SentActivity: ...

    @overload
    @deprecated(_TWO_ARGUMENT_REPLY_DEPRECATION)
    async def reply(
        self,
        conversation_id: str,
        message_id: str | ActivityParams | AdaptiveCard,
        *,
        service_url: Optional[str] = None,
        agentic_identity: Optional[AgenticIdentity] = None,
    ) -> SentActivity: ...

    async def reply(  # type: ignore[reportInconsistentOverload]
        self,
        conversation_id: str,
        message_id: str | ActivityParams | AdaptiveCard = "",
        activity: str | ActivityParams | AdaptiveCard | None = None,
        *,
        service_url: Optional[str] = None,
        agentic_identity: Optional[AgenticIdentity] = None,
    ) -> SentActivity:
        """Send an activity proactively as a reply in a reply chain (thread).

        **3-arg form** ``reply(conversation_id, message_id, activity)``:
        Posts to the reply chain of the message ``message_id``, in the chat or channel ``conversation_id``.
        Any error is raised, including HTTP 404 and 400.
        An activity that has an ``id`` updates that message instead, exactly like :meth:`send`.
        The SDK does not state where a client shows the message in a group chat.

        **2-arg form** ``reply(conversation_id, activity)``:
        Sends to the exact conversation ID provided.

        .. deprecated::
            The 2-arg form is deprecated and will be removed in a future release.
            Use ``send(conversation_id, activity)`` for a top-level message,
            or ``reply(conversation_id, message_id, activity)`` to reply in a reply chain.

        Args:
            conversation_id: The id of the chat or channel: ``channel_data.chat.id`` or ``channel_data.channel.id``,
                **not** ``conversation.id``.
            message_id: The id of the message at the root of the reply chain (3-arg form), or the activity (2-arg form).
                Use ``channel_data.reply_chain.id``.
            activity: The activity to send (only in 3-arg form)

        Raises:
            ValueError: If ``conversation_id`` or ``message_id`` is blank (3-arg form).
        """
        if activity is not None:
            if not isinstance(message_id, str):
                raise TypeError("message_id must be a string when activity is provided")
            if not conversation_id or not conversation_id.strip():
                raise ValueError("conversation_id must be a non-empty string")
            if not message_id.strip():
                raise ValueError("message_id must be a non-empty string")
            return await self._send_activity(
                conversation_id,
                activity,
                service_url=service_url,
                agentic_identity=agentic_identity,
                reply_chain_id=message_id,
            )

        warnings.warn(_TWO_ARGUMENT_REPLY_DEPRECATION, DeprecationWarning, stacklevel=2)
        return await self.send(
            conversation_id,
            message_id,
            service_url=service_url,
            agentic_identity=agentic_identity,
        )

    def use(self, middleware: Callable[[ActivityContext[ActivityBase]], Awaitable[None]]) -> None:
        """Add middleware to run on all activities."""
        self.router.add_handler(lambda _: True, middleware)

    def add_oauth_flow(
        self,
        connection_name: str,
        *,
        oauth_card_text: str = DEFAULT_OAUTH_CARD_TEXT,
        sign_in_button_text: str = DEFAULT_SIGN_IN_BUTTON_TEXT,
    ) -> OAuthFlow:
        """Register an OAuth connection and return its object.

        Args:
            connection_name: The OAuth connection name configured on the bot.
            oauth_card_text: Default text shown on the OAuth card for this flow.
            sign_in_button_text: Default sign-in button label for this flow.

        Returns:
            The registered ``OAuthFlow``.

        Notes:
            Registering a flow turns on per-turn state automatically when the
            ``state`` option was omitted, because connection-less callbacks need
            somewhere to record which connection a sign-in started on. Pass
            ``state=True`` or a ``StateOptions`` to choose the storage yourself,
            or ``state=False`` to opt out — an explicit choice is never
            overridden. With state off, pending hints fall back to a bounded
            process-local cache, so a callback handled by another instance
            cannot be attributed.

            Connection-less verify-state callbacks probe hinted flows first,
            then the remaining registered flows and legacy default connection.
            Sign-in failures use pending silent-SSO hints for attribution and
            notify registered flows as a fallback. Token-exchange callbacks
            carry their connection name and route correctly without state.

        Raises:
            ValueError: if a flow for this connection is already registered
                (connection names are case-insensitive).
        """
        flow = self._oauth_registry.add(
            OAuthFlow(
                connection_name,
                oauth_card_text=oauth_card_text,
                sign_in_button_text=sign_in_button_text,
            )
        )
        # Only after the registry accepts it: a rejected duplicate must not be
        # able to switch state on as a side effect.
        self._enable_state_for_oauth_if_unset()
        return flow

    def _enable_state_for_oauth_if_unset(self) -> None:
        """Turn on per-turn state for OAuth when the app did not say either way.

        A registered flow needs durable pending attribution to route
        connection-less ``signin/verifyState`` and ``signin/failure`` callbacks,
        so state defaults on once a flow exists — matching the C# and TypeScript
        SDKs. ``options.state`` still records what the caller passed: ``None``
        means "unset", and anything else, including ``False``, is an explicit
        decision this leaves alone. An already-resolved loader is also left
        alone, so registering a second flow does not rebuild it.
        """
        if self.options.state is not None or self._state_loader is not None:
            return

        self._state_loader = create_state_loader(True, self.storage)
        self.activity_processor.state_loader = self._state_loader
        logger.debug(
            "Enabled per-turn state because an OAuth flow was registered and no state option was set. "
            "Pass state=False to opt out, or state=True/StateOptions to choose the storage."
        )

    def get_oauth_flow(self, connection_name: str) -> OAuthFlow:
        """Retrieve a previously registered OAuth flow by connection name.

        Args:
            connection_name: The OAuth connection name (case-insensitive).

        Returns:
            The registered ``OAuthFlow``.

        Raises:
            ValueError: if no flow is registered for this connection.
        """
        flow = self._oauth_registry.get(connection_name)
        if flow is None:
            registered = ", ".join(f.connection_name for f in self._oauth_registry.values()) or "<none>"
            raise ValueError(
                f"No OAuth flow registered for connection '{connection_name}'. Registered connections: {registered}."
            )
        return flow

    def _init_http_client(self) -> Client:
        """Initialize the HTTP client from options or create a default one.

        Always injects the app's User-Agent header via clone, which merges
        User-Agent values rather than overwriting them.
        """
        ua_options = ClientOptions(headers={"User-Agent": USER_AGENT})
        client_opt = self.options.client
        if isinstance(client_opt, Client):
            return client_opt.clone(ua_options)
        if isinstance(client_opt, ClientOptions):
            return Client(client_opt).clone(ua_options)
        return Client(ua_options)

    def _init_credentials(self) -> Optional[Credentials]:
        """Initialize authentication credentials from options and environment."""
        client_id = self.options.client_id or os.getenv("CLIENT_ID")
        client_secret = self.options.client_secret or os.getenv("CLIENT_SECRET")
        tenant_id = self.options.tenant_id or os.getenv("TENANT_ID")
        token = self.options.token
        managed_identity_client_id = self.options.managed_identity_client_id or os.getenv("MANAGED_IDENTITY_CLIENT_ID")

        logger.debug(f"Using CLIENT_ID: {client_id}")
        if not tenant_id:
            logger.warning("TENANT_ID is not set, assuming multi-tenant app")
        else:
            logger.debug(f"Using TENANT_ID: {tenant_id} (assuming single-tenant app)")

        if client_id and client_secret:
            logger.debug("Using client secret for auth")
            return ClientCredentials(client_id=client_id, client_secret=client_secret, tenant_id=tenant_id)

        if client_id and token:
            return TokenCredentials(client_id=client_id, tenant_id=tenant_id, token=token)

        if client_id:
            if managed_identity_client_id == "system":
                logger.debug("Using Federated Identity Credentials with system-assigned managed identity")
                return FederatedIdentityCredentials(
                    client_id=client_id,
                    managed_identity_type="system",
                    managed_identity_client_id=None,
                    tenant_id=tenant_id,
                )

            if managed_identity_client_id and managed_identity_client_id != client_id:
                logger.debug("Using Federated Identity Credentials with user-assigned managed identity")
                return FederatedIdentityCredentials(
                    client_id=client_id,
                    managed_identity_type="user",
                    managed_identity_client_id=managed_identity_client_id,
                    tenant_id=tenant_id,
                )

            logger.debug("Using user-assigned managed identity (direct)")
            mi_client_id = managed_identity_client_id or client_id
            return ManagedIdentityCredentials(
                client_id=mi_client_id,
                tenant_id=tenant_id,
            )

        return None

    def _init_certificate_credentials(
        self, client_id: str, tenant_id: Optional[str]
    ) -> Optional[ClientCertificateCredentials]:
        """The certificate credentials from options and environment, or None when no certificate is set."""
        client_certificate_path = self.options.client_certificate_path or os.getenv("CLIENT_CERTIFICATE_PATH")
        client_certificate_base64 = self.options.client_certificate_base64 or os.getenv("CLIENT_CERTIFICATE_BASE64")
        if not client_certificate_path and not client_certificate_base64:
            return None

        return ClientCertificateCredentials(
            client_id=client_id,
            client_certificate_path=client_certificate_path,
            client_certificate_base64=client_certificate_base64,
            client_certificate_password=self.options.client_certificate_password
            or os.getenv("CLIENT_CERTIFICATE_PASSWORD"),
            send_x5c=self.options.send_x5c or False,
            tenant_id=tenant_id,
        )

    def _init_sharepoint_credentials(self, credentials: Optional[Credentials]) -> Optional[SharePointCredentials]:
        """
        Pick the credentials for the SharePoint tokens the file download helpers send. SharePoint doesn't support
        tokens issued for a client secret for file downloads, so these are never one.

        Uses the first of these that's set: ``managed_identity_client_id`` (a federated identity credential, or
        the bot's own managed identity when it's the client ID), the certificate, the token provider, then
        ``credentials`` unless those are a client secret. So the certificate is only used when
        ``managed_identity_client_id`` isn't set. Never changes ``credentials``.
        """
        if credentials is None:
            return None

        client_id, tenant_id = credentials.client_id, credentials.tenant_id
        managed_identity_client_id = self.options.managed_identity_client_id or os.getenv("MANAGED_IDENTITY_CLIENT_ID")
        if managed_identity_client_id:
            return _managed_identity_credentials(client_id, tenant_id, managed_identity_client_id)

        certificate = self._init_certificate_credentials(client_id, tenant_id)
        if certificate is not None:
            return certificate

        if self.options.token:
            return TokenCredentials(client_id=client_id, tenant_id=tenant_id, token=self.options.token)

        if isinstance(credentials, ClientCredentials):
            return None

        return credentials

    @overload
    def event(self, func_or_event_type: F) -> F:
        """Register event handler with auto-detected type from function signature."""
        ...

    @overload
    def event(self, func_or_event_type: Union[EventType, str]) -> Callable[[F], F]:
        """Register event handler with explicit event type."""
        ...

    @overload
    def event(self, func_or_event_type: None = None) -> Callable[[F], F]:
        """Register event handler (no arguments)."""
        ...

    def event(
        self,
        func_or_event_type: Union[F, EventType, str, None] = None,
    ) -> Union[F, Callable[[F], F]]:
        """
        Decorator to register event handlers with automatic type inference.

        Can be used in multiple ways:
        - @app.event (auto-detect from type hints)
        - @app.event("activity")

        Args:
            func_or_event_type: Either the function to decorate or an event type string
            event_type: Explicit event type (keyword-only)

        Returns:
            Decorated function or decorator

        Example:
            ```python
            @app.event
            async def handle_activity(event: ActivityEvent):
                print(f"Activity: {event.activity}")


            @app.event("error")
            async def handle_error(event: ErrorEvent):
                print(f"Error: {event.error}")
            ```
        """

        def decorator(func: F) -> F:
            detected_type = None

            # If event_type is provided, use it directly
            if isinstance(func_or_event_type, str):
                detected_type = func_or_event_type
            else:
                # Otherwise try to detect it from the function signature
                detected_type = get_event_type_from_signature(func)

            if not detected_type:
                raise ValueError(
                    f"Could not determine event type for {func.__name__}. "
                    "Either provide an explicit event_type or use a typed parameter."
                )

            # Validate the detected type against registered events or custom event
            if not is_registered_event(detected_type):
                logger.info(f"Event type '{detected_type}' is not a registered type.")
            detected_type = cast(EventType, detected_type)

            # add it to the event emitter
            self._events.on(detected_type, func)
            return func

        # Check if the first argument is a callable function (direct decoration)
        if callable(func_or_event_type) and not isinstance(func_or_event_type, str):
            # Type narrow to ensure it's actually a function
            func: F = func_or_event_type  # type: ignore[assignment]
            return decorator(func)

        # Otherwise, return the decorator for later application
        return decorator

    def page(self, name: str, dir_path: str, page_path: Optional[str] = None) -> None:
        """
        Register a static page to serve at a specific path.

         Args:
            name: Unique name for the page
            dir_path: Directory containing the static files
            page_path: Optional path to serve the page at (defaults to /pages/{name})

        Example:
            ```python
            app.page("customform", os.path.join(os.path.dirname(__file__), "views", "customform"), "/tabs/dialog-form")
            ```
        """
        self.server.adapter.serve_static(page_path or f"/{name}", dir_path)

    def tab(self, name: str, path: str) -> None:
        """
        Add/update a static tab.
        The tab will be hosted at
        http://localhost:<PORT>/tabs/<name> or https://<BOT_DOMAIN>/tabs/<name>
        Scopes default to 'personal'.

        Args:
            name A unique identifier for the entity which the tab displays.
            path The path to the directory containing the tab's content (HTML, JS, CSS, etc.)
        """
        self.page(name, dir_path=path, page_path=f"/tabs/{name}/")

    def func(self, name_or_func: Union[str, FCtx, None] = None) -> Union[FCtx, Callable[[FCtx], FCtx]]:
        """
        Decorator that registers a function as a remotely callable endpoint.

        Args:
            name_or_func:
            - str: explicit name for the endpoint
            - Callable: directly decorating the function, endpoint name defaults to the function's name

        Example:
            ```python
            @app.func
            async def post_to_chat(ctx: FunctionContext[Any]):
                await ctx.send(ctx.data["message"])
            ```
        """

        def decorator(func: FCtx) -> FCtx:
            endpoint_name = name_or_func if isinstance(name_or_func, str) else func.__name__.replace("_", "-")
            logger.debug("Generated endpoint name for function '%s': %s", func.__name__, endpoint_name)

            async def handler(request: HttpRequest) -> HttpResponse:
                client_context, error = await validate_remote_function_request(
                    request["headers"], self.entra_token_validator
                )
                if error or not client_context:
                    return HttpResponse(status=401, body={"detail": error or "unauthorized"})

                ctx = FunctionContext(
                    id=self.id,
                    api=self.api,
                    data=request["body"],
                    **client_context.__dict__,
                )
                result = await func(ctx)
                return HttpResponse(status=200, body=result)

            self.server.adapter.register_route("POST", f"/api/functions/{endpoint_name}", handler)
            return func

        # Direct decoration: @app.func
        if callable(name_or_func) and not isinstance(name_or_func, str):
            return decorator(name_or_func)

        # Named decoration: @app.func("name")
        return decorator

    async def _stop_plugins(self) -> None:
        for plugin in reversed(self.plugins):
            if hasattr(plugin, "on_stop") and callable(plugin.on_stop):
                await plugin.on_stop()

    async def _get_bot_token(self):
        return await self._token_provider.get_app_token()

    async def _get_graph_token(self, tenant_id: Optional[str] = None) -> Optional[TokenProtocol]:
        return await self._token_provider.get_app_token(
            self.cloud.graph_scope,
            tenant_id or (self.credentials.tenant_id if self.credentials else None) or DEFAULT_TENANT_FOR_GRAPH_TOKEN,
        )

    async def _get_agentic_graph_token(
        self, recipient: Account, tenant_id: Optional[str] = None
    ) -> Optional[TokenProtocol]:
        """
        Acquire a Graph token for an Agentic User, via the federated identity exchange the token manager already
        performs.

        Separate from `_get_graph_token` because the identity differs, not merely the scope: this reads as the agent,
        so it sees the files shared with the agent rather than everything the app may read.
        """
        if not recipient.agentic_app_id or not recipient.agentic_user_id:
            return None

        return await self._token_provider.get_agentic_user_token(
            self.cloud.graph_scope,
            recipient.agentic_app_id,
            recipient.agentic_user_id,
            # The recipient's own tenant wins when the platform sends one, then the tenant the activity arrived from.
            # The fallback to the app's configured tenant is deliberately not repeated here: `TokenManager` applies it
            # in `_resolve_tenant_id` and raises when neither is available, which is a better failure than silently
            # acquiring in the wrong directory.
            recipient.tenant_id or tenant_id,
        )

    def get_app_graph(self, tenant_id: Optional[str] = None) -> "GraphServiceClient":
        """
        Get a Microsoft Graph client configured with the app's token.

        This client can be used for app-only operations that don't require user context.
        For multi-tenant apps, pass a tenant_id to get a tenant-specific token.

        Args:
            tenant_id: Optional tenant ID. If not provided, uses the app's default tenant.

        Raises:
            ImportError: If the graph dependencies are not installed.

        """
        return create_graph_client(lambda: self._get_graph_token(tenant_id), cloud=self.cloud)
