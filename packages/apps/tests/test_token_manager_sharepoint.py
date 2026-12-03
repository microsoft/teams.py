"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

import base64
import datetime
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from unittest.mock import AsyncMock, Mock

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from microsoft_teams.api import (
    ClientCredentials,
    FederatedIdentityCredentials,
    ManagedIdentityCredentials,
    TokenCredentials,
)
from microsoft_teams.api.auth.cloud_environment import PUBLIC
from microsoft_teams.apps import App
from microsoft_teams.apps.client_certificate import load_certificate
from microsoft_teams.apps.files.download import ClientSecretSharePointTokenError
from microsoft_teams.apps.token_manager import TOKEN_EXCHANGE_SCOPE, TokenManager, is_sharepoint_scope

SCOPE = "https://contoso.sharepoint.com/.default"
SHAREPOINT_APP_ID_SCOPE = "00000003-0000-0ff1-ce00-000000000000/.default"
CLIENT_ID = "test-client-id"
ENV_VARS = [
    "CLIENT_ID",
    "CLIENT_SECRET",
    "TENANT_ID",
    "CLIENT_CERTIFICATE_PATH",
    "CLIENT_CERTIFICATE_PASSWORD",
    "CLIENT_CERTIFICATE_BASE64",
    "SEND_X5C",
    "MANAGED_IDENTITY_CLIENT_ID",
]
TOKEN_EXCHANGE_RESOURCE = "api://AzureADTokenExchange"
TOKEN_MANAGER_LOGGER = "microsoft_teams.apps.token_manager"
APP_LOGGER = "microsoft_teams.apps.app"

PATH_SETTING = "client_certificate_path (CLIENT_CERTIFICATE_PATH)"
BASE64_SETTING = "client_certificate_base64 (CLIENT_CERTIFICATE_BASE64)"
FIX = (
    "configure a certificate with client_certificate_path (CLIENT_CERTIFICATE_PATH) or client_certificate_base64 "
    "(CLIENT_CERTIFICATE_BASE64), or a federated identity credential or a managed identity with "
    "managed_identity_client_id (MANAGED_IDENTITY_CLIENT_ID)"
)
NO_SHAREPOINT_CREDENTIAL = (
    "There's no credential for file downloads, because SharePoint doesn't support tokens issued for a "
    "client secret for file downloads. Only pre-authorized download URLs are fetched, and other downloads fail. "
    f"To fix this, {FIX}."
)
APP_TOKEN_CLIENT_SECRET_SHAREPOINT = (
    "get_app_token returned a token issued for a client secret for a SharePoint scope. SharePoint doesn't support "
    "tokens issued for a client secret for file downloads. To download a file, use the file helpers on ctx.files, "
    "which get the SharePoint token with a certificate, a federated identity credential or a managed identity."
)
DOWNLOADS_WONT_GET_TOKENS = "File downloads won't get a token until this is fixed."
CLIENT_SECRET_SHAREPOINT_TOKEN = (
    "The token function returned a SharePoint token issued for a client secret. SharePoint doesn't support tokens "
    f"issued for a client secret for file downloads, so it isn't sent. To fix this, {FIX}. File downloads then use it "
    "instead of the token function. Without one, only pre-authorized download URLs are fetched, and other downloads "
    "fail."
)
ENCRYPTED_KEY = "the private key is encrypted. Set client_certificate_password (CLIENT_CERTIFICATE_PASSWORD)"
WRONG_PASSWORD = "the password is wrong or the file is damaged"
PFX_PASSWORD = "pfx-password"

# How the startup logs name each credential.
A_CLIENT_SECRET = "a client secret"
THE_CERTIFICATE = "the certificate"
THE_BASE64_CERTIFICATE = "the base64 certificate"
THE_TOKEN_FUNCTION = "the token function"
THE_BOTS_MANAGED_IDENTITY = f"the managed identity {CLIENT_ID}"
A_USER_ASSIGNED_FIC = "a federated identity credential through the managed identity managed-identity-client-id"
A_SYSTEM_ASSIGNED_FIC = "a federated identity credential through the system-assigned managed identity"

# What the release logs at debug when it picks each main credential. It logs nothing for a token function.
RELEASE_DEBUG_LINE = {
    A_CLIENT_SECRET: "Using client secret for auth",
    THE_TOKEN_FUNCTION: None,
    THE_BOTS_MANAGED_IDENTITY: "Using user-assigned managed identity (direct)",
    A_USER_ASSIGNED_FIC: "Using Federated Identity Credentials with user-assigned managed identity",
    A_SYSTEM_ASSIGNED_FIC: "Using Federated Identity Credentials with system-assigned managed identity",
}


def fake_jwt(**claims: str) -> str:
    """A JWT-shaped token with the given claims. Only its claims are read."""
    return jwt.encode(claims, "a-test-signing-key-of-at-least-32-bytes", algorithm="HS256")


SECRET_TOKEN = fake_jwt(issued_for="secret", appidacr="1")
CERTIFICATE_TOKEN = fake_jwt(issued_for="certificate", appidacr="2")
ASSERTION_TOKEN = fake_jwt(issued_for="assertion", appidacr="2")
MANAGED_IDENTITY_TOKEN = fake_jwt(issued_for="managed-identity", appidacr="2")
FUNCTION_TOKEN = fake_jwt(issued_for="function", appidacr="2")
AGENTIC_USER_TOKEN = fake_jwt(issued_for="agentic-user", appidacr="2")
MANAGED_IDENTITY_ASSERTION = "managed-identity-assertion"

INVALID_CLIENT_DESCRIPTION = (
    "AADSTS700027: The certificate used to sign the client assertion is not registered on the application."
)
INVALID_CLIENT = {"error": "invalid_client", "error_description": INVALID_CLIENT_DESCRIPTION}

# A failure MSAL returns with tokens still in it. Only its error and ids may be logged.
A_CLIENT_SECRET_VALUE = "a-client-secret-value"
REFRESH_TOKEN = "a-refresh-token"
ID_TOKEN = fake_jwt(issued_for="id-token")
ID_TOKEN_USER = "someone@contoso.com"
FAILURE_WITH_TOKENS = {
    **INVALID_CLIENT,
    "error_codes": [700027],
    "trace_id": "a-trace-id",
    "correlation_id": "a-correlation-id",
    "refresh_token": REFRESH_TOKEN,
    "id_token": ID_TOKEN,
    "id_token_claims": {"preferred_username": ID_TOKEN_USER},
}


def function_token(scope: Any, tenant_id: Optional[str]) -> str:
    return FUNCTION_TOKEN


def failing_token(scope: Any, tenant_id: Optional[str]) -> str:
    raise RuntimeError("the token service is down")


class FakeConfidentialClient:
    def __init__(self, client_id: str, client_credential: Any = None, authority: Optional[str] = None, **options: Any):
        self.client_id = client_id
        self.client_credential = client_credential
        self.authority = authority
        self.options = options
        self.requests: list[tuple[list[str], dict[str, Any]]] = []
        self.user_requests: list[tuple[list[str], dict[str, Any]]] = []
        self.failures: dict[str, dict[str, Any]] = {}
        self.tokens: dict[str, str] = {}

    @property
    def kind(self) -> str:
        if isinstance(self.client_credential, str):
            return "secret"
        return "certificate" if "private_key" in self.client_credential else "assertion"

    def acquire_token_for_client(self, scopes: list[str], **kwargs: Any) -> dict[str, Any]:
        self.requests.append((scopes, kwargs))
        if self.kind in self.failures:
            return self.failures[self.kind]
        return {"access_token": self.tokens[self.kind]}

    def acquire_token_by_user_federated_identity_credential(self, scopes: list[str], **kwargs: Any) -> dict[str, Any]:
        self.user_requests.append((scopes, kwargs))
        return {"access_token": AGENTIC_USER_TOKEN}


class FakeManagedIdentityClient:
    def __init__(self, managed_identity: Any, **_: Any):
        self.managed_identity = dict(managed_identity)
        self.resources: list[str] = []
        self.failures: dict[str, dict[str, Any]] = {}

    def acquire_token_for_client(self, *, resource: str) -> dict[str, Any]:
        self.resources.append(resource)
        if resource == TOKEN_EXCHANGE_RESOURCE:
            return {"access_token": MANAGED_IDENTITY_ASSERTION}
        if "managed-identity" in self.failures:
            return self.failures["managed-identity"]
        return {"access_token": MANAGED_IDENTITY_TOKEN}


class Msal:
    """Records the MSAL clients the token manager makes."""

    def __init__(self) -> None:
        self.clients: list[FakeConfidentialClient] = []
        self.managed_identity_clients: list[FakeManagedIdentityClient] = []
        self.failures: dict[str, dict[str, Any]] = {}
        """What clients of each kind return instead of a token, by kind ("certificate", "managed-identity", ...)."""
        self.tokens = {"secret": SECRET_TOKEN, "certificate": CERTIFICATE_TOKEN, "assertion": ASSERTION_TOKEN}
        """The token confidential clients of each kind return."""

    def confidential_client(self, *args: Any, **kwargs: Any) -> FakeConfidentialClient:
        client = FakeConfidentialClient(*args, **kwargs)
        client.failures = self.failures
        client.tokens = self.tokens
        self.clients.append(client)
        return client

    def managed_identity_client(self, *args: Any, **kwargs: Any) -> FakeManagedIdentityClient:
        client = FakeManagedIdentityClient(*args, **kwargs)
        client.failures = self.failures
        self.managed_identity_clients.append(client)
        return client

    def clients_of(self, kind: str) -> list[FakeConfidentialClient]:
        return [client for client in self.clients if client.kind == kind]

    def requested_scopes(self, kind: Optional[str] = None) -> list[str]:
        clients = self.clients_of(kind) if kind else self.clients
        return [scopes[0] for client in clients for scopes, _ in client.requests]


class RecordingTokenProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, Optional[str]]] = []

    async def get_app_token(self, scope: Any, tenant_id: Optional[str]) -> str:
        self.calls.append((scope, tenant_id))
        return FUNCTION_TOKEN


class NoTokenProvider:
    async def get_app_token(self, scope: Any, tenant_id: Optional[str]) -> None:
        return None


class OpaqueToken:
    """A token object whose value isn't a JWT."""

    app_id = CLIENT_ID
    app_display_name = None
    tenant_id = None
    service_url = ""
    from_ = "azure"
    from_id = ""
    expiration = None

    def is_expired(self, buffer_ms: int = 0) -> bool:
        return False

    def __str__(self) -> str:
        return "opaque-token"


@dataclass
class Certificate:
    private_key: str
    """The private key, as the token manager gives it to MSAL."""
    thumbprint: str
    files: dict[str, Path]
    missing: Path
    pfx_base64: str
    """The certificate and key as a PFX encrypted with PFX_PASSWORD, in base64."""

    def path(self, file: str) -> str:
        return str(self.files[file])

    @property
    def described(self) -> str:
        """How the logs name this certificate once it's read from a file."""
        return f"the certificate from {PATH_SETTING}"

    def name(self, credential: str) -> str:
        if credential == THE_CERTIFICATE:
            return self.described
        if credential == THE_BASE64_CERTIFICATE:
            return f"the certificate from {BASE64_SETTING}"
        return credential

    def settings(self, setting: Optional[str]) -> dict[str, Any]:
        """The app options that set this certificate with the given setting ("path" or "base64"), if any."""
        if setting == "path":
            return {"client_certificate_path": self.path("key_then_certificate")}
        if setting == "base64":
            return {"client_certificate_base64": self.pfx_base64, "client_certificate_password": PFX_PASSWORD}
        return {}


def pem_key(key: rsa.RSAPrivateKey, private_format: serialization.PrivateFormat, passphrase: bytes = b"") -> str:
    encryption = serialization.BestAvailableEncryption(passphrase) if passphrase else serialization.NoEncryption()
    return key.private_bytes(serialization.Encoding.PEM, private_format, encryption).decode("ascii")


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> Certificate:
    """A self-signed certificate and files holding it, made here so that no private key is checked in."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "teams-sdk-test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    certificate_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    pkcs8_key = pem_key(key, serialization.PrivateFormat.PKCS8)
    directory = tmp_path_factory.mktemp("client-certificates")

    def write(file_name: str, content: str) -> Path:
        path = directory / file_name
        # Written as bytes so that the line endings are exactly as given.
        path.write_bytes(content.encode("ascii"))
        return path

    return Certificate(
        private_key=pkcs8_key,
        thumbprint=hashlib.sha1(cert.public_bytes(serialization.Encoding.DER)).hexdigest(),
        files={
            "key_then_certificate": write("key-then-certificate.pem", pkcs8_key + certificate_pem),
            "certificate_then_key": write("certificate-then-key.pem", certificate_pem + pkcs8_key),
            "pkcs1_key": write(
                "pkcs1-key.pem", pem_key(key, serialization.PrivateFormat.TraditionalOpenSSL) + certificate_pem
            ),
            "crlf": write("crlf.pem", (pkcs8_key + certificate_pem).replace("\n", "\r\n")),
            "key_only": write("key-only.pem", pkcs8_key),
            "certificate_only": write("certificate-only.pem", certificate_pem),
            "encrypted_key": write(
                "encrypted-key.pem",
                pem_key(key, serialization.PrivateFormat.PKCS8, b"passphrase") + certificate_pem,
            ),
            "other_key": write(
                "other-key.pem", pem_key(other_key, serialization.PrivateFormat.PKCS8) + certificate_pem
            ),
        },
        missing=directory / "missing.pem",
        pfx_base64=base64.b64encode(
            pkcs12.serialize_key_and_certificates(
                b"teams-sdk-test", key, cert, None, serialization.BestAvailableEncryption(PFX_PASSWORD.encode())
            )
        ).decode("ascii"),
    )


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def msal(monkeypatch: pytest.MonkeyPatch) -> Msal:
    recorder = Msal()
    monkeypatch.setattr(
        "microsoft_teams.apps.token_manager.ConfidentialClientApplication", recorder.confidential_client
    )
    monkeypatch.setattr("microsoft_teams.apps.token_manager.ManagedIdentityClient", recorder.managed_identity_client)
    return recorder


def create_app(**options: Any) -> App:
    return App(client_id=CLIENT_ID, tenant_id="test-tenant-id", **options)


def logged(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == level and record.name.startswith("microsoft_teams")
    ]


def token_manager_logs(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    """What the token manager logged at info and above, in order."""
    return [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if record.name == TOKEN_MANAGER_LOGGER and record.levelno >= logging.INFO
    ]


def release_credential_logs(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The lines the release logs at debug when it picks the main credential."""
    lines = set(RELEASE_DEBUG_LINE.values())
    return [record.getMessage() for record in caplog.records if record.name == APP_LOGGER and record.msg in lines]


def download_failed(credential: str, reason: str) -> str:
    """The warning logged the first time the SharePoint credential fails for a download."""
    return (
        f"A file download couldn't get a SharePoint token with {credential}. Without one, only pre-authorized "
        f"download URLs are fetched, and other downloads fail: {reason}"
    )


def test_the_app_gives_activity_contexts_its_sharepoint_token_getter():
    app = create_app(client_secret="secret")

    assert app.activity_processor.get_sharepoint_token == app._token_manager.get_sharepoint_token


class TestWithAClientSecret:
    async def test_uses_the_certificate_for_sharepoint_and_the_secret_for_every_other_token(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture
    ):
        tokens = create_app(
            client_secret="secret", client_certificate_path=certificate.path("key_then_certificate")
        )._token_manager

        assert str(await tokens.get_bot_token()) == SECRET_TOKEN
        assert str(await tokens.get_graph_token()) == SECRET_TOKEN
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == CERTIFICATE_TOKEN

        [certificate_client] = msal.clients_of("certificate")
        assert certificate_client.client_id == CLIENT_ID
        assert certificate_client.client_credential == {
            "private_key": certificate.private_key,
            "thumbprint": certificate.thumbprint,
        }
        assert certificate_client.authority == "https://login.microsoftonline.com/file-tenant"
        assert certificate_client.requests == [([SCOPE], {})]
        assert SCOPE not in msal.requested_scopes("secret")
        assert token_manager_logs(caplog) == [
            ("INFO", f"Using {certificate.described} for file downloads."),
        ]

    @pytest.mark.parametrize(
        "managed_identity_client_id,managed_identity",
        [
            ("system", {"ManagedIdentityIdType": "SystemAssigned", "Id": None}),
            ("managed-identity-client-id", {"ManagedIdentityIdType": "ClientId", "Id": "managed-identity-client-id"}),
        ],
    )
    async def test_uses_a_federated_identity_credential_for_sharepoint(
        self, msal: Msal, managed_identity_client_id: str, managed_identity: dict[str, Any]
    ):
        tokens = create_app(
            client_secret="secret", managed_identity_client_id=managed_identity_client_id
        )._token_manager

        assert str(await tokens.get_bot_token()) == SECRET_TOKEN
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == ASSERTION_TOKEN

        [assertion_client] = msal.clients_of("assertion")
        assert assertion_client.client_id == CLIENT_ID
        assert assertion_client.authority == "https://login.microsoftonline.com/file-tenant"
        assert assertion_client.requests == [([SCOPE], {})]
        assert assertion_client.client_credential["client_assertion"]() == MANAGED_IDENTITY_ASSERTION

        [managed_identity_client] = msal.managed_identity_clients
        assert managed_identity_client.managed_identity == managed_identity
        assert managed_identity_client.resources == [TOKEN_EXCHANGE_RESOURCE]

    async def test_uses_the_managed_identity_for_sharepoint_when_its_id_is_the_apps_own_client_id(self, msal: Msal):
        tokens = create_app(client_secret="secret", managed_identity_client_id=CLIENT_ID)._token_manager

        assert str(await tokens.get_bot_token()) == SECRET_TOKEN
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == MANAGED_IDENTITY_TOKEN

        [managed_identity_client] = msal.managed_identity_clients
        assert managed_identity_client.managed_identity == {"ManagedIdentityIdType": "ClientId", "Id": CLIENT_ID}
        assert managed_identity_client.resources == ["https://contoso.sharepoint.com"]
        assert msal.clients_of("assertion") == []

    async def test_calls_the_token_function_for_sharepoint_and_the_secret_for_every_other_token(self):
        calls: list[tuple[Any, Optional[str]]] = []

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            calls.append((scope, tenant_id))
            return FUNCTION_TOKEN

        tokens = create_app(client_secret="secret", token=token)._token_manager

        assert str(await tokens.get_bot_token()) == SECRET_TOKEN
        assert calls == []
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == FUNCTION_TOKEN
        assert calls == [(SCOPE, "file-tenant")]

    async def test_calls_get_app_token_on_a_token_provider_object_for_sharepoint(self):
        provider = RecordingTokenProvider()
        tokens = create_app(client_secret="secret", token=provider)._token_manager

        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == FUNCTION_TOKEN
        assert provider.calls == [(SCOPE, "file-tenant")]

    @pytest.mark.parametrize(
        "managed_identity_client_id,with_certificate,expected",
        [("system", True, ASSERTION_TOKEN), ("system", False, ASSERTION_TOKEN), (None, True, CERTIFICATE_TOKEN)],
        ids=[
            "a federated identity credential over a certificate and a token function",
            "a federated identity credential over a token function",
            "the certificate over a token function",
        ],
    )
    async def test_prefers(
        self,
        msal: Msal,
        certificate: Certificate,
        managed_identity_client_id: Optional[str],
        with_certificate: bool,
        expected: str,
    ):
        calls: list[Any] = []

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            calls.append(scope)
            return FUNCTION_TOKEN

        tokens = create_app(
            client_secret="secret",
            client_certificate_path=certificate.path("key_then_certificate") if with_certificate else None,
            token=token,
            managed_identity_client_id=managed_identity_client_id,
        )._token_manager

        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == expected
        assert calls == []
        assert len(msal.clients_of("certificate")) == (1 if expected == CERTIFICATE_TOKEN else 0)

    async def test_uses_the_federated_identity_credential_for_sharepoint_and_never_the_certificate_when_both_are_set(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture
    ):
        tokens = create_app(
            client_secret="secret",
            client_certificate_path=certificate.path("key_then_certificate"),
            managed_identity_client_id="managed-identity-client-id",
        )._token_manager

        assert token_manager_logs(caplog) == [("INFO", f"Using {A_USER_ASSIGNED_FIC} for file downloads.")]
        assert str(await tokens.get_bot_token()) == SECRET_TOKEN
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == ASSERTION_TOKEN
        assert msal.clients_of("certificate") == []
        assert msal.requested_scopes() == [PUBLIC.bot_scope, SCOPE]

    async def test_returns_no_sharepoint_token_and_warns_once_at_startup_when_nothing_but_the_secret_is_set(
        self, msal: Msal, caplog: pytest.LogCaptureFixture
    ):
        tokens = create_app(client_secret="secret")._token_manager

        assert await tokens.get_sharepoint_token(SCOPE, "file-tenant") is None
        assert await tokens.get_sharepoint_token(SCOPE, "other-tenant") is None
        assert msal.clients == []

        assert logged(caplog, logging.ERROR) == []
        assert logged(caplog, logging.WARNING) == [NO_SHAREPOINT_CREDENTIAL]

        assert str(await tokens.get_bot_token()) == SECRET_TOKEN

    async def test_fails_sharepoint_tokens_with_the_certificates_error_and_never_falls_back_to_the_secret(
        self, msal: Msal, certificate: Certificate
    ):
        tokens = create_app(client_secret="secret", client_certificate_path=str(certificate.missing))._token_manager

        assert str(await tokens.get_bot_token()) == SECRET_TOKEN
        with pytest.raises(
            ValueError,
            match=re.escape(
                f"Couldn't load the certificate from {PATH_SETTING}: the file {certificate.missing} doesn't exist"
            ),
        ):
            await tokens.get_sharepoint_token(SCOPE, "file-tenant")
        assert msal.requested_scopes() == [PUBLIC.bot_scope]

    async def test_reads_client_certificate_path_from_the_environment(
        self, msal: Msal, certificate: Certificate, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("CLIENT_ID", "env-client-id")
        monkeypatch.setenv("CLIENT_SECRET", "env-secret")
        monkeypatch.setenv("CLIENT_CERTIFICATE_PATH", certificate.path("key_then_certificate"))
        tokens = App()._token_manager

        assert str(await tokens.get_bot_token()) == SECRET_TOKEN
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == CERTIFICATE_TOKEN
        assert [client.client_id for client in msal.clients_of("certificate")] == ["env-client-id"]
        assert [client.client_credential for client in msal.clients_of("secret")] == ["env-secret"]

    async def test_keeps_using_the_secret_for_agentic_tokens_when_a_certificate_is_also_set(
        self, msal: Msal, certificate: Certificate
    ):
        tokens = create_app(
            client_secret="secret", client_certificate_path=certificate.path("key_then_certificate")
        )._token_manager

        token = await tokens.get_agentic_app_token("target-scope", "agentic-app-id", "agentic-tenant")

        assert str(token) == ASSERTION_TOKEN
        [agentic_client] = msal.clients_of("assertion")
        agentic_client.client_credential["client_assertion"]({})
        [secret_client] = msal.clients_of("secret")
        assert secret_client.requests == [([TOKEN_EXCHANGE_SCOPE], {"fmi_path": "agentic-app-id"})]
        assert msal.clients_of("certificate") == []

    async def test_keeps_using_the_secret_for_agentic_user_tokens_when_a_certificate_is_also_set(
        self, msal: Msal, certificate: Certificate
    ):
        tokens = create_app(
            client_secret="secret", client_certificate_path=certificate.path("key_then_certificate")
        )._token_manager

        token = await tokens.get_agentic_user_token(
            "target-scope", "agentic-app-id", "agentic-user-id", "agentic-tenant"
        )

        assert str(token) == AGENTIC_USER_TOKEN
        [agentic_client] = msal.clients_of("assertion")
        assert agentic_client.client_id == "agentic-app-id"
        assert agentic_client.requests == [([TOKEN_EXCHANGE_SCOPE], {})]
        assert agentic_client.user_requests == [
            (
                ["target-scope"],
                {
                    "assertion": ASSERTION_TOKEN,
                    "user_object_id": "agentic-user-id",
                    "username": None,
                    "data": {"requested_token_use": "on_behalf_of"},
                },
            )
        ]
        agentic_client.client_credential["client_assertion"]({})
        [secret_client] = msal.clients_of("secret")
        assert secret_client.requests == [([TOKEN_EXCHANGE_SCOPE], {"fmi_path": "agentic-app-id"})]
        assert msal.clients_of("certificate") == []


class TestWithoutAClientSecret:
    async def test_uses_the_certificate_only_for_sharepoint_and_the_bots_own_managed_identity_for_every_other_token(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture
    ):
        """As in the release, a bot with no other credential gets its tokens from its own managed identity."""
        tokens = create_app(client_certificate_path=certificate.path("key_then_certificate"))._token_manager

        assert str(await tokens.get_bot_token()) == MANAGED_IDENTITY_TOKEN
        assert str(await tokens.get_graph_token()) == MANAGED_IDENTITY_TOKEN
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == CERTIFICATE_TOKEN
        assert msal.clients_of("secret") == []
        assert msal.requested_scopes("certificate") == [SCOPE]
        [managed_identity_client] = msal.managed_identity_clients
        assert managed_identity_client.managed_identity == {"ManagedIdentityIdType": "ClientId", "Id": CLIENT_ID}

        assert token_manager_logs(caplog) == [
            ("INFO", f"Using {certificate.described} for file downloads."),
        ]

    async def test_still_requires_a_client_secret_for_agentic_tokens_when_only_a_certificate_is_set(
        self, certificate: Certificate
    ):
        tokens = create_app(client_certificate_path=certificate.path("key_then_certificate"))._token_manager

        with pytest.raises(ValueError, match="Agentic app tokens require ClientCredentials"):
            await tokens.get_agentic_app_token("target-scope", "agentic-app-id", "agentic-tenant")

    async def test_still_requires_a_client_secret_for_agentic_user_tokens_when_only_a_certificate_is_set(
        self, msal: Msal, certificate: Certificate
    ):
        tokens = create_app(client_certificate_path=certificate.path("key_then_certificate"))._token_manager

        with pytest.raises(ValueError, match="Agentic user tokens require ClientCredentials"):
            await tokens.get_agentic_user_token("target-scope", "agentic-app-id", "agentic-user-id", "agentic-tenant")
        assert msal.clients == []

    @pytest.mark.parametrize(
        "options,expected",
        [
            ({}, MANAGED_IDENTITY_TOKEN),
            ({"managed_identity_client_id": "system"}, ASSERTION_TOKEN),
            ({"managed_identity_client_id": "managed-identity-client-id"}, ASSERTION_TOKEN),
            ({"token": lambda scope, tenant_id: FUNCTION_TOKEN}, FUNCTION_TOKEN),
        ],
        ids=[
            "a managed identity",
            "a system-assigned federated identity credential",
            "a user-assigned federated identity credential",
            "a token function",
        ],
    )
    async def test_uses_the_same_credential_for_sharepoint_as_for_every_other_token(
        self, caplog: pytest.LogCaptureFixture, options: dict[str, Any], expected: str
    ):
        tokens = create_app(**options)._token_manager

        assert str(await tokens.get_bot_token()) == expected
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == expected
        assert logged(caplog, logging.ERROR) == []

    async def test_returns_no_sharepoint_token_and_logs_nothing_when_no_credentials_are_set(
        self, msal: Msal, caplog: pytest.LogCaptureFixture
    ):
        tokens = App(tenant_id="test-tenant-id")._token_manager

        assert await tokens.get_sharepoint_token(SCOPE, "file-tenant") is None
        assert msal.clients == []
        assert logged(caplog, logging.ERROR) == []
        assert logged(caplog, logging.WARNING) == []


class TestASharePointTokenIssuedForAClientSecret:
    @pytest.mark.parametrize("claim", ["appidacr", "azpacr"])
    async def test_isnt_returned_and_warns_once_with_no_download_failure_warning_when_its_claim_says_so(
        self, caplog: pytest.LogCaptureFixture, claim: str
    ):
        issued = fake_jwt(**{claim: "1"})
        tokens = create_app(token=lambda scope, tenant_id: issued)._token_manager

        with pytest.raises(ClientSecretSharePointTokenError):
            await tokens.get_sharepoint_token(SCOPE, "file-tenant")
        with pytest.raises(ClientSecretSharePointTokenError):
            await tokens.get_sharepoint_token(SCOPE, "file-tenant")

        assert logged(caplog, logging.WARNING) == [CLIENT_SECRET_SHAREPOINT_TOKEN]
        assert logged(caplog, logging.ERROR) == []

    @pytest.mark.parametrize(
        "issued",
        [fake_jwt(appidacr="2"), fake_jwt(), OpaqueToken()],
        ids=["a certificate-issued token", "a token without either claim", "a token whose value isn't a JWT"],
    )
    async def test_causes_no_warning(self, caplog: pytest.LogCaptureFixture, issued: Any):
        tokens = create_app(token=lambda scope, tenant_id: issued)._token_manager

        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == str(issued)
        assert logged(caplog, logging.WARNING) == []


class TestTheCertificateFile:
    @pytest.mark.parametrize(
        "file",
        ["certificate_then_key", "pkcs1_key", "crlf"],
        ids=["the certificate before the key", "a PKCS#1 key", "Windows line endings"],
    )
    async def test_is_read_with(self, msal: Msal, certificate: Certificate, file: str):
        tokens = create_app(client_certificate_path=certificate.path(file))._token_manager

        await tokens.get_sharepoint_token(SCOPE, "file-tenant")

        [certificate_client] = msal.clients_of("certificate")
        assert certificate_client.client_credential == {
            "private_key": certificate.private_key,
            "thumbprint": certificate.thumbprint,
        }

    @pytest.mark.parametrize(
        "file,reason",
        [
            ("key_only", "the file has no certificate"),
            ("certificate_only", "the file has no private key"),
            (
                "encrypted_key",
                "the private key is encrypted. Set client_certificate_password (CLIENT_CERTIFICATE_PASSWORD)",
            ),
            ("other_key", "none of the certificates in the file matches the private key"),
        ],
        ids=[
            "has no certificate",
            "has no private key",
            "has an encrypted private key",
            "has a private key from another certificate",
        ],
    )
    async def test_is_rejected_without_its_contents_in_the_error_when_it(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture, file: str, reason: str
    ):
        tokens = create_app(client_certificate_path=certificate.path(file))._token_manager

        with pytest.raises(ValueError) as raised:
            await tokens.get_sharepoint_token(SCOPE, "file-tenant")

        message = f"Couldn't load the certificate from {PATH_SETTING}: {reason}"
        assert str(raised.value) == message
        assert "-----BEGIN" not in str(raised.value)
        assert "-----BEGIN" not in str(raised.value.__cause__)
        assert logged(caplog, logging.ERROR) == [f"{message}. {DOWNLOADS_WONT_GET_TOKENS}"]
        assert msal.clients == []

    async def test_is_read_once_and_a_client_is_made_once_per_tenant(
        self, msal: Msal, certificate: Certificate, tmp_path: Path
    ):
        path = tmp_path / "read-once.pem"
        path.write_bytes(certificate.files["key_then_certificate"].read_bytes())
        tokens = create_app(client_certificate_path=str(path))._token_manager

        await tokens.get_sharepoint_token(SCOPE, "file-tenant")
        path.unlink()
        await tokens.get_sharepoint_token(SCOPE, "file-tenant")
        await tokens.get_sharepoint_token(SCOPE, "other-tenant")

        assert [client.authority for client in msal.clients_of("certificate")] == [
            "https://login.microsoftonline.com/file-tenant",
            "https://login.microsoftonline.com/other-tenant",
        ]


class TestTheCredentials:
    """
    Which credential the bot's tokens use and which SharePoint's use, for every kind of configuration. The bot's
    tokens use the release's credential. SharePoint's use the first that's set of managed_identity_client_id, the
    certificate, the token function, then the bot's credential unless it's a client secret. A certificate is only
    for file downloads.
    """

    @pytest.mark.parametrize(
        "options,certificate_setting,main,main_token,sharepoint,sharepoint_token",
        [
            pytest.param({"client_secret": "secret"}, None, A_CLIENT_SECRET, SECRET_TOKEN, None, None, id="secret"),
            pytest.param(
                {"client_secret": "secret"},
                "path",
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                THE_CERTIFICATE,
                CERTIFICATE_TOKEN,
                id="secret + certificate",
            ),
            pytest.param(
                {"client_secret": "secret", "token": function_token},
                None,
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                THE_TOKEN_FUNCTION,
                FUNCTION_TOKEN,
                id="secret + token",
            ),
            pytest.param(
                {"client_secret": "secret", "managed_identity_client_id": "managed-identity-client-id"},
                None,
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                A_USER_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="secret + managed identity id (FIC)",
            ),
            pytest.param(
                {"client_secret": "secret", "managed_identity_client_id": "system"},
                None,
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                A_SYSTEM_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="secret + managed identity id (system)",
            ),
            pytest.param(
                {"client_secret": "secret", "managed_identity_client_id": CLIENT_ID},
                None,
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                id="secret + managed identity id (the bot's own)",
            ),
            pytest.param(
                {"client_secret": "secret", "managed_identity_client_id": "system"},
                "path",
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                A_SYSTEM_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="secret + managed identity id (system) + certificate",
            ),
            pytest.param(
                {"client_secret": "secret", "token": function_token},
                "path",
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                THE_CERTIFICATE,
                CERTIFICATE_TOKEN,
                id="secret + token + certificate",
            ),
            pytest.param(
                {"client_secret": "secret", "token": function_token, "managed_identity_client_id": "system"},
                None,
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                A_SYSTEM_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="secret + token + managed identity id (system)",
            ),
            pytest.param(
                {
                    "client_secret": "secret",
                    "token": function_token,
                    "managed_identity_client_id": "managed-identity-client-id",
                },
                None,
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                A_USER_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="secret + token + managed identity id (FIC)",
            ),
            pytest.param(
                {"client_secret": "secret", "token": function_token, "managed_identity_client_id": "system"},
                "path",
                A_CLIENT_SECRET,
                SECRET_TOKEN,
                A_SYSTEM_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="secret + token + managed identity id (system) + certificate",
            ),
            pytest.param(
                {},
                "path",
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                THE_CERTIFICATE,
                CERTIFICATE_TOKEN,
                id="certificate",
            ),
            pytest.param(
                {"token": function_token},
                None,
                THE_TOKEN_FUNCTION,
                FUNCTION_TOKEN,
                THE_TOKEN_FUNCTION,
                FUNCTION_TOKEN,
                id="token",
            ),
            pytest.param(
                {"token": function_token},
                "path",
                THE_TOKEN_FUNCTION,
                FUNCTION_TOKEN,
                THE_CERTIFICATE,
                CERTIFICATE_TOKEN,
                id="token + certificate",
            ),
            pytest.param(
                {"token": function_token, "managed_identity_client_id": "system"},
                None,
                THE_TOKEN_FUNCTION,
                FUNCTION_TOKEN,
                A_SYSTEM_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="token + managed identity id (system)",
            ),
            pytest.param(
                {"token": function_token, "managed_identity_client_id": "managed-identity-client-id"},
                None,
                THE_TOKEN_FUNCTION,
                FUNCTION_TOKEN,
                A_USER_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="token + managed identity id (FIC)",
            ),
            pytest.param(
                {"token": function_token, "managed_identity_client_id": CLIENT_ID},
                None,
                THE_TOKEN_FUNCTION,
                FUNCTION_TOKEN,
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                id="token + managed identity id (the bot's own)",
            ),
            pytest.param(
                {"managed_identity_client_id": CLIENT_ID},
                None,
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                id="managed identity id (the bot's own)",
            ),
            pytest.param(
                {"managed_identity_client_id": CLIENT_ID},
                "path",
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                id="managed identity id (the bot's own) + certificate",
            ),
            pytest.param(
                {"managed_identity_client_id": "managed-identity-client-id"},
                None,
                A_USER_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                A_USER_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="managed identity id (FIC)",
            ),
            pytest.param(
                {"managed_identity_client_id": "managed-identity-client-id"},
                "path",
                A_USER_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                A_USER_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="managed identity id (FIC) + certificate",
            ),
            pytest.param(
                {"managed_identity_client_id": "system"},
                None,
                A_SYSTEM_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                A_SYSTEM_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="managed identity id (system)",
            ),
            pytest.param(
                {"managed_identity_client_id": "system"},
                "path",
                A_SYSTEM_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                A_SYSTEM_ASSIGNED_FIC,
                ASSERTION_TOKEN,
                id="managed identity id (system) + certificate",
            ),
            pytest.param(
                {},
                None,
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                id="client id only",
            ),
            pytest.param(
                {},
                "base64",
                THE_BOTS_MANAGED_IDENTITY,
                MANAGED_IDENTITY_TOKEN,
                THE_BASE64_CERTIFICATE,
                CERTIFICATE_TOKEN,
                id="client id only + base64 certificate",
            ),
        ],
    )
    async def test_for(
        self,
        msal: Msal,
        certificate: Certificate,
        caplog: pytest.LogCaptureFixture,
        options: dict[str, Any],
        certificate_setting: Optional[str],
        main: str,
        main_token: str,
        sharepoint: Optional[str],
        sharepoint_token: Optional[str],
    ):
        caplog.set_level(logging.DEBUG, logger=APP_LOGGER)
        tokens = create_app(**options, **certificate.settings(certificate_setting))._token_manager

        if sharepoint is None:
            assert token_manager_logs(caplog) == [("WARNING", NO_SHAREPOINT_CREDENTIAL)]
        else:
            assert token_manager_logs(caplog) == [("INFO", f"Using {certificate.name(sharepoint)} for file downloads.")]
        release_line = RELEASE_DEBUG_LINE[main]
        assert release_credential_logs(caplog) == ([] if release_line is None else [release_line])
        assert msal.clients == []
        assert msal.managed_identity_clients == []

        assert str(await tokens.get_bot_token()) == main_token
        token = await tokens.get_sharepoint_token(SCOPE, "file-tenant")
        assert (None if token is None else str(token)) == sharepoint_token


class TestGetAppToken:
    """get_app_token returns what the release returns. All it adds is a warning and a count."""

    async def test_returns_the_main_credentials_token_for_every_scope_and_tenant_and_never_uses_the_certificate(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture
    ):
        tokens = create_app(client_secret="secret", **certificate.settings("path"))._token_manager
        caplog.clear()

        assert str(await tokens.get_app_token(SCOPE)) == SECRET_TOKEN
        assert str(await tokens.get_app_token(SHAREPOINT_APP_ID_SCOPE, "other-tenant")) == SECRET_TOKEN
        assert str(await tokens.get_app_token(PUBLIC.graph_scope)) == SECRET_TOKEN
        assert str(await tokens.get_app_token(PUBLIC.bot_scope, "other-tenant")) == SECRET_TOKEN

        assert [
            (client.authority, [scopes[0] for scopes, _ in client.requests]) for client in msal.clients_of("secret")
        ] == [
            ("https://login.microsoftonline.com/test-tenant-id", [SCOPE, PUBLIC.graph_scope]),
            ("https://login.microsoftonline.com/other-tenant", [SHAREPOINT_APP_ID_SCOPE, PUBLIC.bot_scope]),
        ]
        assert msal.clients_of("certificate") == []
        # The secret's token is issued for a client secret, so the first SharePoint scope gets the one warning.
        assert token_manager_logs(caplog) == [("WARNING", APP_TOKEN_CLIENT_SECRET_SHAREPOINT)]

    @pytest.mark.parametrize(
        "other",
        [
            lambda token, provider: {"token": token},
            lambda token, provider: {"token": provider},
            lambda token, provider: {"managed_identity_client_id": "system"},
            lambda token, provider: {"managed_identity_client_id": CLIENT_ID},
        ],
        ids=[
            "a token function",
            "a token provider object",
            "a federated identity credential",
            "the bot's own managed identity",
        ],
    )
    async def test_returns_the_secrets_token_for_sharepoint_scopes_and_never_asks_the_credential_set_next_to_it(
        self, msal: Msal, other: Any
    ):
        calls: list[tuple[Any, Optional[str]]] = []

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            calls.append((scope, tenant_id))
            return FUNCTION_TOKEN

        provider = RecordingTokenProvider()
        tokens = create_app(client_secret="secret", **other(token, provider))._token_manager

        assert str(await tokens.get_app_token(SCOPE, "file-tenant")) == SECRET_TOKEN
        assert str(await tokens.get_app_token(PUBLIC.bot_scope, "file-tenant")) == SECRET_TOKEN

        assert msal.requested_scopes() == [SCOPE, PUBLIC.bot_scope]
        assert calls == []
        assert provider.calls == []
        assert msal.clients_of("assertion") == []
        assert msal.managed_identity_clients == []

    @pytest.mark.parametrize(
        "options,certificate_setting,expected",
        [
            ({}, "path", MANAGED_IDENTITY_TOKEN),
            ({"token": function_token}, None, FUNCTION_TOKEN),
            ({"token": lambda scope, tenant_id: None}, None, None),
            ({"managed_identity_client_id": "system"}, None, ASSERTION_TOKEN),
            ({}, None, MANAGED_IDENTITY_TOKEN),
        ],
        ids=[
            "a certificate, so the bot's own managed identity, as in the release",
            "a token function",
            "a token function that returns nothing",
            "a federated identity credential",
            "the bot's own managed identity",
        ],
    )
    async def test_uses_the_main_credential_for_every_scope_when_the_only_credential_is(
        self,
        msal: Msal,
        certificate: Certificate,
        caplog: pytest.LogCaptureFixture,
        options: dict[str, Any],
        certificate_setting: Optional[str],
        expected: Optional[str],
    ):
        tokens = create_app(**options, **certificate.settings(certificate_setting))._token_manager
        caplog.clear()

        for scope in (SCOPE, PUBLIC.bot_scope):
            token = await tokens.get_app_token(scope)
            assert (None if token is None else str(token)) == expected
        assert msal.clients_of("certificate") == []
        assert token_manager_logs(caplog) == []

    async def test_lets_the_main_credentials_error_through_without_a_warning_as_in_the_release(
        self, caplog: pytest.LogCaptureFixture
    ):
        tokens = create_app(token=failing_token)._token_manager
        caplog.clear()

        with pytest.raises(RuntimeError, match="the token service is down"):
            await tokens.get_app_token(SCOPE)
        assert token_manager_logs(caplog) == []

    @pytest.mark.parametrize("claim", ["appidacr", "azpacr"])
    async def test_returns_a_secret_issued_token_for_a_sharepoint_scope_warns_once_and_counts_each_one(
        self, msal: Msal, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, claim: str
    ):
        issued = fake_jwt(**{claim: "1"})
        msal.tokens["secret"] = issued
        count = Mock()
        monkeypatch.setattr("microsoft_teams.apps.token_manager.record_app_token_client_secret_sharepoint", count)
        tokens = create_app(client_secret="secret")._token_manager
        caplog.clear()

        for scope in (SCOPE, SCOPE, SHAREPOINT_APP_ID_SCOPE, PUBLIC.bot_scope, PUBLIC.graph_scope):
            assert str(await tokens.get_app_token(scope)) == issued

        assert token_manager_logs(caplog) == [("WARNING", APP_TOKEN_CLIENT_SECRET_SHAREPOINT)]
        assert count.call_count == 3

    @pytest.mark.parametrize(
        "issued",
        [fake_jwt(appidacr="2"), fake_jwt(), OpaqueToken()],
        ids=["a certificate-issued token", "a token without either claim", "a token whose value isn't a JWT"],
    )
    async def test_neither_warns_nor_counts(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, issued: Any
    ):
        count = Mock()
        monkeypatch.setattr("microsoft_teams.apps.token_manager.record_app_token_client_secret_sharepoint", count)
        tokens = create_app(token=lambda scope, tenant_id: issued)._token_manager
        caplog.clear()

        assert str(await tokens.get_app_token(SCOPE)) == str(issued)
        assert token_manager_logs(caplog) == []
        count.assert_not_called()

    async def test_adds_no_token_request_certificate_load_or_token_function_call(
        self, msal: Msal, certificate: Certificate, monkeypatch: pytest.MonkeyPatch
    ):
        calls: list[tuple[Any, Optional[str]]] = []

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            calls.append((scope, tenant_id))
            return FUNCTION_TOKEN

        tokens = create_app(
            client_secret="secret",
            # Missing, so a load is never kept and any later attempt would show up.
            client_certificate_path=str(certificate.missing),
            token=token,
        )._token_manager
        load = Mock(wraps=load_certificate)
        monkeypatch.setattr("microsoft_teams.apps.token_manager.load_certificate", load)

        await tokens.get_app_token(SCOPE)
        await tokens.get_app_token(SHAREPOINT_APP_ID_SCOPE, "other-tenant")

        assert msal.requested_scopes() == [SCOPE, SHAREPOINT_APP_ID_SCOPE]
        load.assert_not_called()
        assert calls == []
        assert msal.clients_of("certificate") == []
        assert msal.managed_identity_clients == []

        # The spy does see a load: the download helper tries the missing certificate again.
        with pytest.raises(ValueError, match=re.escape(str(certificate.missing))):
            await tokens.get_sharepoint_token(SCOPE, "file-tenant")
        load.assert_called_once()

    async def test_adds_no_federated_identity_credential_client(
        self, msal: Msal, certificate: Certificate, monkeypatch: pytest.MonkeyPatch
    ):
        calls: list[tuple[Any, Optional[str]]] = []

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            calls.append((scope, tenant_id))
            return FUNCTION_TOKEN

        tokens = create_app(
            client_secret="secret",
            client_certificate_path=str(certificate.missing),
            token=token,
            managed_identity_client_id="system",
        )._token_manager
        load = Mock(wraps=load_certificate)
        monkeypatch.setattr("microsoft_teams.apps.token_manager.load_certificate", load)

        await tokens.get_app_token(SCOPE)
        await tokens.get_app_token(SHAREPOINT_APP_ID_SCOPE, "other-tenant")

        assert msal.requested_scopes() == [SCOPE, SHAREPOINT_APP_ID_SCOPE]
        assert msal.clients_of("assertion") == []
        assert msal.managed_identity_clients == []
        assert calls == []

        # The download helper does make one, and still never loads the certificate.
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == ASSERTION_TOKEN
        assert len(msal.clients_of("assertion")) == 1
        load.assert_not_called()
        assert calls == []

    async def test_still_returns_the_token_when_counting_it_throws(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(
            "microsoft_teams.apps.token_manager.record_app_token_client_secret_sharepoint",
            Mock(side_effect=RuntimeError("the exporter failed")),
        )
        tokens = create_app(client_secret="secret")._token_manager

        assert str(await tokens.get_app_token(SCOPE)) == SECRET_TOKEN

    async def test_is_reached_through_the_apps_token_provider_while_the_certificate_goes_to_the_download_helper(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture
    ):
        app = create_app(client_secret="secret", **certificate.settings("path"))

        assert token_manager_logs(caplog) == [("INFO", f"Using {certificate.described} for file downloads.")]
        assert str(await app.token_provider.get_app_token(SCOPE, "file-tenant")) == SECRET_TOKEN
        assert str(await app.token_provider.get_app_token()) == SECRET_TOKEN
        assert msal.requested_scopes("secret") == [SCOPE, PUBLIC.bot_scope]
        assert msal.clients_of("certificate") == []

        assert str(await app._token_manager.get_sharepoint_token(SCOPE, "file-tenant")) == CERTIFICATE_TOKEN
        [certificate_client] = msal.clients_of("certificate")
        assert certificate_client.client_credential == {
            "private_key": certificate.private_key,
            "thumbprint": certificate.thumbprint,
        }

    async def test_never_returns_the_download_helpers_token_from_a_shared_cache(
        self, msal: Msal, certificate: Certificate
    ):
        """
        Each MSAL client keeps its tokens in its own cache unless it's given one. The helper's certificate client
        and get_app_token's secret client are separate, and neither is given a cache, so neither sees the other's
        tokens.
        """
        tokens = create_app(client_secret="secret", **certificate.settings("path"))._token_manager

        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == CERTIFICATE_TOKEN
        assert str(await tokens.get_app_token(SCOPE, "file-tenant")) == SECRET_TOKEN

        [certificate_client] = msal.clients_of("certificate")
        [secret_client] = msal.clients_of("secret")
        assert certificate_client is not secret_client
        assert "token_cache" not in certificate_client.options
        assert "token_cache" not in secret_client.options

    @pytest.mark.parametrize(
        "scope",
        [
            None,
            PUBLIC.bot_scope,
            PUBLIC.graph_scope,
            "api://other-app/.default",
            "https://contoso.sharepoint.com.evil.com/.default",
        ],
    )
    async def test_gets_every_other_scope_with_the_main_credential(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture, scope: Optional[str]
    ):
        app = create_app(client_secret="secret", client_certificate_path=certificate.path("key_then_certificate"))
        caplog.clear()

        assert str(await app.token_provider.get_app_token(scope)) == SECRET_TOKEN

        assert msal.requested_scopes("secret") == [scope or PUBLIC.bot_scope]
        assert msal.clients_of("certificate") == []
        assert token_manager_logs(caplog) == []

    @pytest.mark.parametrize(
        "certificate_file",
        ["key_then_certificate", "missing", None],
        ids=["a certificate", "a certificate that fails to load", "no SharePoint credential"],
    )
    async def test_never_calls_the_agentic_token_methods(
        self, certificate: Certificate, monkeypatch: pytest.MonkeyPatch, certificate_file: Optional[str]
    ):
        options: dict[str, Any] = {"client_secret": "secret"}
        if certificate_file == "missing":
            options["client_certificate_path"] = str(certificate.missing)
        elif certificate_file:
            options["client_certificate_path"] = certificate.path(certificate_file)
        app = create_app(**options)
        agentic = {
            "get_agentic_user_token": AsyncMock(),
            "get_agentic_app_token": AsyncMock(),
            "_acquire_agentic_app_token": AsyncMock(),
            "_get_agentic_app_client": Mock(),
        }
        for name, method in agentic.items():
            monkeypatch.setattr(app._token_manager, name, method)

        await app.token_provider.get_app_token(SCOPE, "file-tenant")
        await app.token_provider.get_app_token(PUBLIC.graph_scope)

        for method in agentic.values():
            method.assert_not_called()

    async def test_gives_the_apps_own_bot_and_graph_tokens_from_the_main_credential(
        self, msal: Msal, certificate: Certificate
    ):
        app = create_app(client_secret="secret", client_certificate_path=certificate.path("key_then_certificate"))

        assert str(await app._get_bot_token()) == SECRET_TOKEN
        assert str(await app._get_graph_token("file-tenant")) == SECRET_TOKEN
        assert msal.requested_scopes("secret") == [PUBLIC.bot_scope, PUBLIC.graph_scope]
        assert msal.clients_of("certificate") == []


class TestADownloadThatGetsNoSharePointToken:
    """Without a token, only a pre-authorized URL is fetched, so get_sharepoint_token logs the first failure."""

    async def test_warns_once_and_raises_the_error_each_time(self, caplog: pytest.LogCaptureFixture):
        failure = RuntimeError("the token service is down")

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            raise failure

        tokens = create_app(client_secret="secret", token=token)._token_manager
        caplog.clear()

        for _ in range(2):
            with pytest.raises(RuntimeError) as raised:
                await tokens.get_sharepoint_token(SCOPE, "file-tenant")
            assert raised.value is failure

        assert token_manager_logs(caplog) == [
            ("WARNING", download_failed(THE_TOKEN_FUNCTION, "the token service is down"))
        ]

    async def test_warns_once_and_raises_each_time_when_the_token_function_returns_a_string_that_isnt_a_jwt(
        self, caplog: pytest.LogCaptureFixture
    ):
        tokens = create_app(token=lambda scope, tenant_id: "opaque-token")._token_manager
        caplog.clear()

        errors: list[str] = []
        for _ in range(2):
            with pytest.raises(jwt.DecodeError) as raised:
                await tokens.get_sharepoint_token(SCOPE, "file-tenant")
            errors.append(str(raised.value))

        assert token_manager_logs(caplog) == [("WARNING", download_failed(THE_TOKEN_FUNCTION, errors[0]))]

    async def test_warns_once_when_the_certificate_fails_to_load(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture
    ):
        tokens = create_app(client_secret="secret", client_certificate_path=str(certificate.missing))._token_manager
        caplog.clear()

        errors: list[str] = []
        for _ in range(2):
            with pytest.raises(ValueError) as raised:
                await tokens.get_sharepoint_token(SCOPE, "file-tenant")
            errors.append(str(raised.value))

        reason = f"Couldn't load the certificate from {PATH_SETTING}: the file {certificate.missing} doesn't exist"
        assert errors == [reason, reason]
        assert token_manager_logs(caplog) == [
            ("WARNING", download_failed(f"the certificate from {PATH_SETTING}", reason))
        ]
        assert msal.clients == []

    @pytest.mark.parametrize(
        "token",
        [lambda scope, tenant_id: None, NoTokenProvider()],
        ids=["a token function", "a token provider object"],
    )
    async def test_warns_once_when_no_token_is_returned_by(self, caplog: pytest.LogCaptureFixture, token: Any):
        tokens = create_app(client_secret="secret", token=token)._token_manager
        caplog.clear()

        assert await tokens.get_sharepoint_token(SCOPE, "file-tenant") is None
        assert await tokens.get_sharepoint_token(SCOPE, "file-tenant") is None

        assert token_manager_logs(caplog) == [("WARNING", download_failed(THE_TOKEN_FUNCTION, "no token was returned"))]

    @pytest.mark.parametrize(
        "options",
        [{"client_id": CLIENT_ID, "client_secret": "secret"}, {}],
        ids=["only a client secret", "no credentials"],
    )
    async def test_is_not_logged_with(self, msal: Msal, caplog: pytest.LogCaptureFixture, options: dict[str, Any]):
        tokens = App(tenant_id="test-tenant-id", **options)._token_manager
        caplog.clear()

        assert await tokens.get_sharepoint_token(SCOPE, "file-tenant") is None
        assert await tokens.get_sharepoint_token(SCOPE, "other-tenant") is None

        assert token_manager_logs(caplog) == []
        assert msal.clients == []

    @pytest.mark.parametrize("download_first", [True, False], ids=["a download first", "get_app_token first"])
    async def test_is_kept_apart_from_get_app_token_which_never_asks_the_failing_credential(
        self, caplog: pytest.LogCaptureFixture, download_first: bool
    ):
        calls: list[Any] = []

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            calls.append(scope)
            raise RuntimeError("the token service is down")

        app = create_app(client_secret="secret", token=token)
        caplog.clear()

        async def download() -> None:
            with pytest.raises(RuntimeError):
                await app._token_manager.get_sharepoint_token(SCOPE, "file-tenant")

        async def get_app_token() -> None:
            assert str(await app.token_provider.get_app_token(SCOPE, "file-tenant")) == SECRET_TOKEN

        first, second = (download, get_app_token) if download_first else (get_app_token, download)
        for step in (first, second, first, second):
            await step()

        assert calls == [SCOPE, SCOPE]
        download_warning = ("WARNING", download_failed(THE_TOKEN_FUNCTION, "the token service is down"))
        app_token_warning = ("WARNING", APP_TOKEN_CLIENT_SECRET_SHAREPOINT)
        assert token_manager_logs(caplog) == (
            [download_warning, app_token_warning] if download_first else [app_token_warning, download_warning]
        )


class TestAFailedTokenRequest:
    """What's logged and raised when MSAL returns an error instead of a token."""

    @pytest.mark.parametrize(
        "options,certificate_setting,kind,sharepoint",
        [
            pytest.param({}, "path", "certificate", THE_CERTIFICATE, id="a certificate"),
            pytest.param(
                {"managed_identity_client_id": "managed-identity-client-id"},
                None,
                "assertion",
                A_USER_ASSIGNED_FIC,
                id="a federated identity credential",
            ),
            pytest.param(
                {"managed_identity_client_id": CLIENT_ID},
                None,
                "managed-identity",
                THE_BOTS_MANAGED_IDENTITY,
                id="the bot's managed identity",
            ),
        ],
    )
    async def test_for_sharepoint_logs_no_error_and_gives_the_error_and_its_description_in_the_warning(
        self,
        msal: Msal,
        certificate: Certificate,
        caplog: pytest.LogCaptureFixture,
        options: dict[str, Any],
        certificate_setting: Optional[str],
        kind: str,
        sharepoint: str,
    ):
        caplog.set_level(logging.DEBUG, logger=TOKEN_MANAGER_LOGGER)
        app = create_app(client_secret="secret", **options, **certificate.settings(certificate_setting))
        msal.failures[kind] = INVALID_CLIENT
        caplog.clear()

        with pytest.raises(ValueError) as raised:
            await app._token_manager.get_sharepoint_token(SCOPE, "file-tenant")

        reason = f"invalid_client: {INVALID_CLIENT_DESCRIPTION}"
        assert str(raised.value) == reason
        assert token_manager_logs(caplog) == [("WARNING", download_failed(certificate.name(sharepoint), reason))]
        assert logged(caplog, logging.ERROR) == []
        [debug] = [
            message
            for message in logged(caplog, logging.DEBUG)
            if message.startswith("Couldn't get a SharePoint token: ")
        ]
        assert INVALID_CLIENT_DESCRIPTION in debug

        # The bot's other tokens still come from the secret.
        assert str(await app.token_provider.get_app_token(SCOPE, "file-tenant")) == SECRET_TOKEN

    @pytest.mark.parametrize(
        "options,kind,main,prefix",
        [
            pytest.param(
                {"managed_identity_client_id": "managed-identity-client-id"},
                "assertion",
                A_USER_ASSIGNED_FIC,
                "FIC Step 2 failed: ",
                id="a federated identity credential",
            ),
            pytest.param({}, "managed-identity", THE_BOTS_MANAGED_IDENTITY, "", id="the bot's managed identity"),
        ],
    )
    async def test_for_the_bots_tokens_still_logs_both_errors_and_raises_the_error(
        self,
        msal: Msal,
        caplog: pytest.LogCaptureFixture,
        options: dict[str, Any],
        kind: str,
        main: str,
        prefix: str,
    ):
        tokens = create_app(**options)._token_manager
        msal.failures[kind] = INVALID_CLIENT
        caplog.clear()

        with pytest.raises(ValueError) as raised:
            await tokens.get_bot_token()

        assert str(raised.value) == "invalid_client"
        assert token_manager_logs(caplog) == [
            ("ERROR", f"{prefix}Could not acquire access token"),
            ("ERROR", INVALID_CLIENT_DESCRIPTION),
        ]

        # A download with the same credential logs only its one warning.
        caplog.clear()
        with pytest.raises(ValueError) as raised:
            await tokens.get_sharepoint_token(SCOPE, "file-tenant")

        reason = f"invalid_client: {INVALID_CLIENT_DESCRIPTION}"
        assert str(raised.value) == reason
        assert token_manager_logs(caplog) == [("WARNING", download_failed(main, reason))]

    async def test_for_sharepoint_raises_an_exception_msal_returns_as_its_error_as_it_is(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture
    ):
        tokens = create_app(**certificate.settings("path"))._token_manager
        failure = RuntimeError("the token endpoint couldn't be reached")
        msal.failures["certificate"] = {"error": failure}
        caplog.clear()

        with pytest.raises(RuntimeError) as raised:
            await tokens.get_sharepoint_token(SCOPE, "file-tenant")

        assert raised.value is failure
        assert token_manager_logs(caplog) == [("WARNING", download_failed(certificate.described, str(failure)))]

    @pytest.mark.parametrize(
        "options,certificate_setting,kind",
        [
            pytest.param({}, "path", "certificate", id="a certificate"),
            pytest.param(
                {"managed_identity_client_id": "managed-identity-client-id"},
                None,
                "assertion",
                id="a federated identity credential",
            ),
            pytest.param(
                {"managed_identity_client_id": CLIENT_ID},
                None,
                "managed-identity",
                id="the bot's managed identity",
            ),
        ],
    )
    async def test_for_sharepoint_logs_the_error_and_ids_but_no_token_the_failure_carries(
        self,
        msal: Msal,
        certificate: Certificate,
        caplog: pytest.LogCaptureFixture,
        options: dict[str, Any],
        certificate_setting: Optional[str],
        kind: str,
    ):
        caplog.set_level(logging.DEBUG)
        app = create_app(client_secret=A_CLIENT_SECRET_VALUE, **options, **certificate.settings(certificate_setting))
        msal.failures[kind] = FAILURE_WITH_TOKENS

        with pytest.raises(ValueError):
            await app._token_manager.get_sharepoint_token(SCOPE, "file-tenant")

        [debug] = [
            message
            for message in logged(caplog, logging.DEBUG)
            if message.startswith("Couldn't get a SharePoint token: ")
        ]
        assert "invalid_client" in debug
        assert "a-trace-id" in debug
        assert_no_token_or_secret_logged(caplog)


def assert_no_token_or_secret_logged(caplog: pytest.LogCaptureFixture) -> None:
    for value in (REFRESH_TOKEN, ID_TOKEN, ID_TOKEN_USER, MANAGED_IDENTITY_ASSERTION, A_CLIENT_SECRET_VALUE):
        assert value not in caplog.text


class TestIsSharePointScope:
    @pytest.mark.parametrize(
        "scope",
        [
            "https://contoso.sharepoint.com/.default",
            "https://contoso-my.sharepoint.com/.default",
            "https://contoso.sharepoint.us/.default",
            "https://contoso.sharepoint-mil.us/.default",
            "https://contoso.sharepoint.cn/.default",
            "https://contoso.sharepoint.com",
            "HTTPS://CONTOSO.SHAREPOINT.COM/.default",
            "https://contoso.sharepoint.com./.default",
            "https://contoso.sharepoint.com:443/.default",
            "http://contoso.sharepoint.com/.default",
            "00000003-0000-0ff1-ce00-000000000000",
            "00000003-0000-0ff1-ce00-000000000000/.default",
            "00000003-0000-0FF1-CE00-000000000000/.default",
            "api://00000003-0000-0ff1-ce00-000000000000/.default",
            "API://00000003-0000-0ff1-ce00-000000000000",
        ],
    )
    def test_is_true_for(self, scope: str):
        assert is_sharepoint_scope(scope)

    @pytest.mark.parametrize(
        "scope",
        [
            "https://sharepoint.com/.default",
            "https://contoso.sharepoint.com.evil.com/.default",
            "https://contoso-sharepoint.com/.default",
            "https://contoso.sharepoint.com@evil.com/.default",
            "https://evil.com/contoso.sharepoint.com/.default",
            "https://evil.com/?host=contoso.sharepoint.com",
            "https://evil.com/#contoso.sharepoint.com",
            "ftp://contoso.sharepoint.com/.default",
            "contoso.sharepoint.com/.default",
            "//contoso.sharepoint.com/.default",
            "https://[contoso.sharepoint.com/.default",
            "",
            "00000003-0000-0ff1-ce00-000000000000x",
            "00000003-0000-0ff1-ce00-000000000000.default",
            "api://other-app/00000003-0000-0ff1-ce00-000000000000",
            PUBLIC.graph_scope,
            PUBLIC.bot_scope,
            TOKEN_EXCHANGE_SCOPE,
        ],
    )
    def test_is_false_for(self, scope: str):
        assert not is_sharepoint_scope(scope)


class TestManagedIdentityClients:
    @pytest.mark.parametrize("bot_first", [True, False])
    async def test_are_kept_per_identity_so_each_credential_gets_tokens_as_itself(self, msal: Msal, bot_first: bool):
        tokens = TokenManager(
            ManagedIdentityCredentials(client_id="bot-identity", tenant_id="test-tenant-id"),
            sharepoint_credentials=ManagedIdentityCredentials(
                client_id="download-identity", tenant_id="test-tenant-id"
            ),
        )

        for _ in range(2):
            if bot_first:
                await tokens.get_bot_token()
                await tokens.get_sharepoint_token(SCOPE, "file-tenant")
            else:
                await tokens.get_sharepoint_token(SCOPE, "file-tenant")
                await tokens.get_bot_token()

        resources = {client.managed_identity["Id"]: client.resources for client in msal.managed_identity_clients}
        assert len(msal.managed_identity_clients) == 2
        assert all(resource == "https://contoso.sharepoint.com" for resource in resources["download-identity"])
        assert "https://contoso.sharepoint.com" not in resources["bot-identity"]


class TestFederatedIdentityClients:
    @pytest.mark.parametrize("bot_first", [True, False])
    async def test_are_kept_per_identity_so_each_credential_gets_tokens_as_itself(self, msal: Msal, bot_first: bool):
        tokens = TokenManager(
            FederatedIdentityCredentials(
                client_id="bot-app",
                tenant_id="test-tenant-id",
                managed_identity_type="user",
                managed_identity_client_id="bot-identity",
            ),
            sharepoint_credentials=FederatedIdentityCredentials(
                client_id="download-app",
                tenant_id="test-tenant-id",
                managed_identity_type="user",
                managed_identity_client_id="download-identity",
            ),
        )

        for _ in range(2):
            if bot_first:
                await tokens.get_bot_token()
                await tokens.get_sharepoint_token(SCOPE, "test-tenant-id")
            else:
                await tokens.get_sharepoint_token(SCOPE, "test-tenant-id")
                await tokens.get_bot_token()

        clients = {client.client_id: client for client in msal.clients_of("assertion")}
        assert len(msal.clients_of("assertion")) == 2
        assert [scopes for scopes, _ in clients["download-app"].requests] == [[SCOPE], [SCOPE]]
        assert [SCOPE] not in [scopes for scopes, _ in clients["bot-app"].requests]

        clients["bot-app"].client_credential["client_assertion"]()
        clients["download-app"].client_credential["client_assertion"]()
        resources = {client.managed_identity["Id"]: client.resources for client in msal.managed_identity_clients}
        assert resources == {"bot-identity": [TOKEN_EXCHANGE_RESOURCE], "download-identity": [TOKEN_EXCHANGE_RESOURCE]}


class TestASharePointTokenWithoutATenant:
    @pytest.mark.parametrize(
        ("sharepoint_tenant", "expected"), [("download-tenant", "download-tenant"), (None, "bot-tenant")]
    )
    async def test_is_requested_in_the_sharepoint_credentials_tenant_then_the_bots(
        self, sharepoint_tenant: Optional[str], expected: str
    ):
        tenants: list[Optional[str]] = []

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            tenants.append(tenant_id)
            return FUNCTION_TOKEN

        tokens = TokenManager(
            ClientCredentials(client_id=CLIENT_ID, client_secret="secret", tenant_id="bot-tenant"),
            sharepoint_credentials=TokenCredentials(client_id=CLIENT_ID, tenant_id=sharepoint_tenant, token=token),
        )

        assert str(await tokens.get_sharepoint_token(SCOPE)) == FUNCTION_TOKEN
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == FUNCTION_TOKEN
        assert tenants == [expected, "file-tenant"]


class TestTheStartupLogs:
    async def test_come_in_order(self, certificate: Certificate, caplog: pytest.LogCaptureFixture):
        create_app(
            client_secret="secret",
            client_certificate_path=str(certificate.missing),
            client_certificate_base64="bm90IGEgY2VydGlmaWNhdGU=",
        )

        assert token_manager_logs(caplog) == [
            ("WARNING", f"Both {PATH_SETTING} and {BASE64_SETTING} are set. Using {PATH_SETTING}."),
            (
                "ERROR",
                f"Couldn't load the certificate from {PATH_SETTING}: the file {certificate.missing} doesn't exist. "
                f"{DOWNLOADS_WONT_GET_TOKENS}",
            ),
        ]

    async def test_neither_load_nor_mention_the_certificate_when_managed_identity_client_id_is_set(
        self, msal: Msal, certificate: Certificate, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ):
        load = Mock(wraps=load_certificate)
        monkeypatch.setattr("microsoft_teams.apps.token_manager.load_certificate", load)
        tokens = create_app(
            client_secret="secret",
            client_certificate_path=str(certificate.missing),
            client_certificate_base64="not base64!",
            managed_identity_client_id="system",
        )._token_manager

        assert token_manager_logs(caplog) == [("INFO", f"Using {A_SYSTEM_ASSIGNED_FIC} for file downloads.")]
        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == ASSERTION_TOKEN
        load.assert_not_called()
        assert msal.clients_of("certificate") == []
        assert logged(caplog, logging.ERROR) == []
        assert logged(caplog, logging.WARNING) == []

    FAILED_LOADS = {
        # The certificate is only for file downloads, so the bot's own managed identity still gets its tokens,
        # as in the release.
        "the certificate is the only credential and its file is missing": lambda c: (
            {"client_certificate_path": str(c.missing)},
            f"Couldn't load the certificate from {PATH_SETTING}: the file {c.missing} doesn't exist",
            f"the certificate from {PATH_SETTING}",
            MANAGED_IDENTITY_TOKEN,
        ),
        "the certificate is the only credential and its key needs a password": lambda c: (
            {"client_certificate_path": c.path("encrypted_key")},
            f"Couldn't load the certificate from {PATH_SETTING}: {ENCRYPTED_KEY}",
            f"the certificate from {PATH_SETTING}",
            MANAGED_IDENTITY_TOKEN,
        ),
        "the certificate file next to a client secret is missing": lambda c: (
            {"client_secret": "secret", "client_certificate_path": str(c.missing)},
            f"Couldn't load the certificate from {PATH_SETTING}: the file {c.missing} doesn't exist",
            f"the certificate from {PATH_SETTING}",
            SECRET_TOKEN,
        ),
        "the base64 certificate next to a client secret isn't base64": lambda c: (
            {"client_secret": "secret", "client_certificate_base64": "not base64!"},
            f"Couldn't load the certificate from {BASE64_SETTING}: {BASE64_SETTING} isn't valid base64",
            f"the certificate from {BASE64_SETTING}",
            SECRET_TOKEN,
        ),
        "the PFX next to a client secret has the wrong password": lambda c: (
            {
                "client_secret": "secret",
                "client_certificate_base64": c.pfx_base64,
                "client_certificate_password": "wrong-password",
            },
            f"Couldn't load the certificate from {BASE64_SETTING}: {WRONG_PASSWORD}",
            f"the certificate from {BASE64_SETTING}",
            SECRET_TOKEN,
        ),
        "the PFX next to a client secret needs a password and none is set": lambda c: (
            {"client_secret": "secret", "client_certificate_base64": c.pfx_base64},
            f"Couldn't load the certificate from {BASE64_SETTING}: {ENCRYPTED_KEY}",
            f"the certificate from {BASE64_SETTING}",
            SECRET_TOKEN,
        ),
    }

    @pytest.mark.parametrize("case", list(FAILED_LOADS))
    async def test_report_a_certificate_that_fails_to_load_with_one_error_and_no_line_saying_it_is_used_when(
        self, certificate: Certificate, caplog: pytest.LogCaptureFixture, case: str
    ):
        options, load_error, sharepoint, bot_token = self.FAILED_LOADS[case](certificate)
        tokens = create_app(**options)._token_manager

        assert token_manager_logs(caplog) == [("ERROR", f"{load_error}. {DOWNLOADS_WONT_GET_TOKENS}")]
        caplog.clear()

        with pytest.raises(ValueError) as raised:
            await tokens.get_sharepoint_token(SCOPE, "file-tenant")
        assert str(raised.value) == load_error
        assert str(await tokens.get_bot_token()) == bot_token
        assert str(await tokens.get_app_token(SCOPE)) == bot_token

        app_token_warning = [("WARNING", APP_TOKEN_CLIENT_SECRET_SHAREPOINT)] if bot_token == SECRET_TOKEN else []
        assert token_manager_logs(caplog) == [
            ("WARNING", download_failed(sharepoint, load_error)),
            *app_token_warning,
        ]

    async def test_never_name_the_certificate_by_its_thumbprint(
        self, certificate: Certificate, caplog: pytest.LogCaptureFixture
    ):
        create_app(client_certificate_path=certificate.path("key_then_certificate"))

        [(_, sharepoint)] = token_manager_logs(caplog)
        assert sharepoint == f"Using the certificate from {PATH_SETTING} for file downloads."
        assert certificate.thumbprint.upper() not in sharepoint.upper()

    async def test_read_the_certificate_while_the_app_is_constructed(
        self, msal: Msal, certificate: Certificate, tmp_path: Path
    ):
        path = tmp_path / "removed-after-startup.pem"
        path.write_bytes(certificate.files["key_then_certificate"].read_bytes())
        tokens = create_app(client_secret="secret", client_certificate_path=str(path))._token_manager
        path.unlink()

        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == CERTIFICATE_TOKEN

    async def test_leave_a_certificate_that_failed_to_load_to_be_read_again(
        self, msal: Msal, certificate: Certificate, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        path = tmp_path / "added-after-startup.pem"
        tokens = create_app(client_secret="secret", client_certificate_path=str(path))._token_manager
        [error] = logged(caplog, logging.ERROR)
        assert error.endswith(f"doesn't exist. {DOWNLOADS_WONT_GET_TOKENS}")

        with pytest.raises(ValueError):
            await tokens.get_sharepoint_token(SCOPE, "file-tenant")
        path.write_bytes(certificate.files["key_then_certificate"].read_bytes())

        assert str(await tokens.get_sharepoint_token(SCOPE, "file-tenant")) == CERTIFICATE_TOKEN

    async def test_are_logged_once(self, caplog: pytest.LogCaptureFixture):
        tokens = create_app(client_secret="secret")._token_manager
        tokens.log_credentials()

        assert token_manager_logs(caplog) == [("WARNING", NO_SHAREPOINT_CREDENTIAL)]

    async def test_are_not_logged_without_a_client_id(self, certificate: Certificate, caplog: pytest.LogCaptureFixture):
        tokens = App(client_secret="secret", client_certificate_path=str(certificate.missing))._token_manager
        tokens.log_credentials()

        assert token_manager_logs(caplog) == []

    async def test_never_raise(
        self, certificate: Certificate, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ):
        caplog.set_level(logging.DEBUG, logger=TOKEN_MANAGER_LOGGER)
        tokens = create_app(client_certificate_path=certificate.path("key_then_certificate"))._token_manager
        monkeypatch.setattr(tokens, "_describe", Mock(side_effect=RuntimeError("the description failed")))
        tokens._logged_credentials = False
        caplog.clear()

        tokens.log_credentials()

        assert token_manager_logs(caplog) == []
        assert "Couldn't log the credentials: the description failed" in logged(caplog, logging.DEBUG)

    async def test_never_include_the_client_secret_or_the_certificate_password(
        self, certificate: Certificate, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        secret = "the-client-secret-value"
        password = "the-certificate-password-value"
        wrong_password = "the-wrong-password-value"
        key = serialization.load_pem_private_key(certificate.private_key.encode("ascii"), None)
        path = tmp_path / "encrypted.pem"
        path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.BestAvailableEncryption(password.encode()),
            )
            + certificate.files["certificate_only"].read_bytes()
        )

        errors: list[str] = []
        for given in (password, wrong_password):
            app = create_app(client_secret=secret, client_certificate_path=str(path), client_certificate_password=given)
            await app.token_provider.get_app_token(SCOPE, "file-tenant")
            await app.token_provider.get_app_token()
            try:
                await app._token_manager.get_sharepoint_token(SCOPE, "file-tenant")
            except ValueError as error:
                errors.append(str(error))

        assert errors == [f"Couldn't load the certificate from {PATH_SETTING}: {WRONG_PASSWORD}"]
        assert f"Using {certificate.described} for file downloads." in logged(caplog, logging.INFO)
        for value in (secret, password, wrong_password):
            assert value not in caplog.text
