import time

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.modules.identity.google import GoogleTokenError, GoogleTokenVerifier
from tests.helpers import GOOGLE_CLIENT_IDS, google_token, new_rsa_key


@pytest.fixture(scope="module")
def key() -> rsa.RSAPrivateKey:
    return new_rsa_key()


@pytest.fixture
def verifier(key: rsa.RSAPrivateKey) -> GoogleTokenVerifier:
    public = key.public_key()
    return GoogleTokenVerifier(GOOGLE_CLIENT_IDS, lambda _token: public)


def test_valid_token_yields_a_normalised_identity(
    verifier: GoogleTokenVerifier, key: rsa.RSAPrivateKey
) -> None:
    identity = verifier.verify(google_token(key, email="Asha.Kumari@Gmail.com"))
    assert identity.subject == "google-sub-1"
    assert identity.email == "asha.kumari@gmail.com"
    assert identity.full_name == "Asha Kumari"


@pytest.mark.parametrize("audience", GOOGLE_CLIENT_IDS)
def test_both_organisation_client_ids_are_accepted(
    verifier: GoogleTokenVerifier, key: rsa.RSAPrivateKey, audience: str
) -> None:
    assert verifier.verify(google_token(key, aud=audience)).subject == "google-sub-1"


def test_accepts_the_short_issuer_form(
    verifier: GoogleTokenVerifier, key: rsa.RSAPrivateKey
) -> None:
    assert verifier.verify(google_token(key, iss="accounts.google.com"))


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "some-other-app.apps.googleusercontent.com"},
        {"iss": "https://evil.example.com"},
        {"exp": int(time.time()) - 3600},
        {"email_verified": False},
        {"email_verified": None},
        {"email": None},
        {"sub": None},
    ],
)
def test_rejects_tokens_we_must_not_trust(
    verifier: GoogleTokenVerifier, key: rsa.RSAPrivateKey, claims: dict[str, object]
) -> None:
    with pytest.raises(GoogleTokenError):
        verifier.verify(google_token(key, **claims))


def test_rejects_a_token_signed_by_another_key(verifier: GoogleTokenVerifier) -> None:
    with pytest.raises(GoogleTokenError):
        verifier.verify(google_token(new_rsa_key()))


def test_disabled_without_client_ids(key: rsa.RSAPrivateKey) -> None:
    assert GoogleTokenVerifier([], lambda _t: key.public_key()).enabled is False
