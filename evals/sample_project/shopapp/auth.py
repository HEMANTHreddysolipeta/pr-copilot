"""Password hashing, session tokens and role checks."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets

ITERATIONS = 200_000
ROLES = {"customer", "staff", "admin"}


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return salt.hex() + "$" + digest.hex()


def verify_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split("$", 1)
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), ITERATIONS)
    return hmac.compare_digest(candidate.hex(), digest_hex)


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def can_manage_orders(user: dict) -> bool:
    return user.get("active", False) and user.get("role") in {"staff", "admin"}


def can_delete_users(user: dict) -> bool:
    return user.get("active", False) and user.get("role") == "admin"
