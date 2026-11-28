import pytest
from pydantic import ValidationError

from devpilot.auth.passwords import hash_password, verify_password
from devpilot.auth.schemas import LoginInput
from devpilot.config import Settings


@pytest.mark.parametrize(
    "overrides",
    [
        {"app_env": "production"},
        {"allowed_origins": "*"},
        {"allowed_origins": "http://localhost:5103/path"},
        {"allowed_origins": "https://user:secret@example.com"},
        {"allowed_origins": ""},
    ],
)
def test_insecure_cookie_or_origin_configuration_rejected(overrides: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="postgresql+psycopg://u:p@localhost/test",
            redis_url="redis://localhost/0",
            **overrides,
        )


def test_password_hash_is_argon2id_and_invalid_hash_fails_closed() -> None:
    encoded = hash_password("a-strong-test-only-password")
    assert encoded.startswith("$argon2id$")
    assert verify_password(encoded, "a-strong-test-only-password")
    assert not verify_password(encoded, "wrong")
    assert not verify_password("not-a-hash", "password")
    assert not verify_password(None, "password")
    with pytest.raises(ValueError):
        hash_password("short")


def test_login_input_hides_password_and_rejects_unexpected_fields() -> None:
    login = LoginInput(username="OWNER", password="test-only-password")
    assert login.username == "owner"
    assert "test-only-password" not in repr(login)
    with pytest.raises(ValidationError):
        LoginInput(username="owner", password="test-only-password", role="owner")
