"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Agent365BaggageKeys:
    """Agent365-compatible OpenTelemetry baggage keys."""

    agent_blueprint_id: str = "microsoft.a365.agent.blueprint.id"
    agent_description: str = "gen_ai.agent.description"
    agent_id: str = "gen_ai.agent.id"
    agent_name: str = "gen_ai.agent.name"
    agentic_user_email: str = "microsoft.agent.user.email"
    agentic_user_id: str = "microsoft.agent.user.id"
    channel_link: str = "microsoft.channel.link"
    channel_name: str = "microsoft.channel.name"
    conversation_id: str = "gen_ai.conversation.id"
    conversation_item_link: str = "microsoft.conversation.item.link"
    operation_source: str = "service.name"
    tenant_id: str = "microsoft.tenant.id"
    user_email: str = "user.email"
    user_id: str = "user.id"
    user_name: str = "user.name"


@dataclass(frozen=True)
class _AppAttributeNames:
    activity_id: str = "activity.id"
    activity_type: str = "activity.type"
    auth_certificate_source: str = "auth.certificate.source"
    auth_credential_kind: str = "auth.credential.kind"
    auth_credential_use: str = "auth.credential.use"
    auth_error_code: str = "auth.error.code"
    auth_flow: str = "auth.flow"
    auth_scope: str = "auth.scope"
    auth_tenant_source: str = "auth.tenant.source"
    auth_token_result: str = "auth.token.result"
    bot_id: str = "bot.id"
    channel_id: str = "channel.id"
    conversation_id: str = "conversation.id"
    files_download_error_code: str = "files.download.error_code"
    files_download_error_reason: str = "files.download.error_reason"
    files_download_no_token_reason: str = "files.download.no_token_reason"
    files_download_link_status: str = "files.download.link_status"
    """
    The link read's status, when a failed link read fell back to the file's `content_url`.
    On the span only.
    """
    files_download_route: str = "files.download.route"
    """
    On an agentic user's turn: on the span, which read produced the result; on the counter, which read the request
    was.
    One of `link`, `content_url`, or `fallback` after a failed link read.
    Not set on other reads.
    """
    files_download_stopped: str = "files.download.stopped"
    files_download_token: str = "files.download.token"
    files_download_url_expired: str = "files.download.url.expired"
    files_download_url_pre_authorized: str = "files.download.url.pre_authorized"
    handler_dispatch: str = "handler.dispatch"
    handler_type: str = "handler.type"
    http_response_status_code: str = "http.response.status_code"
    invoke_name: str = "invoke.name"
    invoke_response_status: str = "invoke.response.status"
    oauth_callback_invoked: str = "oauth.callback.invoked"
    oauth_connection: str = "oauth.connection"
    oauth_error_type: str = "oauth.error.type"
    oauth_failure_code: str = "oauth.failure.code"
    oauth_operation: str = "oauth.operation"
    oauth_result: str = "oauth.result"
    service_url: str = "service.url"


@dataclass(frozen=True)
class _AppAuthCertificateSources:
    """Where a certificate comes from: a PEM or PFX file, or a base64-encoded PFX."""

    base64: str = "base64"
    pem: str = "pem"
    pfx: str = "pfx"


@dataclass(frozen=True)
class _AppAuthCredentialKinds:
    """The kinds of credential. ``none`` means there isn't one."""

    agentic_app: str = "agentic_app"
    """An agentic app instance's own app-only token, from the agentic app token flow."""
    certificate: str = "certificate"
    client_secret: str = "client_secret"
    federated_identity: str = "federated_identity"
    managed_identity: str = "managed_identity"
    none: str = "none"
    token_function: str = "token_function"


@dataclass(frozen=True)
class _AppAuthCredentialUses:
    """What a credential is used for: the bot's tokens, or the SharePoint tokens the file helpers send."""

    main: str = "main"
    sharepoint: str = "sharepoint"


@dataclass(frozen=True)
class _AppAuthFlows:
    app_only: str = "app_only"


@dataclass(frozen=True)
class _AppAuthTenantSources:
    """Where the tenant for a SharePoint token came from."""

    attachment: str = "attachment"
    conversation: str = "conversation"


@dataclass(frozen=True)
class _AppAuthTokenResults:
    """Whether a token request got a token, got none without an error, or failed."""

    acquired: str = "acquired"
    failed: str = "failed"
    none: str = "none"


@dataclass(frozen=True)
class _AppFilesDownloadErrorReasons:
    """
    Why a download URL or Graph request failed.
    ``cancelled`` and ``network`` mean it got no response: the caller cancelled it, or it failed for any other reason.
    """

    cancelled: str = "cancelled"
    expired: str = "expired"
    failed: str = "failed"
    network: str = "network"
    not_found: str = "not_found"
    refused: str = "refused"
    throttled: str = "throttled"


@dataclass(frozen=True)
class _AppFilesDownloadNoTokenReasons:
    """Why a file download had no SharePoint token."""

    client_secret_token: str = "client_secret_token"
    credential_failed: str = "credential_failed"
    no_credential: str = "no_credential"
    unexpected_activity: str = "unexpected_activity"


@dataclass(frozen=True)
class _AppFilesDownloadTokens:
    """Whether a file download request was sent with a token."""

    not_sent: str = "not_sent"
    sent: str = "sent"


@dataclass(frozen=True)
class _AppFilesDownloadRoutes:
    """
    Which read produced an agentic user's file: its sharing link, its ``content_url``, or its ``content_url`` after a
    failed link read.
    """

    link: str = "link"
    content_url: str = "content_url"
    fallback: str = "fallback"


@dataclass(frozen=True)
class _AppFilesDownloadUrlExpired:
    """Whether a refused download URL had expired. A string, because ``unknown`` isn't a boolean."""

    expired: str = "true"
    fresh: str = "false"
    unknown: str = "unknown"


@dataclass(frozen=True)
class _AppHandlerDispatches:
    invoke: str = "invoke"
    type: str = "type"


@dataclass(frozen=True)
class _AppMetricNames:
    activities_received: str = "microsoft.teams.activities.received"
    app_token_client_secret_sharepoint: str = "microsoft.teams.auth.app_token.client_secret_sharepoint"
    auth_credentials: str = "microsoft.teams.auth.credentials"
    files_download_requests: str = "microsoft.teams.files.download.requests"
    handler_dispatched: str = "microsoft.teams.handler.dispatched"
    handler_duration: str = "microsoft.teams.handler.duration"
    handler_failures: str = "microsoft.teams.handler.failures"
    handler_unmatched: str = "microsoft.teams.handler.unmatched"
    oauth_errors: str = "microsoft.teams.oauth.errors"
    oauth_operation_duration: str = "microsoft.teams.oauth.operation.duration"
    oauth_operations: str = "microsoft.teams.oauth.operations"
    turn_duration: str = "microsoft.teams.activity.process.duration"


@dataclass(frozen=True)
class _AppOAuthErrorTypes:
    exception: str = "exception"
    http_error: str = "http_error"


@dataclass(frozen=True)
class _AppOAuthOperations:
    connection_status: str = "connection_status"
    get_token: str = "get_token"
    signin: str = "signin"
    signin_failure: str = "signin_failure"
    signout: str = "signout"
    token_exchange: str = "token_exchange"
    verify_state: str = "verify_state"


@dataclass(frozen=True)
class _AppOAuthResults:
    cached: str = "token_cached"
    card_sent: str = "signin_card_sent"
    duplicate: str = "duplicate"
    failure: str = "operation_failed"
    hit: str = "token_found"
    miss: str = "token_not_found"
    no_token: str = "no_token"
    notified: str = "notified"
    success: str = "operation_succeeded"


@dataclass(frozen=True)
class _AppSpanNames:
    auth_outbound: str = "microsoft.teams.auth.outbound"
    files_download: str = "microsoft.teams.files.download"
    handler: str = "microsoft.teams.handler"
    oauth: str = "microsoft.teams.oauth"
    state_delete: str = "microsoft.teams.state.delete"
    state_load: str = "microsoft.teams.state.load"
    state_save: str = "microsoft.teams.state.save"
    turn: str = "microsoft.teams.activity.process"


AGENT365_BAGGAGE_KEYS = Agent365BaggageKeys()
APP_ATTRIBUTE_NAMES = _AppAttributeNames()
APP_AUTH_CERTIFICATE_SOURCES = _AppAuthCertificateSources()
APP_AUTH_CREDENTIAL_KINDS = _AppAuthCredentialKinds()
APP_AUTH_CREDENTIAL_USES = _AppAuthCredentialUses()
APP_AUTH_FLOWS = _AppAuthFlows()
APP_AUTH_TENANT_SOURCES = _AppAuthTenantSources()
APP_AUTH_TOKEN_RESULTS = _AppAuthTokenResults()
APP_FILES_DOWNLOAD_ERROR_REASONS = _AppFilesDownloadErrorReasons()
APP_FILES_DOWNLOAD_NO_TOKEN_REASONS = _AppFilesDownloadNoTokenReasons()
APP_FILES_DOWNLOAD_ROUTES = _AppFilesDownloadRoutes()
APP_FILES_DOWNLOAD_TOKENS = _AppFilesDownloadTokens()
APP_FILES_DOWNLOAD_URL_EXPIRED = _AppFilesDownloadUrlExpired()
APP_HANDLER_DISPATCHES = _AppHandlerDispatches()
APP_METRIC_NAMES = _AppMetricNames()
APP_OAUTH_ERROR_TYPES = _AppOAuthErrorTypes()
APP_OAUTH_OPERATIONS = _AppOAuthOperations()
APP_OAUTH_RESULTS = _AppOAuthResults()
APP_OAUTH_ALL_CONNECTIONS = "all"
APP_SPAN_NAMES = _AppSpanNames()
