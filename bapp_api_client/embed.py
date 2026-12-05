"""Embed token verification and signed flow webhooks.

``verify_embed_token`` checks a ``bapp-embed+jwt`` page token (ES256) against the
JWKS published at ``{issuer}/.well-known/jwks.json``. It needs the optional
``cryptography`` dependency::

    pip install 'bapp-api-client[embed]'

``sign_flow_webhook`` / ``send_flow_webhook`` sign and send a flow webhook with
an HMAC-SHA256 shared secret; they only need the standard library and
``requests``.

Example::

    from bapp_api_client.embed import verify_embed_token

    claims = verify_embed_token(
        token,
        audience="https://exemplu.ro",
        tenants=["42"],
        issuer="https://exemplu.ro/api",  # the API address of the platform that signed it
    )
    claims.tenant, claims.sub, claims.data
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import http.cookiejar
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import requests

__all__ = [
    "ANY_TENANT",
    "DEFAULT_ISSUER",
    "EMBED_TOKEN_TYP",
    "JWKS_PATH",
    "EmbedVerifyError",
    "EmbedClaims",
    "JwksCache",
    "verify_embed_token",
    "sign_flow_webhook",
    "WebhookResult",
    "send_flow_webhook",
]

ANY_TENANT = ("*",)
DEFAULT_ISSUER = "https://panel.bapp.ro/api"
EMBED_TOKEN_TYP = "bapp-embed+jwt"
JWKS_PATH = "/.well-known/jwks.json"

JWKS_TTL = 300
JWKS_REFETCH_INTERVAL = 60
JWKS_TIMEOUT = 10
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

_EXTRA_MISSING = "verify_embed_token needs the 'embed' extra: pip install 'bapp-api-client[embed]'"
_SEGMENT = re.compile(r"^[A-Za-z0-9_-]+$")
_SIGNATURE = re.compile(r"^[A-Za-z0-9_-]*$")


class EmbedVerifyError(Exception):
    """A token was refused. ``code`` is one of the shared error codes."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class EmbedClaims:
    tenant: str
    sub: str | None
    email: str | None
    email_verified: bool
    data: dict | None
    jti: str
    exp: int


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _default_fetch(url: str) -> dict:
    response = requests.get(url, timeout=JWKS_TIMEOUT)
    if response.status_code != 200:
        raise ValueError(f"JWKS answered HTTP {response.status_code}")
    return response.json()


def _usable_key(jwk: Any, kid: str) -> bool:
    if not isinstance(jwk, dict) or jwk.get("kid") != kid:
        return False
    if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        return False
    if "alg" in jwk and jwk["alg"] != "ES256":
        return False
    if "use" in jwk and jwk["use"] != "sig":
        return False
    for coordinate in ("x", "y"):
        value = jwk.get(coordinate)
        if not isinstance(value, str) or not _SEGMENT.match(value):
            return False
        try:
            if len(_b64url_decode(value)) != 32:
                return False
        except (binascii.Error, ValueError):
            return False
    return True


def _find_key(jwks: Any, kid: str) -> dict | None:
    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    if not isinstance(keys, list):
        return None
    for jwk in keys:
        if _usable_key(jwk, kid):
            return jwk
    return None


class JwksCache:
    """Per-issuer JWKS cache: entries live 300 s; an unknown ``kid`` refetches at
    most once every 60 s. Thread-safe.

    ``fetch(url) -> dict`` returns the JWKS document; the default is an HTTP GET
    with a 10 s timeout.
    """

    def __init__(self, fetch: Callable[[str], dict] | None = None):
        self._fetch = fetch or _default_fetch
        self._entries: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def _load(self, url: str, now: float) -> dict:
        try:
            document = self._fetch(url)
        except Exception:
            raise EmbedVerifyError("jwks_unavailable") from None
        if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
            raise EmbedVerifyError("jwks_unavailable")
        self._entries[url] = (now, document)
        return document

    def key_for(self, issuer: str, kid: str, now: float) -> dict:
        """Return the JWK for ``kid`` from ``{issuer}/.well-known/jwks.json``."""
        url = issuer.rstrip("/") + JWKS_PATH
        with self._lock:
            entry = self._entries.get(url)
            if entry is None or now - entry[0] >= JWKS_TTL:
                document = self._load(url, now)
                fetched_at = now
            else:
                fetched_at, document = entry
            key = _find_key(document, kid)
            if key is None and now - fetched_at >= JWKS_REFETCH_INTERVAL:
                key = _find_key(self._load(url, now), kid)
            if key is None:
                raise EmbedVerifyError("unknown_kid")
            return key


_DEFAULT_CACHE = JwksCache()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _tenant_list(tenants: Any) -> tuple:
    if tenants is None or isinstance(tenants, (str, bytes, bytearray, dict)):
        raise TypeError("tenants must be a list of tenant ids or ANY_TENANT, not "
                        + type(tenants).__name__)
    try:
        return tuple(tenants)
    except TypeError:
        raise TypeError("tenants must be a list of tenant ids or ANY_TENANT, not "
                        + type(tenants).__name__) from None


def _parse(token: Any) -> tuple[dict, dict, bytes, bytes]:
    if not isinstance(token, str):
        raise EmbedVerifyError("malformed")
    parts = token.split(".")
    if len(parts) != 3:
        raise EmbedVerifyError("malformed")
    header_b64, payload_b64, signature_b64 = parts
    if not _SEGMENT.match(header_b64) or not _SEGMENT.match(payload_b64) \
            or not _SIGNATURE.match(signature_b64):
        raise EmbedVerifyError("malformed")
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        signature = _b64url_decode(signature_b64)
    except (binascii.Error, ValueError, UnicodeDecodeError, RecursionError):
        raise EmbedVerifyError("malformed") from None
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise EmbedVerifyError("malformed")
    signing_input = (header_b64 + "." + payload_b64).encode("ascii")
    return header, payload, signature, signing_input


def verify_embed_token(
    token: str,
    *,
    audience: str,
    tenants,
    issuer: str = DEFAULT_ISSUER,
    jwks: dict | None = None,
    cache: JwksCache | None = None,
    now: float | None = None,
    leeway: int = 60,
    on_jti: Callable[[str, int], bool] | None = None,
) -> EmbedClaims:
    """Verify a ``bapp-embed+jwt`` token and return its claims.

    Args:
        token: the token received by the external page.
        audience: the origin of the external page (``aud``).
        tenants: tenant ids accepted (strings), or ``ANY_TENANT``. An empty list accepts none.
        issuer: the API address of the platform that signed the token; the keys come
            only from ``{issuer}/.well-known/jwks.json``.
        jwks: a JWKS document to use instead of fetching one (no network).
        cache: the JWKS cache (default: one shared per process).
        now: current Unix time (default: ``time.time()``).
        leeway: clock tolerance in seconds for ``exp`` / ``nbf``.
        on_jti: ``on_jti(jti, exp) -> bool``; ``False`` refuses the token as replayed.

    Raises:
        EmbedVerifyError: with ``.code`` set to the reason.
        ImportError: when the ``embed`` extra (``cryptography``) is not installed.
    """
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except ImportError:
        raise ImportError(_EXTRA_MISSING) from None

    accepted = _tenant_list(tenants)
    if now is None:
        now = time.time()
    issuer = issuer.rstrip("/")

    # Token format.
    header, payload, signature, signing_input = _parse(token)
    # Algorithm and type.
    if header.get("alg") != "ES256":
        raise EmbedVerifyError("unsupported_alg")
    if header.get("typ") != EMBED_TOKEN_TYP:
        raise EmbedVerifyError("bad_typ")
    # Key headers: jku, x5u, jwk, x5c are never read; the key is looked up by kid only.
    kid = header.get("kid")
    if not isinstance(kid, str):
        raise EmbedVerifyError("unknown_kid")
    # Signature length.
    if len(signature) != 64:
        raise EmbedVerifyError("bad_signature")
    # Key lookup by kid.
    if jwks is not None:
        jwk = _find_key(jwks, kid)
        if jwk is None:
            raise EmbedVerifyError("unknown_kid")
    else:
        jwk = (cache or _DEFAULT_CACHE).key_for(issuer, kid, now)
    # Signature.
    try:
        public_key = ec.EllipticCurvePublicNumbers(
            int.from_bytes(_b64url_decode(jwk["x"]), "big"),
            int.from_bytes(_b64url_decode(jwk["y"]), "big"),
            ec.SECP256R1(),
        ).public_key()
        der = encode_dss_signature(int.from_bytes(signature[:32], "big"),
                                   int.from_bytes(signature[32:], "big"))
        public_key.verify(der, signing_input, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError):
        raise EmbedVerifyError("bad_signature") from None
    # Issuer.
    iss = payload.get("iss")
    if not isinstance(iss, str) or iss != issuer:
        raise EmbedVerifyError("bad_issuer")
    # Audience.
    aud = payload.get("aud")
    if not isinstance(aud, str) or aud != audience.rstrip("/"):
        raise EmbedVerifyError("bad_audience")
    # Expiry and not-before.
    exp = payload.get("exp")
    if not _is_number(exp):
        raise EmbedVerifyError("malformed")
    if now > exp + leeway:
        raise EmbedVerifyError("expired")
    nbf = payload.get("nbf")
    if nbf is not None:
        if not _is_number(nbf):
            raise EmbedVerifyError("malformed")
        if now < nbf - leeway:
            raise EmbedVerifyError("not_yet_valid")
    # Tenant.
    tenant = payload.get("tenant")
    if not isinstance(tenant, str):
        raise EmbedVerifyError("malformed")
    if "*" not in accepted and tenant not in accepted:
        raise EmbedVerifyError("bad_tenant")
    # Claims.
    jti = payload.get("jti")
    if not isinstance(jti, str):
        raise EmbedVerifyError("malformed")
    sub = payload.get("sub")
    email = payload.get("email")
    if (sub is not None and not isinstance(sub, str)) \
            or (email is not None and not isinstance(email, str)):
        raise EmbedVerifyError("malformed")
    email_verified = payload.get("email_verified", False)
    if email_verified is None:
        email_verified = False
    if not isinstance(email_verified, bool):
        raise EmbedVerifyError("malformed")
    data = payload.get("data")
    if data is not None and not isinstance(data, dict):
        raise EmbedVerifyError("malformed")
    exp = int(exp)
    # Replay hook.
    if on_jti is not None and not on_jti(jti, exp):
        raise EmbedVerifyError("replayed")
    return EmbedClaims(tenant=tenant, sub=sub, email=email, email_verified=email_verified,
                       data=data, jti=jti, exp=exp)


def sign_flow_webhook(
    secret: str,
    body: bytes | str,
    *,
    timestamp: int | None = None,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    """Return the headers that sign ``body`` for a flow webhook.

    The signature is ``sha256=`` + hex HMAC-SHA256(secret, f"{timestamp}.{key}." + body).
    Without ``idempotency_key`` a random 32-character hex key is used; send the same
    key again when retrying the same event.
    """
    if isinstance(body, str):
        body = body.encode("utf-8")
    if timestamp is None:
        timestamp = int(time.time())
    if idempotency_key is None:
        idempotency_key = secrets.token_hex(16)
    message = f"{timestamp}.{idempotency_key}.".encode("utf-8") + bytes(body)
    digest = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return {
        "X-Bapp-Timestamp": str(timestamp),
        "X-Bapp-Idempotency-Key": idempotency_key,
        "X-Bapp-Signature": "sha256=" + digest,
    }


def _no_auth(request):
    return request


@dataclass(frozen=True)
class WebhookResult:
    status: int
    body: Any
    idempotency_key: str


def send_flow_webhook(
    url: str,
    secret: str,
    body: bytes | str,
    *,
    idempotency_key: str | None = None,
    max_retries: int = 3,
    timeout: float = 10,
    backoff: float = 0.5,
    session=None,
) -> WebhookResult:
    """POST ``body`` (sent byte for byte as signed) to a flow webhook URL.

    Retries transport errors and HTTP 429/500/502/503/504 up to ``max_retries``
    times (waiting ``backoff * 2**attempt`` seconds), with a fresh timestamp and
    the same idempotency key. Any other status, a redirect included, is returned
    at once: redirects are not followed. With the default session no client
    credentials are sent: the signature is the only authentication. A ``session``
    you pass in is used as it is, so it must carry no credentials.
    """
    if isinstance(body, str):
        body = body.encode("utf-8")
    body = bytes(body)
    if idempotency_key is None:
        idempotency_key = secrets.token_hex(16)
    own_session = session is None
    if own_session:
        session = requests.Session()
        # A truthy no-op auth keeps requests from adding Authorization from ~/.netrc.
        session.auth = _no_auth
        # No cookie is kept, so a retry never sends one back.
        session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    try:
        attempt = 0
        while True:
            headers = sign_flow_webhook(secret, body, idempotency_key=idempotency_key)
            headers["Content-Type"] = "application/json"
            try:
                response = session.post(url, data=body, headers=headers, timeout=timeout,
                                        allow_redirects=False)
            except (requests.RequestException, OSError):
                if attempt >= max_retries:
                    raise
            else:
                if response.status_code not in RETRY_STATUSES or attempt >= max_retries:
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None
                    return WebhookResult(status=response.status_code, body=payload,
                                         idempotency_key=idempotency_key)
            time.sleep(backoff * (2 ** attempt))
            attempt += 1
    finally:
        if own_session:
            session.close()
