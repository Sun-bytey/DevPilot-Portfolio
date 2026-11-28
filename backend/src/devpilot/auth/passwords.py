from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

hasher = PasswordHasher(type=Type.ID)
_DUMMY_HASH = hasher.hash("devpilot-invalid-user-timing-placeholder")


def hash_password(password: str) -> str:
    if not 12 <= len(password) <= 128:
        raise ValueError("密码长度须为 12–128 个字符。")
    return hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        passed = hasher.verify(password_hash or _DUMMY_HASH, password)
        return passed and password_hash is not None
    except (VerificationError, InvalidHashError):
        return False
