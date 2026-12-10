import hashlib
import hmac

import pytest

from com_event_core import glp

SECRET = "s3cret"
OTHER = "rotated"
BODY = b'{"specversion":"1.0","type":"com.hpe.greenlake.audit-log.v1.logs.created","id":"1"}'


def _sig(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_compute_hmac_matches_documented_challenge_algorithm():
    token = "8cbecfea-d708-4706-bba3-669225084a10"
    expected = hmac.new(SECRET.encode(), token.encode(), hashlib.sha256).hexdigest()
    assert glp.compute_hmac(SECRET, token) == expected


def test_valid_signature_accepted():
    assert glp.verify_signature(BODY, [_sig(SECRET, BODY), None], [SECRET])


def test_second_header_or_second_secret_accepted_for_rotation():
    assert glp.verify_signature(BODY, [_sig("old", BODY), _sig(SECRET, BODY)], [SECRET])
    assert glp.verify_signature(BODY, [_sig(OTHER, BODY)], [SECRET, OTHER])


def test_uppercase_hex_and_prefix_accepted():
    sig = _sig(SECRET, BODY)
    assert glp.verify_signature(BODY, ["SHA256=" + sig[7:].upper()], [SECRET])


@pytest.mark.parametrize("signatures", [
    [_sig("wrong", BODY)],
    [_sig(SECRET, BODY + b" ")],
    [_sig(SECRET, BODY)[7:]],
    [None, ""],
    [],
])
def test_bad_or_missing_signature_rejected(signatures):
    assert not glp.verify_signature(BODY, signatures, [SECRET])


def test_no_secret_never_verifies():
    assert not glp.verify_signature(BODY, [_sig("", BODY)], ["", None])


@pytest.mark.parametrize("token", ["8cbecfea-d708-4706-bba3-669225084a10", "TOKEN1234"])
def test_challenge_token_accepts_opaque_tokens(token):
    assert glp.is_valid_challenge_token(token)


@pytest.mark.parametrize("token", [None, 42, "", "short", BODY.decode(), "a b c d e f g h", "x" * 257])
def test_challenge_token_rejects_anything_that_could_be_an_event_body(token):
    assert not glp.is_valid_challenge_token(token)


@pytest.mark.parametrize("value,expected", [(None, None), ("", None), ("  ", None), ("*", "*"), ("120", "120"), ("007", "7")])
def test_allowed_rate_valid(value, expected):
    assert glp.parse_allowed_rate(value) == expected


@pytest.mark.parametrize("value", ["0", "-100", "fast", "1.5"])
def test_allowed_rate_invalid(value):
    with pytest.raises(ValueError):
        glp.parse_allowed_rate(value)
