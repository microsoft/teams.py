"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import base64
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import PublicKeyAlgorithmOID
from microsoft_teams.api import CustomBaseModel
from pydantic import Field

CLIENT_CERTIFICATE_PATH_SETTING = "client_certificate_path (CLIENT_CERTIFICATE_PATH)"
CLIENT_CERTIFICATE_BASE64_SETTING = "client_certificate_base64 (CLIENT_CERTIFICATE_BASE64)"
CLIENT_CERTIFICATE_PASSWORD_SETTING = "client_certificate_password (CLIENT_CERTIFICATE_PASSWORD)"


class ClientCertificateCredentials(CustomBaseModel):
    """
    A certificate for the SharePoint tokens the file download helpers send. Never used for the bot's other tokens.
    """

    client_id: str
    """
    The client ID of the app registration.
    """
    client_certificate_path: Optional[str] = None
    """
    Path to a PEM or PFX (PKCS#12) file holding the certificate and its private key. The format is detected
    from the content. Used instead of client_certificate_base64 when both are set.
    """
    client_certificate_base64: Optional[str] = Field(default=None, repr=False)
    """
    A base64-encoded PFX (PKCS#12) file holding the certificate and its private key.
    """
    client_certificate_password: Optional[str] = Field(default=None, repr=False)
    """
    The password for an encrypted PEM private key or a PFX.
    """
    send_x5c: bool = False
    """
    Send the certificate chain (x5c) with each token request.
    """
    tenant_id: Optional[str] = None
    """
    The tenant ID.
    """


def _public_key_der(key: Any) -> bytes:
    return key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


@dataclass(frozen=True)
class LoadedCertificate:
    """A certificate as MSAL takes it."""

    private_key: str = field(repr=False)
    """The private key, as unencrypted PKCS#8 PEM."""
    thumbprint: str
    """The SHA-1 thumbprint of the certificate, in lowercase hex."""
    chain: str
    """The certificate, then each issuer in its chain, as PEM."""
    format: Literal["pem", "pfx"]
    """The format it was read from. A base64 value is always a PFX."""


class CertificateLoadError(ValueError):
    """A certificate that couldn't be loaded, with the setting it came from and why."""

    def __init__(self, setting: str, reason: str):
        super().__init__(f"Couldn't load the certificate from {setting}: {reason}")
        self.setting = setting
        self.reason = reason


_PEM_BLOCK = re.compile(rb"-----BEGIN ([A-Z0-9 ]+)-----.+?-----END \1-----", re.DOTALL)
_PEM_PRIVATE_KEY_LABELS = (b"PRIVATE KEY", b"ENCRYPTED PRIVATE KEY", b"RSA PRIVATE KEY")
_PEM_EC_PRIVATE_KEY_LABEL = b"EC PRIVATE KEY"
_NOT_RSA = "the certificate must use an RSA key; Microsoft Entra ID supports only RSA"
_WRONG_PASSWORD = "the password is wrong or the file is damaged"
_ENCRYPTED_KEY_WITHOUT_PASSWORD = f"the private key is encrypted. Set {CLIENT_CERTIFICATE_PASSWORD_SETTING}"


def certificate_setting_of(credentials: ClientCertificateCredentials) -> str:
    """The setting the certificate comes from, as named in the logs."""
    if credentials.client_certificate_path:
        return CLIENT_CERTIFICATE_PATH_SETTING
    return CLIENT_CERTIFICATE_BASE64_SETTING


def _library_message(error: BaseException) -> str:
    message = str(error).strip()
    if message.endswith("."):
        message = message[:-1]
    return message or type(error).__name__


def load_certificate(credentials: ClientCertificateCredentials) -> LoadedCertificate:
    """
    Load the certificate and private key MSAL signs client assertions with.

    A file holds PEM when it contains ``-----BEGIN``, and PFX (PKCS#12) otherwise. The base64 setting holds PFX.
    The key must be RSA. Raises CertificateLoadError with the reason as written in the logs.
    """
    path = credentials.client_certificate_path
    setting = certificate_setting_of(credentials)
    password = credentials.client_certificate_password or None
    certificate_format: Literal["pem", "pfx"]
    try:
        if path:
            try:
                with open(path, "rb") as file:
                    data = file.read()
            except FileNotFoundError as error:
                raise CertificateLoadError(setting, f"the file {path} doesn't exist") from error
            if b"-----BEGIN" in data:
                certificate_format = "pem"
                key, certificates = _read_pem(data, password, setting)
            else:
                certificate_format = "pfx"
                key, certificates = _read_pkcs12(data, password, setting)
        else:
            try:
                data = base64.b64decode("".join((credentials.client_certificate_base64 or "").split()), validate=True)
            except ValueError:
                data = b""
            if not data:
                raise CertificateLoadError(setting, f"{CLIENT_CERTIFICATE_BASE64_SETTING} isn't valid base64")
            certificate_format = "pfx"
            key, certificates = _read_pkcs12(data, password, setting)
        return _to_loaded_certificate(key, certificates, setting, certificate_format)
    except CertificateLoadError:
        raise
    except Exception as error:
        raise CertificateLoadError(setting, _library_message(error)) from error


def _read_pem(data: bytes, password: Optional[str], setting: str) -> tuple[PrivateKeyTypes, list[x509.Certificate]]:
    blocks = [(match.group(1), match.group(0)) for match in _PEM_BLOCK.finditer(data)]
    key_block = next((block for label, block in blocks if label in _PEM_PRIVATE_KEY_LABELS), None)
    if key_block is None:
        if any(label == _PEM_EC_PRIVATE_KEY_LABEL for label, _ in blocks):
            raise CertificateLoadError(setting, _NOT_RSA)
        raise CertificateLoadError(setting, "the file has no private key")

    try:
        key = serialization.load_pem_private_key(key_block, password=None)
    except TypeError as encrypted:
        if password is None:
            raise CertificateLoadError(setting, _ENCRYPTED_KEY_WITHOUT_PASSWORD) from encrypted
        try:
            key = serialization.load_pem_private_key(key_block, password=password.encode())
        except ValueError as error:
            raise CertificateLoadError(setting, _WRONG_PASSWORD) from error

    certificate_blocks = [block for label, block in blocks if label == b"CERTIFICATE"]
    if not certificate_blocks:
        raise CertificateLoadError(setting, "the file has no certificate")
    return key, x509.load_pem_x509_certificates(b"\n".join(certificate_blocks))


def _read_pkcs12(data: bytes, password: Optional[str], setting: str) -> tuple[PrivateKeyTypes, list[x509.Certificate]]:
    try:
        key, certificate, additional_certificates = _parse_pkcs12(data, password)
    except ValueError as error:
        if str(error).startswith("Could not deserialize"):
            raise
        # A file that needs a password fails like this when none is set.
        reason = _WRONG_PASSWORD if password is not None else _ENCRYPTED_KEY_WITHOUT_PASSWORD
        raise CertificateLoadError(setting, reason) from error

    if key is None:
        raise CertificateLoadError(setting, "the file has no private key")
    certificates = ([certificate] if certificate is not None else []) + list(additional_certificates)
    if not certificates:
        raise CertificateLoadError(setting, "the file has no certificate")
    return key, certificates


def _parse_pkcs12(
    data: bytes, password: Optional[str]
) -> tuple[Optional[PrivateKeyTypes], Optional[x509.Certificate], list[x509.Certificate]]:
    if password is not None:
        return pkcs12.load_key_and_certificates(data, password.encode())
    # OpenSSL and Windows write an empty password differently, so try it both ways.
    try:
        return pkcs12.load_key_and_certificates(data, b"")
    except ValueError:
        return pkcs12.load_key_and_certificates(data, None)


def _issued(certificate: x509.Certificate, issuer: x509.Certificate) -> bool:
    try:
        certificate.verify_directly_issued_by(issuer)
        return True
    except (ValueError, TypeError, InvalidSignature):
        return False


def _to_loaded_certificate(
    key: PrivateKeyTypes,
    certificates: list[x509.Certificate],
    setting: str,
    certificate_format: Literal["pem", "pfx"],
) -> LoadedCertificate:
    if not isinstance(key, rsa.RSAPrivateKey):
        raise CertificateLoadError(setting, _NOT_RSA)

    public_key = _public_key_der(key.public_key())
    leaf = next(
        (certificate for certificate in certificates if _public_key_der(certificate.public_key()) == public_key), None
    )
    if leaf is None:
        raise CertificateLoadError(setting, "none of the certificates in the file matches the private key")
    # cryptography reads an RSA-PSS key as RSA, but Entra ID rejects it when the token is requested.
    if leaf.public_key_algorithm_oid != PublicKeyAlgorithmOID.RSAES_PKCS1_v1_5:
        raise CertificateLoadError(setting, _NOT_RSA)

    # x5c must run from the leaf up through each issuer, whatever order the file lists them in. Certificates
    # outside that chain are left out.
    chain = [leaf]
    while issuer := next((c for c in certificates if all(c is not d for d in chain) and _issued(chain[-1], c)), None):
        chain.append(issuer)
    return LoadedCertificate(
        private_key=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
        thumbprint=leaf.fingerprint(hashes.SHA1()).hex(),
        chain="".join(certificate.public_bytes(serialization.Encoding.PEM).decode("ascii") for certificate in chain),
        format=certificate_format,
    )
