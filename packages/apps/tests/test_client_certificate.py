"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

# pyright: basic

import base64
import datetime
import hashlib
import hmac
import itertools
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from microsoft_teams.apps import App
from microsoft_teams.apps.client_certificate import ClientCertificateCredentials, load_certificate
from microsoft_teams.apps.options import InternalAppOptions

CLIENT_ID = "test-client-id"
TENANT_ID = "test-tenant-id"
SCOPE = "https://contoso.sharepoint.com/.default"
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
TOKEN_MANAGER_LOGGER = "microsoft_teams.apps.token_manager"
TOKEN = jwt.encode({"appidacr": "2"}, "a-test-signing-key-of-at-least-32-bytes", algorithm="HS256")
PASSWORD = "the-certificate-password"

PATH_SETTING = "client_certificate_path (CLIENT_CERTIFICATE_PATH)"
BASE64_SETTING = "client_certificate_base64 (CLIENT_CERTIFICATE_BASE64)"
ENCRYPTED = "the private key is encrypted. Set client_certificate_password (CLIENT_CERTIFICATE_PASSWORD)"
WRONG_PASSWORD = "the password is wrong or the file is damaged"
NO_MATCH = "none of the certificates in the file matches the private key"
NOT_RSA = "the certificate must use an RSA key; Microsoft Entra ID supports only RSA"

# Object identifiers, for building a PFX by hand and checking how one was encrypted.
DATA = "1.2.840.113549.1.7.1"
KEY_BAG = "1.2.840.113549.1.12.10.1.1"
CERT_BAG = "1.2.840.113549.1.12.10.1.3"
X509_CERTIFICATE = "1.2.840.113549.1.9.22.1"
SHA1 = "1.3.14.3.2.26"
SHA256 = "2.16.840.1.101.3.4.2.1"
AES_256_CBC = "2.16.840.1.101.3.4.1.42"
PBE_SHA1_3DES = "1.2.840.113549.1.12.1.3"
RSA_ENCRYPTION = "1.2.840.113549.1.1.1"
RSASSA_PSS = "1.2.840.113549.1.1.10"
SHA256_WITH_RSA = "1.2.840.113549.1.1.11"


class FakeClient:
    def __init__(self, client_id: str, client_credential: Any = None, authority: Optional[str] = None, **_: Any):
        self.client_credential = client_credential
        self.authority = authority

    def acquire_token_for_client(self, scopes: list[str], **_: Any) -> dict[str, Any]:
        return {"access_token": TOKEN}


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def clients(monkeypatch: pytest.MonkeyPatch) -> list[FakeClient]:
    """The MSAL clients the token manager makes."""
    made: list[FakeClient] = []

    def make(*args: Any, **kwargs: Any) -> FakeClient:
        made.append(FakeClient(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr("microsoft_teams.apps.token_manager.ConfidentialClientApplication", make)
    return made


@dataclass
class Pki:
    key: rsa.RSAPrivateKey
    certificate: x509.Certificate
    """The certificate for key, issued by the CA."""
    ca: x509.Certificate
    other_key: rsa.RSAPrivateKey
    ec_key: ec.EllipticCurvePrivateKey
    ec_certificate: x509.Certificate


def issue(subject: str, key: Any, issuer: str, issuer_key: Any, rsa_padding: Any = None) -> x509.Certificate:
    now = datetime.datetime.now(datetime.timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(issuer_key, hashes.SHA256(), rsa_padding=rsa_padding)
    )


@pytest.fixture(scope="module")
def pki() -> Pki:
    """A CA, a certificate it issued and a few other keys, made here so that no private key is checked in."""
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ec_key = ec.generate_private_key(ec.SECP256R1())
    return Pki(
        key=key,
        certificate=issue("teams-sdk-test", key, "teams-sdk-test-ca", ca_key),
        ca=issue("teams-sdk-test-ca", ca_key, "teams-sdk-test-ca", ca_key),
        other_key=rsa.generate_private_key(public_exponent=65537, key_size=2048),
        ec_key=ec_key,
        ec_certificate=issue("teams-sdk-test-ec", ec_key, "teams-sdk-test-ec", ec_key),
    )


@pytest.fixture
def write(tmp_path: Path) -> Callable[[bytes], str]:
    """Writes a certificate file and gives its path."""
    numbers = itertools.count()

    def write_file(content: bytes) -> str:
        path = tmp_path / f"certificate-{next(numbers)}"
        path.write_bytes(content)
        return str(path)

    return write_file


def pem(*certificates: x509.Certificate) -> bytes:
    return b"".join(certificate.public_bytes(serialization.Encoding.PEM) for certificate in certificates)


def key_pem(
    key: Any,
    private_format: serialization.PrivateFormat = serialization.PrivateFormat.PKCS8,
    password: Optional[str] = None,
) -> bytes:
    encryption = serialization.BestAvailableEncryption(password.encode()) if password else serialization.NoEncryption()
    return key.private_bytes(serialization.Encoding.PEM, private_format, encryption)


def pfx(
    key: Any,
    certificate: Optional[x509.Certificate],
    cas: Optional[list[x509.Certificate]] = None,
    *,
    password: Optional[str] = None,
    legacy: bool = False,
) -> bytes:
    """A PFX file. Modern ones use AES-256 and a SHA-256 MAC, like OpenSSL 3; legacy ones 3DES and a SHA-1 MAC."""
    if password is None:
        encryption = serialization.NoEncryption()
    else:
        builder = serialization.PrivateFormat.PKCS12.encryption_builder().kdf_rounds(2048)
        if legacy:
            builder = builder.key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC).hmac_hash(hashes.SHA1())
        else:
            builder = builder.key_cert_algorithm(pkcs12.PBES.PBESv2SHA256AndAES256CBC).hmac_hash(hashes.SHA256())
        encryption = builder.build(password.encode())
    return pkcs12.serialize_key_and_certificates(b"teams-sdk-test", key, certificate, cas, encryption)


def der(tag: int, content: bytes) -> bytes:
    size = len(content)
    if size < 0x80:
        return bytes([tag, size]) + content
    length = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(length)]) + length + content


def sequence(*items: bytes) -> bytes:
    return der(0x30, b"".join(items))


def octets(content: bytes) -> bytes:
    return der(0x04, content)


def explicit(content: bytes) -> bytes:
    return der(0xA0, content)


def integer(value: int) -> bytes:
    return der(0x02, value.to_bytes(value.bit_length() // 8 + 1, "big"))


def oid(dotted: str) -> bytes:
    first, second, *rest = (int(arc) for arc in dotted.split("."))
    content = b""
    for arc in (40 * first + second, *rest):
        groups = [arc & 0x7F]
        arc >>= 7
        while arc:
            groups.append(0x80 | (arc & 0x7F))
            arc >>= 7
        content += bytes(reversed(groups))
    return der(0x06, content)


def as_rsa_pss(encoded: bytes) -> bytes:
    """The DER with its rsaEncryption key algorithm changed to RSA-PSS with default parameters (same length)."""
    rsa_encryption = sequence(oid(RSA_ENCRYPTION), b"\x05\x00")
    assert encoded.count(rsa_encryption) == 1
    return encoded.replace(rsa_encryption, sequence(oid(RSASSA_PSS), sequence()))


def rsa_pss_key_pem(key: rsa.RSAPrivateKey) -> bytes:
    """The key as an RSA-PSS key in PKCS#8 PEM, like `openssl genpkey -algorithm RSA-PSS` writes."""
    pkcs8 = key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    encoded = base64.b64encode(as_rsa_pss(pkcs8))
    lines = b"\n".join(encoded[i : i + 64] for i in range(0, len(encoded), 64))
    return b"-----BEGIN PRIVATE KEY-----\n" + lines + b"\n-----END PRIVATE KEY-----\n"


def rsa_pss_certificate(key: rsa.RSAPrivateKey) -> x509.Certificate:
    """A self-signed certificate for the key as an RSA-PSS key."""
    tbs = as_rsa_pss(issue("teams-sdk-test-pss", key, "teams-sdk-test-pss", key).tbs_certificate_bytes)
    signature = key.sign(tbs, padding.PKCS1v15(), hashes.SHA256())
    return x509.load_der_x509_certificate(
        sequence(tbs, sequence(oid(SHA256_WITH_RSA), b"\x05\x00"), der(0x03, b"\x00" + signature))
    )


def pkcs12_mac_key(password: bytes, salt: bytes, iterations: int) -> bytes:
    """The key for a SHA-256 MAC, derived from the encoded password as in RFC 7292 appendix B.2."""
    block_size = 64

    def fill(data: bytes) -> bytes:
        size = block_size * -(-len(data) // block_size)
        return (data * (size // len(data) + 1))[:size] if data else b""

    digest = bytes([3]) * block_size + fill(salt) + fill(password)
    for _ in range(iterations):
        digest = hashlib.sha256(digest).digest()
    return digest


def pfx_with_mac_password(key: Any, certificate: x509.Certificate, mac_password: bytes) -> bytes:
    """
    An unencrypted PFX whose MAC was made with the given password bytes. Built by hand because an empty password
    is encoded two ways: as an empty BMPString (two zero bytes) or as no bytes at all.
    """
    key_bag = sequence(
        oid(KEY_BAG),
        explicit(
            key.private_bytes(
                serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        ),
    )
    cert_bag = sequence(
        oid(CERT_BAG),
        explicit(
            sequence(oid(X509_CERTIFICATE), explicit(octets(certificate.public_bytes(serialization.Encoding.DER))))
        ),
    )
    authenticated_safe = sequence(
        sequence(oid(DATA), explicit(octets(sequence(key_bag)))),
        sequence(oid(DATA), explicit(octets(sequence(cert_bag)))),
    )
    salt, iterations = b"teams-sdk-salt16", 2048
    mac = hmac.new(pkcs12_mac_key(mac_password, salt, iterations), authenticated_safe, hashlib.sha256).digest()
    mac_data = sequence(sequence(sequence(oid(SHA256), b"\x05\x00"), octets(mac)), octets(salt), integer(iterations))
    return sequence(integer(3), sequence(oid(DATA), explicit(octets(authenticated_safe))), mac_data)


def expected(key: Any, certificate: x509.Certificate) -> dict[str, str]:
    """What MSAL should be given for the key and its certificate, when the chain isn't sent."""
    return {
        "private_key": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode("ascii"),
        "thumbprint": certificate.fingerprint(hashes.SHA1()).hex(),
    }


def with_chain(credential: dict[str, str], *chain: x509.Certificate) -> dict[str, str]:
    return {**credential, "public_certificate": pem(*chain).decode("ascii")}


def because(reason: str, setting: str = PATH_SETTING) -> str:
    return f"Couldn't load the certificate from {setting}: {reason}"


def create_app(**options: Any) -> App:
    return App(client_id=CLIENT_ID, tenant_id=TENANT_ID, **options)


def token_manager_logs(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == TOKEN_MANAGER_LOGGER and record.levelno == level
    ]


async def loaded(clients: list[FakeClient], **options: Any) -> dict[str, Any]:
    """What MSAL is given for the certificate that the SharePoint tokens use."""
    tokens = create_app(**options)._token_manager

    assert str(await tokens.get_sharepoint_token(SCOPE, TENANT_ID)) == TOKEN
    [client] = clients
    return client.client_credential


async def rejected(caplog: pytest.LogCaptureFixture, **options: Any) -> str:
    """Why the certificate that the SharePoint tokens use is rejected. Checks that startup logged it once."""
    tokens = create_app(**options)._token_manager

    with pytest.raises(ValueError) as raised:
        await tokens.get_sharepoint_token(SCOPE, TENANT_ID)
    message = str(raised.value)
    assert token_manager_logs(caplog, logging.ERROR) == [
        f"{message}. File downloads won't get a token until this is fixed."
    ]
    return message


def test_the_hand_built_pfx_is_checked_against_its_mac_password(pki: Pki):
    data = pfx_with_mac_password(pki.key, pki.certificate, "pw".encode("utf-16-be") + b"\x00\x00")

    _, certificate, _ = pkcs12.load_key_and_certificates(data, b"pw")
    assert certificate == pki.certificate
    with pytest.raises(ValueError, match="Invalid password"):
        pkcs12.load_key_and_certificates(data, None)


class TestAPemFile:
    async def test_is_read(self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str]):
        path = write(key_pem(pki.key) + pem(pki.certificate))

        assert await loaded(clients, client_certificate_path=path) == expected(pki.key, pki.certificate)

    @pytest.mark.parametrize(
        "private_format,marker",
        [
            (serialization.PrivateFormat.PKCS8, b"-----BEGIN ENCRYPTED PRIVATE KEY-----"),
            (serialization.PrivateFormat.TraditionalOpenSSL, b"Proc-Type: 4,ENCRYPTED"),
        ],
        ids=["PKCS#8", "Proc-Type"],
    )
    async def test_with_an_encrypted_key_is_read_with_the_password(
        self,
        clients: list[FakeClient],
        pki: Pki,
        write: Callable[[bytes], str],
        private_format: serialization.PrivateFormat,
        marker: bytes,
    ):
        key = key_pem(pki.key, private_format, PASSWORD)
        assert marker in key
        path = write(key + pem(pki.certificate))

        credential = await loaded(clients, client_certificate_path=path, client_certificate_password=PASSWORD)

        assert credential == expected(pki.key, pki.certificate)

    @pytest.mark.parametrize(
        "private_format",
        [serialization.PrivateFormat.PKCS8, serialization.PrivateFormat.TraditionalOpenSSL],
        ids=["PKCS#8", "Proc-Type"],
    )
    @pytest.mark.parametrize(
        "password,reason",
        [(None, ENCRYPTED), ("", ENCRYPTED), ("the-wrong-password", WRONG_PASSWORD)],
        ids=["no password", "an empty password", "the wrong password"],
    )
    async def test_with_an_encrypted_key_is_rejected_with(
        self,
        caplog: pytest.LogCaptureFixture,
        pki: Pki,
        write: Callable[[bytes], str],
        private_format: serialization.PrivateFormat,
        password: Optional[str],
        reason: str,
    ):
        path = write(key_pem(pki.key, private_format, PASSWORD) + pem(pki.certificate))

        message = await rejected(caplog, client_certificate_path=path, client_certificate_password=password)

        assert message == because(reason)

    async def test_ignores_the_password_when_the_key_is_not_encrypted(
        self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(key_pem(pki.key) + pem(pki.certificate))

        credential = await loaded(clients, client_certificate_path=path, client_certificate_password=PASSWORD)

        assert credential == expected(pki.key, pki.certificate)

    @pytest.mark.parametrize(
        "private_format,label",
        [
            (serialization.PrivateFormat.TraditionalOpenSSL, b"-----BEGIN EC PRIVATE KEY-----"),
            (serialization.PrivateFormat.PKCS8, b"-----BEGIN PRIVATE KEY-----"),
        ],
        ids=["EC PRIVATE KEY", "PKCS#8"],
    )
    async def test_with_an_ec_key_is_rejected(
        self,
        caplog: pytest.LogCaptureFixture,
        pki: Pki,
        write: Callable[[bytes], str],
        private_format: serialization.PrivateFormat,
        label: bytes,
    ):
        key = key_pem(pki.ec_key, private_format)
        assert key.startswith(label)
        path = write(key + pem(pki.ec_certificate))

        assert await rejected(caplog, client_certificate_path=path) == because(NOT_RSA)

    async def test_with_an_rsa_pss_key_is_rejected(
        self, caplog: pytest.LogCaptureFixture, pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(rsa_pss_key_pem(pki.key) + pem(rsa_pss_certificate(pki.key)))

        assert await rejected(caplog, client_certificate_path=path) == because(NOT_RSA)

    async def test_signed_with_rsa_pss_is_read(
        self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str]
    ):
        pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)
        certificate = issue("teams-sdk-test-pss-signed", pki.key, "teams-sdk-test-pss-signed", pki.key, pss)
        path = write(key_pem(pki.key) + pem(certificate))

        assert await loaded(clients, client_certificate_path=path) == expected(pki.key, certificate)

    async def test_uses_the_certificate_that_matches_the_key_wherever_it_is(
        self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(pem(pki.ca) + key_pem(pki.key) + pem(pki.certificate))

        assert await loaded(clients, client_certificate_path=path) == expected(pki.key, pki.certificate)

    async def test_whose_key_matches_none_of_its_certificates_is_rejected(
        self, caplog: pytest.LogCaptureFixture, pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(key_pem(pki.other_key) + pem(pki.certificate, pki.ca))

        assert await rejected(caplog, client_certificate_path=path) == because(NO_MATCH)

    async def test_whose_key_cannot_be_read_is_rejected_with_the_librarys_message(
        self, caplog: pytest.LogCaptureFixture, pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(b"-----BEGIN PRIVATE KEY-----\nbm90IGEga2V5\n-----END PRIVATE KEY-----\n" + pem(pki.certificate))

        message = await rejected(caplog, client_certificate_path=path)

        assert message.startswith(because("Could not deserialize key data"))
        assert not message.endswith(".")

    @pytest.mark.parametrize(
        "library_message,reason",
        [("the key is damaged.", "the key is damaged"), ("", "ValueError")],
        ids=["ends with a period", "is empty"],
    )
    async def test_whose_key_cannot_be_read_is_rejected_with_a_readable_reason_when_the_librarys_message(
        self,
        caplog: pytest.LogCaptureFixture,
        pki: Pki,
        write: Callable[[bytes], str],
        monkeypatch: pytest.MonkeyPatch,
        library_message: str,
        reason: str,
    ):
        def fail(*args: Any, **kwargs: Any) -> Any:
            raise ValueError(library_message)

        monkeypatch.setattr("microsoft_teams.apps.client_certificate.serialization.load_pem_private_key", fail)
        path = write(key_pem(pki.key) + pem(pki.certificate))

        assert await rejected(caplog, client_certificate_path=path) == because(reason)


class TestAPfxFile:
    async def test_without_a_password_is_read(self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str]):
        path = write(pfx(pki.key, pki.certificate))

        assert await loaded(clients, client_certificate_path=path) == expected(pki.key, pki.certificate)

    @pytest.mark.parametrize("mac_password", [b"\x00\x00", b""], ids=["as an empty BMPString", "as no bytes"])
    @pytest.mark.parametrize("password", [None, ""], ids=["no password set", "an empty password set"])
    async def test_with_an_empty_password_is_read_however_the_password_was_encoded(
        self,
        clients: list[FakeClient],
        pki: Pki,
        write: Callable[[bytes], str],
        mac_password: bytes,
        password: Optional[str],
    ):
        path = write(pfx_with_mac_password(pki.key, pki.certificate, mac_password))

        credential = await loaded(clients, client_certificate_path=path, client_certificate_password=password)

        assert credential == expected(pki.key, pki.certificate)

    @pytest.mark.parametrize(
        "legacy,algorithms",
        [(False, (AES_256_CBC, SHA256)), (True, (PBE_SHA1_3DES, SHA1))],
        ids=["modern (AES-256, SHA-256)", "legacy (3DES, SHA-1)"],
    )
    async def test_with_a_password_is_read(
        self,
        clients: list[FakeClient],
        pki: Pki,
        write: Callable[[bytes], str],
        legacy: bool,
        algorithms: tuple[str, str],
    ):
        data = pfx(pki.key, pki.certificate, password=PASSWORD, legacy=legacy)
        assert all(oid(algorithm) in data for algorithm in algorithms)
        path = write(data)

        credential = await loaded(clients, client_certificate_path=path, client_certificate_password=PASSWORD)

        assert credential == expected(pki.key, pki.certificate)

    @pytest.mark.parametrize("legacy", [False, True], ids=["modern", "legacy"])
    @pytest.mark.parametrize(
        "password,reason",
        [(None, ENCRYPTED), ("", ENCRYPTED), ("the-wrong-password", WRONG_PASSWORD)],
        ids=["no password", "an empty password", "the wrong password"],
    )
    async def test_with_a_password_is_rejected_with(
        self,
        caplog: pytest.LogCaptureFixture,
        pki: Pki,
        write: Callable[[bytes], str],
        legacy: bool,
        password: Optional[str],
        reason: str,
    ):
        path = write(pfx(pki.key, pki.certificate, password=PASSWORD, legacy=legacy))

        message = await rejected(caplog, client_certificate_path=path, client_certificate_password=password)

        assert message == because(reason)

    @pytest.mark.parametrize(
        "contents,reason",
        [
            ("a key only", "the file has no certificate"),
            ("a certificate only", "the file has no private key"),
            ("a key and another key's certificate", NO_MATCH),
        ],
    )
    async def test_is_rejected_when_it_holds(
        self,
        caplog: pytest.LogCaptureFixture,
        pki: Pki,
        write: Callable[[bytes], str],
        contents: str,
        reason: str,
    ):
        key, certificate, cas = {
            "a key only": (pki.key, None, None),
            "a certificate only": (None, pki.certificate, None),
            "a key and another key's certificate": (pki.other_key, None, [pki.certificate]),
        }[contents]
        path = write(pfx(key, certificate, cas, password=PASSWORD))

        message = await rejected(caplog, client_certificate_path=path, client_certificate_password=PASSWORD)

        assert message == because(reason)

    async def test_that_cannot_be_read_is_rejected_with_the_librarys_message(
        self, caplog: pytest.LogCaptureFixture, write: Callable[[bytes], str]
    ):
        path = write(b"not a certificate file")

        assert await rejected(caplog, client_certificate_path=path) == because("Could not deserialize PKCS12 data")

    async def test_with_an_ec_key_is_rejected(
        self, caplog: pytest.LogCaptureFixture, pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(pfx(pki.ec_key, pki.ec_certificate))

        assert await rejected(caplog, client_certificate_path=path) == because(NOT_RSA)

    async def test_with_an_rsa_pss_key_is_rejected(
        self, caplog: pytest.LogCaptureFixture, pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(pfx(pki.key, rsa_pss_certificate(pki.key)))

        assert await rejected(caplog, client_certificate_path=path) == because(NOT_RSA)


class TestABase64Pfx:
    async def test_is_read_with_whitespace_around_and_inside_it(self, clients: list[FakeClient], pki: Pki):
        encoded = base64.b64encode(pfx(pki.key, pki.certificate, password=PASSWORD)).decode("ascii")
        wrapped = "\n " + "\r\n".join(encoded[i : i + 64] for i in range(0, len(encoded), 64)) + " \n"

        credential = await loaded(clients, client_certificate_base64=wrapped, client_certificate_password=PASSWORD)

        assert credential == expected(pki.key, pki.certificate)

    async def test_is_read_from_the_environment(
        self,
        clients: list[FakeClient],
        pki: Pki,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setenv("CLIENT_ID", CLIENT_ID)
        monkeypatch.setenv(
            "CLIENT_CERTIFICATE_BASE64",
            base64.b64encode(pfx(pki.key, pki.certificate, password=PASSWORD)).decode("ascii"),
        )
        monkeypatch.setenv("CLIENT_CERTIFICATE_PASSWORD", PASSWORD)
        tokens = App()._token_manager

        assert str(await tokens.get_sharepoint_token(SCOPE, TENANT_ID)) == TOKEN
        [client] = clients
        assert client.client_credential == expected(pki.key, pki.certificate)
        assert token_manager_logs(caplog, logging.INFO) == [
            f"Using the certificate from {BASE64_SETTING} for file downloads.",
        ]

    @pytest.mark.parametrize("value", ["not base64!", "QQ", " \n\t "], ids=["not base64", "missing padding", "blank"])
    async def test_that_is_not_base64_is_rejected(self, caplog: pytest.LogCaptureFixture, value: str):
        message = await rejected(caplog, client_certificate_base64=value)

        assert message == because(f"{BASE64_SETTING} isn't valid base64", BASE64_SETTING)

    async def test_that_is_not_a_pfx_is_rejected_with_the_librarys_message(self, caplog: pytest.LogCaptureFixture):
        message = await rejected(caplog, client_certificate_base64=base64.b64encode(b"not a pfx").decode("ascii"))

        assert message == because("Could not deserialize PKCS12 data", BASE64_SETTING)

    async def test_is_not_used_when_a_path_is_set_too(
        self,
        clients: list[FakeClient],
        pki: Pki,
        write: Callable[[bytes], str],
        caplog: pytest.LogCaptureFixture,
    ):
        path = write(key_pem(pki.key) + pem(pki.certificate))

        credential = await loaded(clients, client_certificate_path=path, client_certificate_base64="not base64!")

        assert credential == expected(pki.key, pki.certificate)
        assert token_manager_logs(caplog, logging.WARNING) == [
            f"Both {PATH_SETTING} and {BASE64_SETTING} are set. Using {PATH_SETTING}."
        ]
        assert token_manager_logs(caplog, logging.ERROR) == []


async def test_a_missing_file_is_rejected(caplog: pytest.LogCaptureFixture, tmp_path: Path):
    path = tmp_path / "missing.pfx"

    message = await rejected(caplog, client_certificate_path=str(path))

    assert message == because(f"the file {path} doesn't exist")


async def test_the_path_and_password_are_read_from_the_environment(
    clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("CLIENT_CERTIFICATE_PATH", write(pfx(pki.key, pki.certificate, password=PASSWORD)))
    monkeypatch.setenv("CLIENT_CERTIFICATE_PASSWORD", PASSWORD)
    tokens = App()._token_manager

    assert str(await tokens.get_sharepoint_token(SCOPE, TENANT_ID)) == TOKEN
    [client] = clients
    assert client.client_credential == expected(pki.key, pki.certificate)


class TestTheCertificateChain:
    async def test_is_not_sent_unless_asked_for(
        self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(key_pem(pki.key) + pem(pki.certificate, pki.ca))

        assert await loaded(clients, client_certificate_path=path) == expected(pki.key, pki.certificate)

    async def test_is_sent_leaf_first_from_a_pem_file(
        self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(pem(pki.ca) + key_pem(pki.key) + pem(pki.certificate))

        credential = await loaded(clients, client_certificate_path=path, send_x5c=True)

        assert credential == with_chain(expected(pki.key, pki.certificate), pki.certificate, pki.ca)

    @pytest.mark.parametrize("certificate_format", ["pem", "pfx"])
    async def test_is_sent_in_issuer_order_when_the_file_lists_the_root_first(
        self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str], certificate_format: str
    ):
        root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        intermediate_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        root = issue("teams-sdk-test-root", root_key, "teams-sdk-test-root", root_key)
        intermediate = issue("teams-sdk-test-intermediate", intermediate_key, "teams-sdk-test-root", root_key)
        leaf = issue("teams-sdk-test", pki.key, "teams-sdk-test-intermediate", intermediate_key)
        if certificate_format == "pem":
            path = write(pem(root) + key_pem(pki.key) + pem(leaf, pki.ca, intermediate))
            credential = await loaded(clients, client_certificate_path=path, send_x5c=True)
        else:
            path = write(pfx(pki.key, leaf, [root, pki.ca, intermediate], password=PASSWORD))
            credential = await loaded(
                clients, client_certificate_path=path, client_certificate_password=PASSWORD, send_x5c=True
            )

        assert credential == with_chain(expected(pki.key, leaf), leaf, intermediate, root)

    async def test_is_sent_leaf_first_from_a_pfx_file(
        self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(pfx(pki.key, pki.certificate, [pki.ca], password=PASSWORD))

        credential = await loaded(
            clients, client_certificate_path=path, client_certificate_password=PASSWORD, send_x5c=True
        )

        assert credential == with_chain(expected(pki.key, pki.certificate), pki.certificate, pki.ca)

    @pytest.mark.parametrize(
        "value,sent",
        [
            ("true", True),
            ("TRUE", True),
            (" true ", True),
            ("1", True),
            ("yes", True),
            ("on", True),
            ("false", False),
            ("0", False),
            ("", False),
        ],
    )
    async def test_is_sent_when_send_x5c_is_true_in_the_environment(
        self,
        clients: list[FakeClient],
        pki: Pki,
        write: Callable[[bytes], str],
        monkeypatch: pytest.MonkeyPatch,
        value: str,
        sent: bool,
    ):
        monkeypatch.setenv("SEND_X5C", value)
        path = write(key_pem(pki.key) + pem(pki.certificate))

        credential = await loaded(clients, client_certificate_path=path)

        assert ("public_certificate" in credential) == sent

    def test_an_invalid_send_x5c_in_the_environment_is_rejected(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("SEND_X5C", "ture")

        with pytest.raises(ValueError, match="SEND_X5C"):
            create_app()

    async def test_is_not_sent_when_the_option_is_false_whatever_the_environment_says(
        self,
        clients: list[FakeClient],
        pki: Pki,
        write: Callable[[bytes], str],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setenv("SEND_X5C", "true")
        path = write(key_pem(pki.key) + pem(pki.certificate))

        credential = await loaded(clients, client_certificate_path=path, send_x5c=False)

        assert "public_certificate" not in credential

    async def test_is_sent_for_a_certificate_used_only_for_sharepoint(
        self, clients: list[FakeClient], pki: Pki, write: Callable[[bytes], str]
    ):
        path = write(key_pem(pki.key) + pem(pki.certificate))
        tokens = create_app(client_secret="secret", client_certificate_path=path, send_x5c=True)._token_manager

        assert str(await tokens.get_sharepoint_token(SCOPE, TENANT_ID)) == TOKEN

        [client] = clients
        assert client.client_credential == with_chain(expected(pki.key, pki.certificate), pki.certificate)


def test_the_credentials_keep_the_password_out_of_their_text():
    credentials = ClientCertificateCredentials(
        client_id=CLIENT_ID, client_certificate_path="certificate.pfx", client_certificate_password=PASSWORD
    )

    assert PASSWORD not in repr(credentials)
    assert PASSWORD not in str(credentials)
    assert credentials.client_certificate_password == PASSWORD


def test_the_credentials_and_options_keep_the_certificate_and_its_key_out_of_their_text(pki: Pki):
    certificate = base64.b64encode(pfx(pki.key, pki.certificate, password=PASSWORD)).decode()
    credentials = ClientCertificateCredentials(
        client_id=CLIENT_ID, client_certificate_base64=certificate, client_certificate_password=PASSWORD
    )
    loaded = load_certificate(credentials)
    options = InternalAppOptions(client_certificate_base64=certificate, client_certificate_password=PASSWORD)

    for value in (credentials, options):
        assert certificate not in repr(value)
        assert PASSWORD not in repr(value)
        assert certificate not in str(value)
    assert loaded.private_key not in repr(loaded)
    assert "PRIVATE KEY" not in str(loaded)
    assert credentials.client_certificate_base64 == certificate
