"""HPE GreenLake (GLP) webhook contract — verification and signature checks.

Shared by the relay and the bridge so both receivers enforce the same rules.
Contract (developer.greenlake.hpe.com → Event service → Webhooks):

- **Verification challenge**: a CloudEvent of type
  ``com.hpe.greenlake.events.v1beta1.webhooks.verification`` carrying
  ``data.challengeRequest``. Answer ``200 {"verification": <hex>}`` where
  ``<hex>`` is HMAC-SHA256(secret, challengeRequest).
- **Event signature**: header ``HPE-Webhook-Signature: sha256=<hex>`` (and
  ``hpe-webhook-signature2`` during secret rotation) = HMAC-SHA256(secret, raw
  body). A request is authentic when either header matches either secret.
- **Rate negotiation**: an ``OPTIONS`` preflight answered with an optional
  ``WebHook-Allowed-Rate`` (positive integer per minute, or ``*``).

The challenge answer is itself an HMAC computed with the webhook secret, so an
unauthenticated challenge could be abused as a signing oracle: an attacker would
send a forged event body as the "token" and reuse the returned hash as that
body's signature. `is_valid_challenge_token` closes this by accepting only short
opaque tokens, which can never be a JSON event body.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Iterable

__all__ = [
    "VERIFICATION_TYPE",
    "SIGNATURE_HEADERS",
    "compute_hmac",
    "verify_signature",
    "is_valid_challenge_token",
    "parse_allowed_rate",
]

VERIFICATION_TYPE = "com.hpe.greenlake.events.v1beta1.webhooks.verification"
SIGNATURE_HEADERS = ("hpe-webhook-signature", "hpe-webhook-signature2")
_SIGNATURE_PREFIX = "sha256="

# Observed tokens are UUIDs; allow any short opaque token, never JSON.
_CHALLENGE_TOKEN = re.compile(r"^[A-Za-z0-9._~-]{8,256}$")


def compute_hmac(secret: str, message: bytes | str) -> str:
    """Hex HMAC-SHA256 of `message` keyed with `secret`."""
    if isinstance(message, str):
        message = message.encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_signature(body: bytes, signatures: Iterable[str | None], secrets: Iterable[str]) -> bool:
    """True when any ``sha256=<hex>`` signature matches any secret over `body`."""
    expected = [compute_hmac(s, body) for s in secrets if s]
    if not expected:
        return False
    for sig in signatures:
        if not sig:
            continue
        sig = sig.strip()
        if not sig.lower().startswith(_SIGNATURE_PREFIX):
            continue
        received = sig[len(_SIGNATURE_PREFIX):].strip().lower()
        # Compare against every candidate so timing does not reveal which secret matched.
        matched = False
        for candidate in expected:
            matched |= hmac.compare_digest(received, candidate)
        if matched:
            return True
    return False


def is_valid_challenge_token(token: object) -> bool:
    """True for a short opaque challenge token (see module docstring)."""
    return isinstance(token, str) and bool(_CHALLENGE_TOKEN.fullmatch(token))


def parse_allowed_rate(value: str | None) -> str | None:
    """Validate a ``WebHook-Allowed-Rate`` setting; None/empty means omit the header.

    Raises ValueError for anything GreenLake rejects (0, negatives, non-numeric).
    """
    if value is None or not value.strip():
        return None
    value = value.strip()
    if value == "*":
        return value
    if value.isdigit() and int(value) > 0:
        return str(int(value))
    raise ValueError(f"GLP_ALLOWED_RATE must be a positive integer or '*', got {value!r}")
