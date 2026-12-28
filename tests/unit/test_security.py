import hmac
import re
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta, timezone
from json import dumps
from typing import Any

import jwt
import pytest
from argon2 import Type, extract_parameters
from fastapi.testclient import TestClient
from jwt.api_jws import encode as sign_payload
from pwdlib.hashers.argon2 import Argon2Hasher
from pydantic import ValidationError

from app.core.config import Settings
from app.core.security import passwords
from app.core.security.accounts import AccountKeys
from app.core.security.config import SecurityConfigurationError
from app.core.security.passwords import PASSWORD_HASH, PasswordVerification
from app.core.security.tokens import (
    AccessTokenClaims,
    AccessTokens,
    ExpiredTokenError,
    InvalidTokenError,
)
from app.db.seed_data import PASSWORD_HASH as BOOTSTRAP_PASSWORD_HASH
from app.domain.identity import canonical_email
from app.main import create_app

JWT_MATERIAL = bytes(range(32))
CURRENT_MATERIAL = bytes(range(32, 64))
PREVIOUS_MATERIAL = bytes(range(64, 96))
ISSUER = "https://issuer.example.invalid"
AUDIENCE = "helpdesk-unit-tests"
NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
NOW_SECONDS = int(NOW.timestamp())
PASSWORD = " SeNha de teste A\u0301 "
CLAIMS = {
    "sub": "1",
    "iat": NOW_SECONDS,
    "exp": NOW_SECONDS + 1800,
    "ver": 1,
    "iss": ISSUER,
    "aud": AUDIENCE,
}


def encoded(material: bytes) -> str:
    return urlsafe_b64encode(material).decode("ascii").rstrip("=")


@pytest.fixture
def security_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("JWT_SECRET", encoded(JWT_MATERIAL))
    monkeypatch.setenv("JWT_ISSUER", ISSUER)
    monkeypatch.setenv("JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("ACCOUNT_HMAC_KEY", encoded(CURRENT_MATERIAL))
    monkeypatch.setenv("ACCOUNT_HMAC_PREVIOUS_KEY", encoded(PREVIOUS_MATERIAL))
    return Settings(environment="test")


@pytest.fixture
def tokens(security_settings: Settings) -> AccessTokens:
    return AccessTokens(security_settings, clock=lambda: NOW)


def test_argon2id_parameters_unique_salts_and_bootstrap_reuse() -> None:
    assert BOOTSTRAP_PASSWORD_HASH is PASSWORD_HASH
    stored = PASSWORD_HASH.hash(PASSWORD)
    parameters = extract_parameters(stored)
    assert parameters.type is Type.ID
    assert (parameters.memory_cost, parameters.time_cost, parameters.parallelism) == (65536, 3, 4)
    assert PASSWORD_HASH.hash(PASSWORD) != stored
    assert PASSWORD_HASH.check(PASSWORD, stored) == PasswordVerification(valid=True)
    assert not PASSWORD_HASH.verify("wrong test password", stored)


@pytest.mark.parametrize("password", ["a" * 15, "🔑" * 128])
def test_new_password_accepts_length_boundaries_in_characters(password: str) -> None:
    assert PASSWORD_HASH.verify(password, PASSWORD_HASH.hash(password))


@pytest.mark.parametrize("password", ["a" * 14, "a" * 129, " " * 15, ""])
def test_new_password_rejects_out_of_range_or_whitespace_only(password: str) -> None:
    with pytest.raises(ValueError, match="15 a 128"):
        PASSWORD_HASH.hash(password)


def test_password_preserves_case_spaces_and_unicode() -> None:
    stored = PASSWORD_HASH.hash(PASSWORD)
    assert PASSWORD_HASH.verify(PASSWORD, stored)
    assert not PASSWORD_HASH.verify(PASSWORD.strip(), stored)
    assert not PASSWORD_HASH.verify(PASSWORD.lower(), stored)
    assert not PASSWORD_HASH.verify(PASSWORD.replace("A\u0301", "Á"), stored)


def test_verifies_historical_password_without_enforcing_definition_policy() -> None:
    previous_hash = Argon2Hasher(memory_cost=8192, time_cost=1, parallelism=1).hash("antiga")
    assert PASSWORD_HASH.check("antiga", previous_hash) == PasswordVerification(True, True)
    assert PASSWORD_HASH.check("outra", previous_hash) == PasswordVerification(False)


@pytest.mark.parametrize("stored", [None, "invalid-private-hash", "$argon2id$v=19$m=65536,t=3,p=4"])
def test_missing_or_invalid_hash_runs_dummy_verification(
    stored: str | None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Mesmo uma correspondência com o hash fictício deve falhar.
    matching_dummy = PASSWORD_HASH.hash(PASSWORD)
    monkeypatch.setattr(passwords, "_dummy_hash", lambda: matching_dummy)
    verify = passwords._ARGON2.verify
    attempted = []

    def record(candidate: str, hash_value: str) -> bool:
        attempted.append(hash_value)
        return verify(candidate, hash_value)

    monkeypatch.setattr(passwords._ARGON2, "verify", record)
    assert PASSWORD_HASH.check(PASSWORD, stored) == PasswordVerification(False)
    assert attempted[-1] == matching_dummy
    assert caplog.messages == []


def test_dummy_hash_is_cached_with_approved_cost() -> None:
    dummy = passwords._dummy_hash()
    assert passwords._dummy_hash() == dummy
    assert extract_parameters(dummy).memory_cost == 65536
    assert not PASSWORD_HASH.verify(PASSWORD, None)


def test_malformed_unicode_is_rejected_safely_in_passwords() -> None:
    stored = PASSWORD_HASH.hash(PASSWORD)
    malformed = PASSWORD + "\ud800"
    with pytest.raises(ValueError, match="Unicode inválido"):
        PASSWORD_HASH.hash(malformed)
    assert not PASSWORD_HASH.verify(malformed, stored)


def test_access_token_emits_only_the_profile_claims_and_accepts_upper_bounds(
    tokens: AccessTokens,
) -> None:
    user_id, version = 2**63 - 1, 2**31 - 1
    token = tokens.issue(user_id, version)
    assert jwt.get_unverified_header(token)["alg"] == "HS256"
    payload = jwt.decode(token, options={"verify_signature": False})
    assert payload == {**CLAIMS, "sub": str(user_id), "ver": version}
    for claim in ("iat", "exp", "ver"):
        assert type(payload[claim]) is int
    assert tokens.validate(token) == AccessTokenClaims(
        user_id, version, NOW_SECONDS, NOW_SECONDS + 1800
    )


def test_access_token_converts_aware_clock_to_utc(security_settings: Settings) -> None:
    offset = timezone(timedelta(hours=-3))
    tokens = AccessTokens(security_settings, clock=lambda: NOW.astimezone(offset))
    assert tokens.validate(tokens.issue(1, 1)).issued_at == NOW_SECONDS
    assert AccessTokens(security_settings).issue(1, 1)


@pytest.mark.parametrize(
    "clock",
    [NOW.replace(tzinfo=None), datetime(1969, 1, 1, tzinfo=UTC), datetime.max.replace(tzinfo=UTC)],
)
def test_issue_rejects_invalid_clock(security_settings: Settings, clock: datetime) -> None:
    with pytest.raises(ValueError):
        AccessTokens(security_settings, clock=lambda: clock).issue(1, 1)


@pytest.mark.parametrize(
    "subject, version", [(True, 1), (0, 1), (2**63, 1), (1, True), (1, 0), (1, 2**31)]
)
def test_issue_rejects_invalid_identity(tokens: AccessTokens, subject: int, version: int) -> None:
    with pytest.raises(ValueError):
        tokens.issue(subject, version)


def test_expiration_has_zero_tolerance(tokens: AccessTokens, security_settings: Settings) -> None:
    token = tokens.issue(1, 1)
    boundary = NOW + timedelta(minutes=30)
    previous = AccessTokens(security_settings, clock=lambda: boundary - timedelta(microseconds=1))
    assert previous.validate(token).user_id == 1
    for instant in (boundary, boundary + timedelta(microseconds=1)):
        with pytest.raises(ExpiredTokenError) as error:
            AccessTokens(security_settings, clock=lambda instant=instant: instant).validate(token)
        assert error.value.code == "TOKEN_EXPIRED"
        assert token not in str(error.value)


@pytest.mark.parametrize("claim", CLAIMS)
def test_required_claims(tokens: AccessTokens, claim: str) -> None:
    payload = {name: value for name, value in CLAIMS.items() if name != claim}
    with pytest.raises(InvalidTokenError):
        tokens.validate(jwt.encode(payload, JWT_MATERIAL, algorithm="HS256"))


@pytest.mark.parametrize(
    ("claim", "value"),
    [
        ("sub", 1),
        ("sub", "01"),
        ("sub", "0"),
        ("sub", "-1"),
        ("sub", "\u0661"),
        ("sub", str(2**63)),
        ("sub", "1" * 20),
        ("ver", True),
        ("ver", 1.0),
        ("ver", "1"),
        ("ver", -1),
        ("ver", 0),
        ("ver", 2**31),
        ("iat", True),
        ("iat", float(NOW_SECONDS)),
        ("iat", str(NOW_SECONDS)),
        ("iat", -1),
        ("iat", NOW_SECONDS + 1),
        ("iat", 253402300800),
        ("exp", True),
        ("exp", float(NOW_SECONDS + 1800)),
        ("exp", str(NOW_SECONDS + 1800)),
        ("exp", NOW_SECONDS + 1799),
        ("exp", NOW_SECONDS + 1801),
        ("iss", ISSUER + "/wrong"),
        ("iss", 1),
        ("iss", ""),
        ("aud", "wrong"),
        ("aud", [AUDIENCE]),
        ("aud", 1),
        ("aud", ""),
        ("nbf", NOW_SECONDS + 1),
        ("nbf", False),
    ],
)
def test_rejects_invalid_claim_values(tokens: AccessTokens, claim: str, value: Any) -> None:
    payload = dumps({**CLAIMS, claim: value}).encode("utf-8")
    token = sign_payload(payload, JWT_MATERIAL, algorithm="HS256")
    with pytest.raises(InvalidTokenError) as error:
        tokens.validate(token)
    assert error.value.code == "INVALID_TOKEN"


def test_optional_not_before_accepts_the_exact_boundary(tokens: AccessTokens) -> None:
    token = jwt.encode({**CLAIMS, "nbf": NOW_SECONDS}, JWT_MATERIAL, algorithm="HS256")
    assert tokens.validate(token).issued_at == NOW_SECONDS


def test_rejects_expiration_outside_datetime_range(security_settings: Settings) -> None:
    last_second = datetime.max.replace(tzinfo=UTC, microsecond=0)
    issued_at = int(last_second.timestamp())
    token = jwt.encode(
        {**CLAIMS, "iat": issued_at, "exp": issued_at + 1800}, JWT_MATERIAL, algorithm="HS256"
    )
    tokens = AccessTokens(security_settings, clock=lambda: last_second)
    with pytest.raises(InvalidTokenError):
        tokens.validate(token)


def test_rejects_malformed_tampered_and_incorrectly_signed_tokens(tokens: AccessTokens) -> None:
    header, _, signature = tokens.issue(1, 1).split(".")
    _, altered, _ = tokens.issue(2, 1).split(".")
    candidates = (
        "malformed-private-token",
        "\ud800",
        f"{header}.{altered}.{signature}",
        jwt.encode(CLAIMS, CURRENT_MATERIAL, algorithm="HS256"),
        jwt.encode(CLAIMS, JWT_MATERIAL + CURRENT_MATERIAL, algorithm="HS512"),
        jwt.encode(CLAIMS, "", algorithm="none"),
    )
    for candidate in candidates:
        with pytest.raises(InvalidTokenError) as error:
            tokens.validate(candidate)
        assert candidate not in str(error.value)
        assert error.value.__suppress_context__


def test_account_keys_match_canonical_unicode_and_differ_between_accounts(
    security_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    keys = AccountKeys(security_settings)
    email = " USUA\u0301RIO@EXAMPLE.COM "
    assert canonical_email(email) == "usuário@example.com"
    current = keys.current(email)
    assert current == keys.current(canonical_email(email))
    assert current == hmac.digest(CURRENT_MATERIAL, "usuário@example.com".encode(), "sha256").hex()
    assert re.fullmatch(r"[0-9a-f]{64}", current)
    assert current != keys.current("outra@example.com")
    assert caplog.messages == []


def test_rotation_candidates_use_current_for_writes_and_both_for_reads(
    security_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    email = "user@example.com"
    rotating = AccountKeys(security_settings)
    monkeypatch.setenv("ACCOUNT_HMAC_PREVIOUS_KEY", "")
    current_only = AccountKeys(Settings())
    monkeypatch.setenv("ACCOUNT_HMAC_KEY", encoded(PREVIOUS_MATERIAL))
    previous_only = AccountKeys(Settings())
    current, previous = rotating.candidates(email)
    assert current == rotating.current(email) == current_only.current(email)
    assert previous == previous_only.current(email)
    assert current != previous
    assert current_only.candidates(email) == (current,)
    monkeypatch.setattr(rotating, "_digest", lambda *_: current)
    assert rotating.candidates(email) == (current,)


def test_absent_secrets_keep_health_contract_but_security_operations_fail_closed() -> None:
    settings = Settings(environment="production")
    with pytest.raises(SecurityConfigurationError, match="JWT"):
        AccessTokens(settings)
    with pytest.raises(SecurityConfigurationError, match="HMAC"):
        AccountKeys(settings)
    with TestClient(create_app(settings)) as client:
        assert client.get("/health/live").json() == {"status": "alive"}
        readiness = client.get("/health/ready")
        assert readiness.status_code == 503
        assert readiness.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("JWT_SECRET", encoded(b"x" * 31), "32 bytes"),
        ("ACCOUNT_HMAC_KEY", encoded(b"x" * 31), "32 bytes"),
        ("ACCOUNT_HMAC_PREVIOUS_KEY", encoded(b"x" * 31), "32 bytes"),
        ("JWT_SECRET", "invalid-secret-marker!", "Base64url"),
        ("JWT_SECRET", "chave-fictícia-inválida", "Base64url"),
        ("JWT_SECRET", encoded(JWT_MATERIAL) + "=", "Base64url"),
        ("JWT_SECRET", "A" * 42 + "B", "Base64url"),
        ("JWT_SECRET", encoded(PREVIOUS_MATERIAL), "distintos"),
        ("JWT_SECRET", encoded(CURRENT_MATERIAL), "distintos"),
        ("ACCOUNT_HMAC_PREVIOUS_KEY", encoded(CURRENT_MATERIAL), "distintos"),
        ("JWT_AUDIENCE", " ", "configurados juntos"),
        ("JWT_ISSUER", " ", "configurados juntos"),
        ("JWT_SECRET", "", "configurados juntos"),
        ("ACCOUNT_HMAC_KEY", "", "requer ACCOUNT_HMAC_KEY"),
    ],
)
def test_security_configuration_validates_and_redacts_errors(
    security_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: str,
    message: str,
) -> None:
    monkeypatch.setenv(field, value)
    with pytest.raises(ValidationError, match=message) as error:
        Settings()
    diagnostics = (
        str(error.value),
        repr(error.value),
        error.value.json(),
        repr(error.value.errors()),
    )
    key_values = tuple(encoded(k) for k in (JWT_MATERIAL, CURRENT_MATERIAL, PREVIOUS_MATERIAL))
    for diagnostic in diagnostics:
        assert all(key not in diagnostic for key in key_values)
        if value.strip():
            assert value not in diagnostic


def test_secret_representations_and_field_type_error_are_redacted(
    security_settings: Settings,
) -> None:
    representations = [
        repr(security_settings),
        repr(security_settings.model_dump()),
        security_settings.model_dump_json(),
    ]
    for secret in (JWT_MATERIAL, CURRENT_MATERIAL, PREVIOUS_MATERIAL):
        assert all(encoded(secret) not in value for value in representations)
    with pytest.raises(ValidationError) as error:
        Settings(jwt_secret={"nested-private-marker": encoded(JWT_MATERIAL)})
    assert "nested-private-marker" not in error.value.json()
