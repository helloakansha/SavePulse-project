"""Cryptographically secure 6-digit OTP generation, peppered hashing, and verification."""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from flask import current_app

from app.extensions import db
from app.models.common import OTP_PURPOSES
from app.models.donor import OTP

DEFAULT_OTP_MAX_ATTEMPTS = 5
_HASH_SCHEME = "hmac-sha256"


@dataclass(frozen=True)
class OTPVerificationResult:
    """Outcome of an OTP verification attempt."""

    ok: bool
    reason: str
    message: str
    otp: OTP | None = None
    donor_id: int | None = None
    attempts_remaining: int | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def _get_otp_pepper() -> str:
    pepper = (
        current_app.config.get("OTP_PEPPER")
        or current_app.config.get("SECRET_KEY")
        or current_app.config.get("JWT_SECRET_KEY")
    )
    if not pepper:
        raise RuntimeError(
            "OTP_PEPPER, SECRET_KEY, or JWT_SECRET_KEY must be configured before hashing OTPs."
        )
    return str(pepper)


def _get_expiry_minutes(explicit_minutes: int | None = None) -> int:
    minutes = (
        explicit_minutes
        if explicit_minutes is not None
        else int(current_app.config.get("OTP_EXPIRY_MINUTES", 10))
    )
    if minutes <= 0:
        raise ValueError("OTP expiry minutes must be positive.")
    return minutes


def _get_max_attempts(explicit_max: int | None = None) -> int:
    limit = (
        explicit_max
        if explicit_max is not None
        else int(current_app.config.get("OTP_MAX_ATTEMPTS", DEFAULT_OTP_MAX_ATTEMPTS))
    )
    if limit <= 0:
        raise ValueError("OTP max attempts must be positive.")
    return limit


def generate_otp_code(digits: int = 6) -> str:
    """Generate a cryptographically secure numeric OTP string."""
    if digits <= 0:
        raise ValueError("OTP digit length must be positive.")
    upper = 10**digits
    return f"{secrets.randbelow(upper):0{digits}d}"


def hash_otp(code: str, email: str, purpose: str = "auth", salt: str | None = None) -> str:
    """Hash an OTP with a per-record random salt and server-side HMAC pepper."""
    if purpose not in OTP_PURPOSES:
        raise ValueError(f"Unsupported OTP purpose: {purpose!r}")
    normalized_email = _normalize_email(email)
    if not normalized_email:
        raise ValueError("Email is required for OTP hashing.")
    clean_code = (code or "").strip()
    if not clean_code:
        raise ValueError("OTP code is required for hashing.")

    record_salt = salt or secrets.token_hex(16)
    pepper = _get_otp_pepper()
    message = f"{record_salt}:{normalized_email}:{purpose}:{clean_code}".encode("utf-8")
    digest = hmac.new(pepper.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"{_HASH_SCHEME}${record_salt}${digest}"


def verify_otp_hash(code: str, email: str, purpose: str, stored_hash: str) -> bool:
    """Verify a plaintext OTP against its stored salted HMAC hash in constant time."""
    if not code or not stored_hash or purpose not in OTP_PURPOSES:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != _HASH_SCHEME or not parts[1] or not parts[2]:
        return False

    salt = parts[1]
    try:
        expected_hash = hash_otp(code=code, email=email, purpose=purpose, salt=salt)
    except (ValueError, RuntimeError):
        return False

    return hmac.compare_digest(expected_hash, stored_hash)


def invalidate_otps(email: str, purpose: str | None = None, commit: bool = True) -> int:
    """Mark any active (unused) OTP records for an email as consumed/invalidated."""
    normalized_email = _normalize_email(email)
    if not normalized_email:
        return 0
    if purpose is not None and purpose not in OTP_PURPOSES:
        raise ValueError(f"Unsupported OTP purpose: {purpose!r}")

    now = _utcnow()
    query = OTP.query.filter(OTP.email == normalized_email, OTP.used_at.is_(None))
    if purpose is not None:
        query = query.filter(OTP.purpose == purpose)

    count = query.update({"used_at": now}, synchronize_session=False)
    if commit:
        db.session.commit()
    return int(count or 0)


def expire_otp(otp: OTP, commit: bool = True) -> OTP:
    """Immediately expire an OTP record."""
    now = _utcnow()
    if _ensure_utc(otp.expires_at) > now:
        otp.expires_at = now
    if commit:
        db.session.commit()
    return otp


def create_otp(
    email: str,
    purpose: str = "auth",
    donor_id: int | None = None,
    expiry_minutes: int | None = None,
    invalidate_previous: bool = True,
) -> tuple[OTP, str]:
    """Create and persist a hashed 6-digit OTP; returns (OTP record, plaintext code)."""
    normalized_email = _normalize_email(email)
    if not normalized_email:
        raise ValueError("Email is required to create an OTP.")
    if purpose not in OTP_PURPOSES:
        raise ValueError(f"Unsupported OTP purpose: {purpose!r}")

    if invalidate_previous:
        invalidate_otps(normalized_email, purpose=None, commit=False)

    code = generate_otp_code(6)
    code_hash = hash_otp(code=code, email=normalized_email, purpose=purpose)
    now = _utcnow()
    expires_at = now + timedelta(minutes=_get_expiry_minutes(expiry_minutes))

    record = OTP(
        donor_id=donor_id,
        email=normalized_email,
        code_hash=code_hash,
        purpose=purpose,
        attempts=0,
        expires_at=expires_at,
    )
    db.session.add(record)
    db.session.commit()
    return record, code


def verify_otp(
    email: str,
    code: str,
    purpose: str | None = None,
    max_attempts: int | None = None,
) -> OTPVerificationResult:
    """Verify a submitted 6-digit OTP safely, enforcing expiry, attempt limits, and single use."""
    normalized_email = _normalize_email(email)
    clean_code = (code or "").strip()
    if not normalized_email:
        return OTPVerificationResult(ok=False, reason="invalid_input", message="Email is required.")
    if purpose is not None and purpose not in OTP_PURPOSES:
        return OTPVerificationResult(ok=False, reason="invalid_purpose", message="Invalid OTP purpose.")

    limit = _get_max_attempts(max_attempts)

    query = OTP.query.filter(OTP.email == normalized_email)
    if purpose is not None:
        query = query.filter(OTP.purpose == purpose)
    record = query.order_by(OTP.created_at.desc(), OTP.id.desc()).first()

    if record is None:
        return OTPVerificationResult(
            ok=False,
            reason="not_found",
            message="No active verification code found. Request a new code.",
        )

    if record.used_at is not None:
        return OTPVerificationResult(
            ok=False,
            reason="used",
            message="This code has already been used. Request a new code.",
        )

    now = _utcnow()
    if _ensure_utc(record.expires_at) <= now:
        return OTPVerificationResult(
            ok=False,
            reason="expired",
            message="This code has expired. Request a new code.",
        )

    if record.attempts >= limit:
        return OTPVerificationResult(
            ok=False,
            reason="max_attempts",
            message="Too many incorrect attempts. Request a new code.",
            attempts_remaining=0,
        )

    is_valid_format = len(clean_code) == 6 and clean_code.isdigit()
    if not is_valid_format or not verify_otp_hash(
        code=clean_code,
        email=normalized_email,
        purpose=record.purpose,
        stored_hash=record.code_hash,
    ):
        record.attempts += 1
        remaining = max(0, limit - record.attempts)
        if remaining == 0:
            record.used_at = now
        db.session.commit()
        if remaining == 0:
            return OTPVerificationResult(
                ok=False,
                reason="max_attempts",
                message="Too many incorrect attempts. Request a new code.",
                attempts_remaining=0,
            )
        return OTPVerificationResult(
            ok=False,
            reason="invalid_code",
            message="Incorrect code. Please check and try again.",
            attempts_remaining=remaining,
        )

    record.used_at = now
    invalidate_otps(normalized_email, purpose=None, commit=False)
    db.session.commit()

    return OTPVerificationResult(
        ok=True,
        reason="verified",
        message="Code verified.",
        otp=record,
        donor_id=record.donor_id,
        attempts_remaining=max(0, limit - record.attempts),
    )
