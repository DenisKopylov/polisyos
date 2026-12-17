"""Local ASGI service identity fixtures for runtime HTTP tests."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from starlette.types import ASGIApp, Receive, Scope, Send


def client_certificate(spiffe_id: str) -> str:
    """Create a fresh, short-lived client certificate for one synthetic SPIFFE URI."""
    if not isinstance(spiffe_id, str) or not spiffe_id or spiffe_id != spiffe_id.strip():
        raise ValueError("client_certificate_requires_spiffe_uri")
    try:
        parsed = urlsplit(spiffe_id)
        valid_spiffe_id = (
            parsed.scheme == "spiffe"
            and parsed.hostname is not None
            and parsed.path.startswith("/")
            and parsed.username is None
            and parsed.password is None
            and parsed.port is None
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        valid_spiffe_id = False
    if not valid_spiffe_id:
        raise ValueError("client_certificate_requires_spiffe_uri")

    private_key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "PolicyOS test client")])
    now = datetime.now(UTC).replace(tzinfo=None)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(seconds=5))
        .not_valid_after(now + timedelta(minutes=5))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=None,
                decipher_only=None,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.UniformResourceIdentifier(spiffe_id)]),
            critical=False,
        )
        .sign(private_key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")


class _ClientCertificateASGI:
    """Add a local peer certificate to HTTPS scopes without altering the request."""

    def __init__(self, app: ASGIApp, certificate_pem: str) -> None:
        self._app = app
        self._certificate_pem = certificate_pem

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("scheme") != "https":
            await self._app(scope, receive, send)
            return

        raw_extensions = scope.get("extensions", {})
        extensions = dict(raw_extensions) if isinstance(raw_extensions, Mapping) else {}
        raw_tls = extensions.get("tls", {})
        tls = dict(raw_tls) if isinstance(raw_tls, Mapping) else {}
        tls.update(client_cert_chain=[self._certificate_pem], client_cert_error=None)
        extensions["tls"] = tls
        await self._app({**scope, "extensions": extensions}, receive, send)


def with_client_certificate(app: ASGIApp, certificate_pem: str) -> ASGIApp:
    """Wrap an ASGI app with a test certificate on HTTPS scopes only."""
    return _ClientCertificateASGI(app, certificate_pem)
