"""Admin password hashing and verification using Werkzeug security helpers."""

from flask import current_app
from werkzeug.security import check_password_hash, generate_password_hash

_PLACEHOLDER_MARKERS = ("replace-with-", "your-password")


def hash_admin_password(password: str) -> str:
    """Hash a plaintext admin password with Werkzeug's salted password hash."""
    if not isinstance(password, str) or not password.strip():
        raise ValueError("Admin password must be a non-empty string.")
    return generate_password_hash(password)


def verify_admin_password(password: str, stored_hash: str | None = None) -> bool:
    """Verify an admin password against a stored Werkzeug hash safely."""
    if not isinstance(password, str) or not password:
        return False

    candidate_hash = (
        stored_hash if stored_hash is not None else current_app.config.get("ADMIN_PASSWORD_HASH")
    )
    if not isinstance(candidate_hash, str):
        return False

    cleaned = candidate_hash.strip()
    if not cleaned or "$" not in cleaned:
        return False

    lowered = cleaned.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return False

    try:
        return bool(check_password_hash(cleaned, password))
    except (ValueError, TypeError):
        return False
