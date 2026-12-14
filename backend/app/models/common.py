"""Shared model constants, helpers, and timestamp mixins."""

import secrets

BLOOD_GROUPS = ("A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-")
SEX_CHOICES = ("female", "male", "other")
URGENCY_LEVELS = ("critical", "urgent", "planned")
REQUEST_STATUSES = ("pending", "open", "fulfilled", "closed", "rejected")
SLOT_KINDS = ("Blood bank", "Camp", "Hospital")
BOOKING_STATUSES = ("booked", "attended", "no_show", "cancelled")
CAMP_STATUSES = ("new", "contacted", "scheduled", "done", "declined")
OTP_PURPOSES = ("register", "login", "auth")


def generate_donor_code() -> str:
    """Generate a unique human-readable SavePulse donor card code."""
    return f"SP-{secrets.token_hex(4).upper()}"


def generate_certificate_code() -> str:
    """Generate a unique SavePulse donation certificate identifier."""
    return f"CERT-{secrets.token_hex(5).upper()}"
