"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from __future__ import annotations

import os
import warnings
from dataclasses import dataclass, field
from typing import Any, List, Literal, Optional, TypedDict, Union, cast

from microsoft_teams.api import ApiClientSettings
from microsoft_teams.api.auth.cloud_environment import CloudEnvironment
from microsoft_teams.api.auth.credentials import TokenProvider
from microsoft_teams.common import Client, ClientOptions, Storage
from typing_extensions import Unpack

from .diagnostics import Agent365BaggageOptions
from .http.adapter import HttpServerAdapter
from .plugins import PluginBase
from .routing.activity_context import ReplyMode
from .socket_mode import SocketModeOptions
from .state import StateOptions

DANGEROUSLY_ALLOW_UNAUTHENTICATED_REQUESTS_ENV_VAR = "DANGEROUSLY_ALLOW_UNAUTHENTICATED_REQUESTS"
SEND_X5C_ENV_VAR = "SEND_X5C"
_TRUE_ENV_VALUES = {"1", "true", "yes", "on"}
_FALSE_ENV_VALUES = {"0", "false", "no", "off"}


def _parse_bool_env_var(name: str) -> Optional[bool]:
    value = os.getenv(name)
    if value is None:
        return None

    normalized_value = value.strip().lower()
    if not normalized_value:
        return None
    if normalized_value in _TRUE_ENV_VALUES:
        return True
    if normalized_value in _FALSE_ENV_VALUES:
        return False

    raise ValueError(f"{name} must be a boolean value: true/false, 1/0, yes/no, or on/off.")


def _warn_skip_auth_deprecated() -> None:
    warnings.warn(
        "skip_auth is deprecated; use dangerously_allow_unauthenticated_requests instead.",
        DeprecationWarning,
        stacklevel=3,
    )


class AppTelemetryOptions(TypedDict, total=False):
    """Telemetry options applied across SDK-owned app flows."""

    agent365: Agent365BaggageOptions | Literal[False]


class AppOptions(TypedDict, total=False):
    """Configuration options for the Teams App."""

    client_id: Optional[str]
    """The client ID of the app registration."""
    client_secret: Optional[str]
    """The client secret. If provided with client_id, uses ClientCredentials auth.

    File downloads never send it, or a token issued for it, to SharePoint. SharePoint doesn't support tokens
    issued for a client secret for file downloads. Inline images are read with the bot's usual Bot API token.
    To download files users share in personal chats, also set client_certificate_path,
    client_certificate_base64, managed_identity_client_id or token."""
    client_certificate_path: Optional[str]
    """Path to a PEM or PFX (PKCS#12) file holding the app's certificate and its private key.
    The format is detected from the content. The key may be encrypted; set client_certificate_password.
    Uses the CLIENT_CERTIFICATE_PATH environment variable if not provided.

    Only used for the SharePoint tokens the file download helpers send, and only when
    managed_identity_client_id isn't set. It isn't used for the bot's other tokens, including the ones
    get_app_token returns."""
    client_certificate_password: Optional[str]
    """The password of an encrypted PEM private key or of a PFX file.
    Uses the CLIENT_CERTIFICATE_PASSWORD environment variable if not provided."""
    client_certificate_base64: Optional[str]
    """A base64-encoded PFX (PKCS#12) file, for example from an App Service Key Vault reference.
    Uses the CLIENT_CERTIFICATE_BASE64 environment variable if not provided.

    Used like client_certificate_path, which wins when both are set."""
    send_x5c: Optional[bool]
    """Whether to send the certificate chain (x5c) with each token request. Defaults to False.
    Uses the SEND_X5C environment variable (true/false, 1/0, yes/no or on/off) if not provided."""
    tenant_id: Optional[str]
    """The tenant ID. Required for single-tenant apps."""
    application_id_uri: Optional[str]
    """Application ID URI from the Azure portal. Used for user authentication.
    Matches webApplicationInfo.resource in the app manifest."""
    # Custom token provider function
    token: Optional[TokenProvider]
    """Custom token provider function. If provided with client_id (no client_secret), uses TokenCredentials.

    The file download helpers also use it for SharePoint tokens, unless managed_identity_client_id or a
    certificate is set. SharePoint doesn't support tokens issued for a client secret for file downloads, so those
    must come from a certificate or federated identity credential, for the scope and tenant passed in.

    It must return a token for the scope it's given, because the SDK sends that token to the scope's host."""

    # Managed identity configuration (used when client_id provided without client_secret or token)
    managed_identity_client_id: Optional[str]
    """
    The managed identity client ID for user-assigned managed identity.
    Set to "system" for system-assigned managed identity (triggers Federated Identity Credentials).
    If set to a different client ID than client_id, triggers Federated Identity Credentials with user-assigned MI.
    If not set or equals client_id, uses direct managed identity (no federation).

    The file download helpers also use it for SharePoint tokens, even when client_secret is set. They use
    it ahead of a certificate and token, so when it's set, those aren't used for file downloads.
    """

    # HTTP client
    client: Optional[Union[Client, ClientOptions]]
    """HTTP client or client options used to make API requests.
    Accepts a Client instance or ClientOptions. The app always injects its own User-Agent header."""

    # Infrastructure
    storage: Optional[Storage[str, Any]]
    plugins: Optional[List[PluginBase]]
    state: Optional[Union[bool, StateOptions]]
    """Per-turn state opt-in. Off by default (``None``/``False``).

    ``state=True`` enables state on the app's shared ``storage`` (in-memory by
    default). Pass a ``StateOptions`` to configure the
    key prefix or a dedicated ``Storage`` backend. When enabled, handlers
    read/write ``ctx.state.conversation`` and ``ctx.state.user``; when off,
    ``ctx.state`` is ``None``.

    Omitting this option leaves the decision open: registering an OAuth flow with
    ``add_oauth_flow`` then enables state automatically, because connection-less
    ``signin/verifyState`` and ``signin/failure`` callbacks need durable pending
    attribution to reach the right flow. Pass ``state=False`` to opt out
    explicitly — an explicit value is never overridden."""
    dangerously_allow_unauthenticated_requests: Optional[bool]
    """
    Whether to accept incoming requests without JWT validation.
    Defaults to the DANGEROUSLY_ALLOW_UNAUTHENTICATED_REQUESTS environment variable, or False.
    """
    skip_auth: Optional[bool]
    """Deprecated. Use dangerously_allow_unauthenticated_requests instead."""

    # HTTP adapter
    http_server_adapter: Optional[HttpServerAdapter]
    """Custom HTTP server adapter. Defaults to FastAPIAdapter if not provided."""

    socket_mode: Optional[Union[bool, SocketModeOptions]]
    """Experimental: receive activities over an outbound WebSocket instead of an inbound HTTPS endpoint.

    ``True`` enables it with defaults; pass a ``SocketModeOptions`` to select geo
    regions. The bot dials the Teams service, so no public endpoint
    or dev tunnel is needed — but HTTP-only features (``app.function()``, tabs, OAuth
    redirect routes) have no listener to serve them. Mutually exclusive with
    ``http_server_adapter``, and supported only in the public cloud.

    Socket Mode is currently only available for new bots.
    This API is in preview and may change in the future; recommended only for development.
    Diagnostic: ExperimentalTeamsSocketMode
    """

    messaging_endpoint: Optional[str]
    """URL path for the Teams messaging endpoint. Defaults to '/api/messages'."""

    # OAuth
    default_connection_name: Optional[str]
    """The OAuth connection name to use for authentication. Defaults to 'graph'.

    .. deprecated::
        Names a single connection for the whole app, which does not generalize
        past one. Register each connection with ``app.add_oauth_flow(name)`` and
        hold on to the returned ``OAuthFlow`` instead. Still honoured as the
        default for the deprecated ``ctx.sign_in`` / ``ctx.sign_out`` /
        ``ctx.get_user_token`` surface."""

    fetch_user_token: Optional[bool]
    """Whether to eagerly look up the user's OAuth token on every inbound activity.
    The token is used to compute ``ctx.is_signed_in`` and ``ctx.user_token``, and to authenticate
    ``ctx.user_graph`` (which is always constructed regardless of this setting).
    When left unset, this is auto-detected: enabled only when an OAuth connection is
    explicitly configured via ``default_connection_name``, so apps that never use user OAuth
    do not pay for a wasted token request on every turn.
    Set explicitly to ``True`` or ``False`` to override the auto-detection."""

    # API Client Settings
    api_client_settings: Optional[ApiClientSettings]
    """API client settings used for overriding."""

    # Service URL
    service_url: Optional[str]
    """
    Base Service URL for BotBackend.
    Uses environment variable SERVICE_URL if not provided
    and defaults to https://smba.trafficmanager.net/teams
    """

    # Cloud environment
    cloud: Optional[CloudEnvironment]
    """
    Cloud environment for sovereign cloud support.
    Accepts a CloudEnvironment instance or uses CLOUD environment variable.
    Valid env var values: "Public", "USGov", "USGovDoD", "China".
    Defaults to PUBLIC (commercial cloud).
    """
    telemetry: Optional[AppTelemetryOptions]
    """Telemetry configuration. Agent365 baggage is enabled by default; pass False to disable it."""
    reply_mode: Optional[ReplyMode]
    """How the activity context's `reply` places and quotes its response.
    See ``ReplyMode``.
    A `reply_mode` passed to a single `reply` call overrides this setting.
    `quote` quotes the inbound message and matches the reply to the level of that message.
    Streams don't read this setting; choose a stream's placement with ``ctx.stream.create(placement=...)``.
    Defaults to 'combined'.

    This API is in preview and may change in the future.
    Diagnostic: ExperimentalTeamsThreading
    """


@dataclass
class InternalAppOptions:
    """Internal dataclass for AppOptions with defaults and non-nullable fields."""

    # Fields with defaults
    dangerously_allow_unauthenticated_requests: bool = False
    """Whether to accept incoming requests without JWT validation."""
    default_connection_name: str = "graph"
    """The OAuth connection name to use for authentication.

    .. deprecated::
        Use ``app.add_oauth_flow(name)`` and the returned ``OAuthFlow``."""
    fetch_user_token: bool = False
    """When True, eagerly looks up the user's OAuth token on every inbound activity.
    The token is used to compute ``ctx.is_signed_in`` and ``ctx.user_token``, and to authenticate
    ``ctx.user_graph`` (which is always constructed regardless of this setting).
    Resolved by ``from_typeddict``: auto-enabled when an OAuth connection is explicitly configured,
    unless overridden by an explicit ``fetch_user_token`` in ``AppOptions``."""
    plugins: List[PluginBase] = field(default_factory=lambda: [])
    api_client_settings: Optional[ApiClientSettings] = None
    """API client settings used for overriding."""

    # HTTP client
    client: Optional[Union[Client, ClientOptions]] = None
    """HTTP client or client options used to make API requests."""

    # Optional fields
    client_id: Optional[str] = None
    """The client ID of the app registration."""
    client_secret: Optional[str] = None
    """The client secret. If provided with client_id, uses ClientCredentials auth.

    File downloads never send it, or a token issued for it, to SharePoint. SharePoint doesn't support tokens
    issued for a client secret for file downloads. Inline images are read with the bot's usual Bot API token."""
    client_certificate_path: Optional[str] = None
    """Path to a PEM or PFX (PKCS#12) file holding the app's certificate and its private key.
    The format is detected from the content. The key may be encrypted; set client_certificate_password.

    Only used for the SharePoint tokens the file download helpers send, and only when
    managed_identity_client_id isn't set. It isn't used for the bot's other tokens, including the ones
    get_app_token returns."""
    client_certificate_password: Optional[str] = field(default=None, repr=False)
    """The password of an encrypted PEM private key or of a PFX file."""
    client_certificate_base64: Optional[str] = field(default=None, repr=False)
    """A base64-encoded PFX (PKCS#12) file, for example from an App Service Key Vault reference.

    Used like client_certificate_path, which wins when both are set."""
    send_x5c: Optional[bool] = None
    """Whether to send the certificate chain (x5c) with each token request. Defaults to False."""
    tenant_id: Optional[str] = None
    """The tenant ID. Required for single-tenant apps."""
    application_id_uri: Optional[str] = None
    """Application ID URI from the Azure portal. Used for user authentication.
    Matches webApplicationInfo.resource in the app manifest."""
    token: Optional[TokenProvider] = None
    """Custom token provider function. If provided with client_id (no client_secret), uses TokenCredentials.

    The file download helpers also use it for SharePoint tokens, unless managed_identity_client_id or a
    certificate is set. It must return a token for the scope it's given, because the SDK sends that token to the
    scope's host."""
    managed_identity_client_id: Optional[str] = None
    """
    The managed identity client ID for user-assigned managed identity.
    Set to "system" for system-assigned managed identity (triggers Federated Identity Credentials).
    If set to a different client ID than client_id, triggers Federated Identity Credentials with user-assigned MI.
    If not set or equals client_id, uses direct managed identity (no federation).

    The file download helpers also use it for SharePoint tokens, even when client_secret is set. They use
    it ahead of a certificate and token, so when it's set, those aren't used for file downloads.
    """
    storage: Optional[Storage[str, Any]] = None
    state: Optional[Union[bool, StateOptions]] = None
    """Per-turn state opt-in. ``None``/``False`` disables it; ``True`` enables it on
    the app's shared storage; a ``StateOptions`` configures the key prefix or backend.

    ``None`` means "unset" rather than "off": registering an OAuth flow with
    ``add_oauth_flow`` turns state on, since connection-less callbacks need durable
    pending attribution. ``False`` is an explicit opt-out and is never overridden."""
    service_url: Optional[str] = None
    """
    Base Service URL for BotBackend.
    Uses environment variable SERVICE_URL if not provided
    and defaults to https://smba.trafficmanager.net/teams
    """
    http_server_adapter: Optional[HttpServerAdapter] = None
    """Custom HTTP server adapter. Defaults to FastAPIAdapter if not provided."""
    socket_mode: Optional[Union[bool, SocketModeOptions]] = None
    """Experimental: receive activities over an outbound WebSocket instead of an inbound HTTPS endpoint.

    Socket Mode is currently only available for new bots.
    This API is in preview and may change in the future; recommended only for development.
    Diagnostic: ExperimentalTeamsSocketMode
    """
    messaging_endpoint: str = "/api/messages"
    """URL path for the Teams messaging endpoint. Defaults to '/api/messages'."""
    cloud: Optional[CloudEnvironment] = None
    """Cloud environment for sovereign cloud support."""
    telemetry: Optional[AppTelemetryOptions] = None
    """Telemetry configuration."""
    reply_mode: ReplyMode = "combined"
    """How the activity context's `reply` places and quotes its response. See ``ReplyMode``."""

    @classmethod
    def from_typeddict(cls, options: AppOptions) -> "InternalAppOptions":
        """
        Create InternalAppOptions from AppOptions TypedDict with defaults applied.

        Args:
            options: AppOptions TypedDict (potentially with None values)

        Returns:
            InternalAppOptions with proper defaults and non-nullable required fields
        """
        kwargs: dict[str, Any] = {k: v for k, v in options.items() if v is not None}
        dangerously_allow_unauthenticated_requests = kwargs.pop("dangerously_allow_unauthenticated_requests", None)
        skip_auth = kwargs.pop("skip_auth", None)

        if skip_auth is not None:
            _warn_skip_auth_deprecated()

        if dangerously_allow_unauthenticated_requests is None:
            if skip_auth is not None:
                dangerously_allow_unauthenticated_requests = skip_auth
            else:
                dangerously_allow_unauthenticated_requests = (
                    _parse_bool_env_var(DANGEROUSLY_ALLOW_UNAUTHENTICATED_REQUESTS_ENV_VAR) or False
                )
        kwargs["dangerously_allow_unauthenticated_requests"] = dangerously_allow_unauthenticated_requests

        if kwargs.get("send_x5c") is None:
            kwargs["send_x5c"] = _parse_bool_env_var(SEND_X5C_ENV_VAR)

        # Resolve whether to eagerly fetch the user's OAuth token on every inbound activity
        # (used only to populate ctx.is_signed_in / ctx.user_token / ctx.user_graph).
        # An explicit fetch_user_token wins; otherwise auto-detect based on whether an OAuth
        # connection was explicitly configured, so apps that never use user OAuth don't pay
        # for a wasted token request on every turn.
        if options.get("fetch_user_token") is None:
            kwargs["fetch_user_token"] = options.get("default_connection_name") is not None

        return cls(**kwargs)


def merge_app_options_with_defaults(**options: Unpack[AppOptions]) -> AppOptions:
    """
    Create AppOptions with default values merged with provided options.

    Args:
        **options: Configuration options to override defaults

    Returns:
        AppOptions with defaults applied
    """
    defaults: AppOptions = {
        "dangerously_allow_unauthenticated_requests": False,
        "skip_auth": False,
        "default_connection_name": "graph",
        "plugins": [],
    }

    return cast(AppOptions, {**defaults, **options})
