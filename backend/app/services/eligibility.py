"""Blood group compatibility and preliminary donor eligibility calculations."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func

from app.extensions import db
from app.models.donor import Donor
from app.models.slot import Donation

IST = ZoneInfo("Asia/Kolkata")

MIN_AGE_YEARS = 18
MAX_AGE_YEARS = 65
MIN_WEIGHT_KG = 45

# Whole-blood / red-cell compatibility: donor blood group -> recipient blood groups.
DONOR_CAN_GIVE_TO: dict[str, tuple[str, ...]] = {
    "O-": ("O-", "O+", "A-", "A+", "B-", "B+", "AB-", "AB+"),
    "O+": ("O+", "A+", "B+", "AB+"),
    "A-": ("A-", "A+", "AB-", "AB+"),
    "A+": ("A+", "AB+"),
    "B-": ("B-", "B+", "AB-", "AB+"),
    "B+": ("B+", "AB+"),
    "AB-": ("AB-", "AB+"),
    "AB+": ("AB+",),
}

# Inverse mapping: recipient blood group -> compatible donor blood groups.
RECIPIENT_ACCEPTS_FROM: dict[str, tuple[str, ...]] = {
    recipient: tuple(
        donor_group
        for donor_group, targets in DONOR_CAN_GIVE_TO.items()
        if recipient in targets
    )
    for recipient in DONOR_CAN_GIVE_TO
}


def today_ist() -> date:
    """Return today's calendar date in India Standard Time."""
    return datetime.now(IST).date()


def get_compatible_recipients(blood_group: str) -> list[str]:
    """Return recipient blood groups that can safely receive from the given donor group."""
    return list(DONOR_CAN_GIVE_TO.get(blood_group, ()))


def get_compatible_donor_groups(recipient_blood_group: str) -> list[str]:
    """Return donor blood groups whose blood can safely go to the recipient blood group."""
    return list(RECIPIENT_ACCEPTS_FROM.get(recipient_blood_group, ()))


def get_recovery_gap_days(sex: str) -> int:
    """India national recovery interval: 120 days for female donors, 90 days otherwise."""
    return 120 if (sex or "").strip().lower() == "female" else 90


def calculate_age_years(dob: date, as_of: date | None = None) -> int:
    """Calculate completed age in years on the given date."""
    ref = as_of or today_ist()
    return ref.year - dob.year - ((ref.month, ref.day) < (dob.month, dob.day))


def get_last_donation_date(donor_id: int) -> date | None:
    """Return the donor's most recent recorded donation date, if any."""
    return (
        db.session.query(func.max(Donation.donated_on))
        .filter(Donation.donor_id == donor_id)
        .scalar()
    )


def compute_donor_eligibility(
    donor: Donor,
    last_donation: date | None = None,
    as_of: date | None = None,
    *,
    last_donation_loaded: bool = False,
) -> dict:
    """Evaluate preliminary donor eligibility separately from alert availability preference."""
    ref_date = as_of or today_ist()
    latest_date = last_donation if last_donation_loaded else get_last_donation_date(donor.id)

    gap_days = get_recovery_gap_days(donor.sex)
    next_date = latest_date + timedelta(days=gap_days) if latest_date else None

    age = calculate_age_years(donor.dob, as_of=ref_date)
    age_eligible = MIN_AGE_YEARS <= age <= MAX_AGE_YEARS
    weight_eligible = int(donor.weight_kg) >= MIN_WEIGHT_KG
    recovery_eligible = next_date is None or ref_date >= next_date

    can_give = bool(age_eligible and weight_eligible and recovery_eligible)
    eligible_for_matching = bool(can_give and donor.available and donor.email_verified)

    return {
        "can_give": can_give,
        "eligible_for_matching": eligible_for_matching,
        "last_donation": latest_date.isoformat() if latest_date else None,
        "next_date": next_date.isoformat() if next_date else None,
        "gap_days": gap_days,
        "age_eligible": age_eligible,
        "weight_eligible": weight_eligible,
        "recovery_eligible": recovery_eligible,
        "disclaimer": (
            "Preliminary screening only; the blood bank checks haemoglobin, blood pressure, "
            "and weight on the day and makes the final decision."
        ),
    }
