"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

import asyncio
import base64
import datetime
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Optional
from unittest.mock import AsyncMock, Mock

import httpx2
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from microsoft_teams.apps import App
from microsoft_teams.apps.files.download import FileFetchTarget, GraphCredential, SharePointCredential, open_file_stream
from microsoft_teams.apps.files.errors import (
    FileAccessError,
    FileCredentialError,
    FileDownloadError,
    FileSharePointTokenError,
    FileUrlExpiredError,
)
from microsoft_teams.apps.files.graph_share import encode_sharing_url
from microsoft_teams.apps.files_credential import select_sharepoint_credential
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

# The names are written out rather than imported, so a rename that would break dashboards fails here. They're the
# same in every SDK.
DOWNLOAD_SPAN = "microsoft.teams.files.download"
OUTBOUND_SPAN = "microsoft.teams.auth.outbound"
CREDENTIALS_GAUGE = "microsoft.teams.auth.credentials"
APP_TOKEN_COUNTER = "microsoft.teams.auth.app_token.client_secret_sharepoint"
DOWNLOAD_COUNTER = "microsoft.teams.files.download.requests"

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret-value"
CONFIGURED_TENANT = "configured-tenant-id"
ATTACHMENT_TENANT = "attachment-tenant-id"
CONVERSATION_TENANT = "conversation-tenant-id"
PFX_PASSWORD = "pfx-password"
DOWNLOAD_URL = (
    "https://contoso.sharepoint.com/personal/user_contoso_com/_layouts/15/download.aspx?UniqueId=test-item-id"
)
CONTENT_URL = "https://contoso.sharepoint.com/personal/user_contoso_com/Documents/report.pdf"
PRE_AUTHORIZED_VALUE = "test-pre-authorized-value"
# Only a pre-authorized URL is sent without a SharePoint token.
PRE_AUTHORIZED_URL = f"{DOWNLOAD_URL}&tempauth={PRE_AUTHORIZED_VALUE}"
SCOPE = "https://contoso.sharepoint.com/.default"
SHAREPOINT_APP_ID_SCOPE = "00000003-0000-0ff1-ce00-000000000000/.default"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
SHAREPOINT_APP_ID = "00000003-0000-0ff1-ce00-000000000000"
MINUTE = 60
HOUR = 60 * MINUTE
HTML_TYPE = {"content-type": "text/html; charset=utf-8"}
JSON_TYPE = {"content-type": "application/json"}
SERVICE_MESSAGE = "test-service-message-about-the-file"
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
APP_TOKEN_CLIENT_SECRET_SHAREPOINT = (
    "get_app_token returned a token issued for a client secret for a SharePoint scope. SharePoint doesn't support "
    "tokens issued for a client secret for file downloads. To download a file, use the file helpers on ctx.files, "
    "which get the SharePoint token with a certificate, a federated identity credential or a managed identity."
)


def fake_jwt(**claims: str) -> str:
    """A JWT-shaped SharePoint token with the given claims, unless `aud` overrides it. Only its claims are read."""
    return jwt.encode(
        {"aud": SHAREPOINT_APP_ID, **claims}, "a-test-signing-key-of-at-least-32-bytes", algorithm="HS256"
    )


def expiry_in(seconds: int) -> str:
    """A pre-authorized grant whose expiry is `seconds` from now."""
    claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + seconds}).encode()).decode()
    return f"x.{claims.rstrip('=')}.x"


def url_with_expiry(expiry: str) -> str:
    return f"{DOWNLOAD_URL}&tempauth={expiry}"


def json_error(code: str) -> str:
    return json.dumps({"error": {"code": code, "message": SERVICE_MESSAGE}})


SECRET_TOKEN = fake_jwt(issued_for="secret", appidacr="1")
CERTIFICATE_TOKEN = fake_jwt(issued_for="certificate", appidacr="2")
ASSERTION_TOKEN = fake_jwt(issued_for="assertion", appidacr="2")
MANAGED_IDENTITY_TOKEN = fake_jwt(issued_for="managed-identity", appidacr="2")
FUNCTION_TOKEN = fake_jwt(issued_for="function", appidacr="2")
SHAREPOINT_TOKEN = fake_jwt(issued_for="sharepoint")

INVALID_CLIENT_DESCRIPTION = (
    "AADSTS700027: The certificate used to sign the client assertion is not registered on the application."
)
INVALID_CLIENT = {"error": "invalid_client", "error_description": INVALID_CLIENT_DESCRIPTION}


def function_token(scope: Any, tenant_id: Optional[str]) -> str:
    return FUNCTION_TOKEN


async def agent_token() -> Optional[str]:
    return "agent-token"


AGENTIC_USER = GraphCredential(actor="agentic_user", token=agent_token)


class FakeConfidentialClient:
    def __init__(self, client_id: str, client_credential: Any = None, authority: Optional[str] = None, **options: Any):
        self.client_credential = client_credential
        self.authority = authority or ""
        self.requests: list[list[str]] = []
        self.failures: dict[str, dict[str, Any]] = {}
        self.tokens: dict[str, str] = {}

    @property
    def kind(self) -> str:
        if isinstance(self.client_credential, str):
            return "secret"
        return "certificate" if "private_key" in self.client_credential else "assertion"

    def acquire_token_for_client(self, scopes: list[str], **kwargs: Any) -> dict[str, Any]:
        self.requests.append(scopes)
        if self.kind in self.failures:
            return self.failures[self.kind]
        return {"access_token": self.tokens[self.kind]}


class FakeManagedIdentityClient:
    def __init__(self, managed_identity: Any, **_: Any):
        self.resources: list[str] = []

    def acquire_token_for_client(self, *, resource: str) -> dict[str, Any]:
        self.resources.append(resource)
        return {"access_token": MANAGED_IDENTITY_TOKEN}


class Msal:
    """Records the MSAL clients the token manager makes."""

    def __init__(self) -> None:
        self.clients: list[FakeConfidentialClient] = []
        self.failures: dict[str, dict[str, Any]] = {}
        """What clients of each kind return instead of a token, by kind ("secret", "certificate", "assertion")."""
        self.tokens = {"secret": SECRET_TOKEN, "certificate": CERTIFICATE_TOKEN, "assertion": ASSERTION_TOKEN}

    def confidential_client(self, *args: Any, **kwargs: Any) -> FakeConfidentialClient:
        client = FakeConfidentialClient(*args, **kwargs)
        client.failures = self.failures
        client.tokens = self.tokens
        self.clients.append(client)
        return client

    def requests(self) -> list[tuple[str, str, str]]:
        """Each token request: the kind of client, the scope and the tenant."""
        return [
            (client.kind, scopes[0], client.authority.rsplit("/", 1)[-1])
            for client in self.clients
            for scopes in client.requests
        ]


@dataclass
class Certificate:
    thumbprint: str
    pem: Path
    """The key and the certificate in a PEM file."""
    pfx: Path
    """The key and the certificate in a PFX file encrypted with PFX_PASSWORD."""
    pfx_base64: str
    missing: Path


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> Certificate:
    """A self-signed certificate and files holding it, made here so that no private key is checked in."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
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
    pem_key = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    pfx = pkcs12.serialize_key_and_certificates(
        b"teams-sdk-test", key, cert, None, serialization.BestAvailableEncryption(PFX_PASSWORD.encode())
    )
    directory = tmp_path_factory.mktemp("telemetry-certificates")
    (directory / "certificate.pem").write_bytes(pem_key + cert.public_bytes(serialization.Encoding.PEM))
    (directory / "certificate.pfx").write_bytes(pfx)
    return Certificate(
        thumbprint=hashlib.sha1(cert.public_bytes(serialization.Encoding.DER)).hexdigest(),
        pem=directory / "certificate.pem",
        pfx=directory / "certificate.pfx",
        pfx_base64=base64.b64encode(pfx).decode("ascii"),
        missing=directory / "missing.pem",
    )


@dataclass
class Telemetry:
    spans: InMemorySpanExporter
    metrics: InMemoryMetricReader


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
    monkeypatch.setattr("microsoft_teams.apps.token_manager.ManagedIdentityClient", FakeManagedIdentityClient)
    return recorder


@pytest.fixture(autouse=True)
def telemetry(monkeypatch: pytest.MonkeyPatch):
    """Sends the SDK's spans and metrics to memory for each test."""
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    metrics = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metrics])
    tracer = tracer_provider.get_tracer("Microsoft.Teams.Apps")
    meter = meter_provider.get_meter("Microsoft.Teams.Apps")
    monkeypatch.setattr("microsoft_teams.apps.files.download.get_tracer", lambda: tracer)
    monkeypatch.setattr("microsoft_teams.apps.diagnostics._helpers.get_meter", lambda: meter)
    # The configured credentials are kept for the process, so each test starts with none.
    monkeypatch.setattr("microsoft_teams.apps.diagnostics._helpers._configured_credentials", {})
    yield Telemetry(spans, metrics)
    meter_provider.shutdown()
    tracer_provider.shutdown()


def create_app(**options: Any) -> App:
    return App(client_id=CLIENT_ID, tenant_id=CONFIGURED_TENANT, **options)


def points(telemetry: Telemetry, name: str) -> list[tuple[dict[str, Any], Any]]:
    """The attributes and value of each point of a metric, collected now."""
    data = telemetry.metrics.get_metrics_data()
    if data is None:
        return []
    return [
        (dict(point.attributes or {}), point.value)
        for resource_metrics in data.resource_metrics
        for scope_metrics in resource_metrics.scope_metrics
        for metric in scope_metrics.metrics
        if metric.name == name
        for point in metric.data.data_points
    ]


def gauge(telemetry: Telemetry) -> list[dict[str, Any]]:
    """The credentials gauge's points, main first. Each is 1."""
    gauge_points = points(telemetry, CREDENTIALS_GAUGE)
    assert all(value == 1 for _, value in gauge_points)
    return sorted(
        (attributes for attributes, _ in gauge_points), key=lambda attributes: attributes["auth.credential.use"]
    )


def credentials(main: str, sharepoint: str, source: Optional[str] = None) -> list[dict[str, Any]]:
    """The gauge's points for an app with these kinds of credential."""
    sharepoint_point = {"auth.credential.use": "sharepoint", "auth.credential.kind": sharepoint}
    if source:
        sharepoint_point["auth.certificate.source"] = source
    return [{"auth.credential.use": "main", "auth.credential.kind": main}, sharepoint_point]


def request_attributes(
    reason: Optional[str] = None,
    kind: str = "certificate",
    status: Optional[int] = 200,
    pre_authorized: bool = False,
    stopped: bool = False,
) -> dict[str, Any]:
    """
    What a download request records on its span and counter. A request that throws has no status, and neither does a
    download that was stopped before its request.
    """
    attributes: dict[str, Any] = {
        "files.download.token": "not_sent" if reason else "sent",
        "files.download.url.pre_authorized": pre_authorized,
        "files.download.stopped": stopped,
        "auth.credential.kind": kind,
    }
    if reason:
        attributes["files.download.no_token_reason"] = reason
    if status is not None and not stopped:
        attributes["http.response.status_code"] = status
    return attributes


def outbound_attributes(
    result: str = "acquired", kind: str = "certificate", tenant: str = "attachment", error_code: Optional[str] = None
) -> dict[str, Any]:
    """What a SharePoint token request records on its span."""
    attributes: dict[str, Any] = {
        "auth.flow": "app_only",
        "auth.credential.use": "sharepoint",
        "auth.scope": SCOPE,
        "auth.tenant.source": tenant,
        "auth.credential.kind": kind,
        "auth.token.result": result,
    }
    if error_code:
        attributes["auth.error.code"] = error_code
    return attributes


def finished(telemetry: Telemetry, name: str) -> list[ReadableSpan]:
    return [span for span in telemetry.spans.get_finished_spans() if span.name == name]


def summary(span: ReadableSpan) -> dict[str, Any]:
    return {
        "kind": span.kind,
        "status": span.status.status_code,
        "attributes": dict(span.attributes or {}),
        "events": [event.name for event in span.events],
    }


def recorded_values(telemetry: Telemetry) -> list[str]:
    """Every value recorded: metric attributes, span attributes, event attributes and status descriptions."""
    values: list[str] = []
    data = telemetry.metrics.get_metrics_data()
    for resource_metrics in data.resource_metrics if data else []:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                for point in metric.data.data_points:
                    values += [str(value) for value in (point.attributes or {}).values()]
    for span in telemetry.spans.get_finished_spans():
        values += [str(value) for value in (span.attributes or {}).values()]
        values += [str(value) for event in span.events for value in (event.attributes or {}).values()]
        if span.status.description:
            values.append(span.status.description)
    return values


def logged_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name.startswith("microsoft_teams")
    ]


class Storage:
    """File storage that answers every request with `status`, `headers` and `body`, or raises `error`."""

    def __init__(
        self,
        status: int = 200,
        error: Optional[Exception] = None,
        headers: Optional[dict[str, str]] = None,
        body: Optional[str] = None,
    ):
        self.status = status
        self.error = error
        self.headers = headers
        self.body = body
        self.requests: list[tuple[str, Optional[str]]] = []
        """The URL and Authorization header of each request."""

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append((str(request.url), request.headers.get("Authorization")))
        if self.error:
            raise self.error
        if self.status == 200:
            return httpx2.Response(200, content=b"file-bytes", headers={"content-type": "application/pdf"})
        return httpx2.Response(self.status, headers=self.headers, text=self.body)


class StalledBody(httpx2.AsyncByteStream):
    """An error body that never arrives. Sets `reading` once the download starts reading it."""

    def __init__(self, reading: asyncio.Event) -> None:
        self.reading = reading

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.reading.set()
        await asyncio.Event().wait()
        yield b""


class StalledStorage(Storage):
    """
    File storage that stalls until the download is cancelled: before it answers, or, given a status, while it sends
    that status's JSON error body. Sets `stalled` once the download is waiting on it.
    """

    def __init__(self, status: Optional[int] = None):
        super().__init__()
        self.stalled_status = status
        self.stalled = asyncio.Event()

    async def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append((str(request.url), request.headers.get("Authorization")))
        if self.stalled_status is not None:
            return httpx2.Response(self.stalled_status, headers=JSON_TYPE, stream=StalledBody(self.stalled))
        self.stalled.set()
        await asyncio.Event().wait()
        return httpx2.Response(200)


async def download(
    storage: Storage,
    *,
    url: Optional[str] = DOWNLOAD_URL,
    content_url: Optional[str] = None,
    tenant_id: Optional[str] = ATTACHMENT_TENANT,
    credential: Optional[GraphCredential] = None,
    sharepoint_credential: Optional[SharePointCredential] = None,
    agentic_turn: bool = False,
    teams_turn: bool = True,
) -> Optional[Exception]:
    """Download a personal file from `storage`. Returns the error it raised, if any."""
    target = FileFetchTarget(scope="personal", download_url=url, content_url=content_url, tenant_id=tenant_id)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(storage.handler)) as client:
        try:
            async with open_file_stream(
                target,
                client=client,
                credential=credential,
                sharepoint_credential=sharepoint_credential,
                agentic_turn=agentic_turn,
                teams_turn=teams_turn,
            ) as opened:
                async for _ in opened.chunks:
                    pass
        except Exception as error:
            return error
    return None


def sharepoint_credential(result: Any = SHAREPOINT_TOKEN, kind: str = "certificate") -> SharePointCredential:
    """A SharePoint credential whose token function returns `result`, or raises it when it's an error."""
    token = AsyncMock(side_effect=result) if isinstance(result, BaseException) else AsyncMock(return_value=result)
    return SharePointCredential(token=token, conversation_tenant_id=CONVERSATION_TENANT, kind=kind)


def bot_credential(app: App) -> SharePointCredential:
    """The SharePoint credential the app gives a turn's download helper."""
    tokens = app._token_manager
    credential = select_sharepoint_credential(
        channel_id="msteams",
        recipient=None,
        agentic_user_turn=False,
        tenant_id=CONVERSATION_TENANT,
        get_sharepoint_token=tokens.get_sharepoint_token,
        get_agentic_sharepoint_token=AsyncMock(return_value=None),
        credential_kind=tokens.sharepoint_credential_kind,
    )
    assert credential is not None
    return credential


def caused_by(cause: Exception) -> Exception:
    error = RuntimeError("couldn't get a SharePoint token")
    error.__cause__ = cause
    return error


# Each configuration, as app options made from the test certificate, and the kinds of credential it gives the bot's
# main tokens and the download helper's SharePoint tokens.
CONFIGURATIONS = [
    pytest.param(lambda c: {"client_secret": CLIENT_SECRET}, "client_secret", "none", None, id="secret"),
    pytest.param(
        lambda c: {"client_secret": CLIENT_SECRET, "client_certificate_path": str(c.pem)},
        "client_secret",
        "certificate",
        "pem",
        id="secret and a PEM file",
    ),
    pytest.param(
        lambda c: {
            "client_secret": CLIENT_SECRET,
            "client_certificate_path": str(c.pfx),
            "client_certificate_password": PFX_PASSWORD,
        },
        "client_secret",
        "certificate",
        "pfx",
        id="secret and a PFX file",
    ),
    pytest.param(
        lambda c: {
            "client_secret": CLIENT_SECRET,
            "client_certificate_base64": c.pfx_base64,
            "client_certificate_password": PFX_PASSWORD,
        },
        "client_secret",
        "certificate",
        "base64",
        id="secret and a base64 certificate",
    ),
    pytest.param(
        lambda c: {"client_secret": CLIENT_SECRET, "client_certificate_path": str(c.missing)},
        "client_secret",
        "certificate",
        None,
        id="secret and a missing certificate file",
    ),
    pytest.param(
        lambda c: {"client_secret": CLIENT_SECRET, "token": function_token},
        "client_secret",
        "token_function",
        None,
        id="secret and a token function",
    ),
    pytest.param(
        lambda c: {"client_secret": CLIENT_SECRET, "managed_identity_client_id": "system"},
        "client_secret",
        "federated_identity",
        None,
        id="secret and a system-assigned FIC",
    ),
    pytest.param(
        lambda c: {"client_secret": CLIENT_SECRET, "managed_identity_client_id": "managed-identity-client-id"},
        "client_secret",
        "federated_identity",
        None,
        id="secret and a user-assigned FIC",
    ),
    pytest.param(
        lambda c: {"client_secret": CLIENT_SECRET, "managed_identity_client_id": CLIENT_ID},
        "client_secret",
        "managed_identity",
        None,
        id="secret and the bot's managed identity",
    ),
    pytest.param(
        lambda c: {
            "client_secret": CLIENT_SECRET,
            "client_certificate_path": str(c.pem),
            "managed_identity_client_id": "system",
        },
        "client_secret",
        "federated_identity",
        None,
        id="secret, a PEM file and a system-assigned FIC",
    ),
    pytest.param(
        lambda c: {"managed_identity_client_id": "system"},
        "federated_identity",
        "federated_identity",
        None,
        id="system-assigned FIC",
    ),
    pytest.param(lambda c: {}, "managed_identity", "managed_identity", None, id="no settings"),
    pytest.param(lambda c: {"token": function_token}, "token_function", "token_function", None, id="token function"),
    pytest.param(
        lambda c: {"client_certificate_path": str(c.pem)},
        "managed_identity",
        "certificate",
        "pem",
        id="only a PEM file",
    ),
]


class TestTheCredentialsGauge:
    @pytest.mark.parametrize("options, main, sharepoint, source", CONFIGURATIONS)
    def test_reports_the_kind_of_each_credential(self, certificate, telemetry, options, main, sharepoint, source):
        app = create_app(**options(certificate))
        assert gauge(telemetry) == []

        app._token_manager.record_configured_credentials()

        assert gauge(telemetry) == credentials(main, sharepoint, source)

    def test_reads_the_settings_from_the_environment(self, certificate, telemetry, monkeypatch):
        monkeypatch.setenv("CLIENT_ID", CLIENT_ID)
        monkeypatch.setenv("CLIENT_SECRET", CLIENT_SECRET)
        monkeypatch.setenv("CLIENT_CERTIFICATE_BASE64", certificate.pfx_base64)
        monkeypatch.setenv("CLIENT_CERTIFICATE_PASSWORD", PFX_PASSWORD)
        app = App()

        app._token_manager.record_configured_credentials()

        assert gauge(telemetry) == credentials("client_secret", "certificate", "base64")

    def test_reports_none_without_a_client_id(self, telemetry):
        app = App()

        app._token_manager.record_configured_credentials()

        assert gauge(telemetry) == credentials("none", "none")

    def test_is_skipped_without_raising_when_recording_fails(self, telemetry, caplog, monkeypatch):
        caplog.set_level(logging.DEBUG, logger="microsoft_teams.apps.token_manager")
        app = create_app(client_secret=CLIENT_SECRET)
        monkeypatch.setattr(
            "microsoft_teams.apps.token_manager.record_configured_credentials",
            Mock(side_effect=RuntimeError("the meter failed")),
        )

        app._token_manager.record_configured_credentials()

        assert gauge(telemetry) == []
        assert "Couldn't record the configured credentials: the meter failed" in caplog.messages

    def test_reports_the_same_points_on_every_collection(self, certificate, telemetry):
        app = create_app(client_secret=CLIENT_SECRET, client_certificate_path=str(certificate.pem))
        app._token_manager.record_configured_credentials()

        first = gauge(telemetry)

        assert gauge(telemetry) == first == credentials("client_secret", "certificate", "pem")

    async def test_is_recorded_once_when_the_app_initializes(self, certificate, telemetry, monkeypatch):
        app = create_app(
            client_secret=CLIENT_SECRET,
            client_certificate_path=str(certificate.pem),
            dangerously_allow_unauthenticated_requests=True,
        )
        tokens = app._token_manager
        record = Mock(wraps=tokens.record_configured_credentials)
        monkeypatch.setattr(tokens, "record_configured_credentials", record)
        assert gauge(telemetry) == []

        await app.initialize()
        await app.initialize()

        record.assert_called_once_with()
        assert gauge(telemetry) == credentials("client_secret", "certificate", "pem")


class TestGetAppToken:
    @pytest.mark.parametrize("scope", [SCOPE, SHAREPOINT_APP_ID_SCOPE])
    async def test_counts_secret_tokens_for_sharepoint_and_warns_once(self, msal, telemetry, caplog, scope):
        app = create_app(client_secret=CLIENT_SECRET)
        caplog.clear()

        tokens = [await app._token_manager.get_app_token(scope) for _ in range(2)]

        assert [str(token) for token in tokens] == [SECRET_TOKEN, SECRET_TOKEN]
        assert msal.requests() == [("secret", scope, CONFIGURED_TENANT)] * 2
        assert points(telemetry, APP_TOKEN_COUNTER) == [({}, 2)]
        assert logged_warnings(caplog) == [APP_TOKEN_CLIENT_SECRET_SHAREPOINT]

    async def test_uses_the_main_credential_when_a_certificate_is_set(self, certificate, msal, telemetry):
        app = create_app(
            client_secret=CLIENT_SECRET,
            client_certificate_base64=certificate.pfx_base64,
            client_certificate_password=PFX_PASSWORD,
        )

        token = await app._token_manager.get_app_token(SCOPE)

        assert str(token) == SECRET_TOKEN
        assert msal.requests() == [("secret", SCOPE, CONFIGURED_TENANT)]
        assert points(telemetry, APP_TOKEN_COUNTER) == [({}, 1)]

    async def test_counts_a_secret_token_from_a_token_function(self, msal, telemetry):
        secret_token = fake_jwt(issued_for="function", azpacr="1")
        app = create_app(token=lambda scope, tenant_id: secret_token)

        token = await app._token_manager.get_app_token(SCOPE)

        assert str(token) == secret_token
        assert msal.requests() == []
        assert points(telemetry, APP_TOKEN_COUNTER) == [({}, 1)]

    async def test_doesnt_count_other_scopes(self, msal, telemetry, caplog):
        app = create_app(client_secret=CLIENT_SECRET)
        caplog.clear()

        await app._token_manager.get_app_token(GRAPH_SCOPE)
        await app._token_manager.get_bot_token()

        assert [kind for kind, _, _ in msal.requests()] == ["secret", "secret"]
        assert points(telemetry, APP_TOKEN_COUNTER) == []
        assert logged_warnings(caplog) == []

    async def test_doesnt_count_a_token_that_wasnt_issued_for_a_secret(self, msal, telemetry, caplog):
        app = create_app(token=function_token)
        caplog.clear()

        token = await app._token_manager.get_app_token(SCOPE)

        assert str(token) == FUNCTION_TOKEN
        assert points(telemetry, APP_TOKEN_COUNTER) == []
        assert logged_warnings(caplog) == []


class TestAFileDownload:
    async def test_records_the_token_it_sent(self, telemetry):
        storage = Storage()
        credential = sharepoint_credential()

        assert await download(storage, sharepoint_credential=credential) is None

        credential.token.assert_awaited_once_with(SCOPE, ATTACHMENT_TENANT)
        assert storage.requests == [(DOWNLOAD_URL, f"Bearer {SHAREPOINT_TOKEN}")]
        [download_span] = finished(telemetry, DOWNLOAD_SPAN)
        [outbound] = finished(telemetry, OUTBOUND_SPAN)
        assert summary(download_span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.UNSET,
            "attributes": request_attributes(),
            "events": [],
        }
        assert summary(outbound) == {
            "kind": SpanKind.CLIENT,
            "status": StatusCode.UNSET,
            "attributes": outbound_attributes(),
            "events": [],
        }
        assert outbound.parent is not None and outbound.parent.span_id == download_span.context.span_id
        assert points(telemetry, DOWNLOAD_COUNTER) == [(request_attributes(), 1)]

    async def test_records_the_conversation_tenant_when_the_attachment_has_none(self, telemetry):
        credential = sharepoint_credential()

        await download(Storage(), tenant_id=None, sharepoint_credential=credential)

        credential.token.assert_awaited_once_with(SCOPE, CONVERSATION_TENANT)
        [outbound] = finished(telemetry, OUTBOUND_SPAN)
        assert dict(outbound.attributes) == outbound_attributes(tenant="conversation")

    @pytest.mark.parametrize(
        "agentic_turn, teams_turn",
        [
            pytest.param(False, False, id="not from Teams"),
            pytest.param(True, True, id="an agentic recipient with no agentic app ID"),
        ],
    )
    async def test_sends_a_pre_authorized_url_without_a_token_on_an_unexpected_activity(
        self, telemetry, agentic_turn, teams_turn
    ):
        storage = Storage()

        assert await download(storage, url=PRE_AUTHORIZED_URL, agentic_turn=agentic_turn, teams_turn=teams_turn) is None

        attributes = request_attributes(reason="unexpected_activity", kind="none", pre_authorized=True)
        assert storage.requests == [(PRE_AUTHORIZED_URL, None)]
        assert finished(telemetry, OUTBOUND_SPAN) == []
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == attributes
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_sends_a_pre_authorized_url_without_requesting_a_token_when_the_credential_is_none(self, telemetry):
        credential = sharepoint_credential(kind="none")
        storage = Storage()

        await download(storage, url=PRE_AUTHORIZED_URL, sharepoint_credential=credential)

        credential.token.assert_not_awaited()
        assert storage.requests == [(PRE_AUTHORIZED_URL, None)]
        assert finished(telemetry, OUTBOUND_SPAN) == []
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == request_attributes(reason="no_credential", kind="none", pre_authorized=True)

    @pytest.mark.parametrize("token", [None, ""])
    async def test_records_a_credential_that_returns_no_token(self, telemetry, token):
        storage = Storage()

        await download(storage, url=PRE_AUTHORIZED_URL, sharepoint_credential=sharepoint_credential(token))

        attributes = request_attributes(reason="credential_failed", pre_authorized=True)
        assert storage.requests == [(PRE_AUTHORIZED_URL, None)]
        [outbound] = finished(telemetry, OUTBOUND_SPAN)
        assert summary(outbound) == {
            "kind": SpanKind.CLIENT,
            "status": StatusCode.UNSET,
            "attributes": outbound_attributes(result="none"),
            "events": [],
        }
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == attributes
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(ValueError(f"invalid_client: {INVALID_CLIENT_DESCRIPTION}"), id="in the message"),
            pytest.param(caused_by(ValueError(f"invalid_client: {INVALID_CLIENT_DESCRIPTION}")), id="in the cause"),
        ],
    )
    async def test_records_the_entra_error_code_of_a_failed_token_request(self, telemetry, error):
        storage = Storage()

        assert (
            await download(storage, url=PRE_AUTHORIZED_URL, sharepoint_credential=sharepoint_credential(error)) is None
        )

        attributes = request_attributes(reason="credential_failed", pre_authorized=True)
        assert storage.requests == [(PRE_AUTHORIZED_URL, None)]
        [outbound] = finished(telemetry, OUTBOUND_SPAN)
        assert summary(outbound) == {
            "kind": SpanKind.CLIENT,
            "status": StatusCode.ERROR,
            "attributes": outbound_attributes(result="failed", error_code="AADSTS700027"),
            "events": ["exception"],
        }
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert span.status.status_code == StatusCode.UNSET
        assert dict(span.attributes) == attributes
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_records_a_failed_token_request_without_an_entra_error_code(self, telemetry):
        error = RuntimeError("the token service is down")

        await download(Storage(), url=PRE_AUTHORIZED_URL, sharepoint_credential=sharepoint_credential(error))

        [outbound] = finished(telemetry, OUTBOUND_SPAN)
        assert outbound.status.status_code == StatusCode.ERROR
        assert dict(outbound.attributes) == outbound_attributes(result="failed")
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == request_attributes(reason="credential_failed", pre_authorized=True)

    # Only a pre-authorized URL works without a token, so for any other URL the download stops before calling
    # SharePoint, and is recorded as a failure.

    @pytest.mark.parametrize(
        "credential, tenant_id, reason, kind, outbound",
        [
            pytest.param(lambda: None, ATTACHMENT_TENANT, "no_credential", "none", [], id="no credential"),
            pytest.param(
                lambda: sharepoint_credential(kind="none"),
                ATTACHMENT_TENANT,
                "no_credential",
                "none",
                [],
                id="a credential of kind none",
            ),
            pytest.param(
                lambda: SharePointCredential(
                    token=AsyncMock(return_value=SHAREPOINT_TOKEN), conversation_tenant_id=None, kind="certificate"
                ),
                None,
                "unexpected_activity",
                "certificate",
                [],
                id="no tenant",
            ),
            pytest.param(
                lambda: sharepoint_credential(None),
                ATTACHMENT_TENANT,
                "credential_failed",
                "certificate",
                [
                    {
                        "kind": SpanKind.CLIENT,
                        "status": StatusCode.UNSET,
                        "attributes": outbound_attributes(result="none"),
                        "events": [],
                    }
                ],
                id="no token returned",
            ),
            pytest.param(
                lambda: sharepoint_credential(ValueError(f"invalid_client: {INVALID_CLIENT_DESCRIPTION}")),
                ATTACHMENT_TENANT,
                "credential_failed",
                "certificate",
                [
                    {
                        "kind": SpanKind.CLIENT,
                        "status": StatusCode.ERROR,
                        "attributes": outbound_attributes(result="failed", error_code="AADSTS700027"),
                        "events": ["exception"],
                    }
                ],
                id="the token request failed",
            ),
        ],
    )
    async def test_stops_a_url_that_isnt_pre_authorized_when_there_is_no_token(
        self, telemetry, credential, tenant_id, reason, kind, outbound
    ):
        storage = Storage()

        error = await download(
            storage,
            tenant_id=tenant_id,
            sharepoint_credential=credential(),
        )

        attributes = request_attributes(reason=reason, kind=kind, stopped=True)
        assert isinstance(error, FileSharePointTokenError)
        assert error.reason == reason
        assert storage.requests == []
        assert [summary(span) for span in finished(telemetry, OUTBOUND_SPAN)] == outbound
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.ERROR,
            "attributes": attributes,
            "events": ["exception"],
        }
        assert span.status.description == str(error)
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    # An agentic user's turn reads through Graph, and no SharePoint token is requested.

    async def test_records_the_graph_read_with_its_route_on_an_agentic_users_turn(self, telemetry, caplog):
        storage = Storage()
        credential = sharepoint_credential()

        error = await download(
            storage, content_url=CONTENT_URL, credential=AGENTIC_USER, sharepoint_credential=credential
        )

        assert error is None
        credential.token.assert_not_awaited()
        [(url, _)] = storage.requests
        assert "/shares/" in url
        assert url != DOWNLOAD_URL
        assert finished(telemetry, OUTBOUND_SPAN) == []
        attributes = {"files.download.route": "content_url", "http.response.status_code": 200}
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.UNSET,
            "attributes": attributes,
            "events": [],
        }
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]
        assert logged_warnings(caplog) == []

    @pytest.mark.parametrize("key", ["tempauth", "TempAuth"])
    async def test_records_a_pre_authorized_url(self, telemetry, key):
        url = f"{DOWNLOAD_URL}&{key}={PRE_AUTHORIZED_VALUE}"
        storage = Storage()

        await download(storage, url=url, sharepoint_credential=sharepoint_credential())

        assert storage.requests == [(url, f"Bearer {SHAREPOINT_TOKEN}")]
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == request_attributes(pre_authorized=True)
        assert points(telemetry, DOWNLOAD_COUNTER) == [(request_attributes(pre_authorized=True), 1)]

    @pytest.mark.parametrize(
        "status, error_type, why",
        [
            # The URL has no expiry to read, so it's unknown, which isn't known to have expired.
            (
                401,
                FileAccessError,
                {"files.download.url.expired": "unknown", "files.download.error_reason": "refused"},
            ),
            (
                403,
                FileAccessError,
                {"files.download.url.expired": "unknown", "files.download.error_reason": "refused"},
            ),
            (500, FileDownloadError, {"files.download.error_reason": "failed"}),
        ],
    )
    async def test_records_the_status_of_a_failed_request(self, telemetry, status, error_type, why):
        error = await download(Storage(status), sharepoint_credential=sharepoint_credential())

        attributes = {**request_attributes(status=status), **why}
        assert type(error) is error_type
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.ERROR,
            "attributes": attributes,
            "events": ["exception"],
        }
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    # An HTML 401 with no code.
    @pytest.mark.parametrize(
        "seconds, error_type, expired, reason",
        [
            pytest.param(HOUR, FileAccessError, "false", "refused", id="refused, an hour from now"),
            pytest.param(-HOUR, FileUrlExpiredError, "true", "expired", id="expired, an hour ago"),
        ],
    )
    async def test_records_a_401_for_a_url_with_an_expiry(self, telemetry, seconds, error_type, expired, reason):
        storage = Storage(401, headers=HTML_TYPE, body="<html>401 UNAUTHORIZED</html>")

        error = await download(
            storage, url=url_with_expiry(expiry_in(seconds)), sharepoint_credential=sharepoint_credential()
        )

        attributes = {
            **request_attributes(status=401, pre_authorized=True),
            "files.download.url.expired": expired,
            "files.download.error_reason": reason,
        }
        assert type(error) is error_type
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.ERROR,
            "attributes": attributes,
            "events": ["exception"],
        }
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_records_sharepoints_error_code_on_the_span_not_the_counter(self, telemetry):
        storage = Storage(401, headers=JSON_TYPE, body=json_error("unauthenticated"))

        error = await download(
            storage, url=url_with_expiry(expiry_in(HOUR)), sharepoint_credential=sharepoint_credential()
        )

        counted = {
            **request_attributes(status=401, pre_authorized=True),
            "files.download.url.expired": "false",
            "files.download.error_reason": "refused",
        }
        assert isinstance(error, FileAccessError)
        assert (error.actor, error.error_code) == ("app", "unauthenticated")
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == {**counted, "files.download.error_code": "unauthenticated"}
        assert points(telemetry, DOWNLOAD_COUNTER) == [(counted, 1)]

    @pytest.mark.parametrize(
        "status, headers, reason",
        [
            (404, {}, "not_found"),
            (429, {"retry-after": "30"}, "throttled"),
            (503, {"retry-after": "30"}, "throttled"),
            (503, {}, "failed"),
        ],
    )
    async def test_records_other_statuses_without_reading_the_urls_expiry(self, telemetry, status, headers, reason):
        storage = Storage(status, headers=headers)

        error = await download(
            storage, url=url_with_expiry(expiry_in(HOUR)), sharepoint_credential=sharepoint_credential()
        )

        attributes = {**request_attributes(status=status, pre_authorized=True), "files.download.error_reason": reason}
        assert type(error) is FileDownloadError
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.ERROR,
            "attributes": attributes,
            "events": ["exception"],
        }
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_records_a_request_that_throws_without_a_status(self, telemetry):
        storage = Storage(error=httpx2.ConnectError("socket hang up"))

        error = await download(storage, sharepoint_credential=sharepoint_credential())

        attributes = {**request_attributes(status=None), "files.download.error_reason": "network"}
        assert isinstance(error, httpx2.ConnectError)
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.ERROR,
            "attributes": attributes,
            "events": ["exception"],
        }
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_counts_a_request_cancelled_while_in_flight(self, telemetry):
        storage = StalledStorage()

        task = asyncio.create_task(download(storage, sharepoint_credential=sharepoint_credential()))
        await storage.stalled.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        # The counter tells a cancellation from a network failure. The span records it as an error, so a cancelled
        # download doesn't look like a success.
        attributes = {**request_attributes(status=None), "files.download.error_reason": "cancelled"}
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.ERROR,
            "attributes": attributes,
            "events": ["exception"],
        }
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_counts_a_request_cancelled_while_its_error_body_is_read(self, telemetry):
        storage = StalledStorage(500)

        task = asyncio.create_task(download(storage, sharepoint_credential=sharepoint_credential()))
        await storage.stalled.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        # Cancelled before the status was classified, so there's no error reason, but the span is still an error.
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span)["status"] == StatusCode.ERROR
        assert summary(span)["events"] == ["exception"]
        assert summary(span)["attributes"] == request_attributes(status=500)
        assert points(telemetry, DOWNLOAD_COUNTER) == [(request_attributes(status=500), 1)]


class TestADownloadWithTheBotsSettings:
    async def test_records_the_certificate(self, certificate, msal, telemetry):
        app = create_app(client_secret=CLIENT_SECRET, client_certificate_path=str(certificate.pem))
        storage = Storage()

        await download(storage, sharepoint_credential=bot_credential(app))

        assert msal.requests() == [("certificate", SCOPE, ATTACHMENT_TENANT)]
        assert storage.requests == [(DOWNLOAD_URL, f"Bearer {CERTIFICATE_TOKEN}")]
        [outbound] = finished(telemetry, OUTBOUND_SPAN)
        assert dict(outbound.attributes) == outbound_attributes()
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == request_attributes()

    async def test_records_the_token_function(self, msal, telemetry):
        calls: list[tuple[Any, Optional[str]]] = []

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            calls.append((scope, tenant_id))
            return FUNCTION_TOKEN

        app = create_app(client_secret=CLIENT_SECRET, token=token)
        storage = Storage()

        await download(storage, sharepoint_credential=bot_credential(app))

        assert calls == [(SCOPE, ATTACHMENT_TENANT)]
        assert msal.requests() == []
        assert storage.requests == [(DOWNLOAD_URL, f"Bearer {FUNCTION_TOKEN}")]
        [outbound] = finished(telemetry, OUTBOUND_SPAN)
        assert dict(outbound.attributes) == outbound_attributes(kind="token_function")
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == request_attributes(kind="token_function")

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param(lambda c: {"managed_identity_client_id": "system"}, id="FIC"),
            pytest.param(
                lambda c: {"client_secret": CLIENT_SECRET, "managed_identity_client_id": "system"}, id="secret and FIC"
            ),
            pytest.param(
                lambda c: {
                    "client_secret": CLIENT_SECRET,
                    "client_certificate_path": str(c.pem),
                    "managed_identity_client_id": "system",
                },
                id="secret, a certificate and FIC",
            ),
        ],
    )
    async def test_records_the_federated_identity_credential(self, certificate, msal, telemetry, options):
        app = create_app(**options(certificate))
        storage = Storage()

        await download(storage, sharepoint_credential=bot_credential(app))

        assert msal.requests() == [("assertion", SCOPE, ATTACHMENT_TENANT)]
        assert storage.requests == [(DOWNLOAD_URL, f"Bearer {ASSERTION_TOKEN}")]
        [outbound] = finished(telemetry, OUTBOUND_SPAN)
        assert dict(outbound.attributes) == outbound_attributes(kind="federated_identity")
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == request_attributes(kind="federated_identity")

    async def test_sends_a_pre_authorized_url_without_requesting_a_token_when_the_bot_has_only_a_client_secret(
        self, msal, telemetry
    ):
        app = create_app(client_secret=CLIENT_SECRET)
        storage = Storage()

        assert await download(storage, url=PRE_AUTHORIZED_URL, sharepoint_credential=bot_credential(app)) is None

        attributes = request_attributes(reason="no_credential", kind="none", pre_authorized=True)
        assert msal.requests() == []
        assert storage.requests == [(PRE_AUTHORIZED_URL, None)]
        assert finished(telemetry, OUTBOUND_SPAN) == []
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes) == attributes
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_stops_a_url_that_isnt_pre_authorized_when_the_bot_has_only_a_client_secret(self, msal, telemetry):
        app = create_app(client_secret=CLIENT_SECRET)
        storage = Storage()

        error = await download(storage, sharepoint_credential=bot_credential(app))

        attributes = request_attributes(reason="no_credential", kind="none", stopped=True)
        assert isinstance(error, FileSharePointTokenError)
        assert error.reason == "no_credential"
        assert msal.requests() == []
        assert storage.requests == []
        assert finished(telemetry, OUTBOUND_SPAN) == []
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.ERROR,
            "attributes": attributes,
            "events": ["exception"],
        }
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    # A token function that returns a token issued for a client secret: it isn't sent.

    async def test_sends_a_pre_authorized_url_without_a_secrets_token_and_records_client_secret_token(
        self, msal, telemetry
    ):
        calls: list[tuple[Any, Optional[str]]] = []

        def token(scope: Any, tenant_id: Optional[str]) -> str:
            calls.append((scope, tenant_id))
            return SECRET_TOKEN

        app = create_app(client_secret=CLIENT_SECRET, token=token)
        storage = Storage()

        assert await download(storage, url=PRE_AUTHORIZED_URL, sharepoint_credential=bot_credential(app)) is None

        attributes = request_attributes(reason="client_secret_token", kind="token_function", pre_authorized=True)
        assert calls == [(SCOPE, ATTACHMENT_TENANT)]
        assert storage.requests == [(PRE_AUTHORIZED_URL, None)]
        [outbound] = finished(telemetry, OUTBOUND_SPAN)
        assert summary(outbound) == {
            "kind": SpanKind.CLIENT,
            "status": StatusCode.UNSET,
            "attributes": outbound_attributes(result="none", kind="token_function"),
            "events": [],
        }
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.UNSET,
            "attributes": attributes,
            "events": [],
        }
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_stops_a_url_that_isnt_pre_authorized_for_a_secrets_token_and_warns_once(
        self, msal, telemetry, caplog
    ):
        app = create_app(client_secret=CLIENT_SECRET, token=lambda scope, tenant_id: SECRET_TOKEN)
        caplog.clear()
        storage = Storage()

        errors = [await download(storage, sharepoint_credential=bot_credential(app)) for _ in range(2)]

        attributes = request_attributes(reason="client_secret_token", kind="token_function", stopped=True)
        assert all(isinstance(error, FileSharePointTokenError) for error in errors)
        assert [getattr(error, "reason", None) for error in errors] == ["client_secret_token"] * 2
        assert storage.requests == []
        assert msal.requests() == []
        assert [summary(span) for span in finished(telemetry, OUTBOUND_SPAN)] == [
            {
                "kind": SpanKind.CLIENT,
                "status": StatusCode.UNSET,
                "attributes": outbound_attributes(result="none", kind="token_function"),
                "events": [],
            }
        ] * 2
        assert [summary(span) for span in finished(telemetry, DOWNLOAD_SPAN)] == [
            {
                "kind": SpanKind.INTERNAL,
                "status": StatusCode.ERROR,
                "attributes": attributes,
                "events": ["exception"],
            }
        ] * 2
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 2)]
        [warning] = logged_warnings(caplog)
        assert warning.startswith(
            "The token function returned a SharePoint token issued for a client secret. SharePoint doesn't support "
            "tokens issued for a client secret for file downloads, so it isn't sent."
        )

    async def test_records_each_failure_and_warns_once(self, certificate, msal, telemetry, caplog):
        msal.failures["certificate"] = INVALID_CLIENT
        app = create_app(client_secret=CLIENT_SECRET, client_certificate_path=str(certificate.pem))
        caplog.clear()
        storage = Storage()

        for _ in range(2):
            assert await download(storage, url=PRE_AUTHORIZED_URL, sharepoint_credential=bot_credential(app)) is None

        assert storage.requests == [(PRE_AUTHORIZED_URL, None)] * 2
        assert [summary(span) for span in finished(telemetry, OUTBOUND_SPAN)] == [
            {
                "kind": SpanKind.CLIENT,
                "status": StatusCode.ERROR,
                "attributes": outbound_attributes(result="failed", error_code="AADSTS700027"),
                "events": ["exception"],
            }
        ] * 2
        assert points(telemetry, DOWNLOAD_COUNTER) == [
            (request_attributes(reason="credential_failed", pre_authorized=True), 2)
        ]
        [warning] = logged_warnings(caplog)
        assert re.fullmatch(
            r"A file download couldn't get a SharePoint token with the certificate from "
            r"client_certificate_path \(CLIENT_CERTIFICATE_PATH\)\. Without one, only pre-authorized download URLs are "
            r"fetched, and other downloads fail: .*AADSTS700027.*",
            warning,
        )

    async def test_records_and_logs_nothing_sensitive(self, certificate, msal, telemetry, caplog):
        app = create_app(
            client_secret=CLIENT_SECRET,
            client_certificate_path=str(certificate.pfx),
            client_certificate_password=PFX_PASSWORD,
        )
        secret_only = create_app(client_secret=CLIENT_SECRET)
        with_secret_token = create_app(token=lambda scope, tenant_id: SECRET_TOKEN)
        expiry = expiry_in(HOUR)
        refusing = Storage(401, headers=JSON_TYPE, body=json_error("unauthenticated"))
        caplog.clear()
        caplog.set_level(logging.DEBUG, logger="microsoft_teams")
        tokens = app._token_manager
        tokens.record_configured_credentials()
        secret_only._token_manager.record_configured_credentials()
        await tokens.get_app_token(SCOPE)
        await download(Storage(), url=PRE_AUTHORIZED_URL, sharepoint_credential=bot_credential(app))
        refused = await download(refusing, url=url_with_expiry(expiry), sharepoint_credential=bot_credential(app))
        await download(Storage(), url=PRE_AUTHORIZED_URL, sharepoint_credential=bot_credential(secret_only))
        stopped = await download(Storage(), sharepoint_credential=bot_credential(secret_only))
        stopped_for_a_secrets_token = await download(Storage(), sharepoint_credential=bot_credential(with_secret_token))
        msal.failures["certificate"] = INVALID_CLIENT
        await download(Storage(), url=PRE_AUTHORIZED_URL, sharepoint_credential=bot_credential(app))
        stopped_after_a_failure = await download(Storage(), sharepoint_credential=bot_credential(app))

        values = recorded_values(telemetry)
        logged = [record.getMessage() for record in caplog.records if record.name.startswith("microsoft_teams")]

        assert isinstance(refused, FileAccessError) and refused.actor == "app"
        assert isinstance(stopped, FileSharePointTokenError)
        assert isinstance(stopped_for_a_secrets_token, FileSharePointTokenError)
        assert stopped_for_a_secrets_token.reason == "client_secret_token"
        assert isinstance(stopped_after_a_failure, FileSharePointTokenError)
        assert "pfx" in values
        assert SCOPE in values
        assert "unauthenticated" in values
        assert logged
        recorded = "\n".join(values)
        for sensitive in [
            CLIENT_SECRET,
            SECRET_TOKEN,
            CERTIFICATE_TOKEN,
            PFX_PASSWORD,
            certificate.pfx_base64,
            str(certificate.pfx),
            certificate.pfx.parent.name,
            certificate.thumbprint,
            certificate.thumbprint.upper(),
            CLIENT_ID,
            CONFIGURED_TENANT,
            ATTACHMENT_TENANT,
            CONVERSATION_TENANT,
            PRE_AUTHORIZED_VALUE,
            DOWNLOAD_URL,
            "user_contoso_com",
            "test-item-id",
            expiry,
            SERVICE_MESSAGE,
            "/personal/",
            "report.pdf",
        ]:
            assert sensitive not in recorded
            assert not [message for message in logged if sensitive in message], sensitive


LINK = "https://contoso-my.sharepoint.com/:b:/g/personal/a/EaBcDeF?e=xYz12"


async def read_as_agentic_user(storage: Storage, *, link: Optional[str] = LINK) -> Optional[Exception]:
    """Download a file on an agentic user's turn, through its sharing link unless `link` is `None`."""
    return await download(storage, url=link, content_url=CONTENT_URL, tenant_id=None, credential=AGENTIC_USER)


def recorded_text(telemetry: Telemetry) -> str:
    """Every attribute value, status description and event on the download spans, as one string."""
    parts: list[str] = []
    for span in finished(telemetry, DOWNLOAD_SPAN):
        parts += [str(value) for value in (span.attributes or {}).values()]
        parts.append(span.status.description or "")
        parts += [event.name + str(dict(event.attributes or {})) for event in span.events]
    return " ".join(parts)


class TestAnAgenticUserRead:
    async def test_records_the_content_url_route_when_the_download_url_has_a_tempauth_parameter(self, telemetry):
        assert await read_as_agentic_user(Storage(), link=f"{LINK}&tempauth=v1.abc") is None

        attributes = {"files.download.route": "content_url", "http.response.status_code": 200}
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes or {}) == attributes
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_drops_a_graph_error_code_that_isnt_an_identifier(self, telemetry, caplog):
        bad_code = "u!c2VjcmV0\nforged"
        storage = Storage(403, headers=JSON_TYPE, body=json.dumps({"error": {"code": bad_code, "message": "no"}}))

        error = await read_as_agentic_user(storage)

        assert isinstance(error, FileAccessError)
        assert isinstance(error.__cause__, FileAccessError)
        assert (error.error_code, error.__cause__.error_code) == (None, None)
        assert "u!c2VjcmV0" not in str(error) and "\n" not in str(error)
        assert str(error).endswith("The file's sharing link was also tried and failed (status 403); see __cause__.")
        assert logged_warnings(caplog) == [
            "the file's sharing link couldn't be read (status 403), so the SDK is reading its content_url on the "
            "developer's behalf"
        ]
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert "files.download.error_code" not in dict(span.attributes or {})

    @pytest.mark.parametrize("length,kept", [(64, True), (65, False)], ids=["64 characters", "65 characters"])
    async def test_keeps_a_graph_error_code_of_up_to_64_characters(self, telemetry, caplog, length, kept):
        code = "a" * length
        storage = Storage(403, headers=JSON_TYPE, body=json.dumps({"error": {"code": code, "message": "no"}}))

        error = await read_as_agentic_user(storage)

        assert isinstance(error, FileAccessError)
        assert error.error_code == (code if kept else None)
        assert (f"code {code}" in str(error)) is kept
        assert (f"code {code}" in logged_warnings(caplog)[0]) is kept
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert ("files.download.error_code" in dict(span.attributes or {})) is kept

    async def test_records_the_link_route_on_a_link_read(self, telemetry):
        assert await read_as_agentic_user(Storage()) is None

        attributes = {"files.download.route": "link", "http.response.status_code": 200}
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes or {}) == attributes
        assert span.status.status_code == StatusCode.UNSET
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_records_the_error_code_on_the_span_only(self, telemetry):
        error = await read_as_agentic_user(Storage(401, headers=JSON_TYPE, body=json_error("unauthenticated")))

        assert isinstance(error, FileAccessError)
        attributes = {
            "files.download.route": "link",
            "http.response.status_code": 401,
            "files.download.error_reason": "refused",
        }
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.ERROR,
            "attributes": {**attributes, "files.download.error_code": "unauthenticated"},
            "events": [],
        }
        assert span.status.description is None
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_records_the_content_url_route_on_a_failed_content_url_read(self, telemetry):
        error = await read_as_agentic_user(Storage(403, headers=JSON_TYPE, body=json_error("accessDenied")), link=None)

        assert isinstance(error, FileAccessError)
        assert points(telemetry, DOWNLOAD_COUNTER) == [
            (
                {
                    "files.download.route": "content_url",
                    "http.response.status_code": 403,
                    "files.download.error_reason": "refused",
                },
                1,
            )
        ]

    async def test_records_the_reason_for_a_status_other_than_401_or_403(self, telemetry):
        error = await read_as_agentic_user(Storage(404, headers=JSON_TYPE, body=json_error("itemNotFound")), link=None)

        assert isinstance(error, FileDownloadError)
        assert points(telemetry, DOWNLOAD_COUNTER) == [
            (
                {
                    "files.download.route": "content_url",
                    "http.response.status_code": 404,
                    "files.download.error_reason": "not_found",
                },
                1,
            )
        ]

    async def test_records_both_requests_and_the_links_status_when_it_falls_back(self, telemetry):
        def respond(request: httpx2.Request) -> httpx2.Response:
            if "/shares/" + encode_sharing_url(LINK) + "/" in str(request.url):
                return httpx2.Response(403, headers=JSON_TYPE, text=json_error("accessDenied"))
            return httpx2.Response(200, content=b"file-bytes")

        storage = Storage()
        storage.handler = respond  # type: ignore[method-assign]

        assert await read_as_agentic_user(storage) is None

        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert summary(span) == {
            "kind": SpanKind.INTERNAL,
            "status": StatusCode.UNSET,
            "attributes": {
                "files.download.route": "fallback",
                "files.download.link_status": 403,
                "http.response.status_code": 200,
            },
            "events": [],
        }
        assert points(telemetry, DOWNLOAD_COUNTER) == [
            (
                {
                    "files.download.route": "link",
                    "http.response.status_code": 403,
                    "files.download.error_reason": "refused",
                },
                1,
            ),
            ({"files.download.route": "fallback", "http.response.status_code": 200}, 1),
        ]

    async def test_records_the_content_url_reads_outcome_and_both_requests_when_the_fallback_also_fails(
        self, telemetry
    ):
        def respond(request: httpx2.Request) -> httpx2.Response:
            if "/shares/" + encode_sharing_url(LINK) + "/" in str(request.url):
                return httpx2.Response(404, headers=JSON_TYPE, text=json_error("itemNotFound"))
            return httpx2.Response(403, headers=JSON_TYPE, text=json_error("accessDenied"))

        storage = Storage()
        storage.handler = respond  # type: ignore[method-assign]

        assert isinstance(await read_as_agentic_user(storage), FileAccessError)

        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert (dict(span.attributes or {}), span.status.status_code) == (
            {
                "files.download.route": "fallback",
                "files.download.link_status": 404,
                "http.response.status_code": 403,
                "files.download.error_reason": "refused",
                "files.download.error_code": "accessDenied",
            },
            StatusCode.ERROR,
        )
        assert points(telemetry, DOWNLOAD_COUNTER) == [
            (
                {
                    "files.download.route": "link",
                    "http.response.status_code": 404,
                    "files.download.error_reason": "not_found",
                },
                1,
            ),
            (
                {
                    "files.download.route": "fallback",
                    "http.response.status_code": 403,
                    "files.download.error_reason": "refused",
                },
                1,
            ),
        ]

    async def test_surfaces_a_cancel_while_the_fallbacks_token_is_acquired_without_a_fallback_request(
        self, telemetry, caplog
    ):
        waiting = asyncio.Event()
        tokens = 0

        async def second_token_waits() -> Optional[str]:
            nonlocal tokens
            tokens += 1
            if tokens == 1:
                return "agent-token"
            waiting.set()
            await asyncio.Event().wait()
            return "agent-token"

        storage = Storage(403, headers=JSON_TYPE, body=json_error("accessDenied"))
        credential = GraphCredential(actor="agentic_user", token=second_token_waits)
        task = asyncio.create_task(
            download(storage, url=LINK, content_url=CONTENT_URL, tenant_id=None, credential=credential)
        )
        await asyncio.wait_for(waiting.wait(), 5)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(storage.requests) == 1
        assert len(logged_warnings(caplog)) == 1
        assert points(telemetry, DOWNLOAD_COUNTER) == [
            (
                {
                    "files.download.route": "link",
                    "http.response.status_code": 403,
                    "files.download.error_reason": "refused",
                },
                1,
            )
        ]
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert (dict(span.attributes or {}), span.status.status_code) == (
            {"files.download.route": "fallback", "files.download.link_status": 403},
            StatusCode.ERROR,
        )

    async def test_records_a_network_failure_with_no_status(self, telemetry):
        error = await read_as_agentic_user(Storage(error=httpx2.ConnectError("unreachable")))

        assert isinstance(error, httpx2.ConnectError)
        attributes = {"files.download.route": "link", "files.download.error_reason": "network"}
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert (dict(span.attributes or {}), span.status.status_code) == (attributes, StatusCode.ERROR)
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_records_a_read_cancelled_while_in_flight(self, telemetry):
        storage = StalledStorage()

        task = asyncio.create_task(read_as_agentic_user(storage))
        await storage.stalled.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        attributes = {"files.download.route": "link", "files.download.error_reason": "cancelled"}
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert (dict(span.attributes or {}), span.status.status_code, span.events) == (
            attributes,
            StatusCode.ERROR,
            (),
        )
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_counts_a_read_cancelled_while_its_error_body_is_read_once(self, telemetry):
        storage = StalledStorage(403)

        task = asyncio.create_task(read_as_agentic_user(storage))
        await storage.stalled.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert points(telemetry, DOWNLOAD_COUNTER) == [
            ({"files.download.route": "link", "http.response.status_code": 403}, 1)
        ]
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert span.status.status_code == StatusCode.ERROR

    async def test_records_a_span_but_no_request_when_the_token_cannot_be_acquired(self, telemetry):
        async def raises() -> Optional[str]:
            raise RuntimeError("AADSTS700016: no such app")

        credential = GraphCredential(actor="agentic_user", token=raises)

        error = await download(Storage(), url=LINK, content_url=CONTENT_URL, tenant_id=None, credential=credential)

        assert isinstance(error, FileCredentialError)
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert (dict(span.attributes or {}), span.status.status_code) == (
            {"files.download.route": "link"},
            StatusCode.ERROR,
        )
        assert points(telemetry, DOWNLOAD_COUNTER) == []

    async def test_ends_the_span_before_the_caller_reads_the_bytes(self, telemetry):
        target = FileFetchTarget(scope="personal", download_url=LINK, content_url=CONTENT_URL)
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(Storage().handler)) as client:
            async with open_file_stream(target, client=client, credential=AGENTIC_USER):
                assert len(finished(telemetry, DOWNLOAD_SPAN)) == 1

    async def test_records_no_link_content_url_or_service_text(self, telemetry):
        await read_as_agentic_user(Storage(404, headers=JSON_TYPE, body=json_error("itemNotFound")))
        await read_as_agentic_user(Storage(403, headers=JSON_TYPE, body=json_error("accessDenied")), link=None)

        recorded = recorded_text(telemetry)
        assert len(finished(telemetry, DOWNLOAD_SPAN)) == 2
        assert SERVICE_MESSAGE not in recorded
        assert "u!" not in recorded
        assert CONTENT_URL not in recorded
        assert LINK not in recorded
        assert "agent-token" not in recorded

    @pytest.mark.parametrize(
        "status,code,reason",
        [
            (404, "itemNotFound", "not_found"),
            (429, "activityLimitReached", "throttled"),
            (500, "generalException", "failed"),
            (409, "conflict", "failed"),
        ],
    )
    async def test_records_the_reason_and_the_code_for_a_failed_content_url_read(
        self, telemetry, status: int, code: str, reason: str
    ):
        error = await read_as_agentic_user(Storage(status, headers=JSON_TYPE, body=json_error(code)), link=None)

        assert isinstance(error, FileDownloadError)
        attributes = {
            "files.download.route": "content_url",
            "http.response.status_code": status,
            "files.download.error_reason": reason,
        }
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert dict(span.attributes or {}) == {**attributes, "files.download.error_code": code}
        assert points(telemetry, DOWNLOAD_COUNTER) == [(attributes, 1)]

    async def test_sends_nothing_and_counts_nothing_when_the_caller_cancels_while_the_token_is_acquired(
        self, telemetry
    ):
        waiting = asyncio.Event()

        async def token_waits() -> Optional[str]:
            waiting.set()
            await asyncio.Event().wait()
            return "agent-token"

        storage = Storage()
        credential = GraphCredential(actor="agentic_user", token=token_waits)
        task = asyncio.create_task(
            download(storage, url=LINK, content_url=CONTENT_URL, tenant_id=None, credential=credential)
        )
        await waiting.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert storage.requests == []
        assert points(telemetry, DOWNLOAD_COUNTER) == []
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert (dict(span.attributes or {}), span.status.status_code) == (
            {"files.download.route": "link"},
            StatusCode.ERROR,
        )

    @pytest.mark.parametrize(
        "raised",
        [ValueError("the developer's own code"), FileAccessError(403, "agentic_user")],
        ids=["value", "access"],
    )
    async def test_leaves_an_error_the_callers_own_code_raises_alone(self, telemetry, raised: Exception):
        target = FileFetchTarget(scope="personal", download_url=LINK, content_url=CONTENT_URL)
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(Storage().handler)) as client:
            with pytest.raises(type(raised)) as err:
                async with open_file_stream(target, client=client, credential=AGENTIC_USER):
                    assert not trace.get_current_span().get_span_context().is_valid
                    raise raised

        assert err.value is raised
        assert points(telemetry, DOWNLOAD_COUNTER) == [
            ({"files.download.route": "link", "http.response.status_code": 200}, 1)
        ]
        [span] = finished(telemetry, DOWNLOAD_SPAN)
        assert span.status.status_code == StatusCode.UNSET
