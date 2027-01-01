"""Argon2id password hashing and opaque token helpers (FR-SEC-01)."""

from __future__ import annotations

import hashlib
import math
import secrets

import argon2
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_ph = argon2.PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=2,
    hash_len=32,
    salt_len=16,
    type=argon2.Type.ID,
)

_DUMMY_HASH: str | None = None
_COMMON_WEAK = ("password", "12345678", "qwertyuiop", "letmein", "adminadmin", "changeme")


def validate_password_strength(password: str) -> None:
    if not isinstance(password, str) or len(password) < 12:
        raise ValueError("password must be at least 12 characters")
    lowered = password.lower()
    if any(needle in lowered for needle in _COMMON_WEAK) or len(set(password)) <= 3:
        raise ValueError("password is too predictable")
    classes = sum(
        (
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        )
    )
    alphabet = 0
    if any(c.islower() for c in password):
        alphabet += 26
    if any(c.isupper() for c in password):
        alphabet += 26
    if any(c.isdigit() for c in password):
        alphabet += 10
    if any(not c.isalnum() for c in password):
        alphabet += 33
    entropy_bits = len(password) * math.log2(max(alphabet, 2))
    if entropy_bits < 60 and classes < 3:
        raise ValueError("password needs at least 60 bits of estimated entropy")


def hash_password(password: str) -> str:
    validate_password_strength(password)
    return _ph.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _ph.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def dummy_verify(password: str) -> bool:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = _ph.hash("mendicant-timing-equalizer-dummy-password-01")
    try:
        _ph.verify(_DUMMY_HASH, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        pass
    return False


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
