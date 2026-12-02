"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import asyncio
import logging
from inspect import isawaitable
from typing import Any, Callable, Optional, Union
from urllib.parse import urlsplit

import jwt
import requests
from microsoft_teams.api import (
    ClientCredentials,
    Credentials,
    JsonWebToken,
    TokenProtocol,
)
from microsoft_teams.api.auth.cloud_environment import PUBLIC, CloudEnvironment
from microsoft_teams.api.auth.credentials import (
    AgenticAppTokenProviderProtocol,
    AgenticUserTokenProviderProtocol,
    FederatedIdentityCredentials,
    ManagedIdentityCredentials,
    TokenCredentials,
    TokenProviderProtocol,
)
from msal import (
    ConfidentialClientApplication,
    ManagedIdentityClient,
    SystemAssignedManagedIdentity,
    UserAssignedManagedIdentity,
)

from .client_certificate import (
    CLIENT_CERTIFICATE_BASE64_SETTING,
    CLIENT_CERTIFICATE_PATH_SETTING,
    CertificateLoadError,
    ClientCertificateCredentials,
    LoadedCertificate,
    certificate_setting_of,
    load_certificate,
)
from .diagnostics._constants import (
    APP_ATTRIBUTE_NAMES,
    APP_AUTH_CERTIFICATE_SOURCES,
    APP_AUTH_CREDENTIAL_KINDS,
    APP_AUTH_CREDENTIAL_USES,
)
from .diagnostics._helpers import record_app_token_client_secret_sharepoint, record_configured_credentials
from .files.download import ClientSecretSharePointTokenError

DEFAULT_TENANT_FOR_GRAPH_TOKEN = "common"
TOKEN_EXCHANGE_SCOPE = "api://AzureADTokenExchange/.default"
AGENT_BOT_API_SCOPE = "https://botapi.skype.com/.default"

MANAGED_IDENTITY_CLIENT_ID_SETTING = "managed_identity_client_id (MANAGED_IDENTITY_CLIENT_ID)"

SHAREPOINT_CREDENTIAL_FIX = (
    f"configure a certificate with {CLIENT_CERTIFICATE_PATH_SETTING} or {CLIENT_CERTIFICATE_BASE64_SETTING}, "
    f"or a federated identity credential or a managed identity with {MANAGED_IDENTITY_CLIENT_ID_SETTING}"
)

NO_SHAREPOINT_CREDENTIAL_MESSAGE = (
    "There's no credential for file downloads, because SharePoint doesn't support tokens issued for a "
    "client secret for file downloads. Only pre-authorized download URLs are fetched, and other downloads fail. "
    f"To fix this, {SHAREPOINT_CREDENTIAL_FIX}."
)

BOTH_CERTIFICATE_SETTINGS_MESSAGE = (
    f"Both {CLIENT_CERTIFICATE_PATH_SETTING} and {CLIENT_CERTIFICATE_BASE64_SETTING} are set. "
    f"Using {CLIENT_CERTIFICATE_PATH_SETTING}."
)

CERTIFICATE_FOR_SHAREPOINT_IMPACT = "File downloads won't get a token until this is fixed."

CLIENT_SECRET_SHAREPOINT_TOKEN_MESSAGE = (
    "The token function returned a SharePoint token issued for a client secret. SharePoint doesn't support tokens "
    f"issued for a client secret for file downloads, so it isn't sent. To fix this, {SHAREPOINT_CREDENTIAL_FIX}. "
    "File downloads then use it instead of the token function. Without one, only pre-authorized download URLs are "
    "fetched, and other downloads fail."
)

SHAREPOINT_RESOURCE_ID = "00000003-0000-0ff1-ce00-000000000000"
SHAREPOINT_HOST_SUFFIXES = (
    ".sharepoint.com",
    ".sharepoint.us",
    ".sharepoint-mil.us",
    ".sharepoint.cn",
)

APP_TOKEN_CLIENT_SECRET_SHAREPOINT_MESSAGE = (
    "get_app_token returned a token issued for a client secret for a SharePoint scope. SharePoint doesn't support "
    "tokens issued for a client secret for file downloads. To download a file, use the file helpers on ctx.files, "
    "which get the SharePoint token with a certificate, a federated identity credential or a managed identity."
)

NO_TOKEN_RETURNED = "no token was returned"

_LOGGABLE_TOKEN_FAILURE_KEYS = ("error", "error_description", "error_codes", "suberror", "trace_id", "correlation_id")

logger = logging.getLogger(__name__)


def _loggable_token_failure(token_res: dict[str, Any]) -> dict[str, Any]:
    """An MSAL failure with only its error and ids, since it can still carry a refresh or ID token."""
    return {key: token_res[key] for key in _LOGGABLE_TOKEN_FAILURE_KEYS if key in token_res}


SharePointCredentials = Union[
    TokenCredentials, ManagedIdentityCredentials, FederatedIdentityCredentials, ClientCertificateCredentials
]
"""
The credentials the file download helpers can use for SharePoint tokens. Only these can be a certificate. Never a client
secret, because SharePoint doesn't support tokens issued for a client secret for file downloads.
"""


def is_sharepoint_scope(scope: str) -> bool:
    """
    Whether a scope asks for a SharePoint token: SharePoint's resource ID, optionally after ``api://``,
    or an http(s) URL on a SharePoint host, such as ``https://contoso.sharepoint.com/.default``.
    """
    resource = scope.lower().removeprefix("api://")
    if resource.startswith(SHAREPOINT_RESOURCE_ID):
        rest = resource[len(SHAREPOINT_RESOURCE_ID) :]
        if rest == "" or rest.startswith("/"):
            return True

    try:
        url = urlsplit(scope)
        host = url.hostname
    except ValueError:
        return False
    if url.scheme not in ("http", "https") or not host:
        return False
    return host.removesuffix(".").endswith(SHAREPOINT_HOST_SUFFIXES)


def _client_auth_method_of(token: str) -> Optional[str]:
    """
    How a token's client authenticated. The SDK reads Entra's ``appidacr`` (or ``azpacr`` in v2 tokens) to tell
    whether a token was issued for a client secret: "1" is a client secret, "2" a certificate or client assertion.
    """
    try:
        claims: dict[str, Any] = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return None

    value = claims.get("appidacr")
    if value is None:
        value = claims.get("azpacr")
    return value if isinstance(value, str) else None


def _credential_kind_of(credentials: Optional[Union[Credentials, ClientCertificateCredentials]]) -> str:
    """The kind of credential, as reported in telemetry."""
    if credentials is None:
        return APP_AUTH_CREDENTIAL_KINDS.none
    if isinstance(credentials, ClientCredentials):
        return APP_AUTH_CREDENTIAL_KINDS.client_secret
    if isinstance(credentials, ClientCertificateCredentials):
        return APP_AUTH_CREDENTIAL_KINDS.certificate
    if isinstance(credentials, TokenCredentials):
        return APP_AUTH_CREDENTIAL_KINDS.token_function
    if isinstance(credentials, FederatedIdentityCredentials):
        return APP_AUTH_CREDENTIAL_KINDS.federated_identity
    return APP_AUTH_CREDENTIAL_KINDS.managed_identity


def _certificate_source_of(
    credentials: ClientCertificateCredentials, certificate: Optional[LoadedCertificate]
) -> Optional[str]:
    """Where the certificate comes from, for telemetry. A file's format is only known once it's loaded."""
    if not credentials.client_certificate_path:
        return APP_AUTH_CERTIFICATE_SOURCES.base64
    return certificate.format if certificate is not None else None


class TokenManager:
    """Manages authentication tokens for the Teams application."""

    def __init__(
        self,
        credentials: Optional[Credentials],
        cloud: Optional[CloudEnvironment] = None,
        *,
        sharepoint_credentials: Optional[SharePointCredentials] = None,
    ):
        """
        Args:
            credentials: The credentials used for the bot's tokens.
            cloud: The cloud environment. Defaults to the public cloud.
            sharepoint_credentials: The credentials the file download helpers use for SharePoint tokens. Never
                a client secret, because SharePoint doesn't support tokens issued for a client secret for file
                downloads. Defaults to ``credentials`` unless those are a client secret, in which case there are
                none.
        """
        if sharepoint_credentials is None and not isinstance(credentials, ClientCredentials):
            sharepoint_credentials = credentials
        self._credentials = credentials
        self._cloud = cloud or PUBLIC
        self._confidential_clients_by_tenant: dict[str, ConfidentialClientApplication] = {}
        self._federated_identity_clients: dict[tuple[str, str, str, Optional[str]], ConfidentialClientApplication] = {}
        self._agentic_app_clients_by_tenant_and_app_id: dict[tuple[str, str], ConfidentialClientApplication] = {}
        self._managed_identity_clients: dict[Optional[str], ManagedIdentityClient] = {}
        self._sharepoint_credentials = sharepoint_credentials
        self._client_certificate_clients_by_tenant: dict[str, ConfidentialClientApplication] = {}
        self._client_certificate: Optional[LoadedCertificate] = None
        self._logged_credentials = False
        self._warned_download_without_sharepoint_token = False
        self._warned_client_secret_sharepoint_token = False
        self._warned_app_token_client_secret_sharepoint = False

    @property
    def sharepoint_credential_kind(self) -> str:
        """The kind of credential the file download helpers use for SharePoint tokens, as reported in telemetry."""
        return _credential_kind_of(self._sharepoint_credentials)

    def log_credentials(self) -> None:
        """
        Log once which credentials the file download helpers use for SharePoint tokens.

        Loads the certificate, if there is one, so a problem with it shows up at startup rather than on the first
        download. That problem is logged as an error, in place of the line naming the credentials. Never raises.
        """
        if self._logged_credentials:
            return
        self._logged_credentials = True

        if self._credentials is None:
            return

        try:
            credentials = self._sharepoint_credentials
            if isinstance(credentials, ClientCertificateCredentials):
                if credentials.client_certificate_path and credentials.client_certificate_base64:
                    logger.warning(BOTH_CERTIFICATE_SETTINGS_MESSAGE)
                try:
                    self._load_client_certificate(credentials)
                except CertificateLoadError as error:
                    logger.error(f"{error}. {CERTIFICATE_FOR_SHAREPOINT_IMPACT}")
                    return

            if credentials is None:
                logger.warning(NO_SHAREPOINT_CREDENTIAL_MESSAGE)
            else:
                logger.info(f"Using {self._describe(credentials)} for file downloads.")
        except Exception as error:
            logger.debug(f"Couldn't log the credentials: {error}")

    def record_configured_credentials(self) -> None:
        """
        Report the kinds of credential configured, for telemetry. Never a secret, a path or a thumbprint.

        The app calls this when it initializes rather than when it's constructed, because apps often set up
        OpenTelemetry after constructing the app. Never raises.
        """
        try:
            sharepoint: dict[str, str] = {
                APP_ATTRIBUTE_NAMES.auth_credential_use: APP_AUTH_CREDENTIAL_USES.sharepoint,
                APP_ATTRIBUTE_NAMES.auth_credential_kind: _credential_kind_of(self._sharepoint_credentials),
            }
            if isinstance(self._sharepoint_credentials, ClientCertificateCredentials):
                source = _certificate_source_of(self._sharepoint_credentials, self._client_certificate)
                if source is not None:
                    sharepoint[APP_ATTRIBUTE_NAMES.auth_certificate_source] = source

            record_configured_credentials(
                [
                    {
                        APP_ATTRIBUTE_NAMES.auth_credential_use: APP_AUTH_CREDENTIAL_USES.main,
                        APP_ATTRIBUTE_NAMES.auth_credential_kind: _credential_kind_of(self._credentials),
                    },
                    sharepoint,
                ]
            )
        except Exception as error:
            logger.debug(f"Couldn't record the configured credentials: {error}")

    async def get_bot_token(self) -> Optional[TokenProtocol]:
        """Refresh the bot authentication token."""
        return await self.get_app_token(self._cloud.bot_scope, default_tenant_id=self._cloud.login_tenant)

    async def get_app_token(
        self,
        scope: str,
        tenant_id: Optional[str] = None,
        *,
        default_tenant_id: str | None = None,
        caller_name: str | None = None,
    ) -> Optional[TokenProtocol]:
        """Get an app token for the requested scope."""
        resolved_tenant_id = self._resolve_tenant_id(tenant_id, default_tenant_id or self._cloud.login_tenant)
        if resolved_tenant_id is None:
            raise ValueError("tenant_id is required to get an app token")
        token = await self._get_token(
            scope,
            tenant_id=resolved_tenant_id,
            caller_name=caller_name,
        )
        self._note_client_secret_token_for_sharepoint(scope, token)
        return token

    async def get_graph_token(self, tenant_id: Optional[str] = None) -> Optional[TokenProtocol]:
        """
        Get or refresh a Graph API token.

        Args:
            tenant_id: If provided, gets a tenant-specific token. Otherwise uses app's default.
            force: Force refresh even if token is not expired

        Returns:
            The graph token or None if not available
        """
        return await self.get_app_token(
            self._cloud.graph_scope,
            tenant_id=tenant_id,
            default_tenant_id=DEFAULT_TENANT_FOR_GRAPH_TOKEN,
        )

    async def get_sharepoint_token(self, scope: str, tenant_id: Optional[str] = None) -> Optional[TokenProtocol]:
        """
        Get the app-only token the file download helpers send to SharePoint with a file's download URL. Nothing
        else uses these credentials.

        SharePoint doesn't support tokens issued for a client secret for file downloads, so this never uses one. It
        uses the first that's set: a federated identity credential or managed identity in
        ``managed_identity_client_id``, the certificate, the token function, or the bot's managed identity. That
        holds even when a client secret is configured and used for other tokens.

        When this fails, the download helpers fetch a pre-authorized URL without a token and stop any other download,
        so the first failure is logged here as a warning before the error is raised or None returned.

        Args:
            scope: The scope to request, e.g. ``https://contoso.sharepoint.com/.default``.
            tenant_id: The tenant to get the token in. Defaults to the SharePoint credentials' tenant, then the main
                credentials'.

        Returns:
            The token, or None when the app has no such credential or it returns no token.

        Raises:
            ClientSecretSharePointTokenError: The token function returned a token issued for a client secret. It
                isn't returned, because SharePoint doesn't support tokens issued for a client secret for file
                downloads.
        """
        credentials = self._sharepoint_credentials
        if credentials is None:
            return None

        # The SharePoint credentials can be in another tenant than the bot's main credentials.
        resolved_tenant_id = self._resolve_tenant_id(tenant_id or credentials.tenant_id, self._cloud.login_tenant)
        if resolved_tenant_id is None:
            raise ValueError("tenant_id is required to get a SharePoint token")

        try:
            token = await self._get_sharepoint_token_with(credentials, scope, resolved_tenant_id)
        except ClientSecretSharePointTokenError:
            # A secret's token already has its own warning.
            raise
        except Exception as error:
            self._warn_download_without_token(credentials, str(error))
            raise
        if token is None:
            self._warn_download_without_token(credentials, NO_TOKEN_RETURNED)
            return None

        return token

    async def get_agentic_user_token(
        self,
        scope: str,
        agentic_app_id: str,
        agentic_user_id: str,
        tenant_id: str | None = None,
        *,
        caller_name: str | None = None,
    ) -> Optional[TokenProtocol]:
        """Get a resource token for an agentic user acting through its agentic app."""
        if not agentic_app_id:
            raise ValueError("agentic_app_id is required to get an agentic user token")
        if not agentic_user_id:
            raise ValueError("agentic_user_id is required to get an agentic user token")

        credentials = self._credentials
        if credentials is None:
            if caller_name:
                logger.debug(f"No credentials provided for {caller_name}")
            return None

        resolved_tenant_id = self._resolve_tenant_id(tenant_id, None)
        if resolved_tenant_id is None:
            raise ValueError("tenant_id is required to get an agentic user token")

        if isinstance(credentials, TokenCredentials):
            provider = credentials.token
            if not isinstance(provider, AgenticUserTokenProviderProtocol):
                raise ValueError(
                    "Agentic user tokens require a token provider implementing get_agentic_user_token. "
                    "Falling back to an app-only token would authenticate under the wrong identity."
                )
            result = provider.get_agentic_user_token(
                scope,
                agentic_app_id,
                agentic_user_id,
                resolved_tenant_id,
            )
            return await self._to_provider_token(result)

        if not isinstance(credentials, ClientCredentials):
            raise ValueError("Agentic user tokens require ClientCredentials")
        t2_confidential_client, t2 = await self._acquire_agentic_app_token(
            TOKEN_EXCHANGE_SCOPE,
            agentic_app_id,
            resolved_tenant_id,
            credentials,
        )

        t3_raw: dict[str, Any] = await asyncio.to_thread(
            lambda: t2_confidential_client.acquire_token_by_user_federated_identity_credential(
                [scope],
                assertion=t2,
                user_object_id=agentic_user_id,
                username=None,
                data={"requested_token_use": "on_behalf_of"},
            )
        )
        return self._handle_token_response(t3_raw, caller_name or "get_agentic_user_token")

    async def get_agentic_app_token(
        self,
        scope: str,
        agentic_app_id: str,
        tenant_id: str | None = None,
        *,
        caller_name: str | None = None,
    ) -> Optional[TokenProtocol]:
        """Get an app-only token for an agentic app."""
        if not agentic_app_id:
            raise ValueError("agentic_app_id is required to get an agentic app token")

        credentials = self._credentials
        if credentials is None:
            if caller_name:
                logger.debug(f"No credentials provided for {caller_name}")
            return None

        resolved_tenant_id = self._resolve_tenant_id(tenant_id, None)
        if resolved_tenant_id is None:
            raise ValueError("tenant_id is required to get an agentic app token")

        if isinstance(credentials, TokenCredentials):
            provider = credentials.token
            if not isinstance(provider, AgenticAppTokenProviderProtocol):
                raise ValueError(
                    "Agentic app tokens require a token provider implementing get_agentic_app_token. "
                    "Falling back to an app-only token would authenticate under the wrong identity."
                )
            result = provider.get_agentic_app_token(scope, agentic_app_id, resolved_tenant_id)
            return await self._to_provider_token(result)

        if not isinstance(credentials, ClientCredentials):
            raise ValueError("Agentic app tokens require ClientCredentials")

        _, token = await self._acquire_agentic_app_token(
            scope,
            agentic_app_id,
            resolved_tenant_id,
            credentials,
        )
        return JsonWebToken(token)

    def _get_access_token_or_raise(self, token_res: dict[str, Any], error_prefix: str) -> str:
        if token_res.get("access_token", None):
            return token_res["access_token"]

        error_description = token_res.get("error_description") or token_res.get("error") or "Could not acquire token"
        logger.error(f"{error_prefix}: {error_description}")
        raise ValueError(f"{error_prefix}: {error_description}")

    async def _get_token(
        self, scope: str, tenant_id: str, *, caller_name: str | None = None
    ) -> Optional[TokenProtocol]:
        credentials = self._credentials
        if self._credentials is None:
            if caller_name:
                logger.debug(f"No credentials provided for {caller_name}")
            return None
        if isinstance(credentials, ClientCredentials):
            return await self._get_token_with_client_credentials(credentials, scope, tenant_id)
        elif isinstance(credentials, ManagedIdentityCredentials):
            return await self._get_token_with_managed_identity(credentials, scope)
        elif isinstance(credentials, FederatedIdentityCredentials):
            return await self._get_token_with_federated_identity(credentials, scope, tenant_id)
        elif isinstance(credentials, TokenCredentials):
            return await self._get_token_with_token_provider(credentials, scope, tenant_id)

        return None

    async def _get_token_with_client_credentials(
        self,
        credentials: ClientCredentials,
        scope: str,
        tenant_id: str,
    ) -> TokenProtocol:
        """Get token using ClientCredentials (client secret)."""
        confidential_client = self._get_confidential_client(credentials, tenant_id)

        # ConfidentialClientApplication expects scopes as a list
        token_res: dict[str, Any] = await asyncio.to_thread(
            lambda: confidential_client.acquire_token_for_client([scope])
        )

        return self._handle_token_response(token_res)

    async def _get_token_with_managed_identity(
        self,
        credentials: ManagedIdentityCredentials,
        scope: str,
    ) -> TokenProtocol:
        """Get token using ManagedIdentityCredentials (direct, no federation)."""
        mi_client = self._get_managed_identity_client(credentials)

        # ManagedIdentityClient expects resource as a keyword-only string parameter
        resource = scope.removesuffix("/.default")
        token_res: dict[str, Any] = await asyncio.to_thread(
            lambda: mi_client.acquire_token_for_client(resource=resource)
        )

        return self._handle_token_response(token_res)

    async def _get_token_with_federated_identity(
        self,
        credentials: FederatedIdentityCredentials,
        scope: str,
        tenant_id: str,
    ) -> TokenProtocol:
        """Get token using Federated Identity Credentials (two-step flow)."""

        confidential_client = self._get_federated_identity_client(credentials, tenant_id)

        token_res: dict[str, Any] = await asyncio.to_thread(
            lambda: confidential_client.acquire_token_for_client([scope])
        )

        return self._handle_token_response(token_res, error_prefix="FIC Step 2 failed")

    async def _acquire_managed_identity_token(self, credentials: FederatedIdentityCredentials) -> str:
        """Acquire managed identity token for federated identity credentials."""
        return await asyncio.to_thread(lambda: self._acquire_managed_identity_token_sync(credentials))

    def _acquire_managed_identity_token_sync(self, credentials: FederatedIdentityCredentials) -> str:
        """Acquire managed identity token for federated identity credentials."""
        # Use shared method to get or create the managed identity client
        mi_client = self._get_managed_identity_client(credentials)

        mi_token_res: dict[str, Any] = mi_client.acquire_token_for_client(resource="api://AzureADTokenExchange")

        if not mi_token_res.get("access_token"):
            logger.error("FIC Step 1 failed: Could not acquire MI token")
            error = mi_token_res.get("error", ValueError("Error retrieving MI token"))
            if not isinstance(error, BaseException):
                error = ValueError(error)
            raise error

        return mi_token_res["access_token"]

    async def _get_token_with_token_provider(
        self,
        credentials: TokenCredentials,
        scope: str,
        tenant_id: str,
    ) -> Optional[TokenProtocol]:
        """Get an app-only token using custom token credentials."""
        provider = credentials.token
        if isinstance(provider, TokenProviderProtocol):
            result = provider.get_app_token(scope, tenant_id)
        else:
            result = provider(scope, tenant_id)
        return await self._to_provider_token(result)

    async def _to_provider_token(self, result: Any) -> Optional[TokenProtocol]:
        value = await result if isawaitable(result) else result
        if value is None:
            return None
        if isinstance(value, TokenProtocol):
            return value
        return JsonWebToken(str(value))

    async def _acquire_agentic_app_token(
        self,
        scope: str,
        agentic_app_id: str,
        tenant_id: str,
        credentials: ClientCredentials,
    ) -> tuple[ConfidentialClientApplication, str]:
        confidential_client = self._get_confidential_client(credentials, tenant_id)

        def get_blueprint_assertion(_context: dict[str, Any]) -> str:
            token_res: dict[str, Any] = confidential_client.acquire_token_for_client(
                [TOKEN_EXCHANGE_SCOPE],
                fmi_path=agentic_app_id,
            )
            return self._get_access_token_or_raise(token_res, "Agent token exchange step 1 failed")

        agentic_client = self._get_agentic_app_client(
            tenant_id,
            agentic_app_id,
            get_blueprint_assertion,
        )
        token_res: dict[str, Any] = await asyncio.to_thread(lambda: agentic_client.acquire_token_for_client([scope]))
        token = self._get_access_token_or_raise(token_res, "Agent token exchange step 2 failed")
        return agentic_client, token

    def _handle_token_response(self, token_res: dict[str, Any], error_prefix: str = "") -> TokenProtocol:
        """Handle token response from MSAL client."""
        if token_res.get("access_token", None):
            access_token = token_res["access_token"]
            return JsonWebToken(access_token)
        else:
            error_msg = f"{error_prefix}: " if error_prefix else ""
            logger.error(f"{error_msg}Could not acquire access token")
            logger.debug(f"TokenRes: {token_res}")

            error = token_res.get("error", "Error retrieving token")
            if not isinstance(error, BaseException):
                error = ValueError(error)

            error_description = token_res.get("error_description", "Error retrieving token from MSAL")
            logger.error(error_description)
            raise error

    def _get_confidential_client(self, credentials: ClientCredentials, tenant_id: str) -> ConfidentialClientApplication:
        """Get or create ConfidentialClientApplication for ClientCredentials."""
        # Check if client already exists in cache
        cached_client = self._confidential_clients_by_tenant.get(tenant_id)
        if cached_client:
            return cached_client

        client: ConfidentialClientApplication = ConfidentialClientApplication(
            credentials.client_id,
            client_credential=credentials.client_secret,
            authority=f"{self._cloud.login_endpoint}/{tenant_id}",
        )
        self._confidential_clients_by_tenant[tenant_id] = client
        return client

    def _get_federated_identity_client(
        self, credentials: FederatedIdentityCredentials, tenant_id: str
    ) -> ConfidentialClientApplication:
        """Get or create ConfidentialClientApplication for FederatedIdentityCredentials."""
        # Cached per tenant and identity. The SharePoint credentials can use a different app or managed identity
        # from the bot's, and each must get tokens as itself.
        key = (
            tenant_id,
            credentials.client_id,
            credentials.managed_identity_type,
            credentials.managed_identity_client_id,
        )
        cached_client = self._federated_identity_clients.get(key)
        if cached_client:
            return cached_client

        client: ConfidentialClientApplication = ConfidentialClientApplication(
            credentials.client_id,
            client_credential={"client_assertion": lambda: self._acquire_managed_identity_token_sync(credentials)},
            authority=f"{self._cloud.login_endpoint}/{tenant_id}",
        )
        self._federated_identity_clients[key] = client
        return client

    def _get_agentic_app_client(
        self,
        tenant_id: str,
        agentic_app_id: str,
        client_assertion: Callable[[dict[str, Any]], str],
    ) -> ConfidentialClientApplication:
        cached_client = self._agentic_app_clients_by_tenant_and_app_id.get((tenant_id, agentic_app_id))
        if cached_client:
            return cached_client

        client: ConfidentialClientApplication = ConfidentialClientApplication(
            agentic_app_id,
            client_credential={"client_assertion": client_assertion},
            authority=f"{self._cloud.login_endpoint}/{tenant_id}",
        )
        self._agentic_app_clients_by_tenant_and_app_id[(tenant_id, agentic_app_id)] = client
        return client

    def _get_managed_identity_client(
        self, credentials: ManagedIdentityCredentials | FederatedIdentityCredentials
    ) -> ManagedIdentityClient:
        """Get or create ManagedIdentityClient for ManagedIdentityCredentials or FederatedIdentityCredentials."""
        # Determine managed identity type; None is the system-assigned managed identity
        mi_client_id: Optional[str]
        if isinstance(credentials, FederatedIdentityCredentials):
            if credentials.managed_identity_type == "system":
                mi_client_id = None
            else:  # "user"
                mi_client_id = credentials.managed_identity_client_id or credentials.client_id
        else:  # ManagedIdentityCredentials
            # ManagedIdentityCredentials only supports user-assigned
            mi_client_id = credentials.client_id

        # ManagedIdentityClient is tenant-agnostic, so one is cached per managed identity. The SharePoint credentials
        # can use a different managed identity from the bot's, and each must get tokens as itself.
        cached_client = self._managed_identity_clients.get(mi_client_id)
        if cached_client:
            return cached_client

        managed_identity = (
            UserAssignedManagedIdentity(client_id=mi_client_id) if mi_client_id else SystemAssignedManagedIdentity()
        )
        client = ManagedIdentityClient(
            managed_identity,
            http_client=requests.Session(),
        )
        self._managed_identity_clients[mi_client_id] = client
        return client

    def _resolve_tenant_id(self, tenant_id: str | None, default_tenant_id: str | None) -> str | None:
        return tenant_id or (self._credentials.tenant_id if self._credentials else None) or default_tenant_id

    def _note_client_secret_token_for_sharepoint(self, scope: str, token: Optional[TokenProtocol]) -> None:
        """
        Count, and warn once about, a token issued for a client secret that get_app_token returns for a
        SharePoint scope, since SharePoint doesn't support these for file downloads. Only reads the token's claims,
        so it adds no token request, certificate load or network call, and it never raises.
        """
        try:
            if token is None or not is_sharepoint_scope(scope) or _client_auth_method_of(str(token)) != "1":
                return

            record_app_token_client_secret_sharepoint()
            if not self._warned_app_token_client_secret_sharepoint:
                self._warned_app_token_client_secret_sharepoint = True
                logger.warning(APP_TOKEN_CLIENT_SECRET_SHAREPOINT_MESSAGE)
        except Exception as error:
            # Logging only. get_app_token returns the token whatever happens here.
            logger.debug(f"Couldn't check the app token: {error}")

    async def _get_sharepoint_token_with(
        self, credentials: SharePointCredentials, scope: str, tenant_id: str
    ) -> Optional[TokenProtocol]:
        """
        Get a SharePoint token with the given credentials. Only the SharePoint credentials come through here.
        The bot's other tokens go through _get_token.

        A token issued for a client secret is never returned, because SharePoint doesn't support tokens issued for a
        client secret for file downloads: this warns once and raises ClientSecretSharePointTokenError instead.
        """
        token = await self._get_sharepoint_token_from(credentials, scope, tenant_id)

        if token is not None and _client_auth_method_of(str(token)) == "1":
            if not self._warned_client_secret_sharepoint_token:
                self._warned_client_secret_sharepoint_token = True
                logger.warning(CLIENT_SECRET_SHAREPOINT_TOKEN_MESSAGE)
            raise ClientSecretSharePointTokenError()

        return token

    async def _get_sharepoint_token_from(
        self, credentials: SharePointCredentials, scope: str, tenant_id: str
    ) -> Optional[TokenProtocol]:
        if isinstance(credentials, TokenCredentials):
            return await self._get_token_with_token_provider(credentials, scope, tenant_id)

        if isinstance(credentials, ManagedIdentityCredentials):
            managed_identity_client = self._get_managed_identity_client(credentials)
            resource = scope.removesuffix("/.default")
            token_res: dict[str, Any] = await asyncio.to_thread(
                lambda: managed_identity_client.acquire_token_for_client(resource=resource)
            )
            return self._sharepoint_token_from(token_res)

        if isinstance(credentials, ClientCertificateCredentials):
            client = self._get_client_certificate_client(credentials, tenant_id)
        else:
            client = self._get_federated_identity_client(credentials, tenant_id)
        token_res = await asyncio.to_thread(lambda: client.acquire_token_for_client([scope]))
        return self._sharepoint_token_from(token_res)

    def _sharepoint_token_from(self, token_res: dict[str, Any]) -> TokenProtocol:
        """
        The token in an MSAL response. A failure is only logged at debug here, with its error and ids but no token.
        The error raised includes Entra's description, so the one warning about it can say why.
        """
        access_token = token_res.get("access_token")
        if access_token:
            return JsonWebToken(access_token)

        logger.debug(f"Couldn't get a SharePoint token: {_loggable_token_failure(token_res)}")
        error = token_res.get("error", "Error retrieving token")
        if isinstance(error, BaseException):
            raise error
        description = token_res.get("error_description", "Error retrieving token from MSAL")
        raise ValueError(f"{error}: {description}")

    def _warn_download_without_token(self, credentials: SharePointCredentials, reason: str) -> None:
        if not self._warned_download_without_sharepoint_token:
            self._warned_download_without_sharepoint_token = True
            logger.warning(
                f"A file download couldn't get a SharePoint token with {self._describe(credentials)}. "
                f"Without one, only pre-authorized download URLs are fetched, and other downloads fail: {reason}"
            )

    def _describe(self, credentials: SharePointCredentials) -> str:
        """The credentials as named in the logs. Never includes a secret."""
        if isinstance(credentials, ClientCertificateCredentials):
            return f"the certificate from {certificate_setting_of(credentials)}"
        if isinstance(credentials, TokenCredentials):
            return "the token function"
        if isinstance(credentials, FederatedIdentityCredentials):
            if credentials.managed_identity_type == "system":
                return "a federated identity credential through the system-assigned managed identity"
            managed_identity_client_id = credentials.managed_identity_client_id or credentials.client_id
            return f"a federated identity credential through the managed identity {managed_identity_client_id}"
        return f"the managed identity {credentials.client_id}"

    def _get_client_certificate_client(
        self, credentials: ClientCertificateCredentials, tenant_id: str
    ) -> ConfidentialClientApplication:
        """Get or create ConfidentialClientApplication for ClientCertificateCredentials."""
        cached_client = self._client_certificate_clients_by_tenant.get(tenant_id)
        if cached_client:
            return cached_client

        certificate = self._load_client_certificate(credentials)
        # MSAL signs with RS256 and names the certificate by its SHA-1 thumbprint (x5t).
        # Given public_certificate, it also sends the chain (x5c).
        client_credential: dict[str, Any] = {
            "private_key": certificate.private_key,
            "thumbprint": certificate.thumbprint,
        }
        if credentials.send_x5c:
            client_credential["public_certificate"] = certificate.chain
        client: ConfidentialClientApplication = ConfidentialClientApplication(
            credentials.client_id,
            client_credential=client_credential,
            authority=f"{self._cloud.login_endpoint}/{tenant_id}",
        )
        self._client_certificate_clients_by_tenant[tenant_id] = client
        return client

    def _load_client_certificate(self, credentials: ClientCertificateCredentials) -> LoadedCertificate:
        """
        Load the certificate the first time it's needed, and keep it once it loads.
        A failure isn't kept, so the next token request tries again.
        """
        if self._client_certificate is None:
            self._client_certificate = load_certificate(credentials)
        return self._client_certificate
