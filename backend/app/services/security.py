"""Origin/CSRF validation and input normalization helpers for API routes."""

import re
from datetime import date, datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from flask import current_app, request

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DEV_LOCAL_ORIGINS: tuple[str, ...] = (
    "http://127.0.0.1:5501",
    "http://localhost:5501",
    "http://127.0.0.1:5500",
    "http://localhost:5500",
    "http://127.0.0.1:3000",
    "http://localhost:3000",
)


def _origin_of(url: str | None) -> str | None:
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or cleaned.lower() == "null":
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def get_allowed_origins() -> set[str]:
    """Return all trusted browser origins (self host, configured origins, and dev servers in dev)."""
    origins: set[str] = set()

    if request.host:
        origins.add(f"{request.scheme.lower()}://{request.host.lower()}")

    frontend_origin = _origin_of(current_app.config.get("FRONTEND_ORIGIN"))
    if frontend_origin:
        origins.add(frontend_origin)

    extra = current_app.config.get("ALLOWED_ORIGINS") or ""
    if isinstance(extra, str):
        for item in extra.split(","):
            parsed = _origin_of(item)
            if parsed:
                origins.add(parsed)

    if current_app.config.get("ENV_NAME") == "development":
        origins.update(DEV_LOCAL_ORIGINS)

    return origins


def verify_same_origin_request() -> tuple[bool, str | None]:
    """Verify Origin/Referer/Sec-Fetch-Site headers for cookie-authenticated POST routes."""
    allowed = get_allowed_origins()
    origin_hdr = request.headers.get("Origin")
    referer_hdr = request.headers.get("Referer")
    fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()

    if origin_hdr is not None:
        origin = _origin_of(origin_hdr)
        if not origin or origin not in allowed:
            return False, "Cross-origin request blocked."
        return True, None

    if referer_hdr is not None:
        ref_origin = _origin_of(referer_hdr)
        if not ref_origin or ref_origin not in allowed:
            return False, "Cross-origin request blocked."
        return True, None

    if fetch_site == "cross-site":
        return False, "Cross-site request blocked."

    return True, None


def normalize_email(raw_email: object) -> str | None:
    """Validate and lowercase an email address."""
    if not isinstance(raw_email, str):
        return None
    cleaned = raw_email.strip().lower()
    if not cleaned or len(cleaned) > 255 or not _EMAIL_RE.match(cleaned):
        return None
    return cleaned


def normalize_indian_phone(raw_phone: object) -> str | None:
    """Normalize an Indian mobile number to +91XXXXXXXXXX or return None if invalid."""
    if not isinstance(raw_phone, str):
        return None
    digits = re.sub(r"\D", "", raw_phone.strip())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]

    if len(digits) != 10 or digits[0] not in "6789":
        return None
    return f"+91{digits}"


def parse_dob_within_donor_age(raw_dob: object, min_age: int = 18, max_age: int = 65) -> date | None:
    """Parse YYYY-MM-DD date of birth and enforce SavePulse age eligibility (18-65)."""
    if not isinstance(raw_dob, str):
        return None
    cleaned = raw_dob.strip()
    try:
        dob = date.fromisoformat(cleaned)
    except ValueError:
        return None

    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    if dob >= today:
        return None

    age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    if age < min_age or age > max_age:
        return None
    return dob
