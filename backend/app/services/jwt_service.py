"""HS256 JWT creation and verification utilities powered by PyJWT."""

import secrets
from datetime import datetime, timedelta, timezone

import jwt
from flask import current_app
from jwt import PyJWTError

JWT_ALGORITHM = "HS256"
JWT_ISSUER = "savepulse-api"
REQUIRED_CLAIMS = ["sub", "role", "type", "iss", "iat", "exp", "jti"]


class TokenError(Exception):
    """Raised when a JWT is missing, malformed, expired, or fails claim verification."""


def _get_jwt_secret() -> str:
    secret = current_app.config.get("JWT_SECRET_KEY")
    if not secret:
        raise RuntimeError("JWT_SECRET_KEY must be configured before issuing or verifying JWTs.")
    return str(secret)


def _get_expiry_delta(expires_delta: timedelta | None = None) -> timedelta:
    if expires_delta is not None:
        return expires_delta
    configured = current_app.config.get("JWT_ACCESS_EXPIRES")
    if isinstance(configured, timedelta):
        return configured
    return timedelta(days=7)


def _encode_token(subject: str, role: str, expires_delta: timedelta | None = None) -> str:
    now = datetime.now(timezone.utc)
    exp = now + _get_expiry_delta(expires_delta)
    payload = {
        "sub": subject,
        "role": role,
        "type": "access",
        "iss": JWT_ISSUER,
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
        "jti": secrets.token_hex(16),
    }
    secret = _get_jwt_secret()
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def create_donor_token(donor_id: int, expires_delta: timedelta | None = None) -> str:
    """Issue a signed HS256 access JWT for an authenticated donor."""
    if not isinstance(donor_id, int) or isinstance(donor_id, bool) or donor_id <= 0:
        raise ValueError("donor_id must be a positive integer.")
    return _encode_token(subject=str(donor_id), role="donor", expires_delta=expires_delta)


def create_admin_token(expires_delta: timedelta | None = None) -> str:
    """Issue a signed HS256 access JWT for an authenticated admin session."""
    return _encode_token(subject="admin", role="admin", expires_delta=expires_delta)


def decode_token(token: str, expected_role: str | None = None) -> dict:
    """Decode and validate an HS256 JWT signature, expiry, issuer, and role claims."""
    if not token or not isinstance(token, str):
        raise TokenError("Authentication token is missing.")

    secret = _get_jwt_secret()
    try:
        claims = jwt.decode(
            token.strip(),
            secret,
            algorithms=[JWT_ALGORITHM],
            issuer=JWT_ISSUER,
            options={"require": REQUIRED_CLAIMS},
        )
    except PyJWTError as exc:
        raise TokenError("Invalid or expired authentication token.") from exc

    if claims.get("type") != "access":
        raise TokenError("Invalid token type.")

    role = claims.get("role")
    if role not in ("donor", "admin"):
        raise TokenError("Invalid token role.")
    if expected_role is not None and role != expected_role:
        raise TokenError("Insufficient token permissions.")

    return claims


def verify_donor_token(token: str) -> int:
    """Validate a donor JWT and return the integer donor ID."""
    claims = decode_token(token, expected_role="donor")
    raw_sub = claims.get("sub")
    try:
        donor_id = int(raw_sub)
    except (TypeError, ValueError) as exc:
        raise TokenError("Invalid donor subject claim.") from exc
    if donor_id <= 0:
        raise TokenError("Invalid donor subject claim.")
    return donor_id


def verify_admin_token(token: str) -> dict:
    """Validate an admin JWT and return its verified claims."""
    claims = decode_token(token, expected_role="admin")
    if claims.get("sub") != "admin":
        raise TokenError("Invalid admin subject claim.")
    return claims
