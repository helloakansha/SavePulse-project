"""Donation slot querying, atomic booking/cancellation, and donation record services."""

from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import threading
from zoneinfo import ZoneInfo

from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.common import BOOKING_STATUSES, SLOT_KINDS
from app.models.donor import Donor
from app.models.slot import Booking, Donation, DonationSlot
from app.services.eligibility import compute_donor_eligibility, today_ist
from app.services.email_service import send_booking_confirmation_email

IST = ZoneInfo("Asia/Kolkata")
SEAT_CONSUMING_STATUSES = ("booked", "attended")
VALID_BOOKING_TRANSITIONS: dict[str, set[str]] = {
    "booked": {"attended", "no_show", "cancelled"},
    "attended": set(),
    "no_show": set(),
    "cancelled": set(),
}


class EntityNotFoundError(ValueError):
    """Raised when a referenced parent record does not exist."""


class DuplicateDonationError(ValueError):
    """Raised when recording a duplicate donation for a donor on the same date."""

# SQLite lacks SELECT ... FOR UPDATE; serialize SQLite write checks per engine in tests.
_SQLITE_LOCK_GUARD = threading.Lock()
_SQLITE_WRITE_LOCKS: dict[int, threading.Lock] = defaultdict(threading.Lock)


def _sqlite_lock_for_current_engine():
    engine = db.engine
    if engine.dialect.name != "sqlite":
        return nullcontext()
    with _SQLITE_LOCK_GUARD:
        lock = _SQLITE_WRITE_LOCKS[id(engine)]
    return lock


@dataclass(frozen=True)
class BookingActionResult:
    ok: bool
    status_code: int
    message: str
    booking: Booking | None = None
    slot: DonationSlot | None = None
    email_sent: bool = False


@dataclass(frozen=True)
class SlotAdminResult:
    ok: bool
    status_code: int
    message: str
    slot: DonationSlot | None = None


@dataclass(frozen=True)
class AdminBookingStatusResult:
    ok: bool
    status_code: int
    message: str
    booking: Booking | None = None
    donation: Donation | None = None
    donation_created: bool = False


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_ist_when(dt: datetime) -> str:
    local_dt = _ensure_utc(dt).astimezone(IST)
    return local_dt.strftime("%a, %d %b, %I:%M %p")


def get_open_slots_for_city(preferred_city: str | None = None) -> list[tuple[DonationSlot, int]]:
    """Return active future slots with remaining capacity (> 0), preferring the donor's city."""
    now = datetime.now(timezone.utc)
    booked_counts_sq = (
        db.session.query(
            Booking.slot_id.label("slot_id"),
            func.count(Booking.id).label("used_spots"),
        )
        .filter(Booking.status.in_(SEAT_CONSUMING_STATUSES))
        .group_by(Booking.slot_id)
        .subquery()
    )

    query = (
        db.session.query(
            DonationSlot,
            func.coalesce(booked_counts_sq.c.used_spots, 0).label("used_spots"),
        )
        .outerjoin(booked_counts_sq, DonationSlot.id == booked_counts_sq.c.slot_id)
        .filter(
            DonationSlot.active.is_(True),
            DonationSlot.starts_at > now,
        )
    )

    if preferred_city and preferred_city.strip():
        city_priority = case(
            (func.lower(DonationSlot.city) == preferred_city.strip().lower(), 0),
            else_=1,
        )
        query = query.order_by(city_priority.asc(), DonationSlot.starts_at.asc(), DonationSlot.id.asc())
    else:
        query = query.order_by(DonationSlot.starts_at.asc(), DonationSlot.id.asc())

    rows = query.all()
    available: list[tuple[DonationSlot, int]] = []
    for slot, used_spots in rows:
        spots_left = int(slot.capacity) - int(used_spots or 0)
        if spots_left > 0:
            available.append((slot, spots_left))
    return available


def book_slot_for_donor(donor: Donor, slot_id: int) -> BookingActionResult:
    """Atomically book an active future slot for an eligible donor without overbooking."""
    donor_id = donor.id
    if not donor.email_verified:
        return BookingActionResult(
            ok=False, status_code=401, message="Email verification is required."
        )

    now = datetime.now(timezone.utc)
    with _sqlite_lock_for_current_engine():
        try:
            # Clear any prior read-only snapshot so row locking reads committed state.
            db.session.rollback()

            locked_donor = db.session.get(Donor, donor_id)
            if locked_donor is None or not locked_donor.email_verified:
                db.session.rollback()
                return BookingActionResult(
                    ok=False, status_code=401, message="Session is no longer valid."
                )

            slot = (
                db.session.query(DonationSlot)
                .filter(DonationSlot.id == slot_id)
                .with_for_update()
                .first()
            )
            if slot is None:
                db.session.rollback()
                return BookingActionResult(
                    ok=False, status_code=404, message="Donation slot not found."
                )

            if not slot.active:
                db.session.rollback()
                return BookingActionResult(
                    ok=False, status_code=409, message="This slot is not open for booking."
                )

            if _ensure_utc(slot.starts_at) <= now:
                db.session.rollback()
                return BookingActionResult(
                    ok=False, status_code=409, message="This slot has already started or passed."
                )

            eligibility = compute_donor_eligibility(locked_donor)
            if not eligibility["can_give"]:
                db.session.rollback()
                return BookingActionResult(
                    ok=False,
                    status_code=400,
                    message="You are not currently eligible to book a donation slot.",
                )

            existing_active = Booking.query.filter_by(
                donor_id=locked_donor.id, status="booked"
            ).first()
            if existing_active is not None:
                db.session.rollback()
                return BookingActionResult(
                    ok=False,
                    status_code=409,
                    message="You already have an upcoming booking. Cancel it before booking another slot.",
                )

            already_attended_same = Booking.query.filter_by(
                slot_id=slot.id, donor_id=locked_donor.id, status="attended"
            ).first()
            if already_attended_same is not None:
                db.session.rollback()
                return BookingActionResult(
                    ok=False,
                    status_code=409,
                    message="You have already completed a booking for this slot.",
                )

            used_spots = (
                db.session.query(func.count(Booking.id))
                .filter(
                    Booking.slot_id == slot.id,
                    Booking.status.in_(SEAT_CONSUMING_STATUSES),
                )
                .scalar()
            )
            if int(used_spots or 0) >= int(slot.capacity):
                db.session.rollback()
                return BookingActionResult(
                    ok=False, status_code=409, message="This slot is now full."
                )

            booking = Booking(slot_id=slot.id, donor_id=locked_donor.id, status="booked")
            db.session.add(booking)
            db.session.commit()
            donor_email = locked_donor.email
            donor_name = locked_donor.name
            slot_place = slot.place
            slot_kind = slot.kind
            slot_city = slot.city
            slot_address = slot.address
            slot_starts_at = slot.starts_at
        except IntegrityError:
            db.session.rollback()
            return BookingActionResult(
                ok=False,
                status_code=409,
                message="Could not complete booking because an active booking already exists.",
            )
        except Exception:
            db.session.rollback()
            raise

    email_result = send_booking_confirmation_email(
        to_email=donor_email,
        place=slot_place,
        kind=slot_kind,
        city=slot_city,
        starts_at_display=_format_ist_when(slot_starts_at),
        address=slot_address,
        donor_name=donor_name,
    )

    return BookingActionResult(
        ok=True,
        status_code=201,
        message="Booked.",
        booking=booking,
        slot=slot,
        email_sent=bool(email_result.sent),
    )


def cancel_booking_for_donor(donor: Donor, booking_id: int) -> BookingActionResult:
    """Cancel an upcoming 'booked' reservation owned by the authenticated donor."""
    donor_id = donor.id
    now = datetime.now(timezone.utc)
    with _sqlite_lock_for_current_engine():
        try:
            db.session.rollback()
            booking = (
                db.session.query(Booking)
                .filter(Booking.id == booking_id, Booking.donor_id == donor_id)
                .with_for_update()
                .first()
            )
            if booking is None:
                db.session.rollback()
                return BookingActionResult(ok=False, status_code=404, message="Booking not found.")

            if booking.status == "cancelled":
                db.session.rollback()
                return BookingActionResult(
                    ok=False, status_code=409, message="This booking has already been cancelled."
                )

            if booking.status != "booked":
                db.session.rollback()
                return BookingActionResult(
                    ok=False,
                    status_code=409,
                    message="Completed or no-show bookings cannot be cancelled.",
                )

            slot = db.session.get(DonationSlot, booking.slot_id)
            if slot is not None and _ensure_utc(slot.starts_at) <= now:
                db.session.rollback()
                return BookingActionResult(
                    ok=False, status_code=409, message="Past slot bookings cannot be cancelled."
                )

            booking.status = "cancelled"
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    return BookingActionResult(
        ok=True,
        status_code=200,
        message="Booking cancelled.",
        booking=booking,
        slot=slot,
    )


def _validate_donation_units(raw_units: object) -> Decimal:
    if isinstance(raw_units, bool) or raw_units is None:
        raise ValueError("Donation units must be a number between 0.5 and 3.0.")
    try:
        units = Decimal(str(raw_units))
    except Exception as exc:
        raise ValueError("Invalid donation units.") from exc
    if units < Decimal("0.5") or units > Decimal("3.0"):
        raise ValueError("Donation units must be between 0.5 and 3.0.")
    if (units * 2) != (units * 2).to_integral_value():
        raise ValueError("Donation units must be in increments of 0.5.")
    return units.quantize(Decimal("0.1"))


def _validate_donation_date(donated_on: date) -> date:
    if not isinstance(donated_on, date) or isinstance(donated_on, datetime):
        raise ValueError("Donation date must be a valid date.")
    if donated_on > today_ist():
        raise ValueError("Donation date cannot be in the future.")
    return donated_on


def record_donation_for_booking(
    booking: Booking,
    units: object = Decimal("1.0"),
    donated_on: date | None = None,
) -> tuple[Donation, bool]:
    """Idempotently create a Donation record for an attended booking (reserved for admin workflows)."""
    existing = Donation.query.filter_by(booking_id=booking.id).first()
    if existing is not None:
        return existing, False

    slot = db.session.get(DonationSlot, booking.slot_id)
    if slot is None:
        raise ValueError("Associated donation slot not found.")

    clean_units = _validate_donation_units(units)
    slot_date_ist = _ensure_utc(slot.starts_at).astimezone(IST).date()
    clean_date = _validate_donation_date(donated_on or slot_date_ist)

    donation = Donation(
        donor_id=booking.donor_id,
        booking_id=booking.id,
        donated_on=clean_date,
        units=clean_units,
        place=slot.place,
    )
    try:
        db.session.add(donation)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = Donation.query.filter_by(booking_id=booking.id).one()
        return existing, False
    return donation, True


def record_walkin_donation(
    donor_id: int,
    donated_on: date,
    place: str,
    units: object = Decimal("1.0"),
) -> Donation:
    """Create a validated walk-in Donation record for a donor (reserved for admin workflows)."""
    with _sqlite_lock_for_current_engine():
        donor = db.session.get(Donor, donor_id)
        if donor is None:
            raise EntityNotFoundError("Donor not found.")

        clean_place = (place or "").strip()
        if len(clean_place) < 2 or len(clean_place) > 120:
            raise ValueError("Place must be between 2 and 120 characters.")

        clean_date = _validate_donation_date(donated_on)
        if donor.dob and clean_date < donor.dob:
            raise ValueError("Donation date cannot be before the donor's date of birth.")

        clean_units = _validate_donation_units(units)

        existing_same_day = Donation.query.filter_by(
            donor_id=donor.id, donated_on=clean_date
        ).first()
        if existing_same_day is not None:
            raise DuplicateDonationError(
                "A donation record already exists for this donor on that date."
            )

        donation = Donation(
            donor_id=donor.id,
            booking_id=None,
            donated_on=clean_date,
            units=clean_units,
            place=clean_place,
        )
        db.session.add(donation)
        db.session.commit()
        return donation


def create_slots_for_admin(
    *,
    place: str,
    kind: str,
    city: str,
    address: str | None,
    starts_at_utc: datetime,
    capacity: int,
    repeat: int = 1,
) -> list[DonationSlot]:
    """Atomically create 1..30 daily donation slots after validating bounds and future start time."""
    clean_place = (place or "").strip()
    if len(clean_place) < 2 or len(clean_place) > 120:
        raise ValueError("Place must be between 2 and 120 characters.")

    kind_map = {k.lower(): k for k in SLOT_KINDS}
    clean_kind = kind_map.get((kind or "").strip().lower())
    if clean_kind is None:
        raise ValueError("Type must be Blood bank, Camp, or Hospital.")

    clean_city = (city or "").strip()
    if len(clean_city) < 2 or len(clean_city) > 60:
        raise ValueError("City must be between 2 and 60 characters.")

    clean_address = (address or "").strip() or None
    if clean_address is not None and len(clean_address) > 200:
        raise ValueError("Address cannot exceed 200 characters.")

    utc_start = _ensure_utc(starts_at_utc)
    if utc_start <= datetime.now(timezone.utc):
        raise ValueError("Slot start time must be in the future.")

    if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 1 or capacity > 500:
        raise ValueError("Seats capacity must be between 1 and 500.")

    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1 or repeat > 30:
        raise ValueError("Repeat days must be between 1 and 30.")

    slots: list[DonationSlot] = []
    try:
        for offset in range(repeat):
            slots.append(
                DonationSlot(
                    place=clean_place,
                    kind=clean_kind,
                    city=clean_city,
                    address=clean_address,
                    starts_at=utc_start + timedelta(days=offset),
                    capacity=capacity,
                    active=True,
                )
            )
        db.session.add_all(slots)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return slots


def toggle_slot_active_for_admin(slot_id: int, active: bool) -> SlotAdminResult:
    """Activate or deactivate a donation slot with row locking."""
    if not isinstance(active, bool):
        return SlotAdminResult(ok=False, status_code=400, message="Active flag must be true or false.")

    now = datetime.now(timezone.utc)
    with _sqlite_lock_for_current_engine():
        try:
            db.session.rollback()
            slot = (
                db.session.query(DonationSlot)
                .filter(DonationSlot.id == slot_id)
                .with_for_update()
                .first()
            )
            if slot is None:
                db.session.rollback()
                return SlotAdminResult(ok=False, status_code=404, message="Donation slot not found.")

            if active and _ensure_utc(slot.starts_at) <= now:
                db.session.rollback()
                return SlotAdminResult(
                    ok=False,
                    status_code=409,
                    message="Past donation slots cannot be reopened for booking.",
                )

            slot.active = active
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    return SlotAdminResult(
        ok=True,
        status_code=200,
        message="Slot open for booking." if active else "Slot hidden from donors.",
        slot=slot,
    )


def update_slot_capacity(slot_id: int, capacity: int) -> SlotAdminResult:
    """Update slot capacity atomically, refusing reduction below booked/attended seats."""
    if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 1 or capacity > 500:
        return SlotAdminResult(
            ok=False, status_code=400, message="Capacity must be an integer between 1 and 500."
        )

    with _sqlite_lock_for_current_engine():
        try:
            db.session.rollback()
            slot = (
                db.session.query(DonationSlot)
                .filter(DonationSlot.id == slot_id)
                .with_for_update()
                .first()
            )
            if slot is None:
                db.session.rollback()
                return SlotAdminResult(ok=False, status_code=404, message="Donation slot not found.")

            used_seats = (
                db.session.query(func.count(Booking.id))
                .filter(
                    Booking.slot_id == slot.id,
                    Booking.status.in_(SEAT_CONSUMING_STATUSES),
                )
                .scalar()
                or 0
            )
            if capacity < int(used_seats):
                db.session.rollback()
                return SlotAdminResult(
                    ok=False,
                    status_code=409,
                    message=(
                        f"Cannot reduce capacity to {capacity}: {int(used_seats)} seat(s) are already booked or attended."
                    ),
                )

            slot.capacity = capacity
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    return SlotAdminResult(
        ok=True, status_code=200, message="Slot capacity updated.", slot=slot
    )


def update_booking_status_for_admin(
    booking_id: int, target_status: str
) -> AdminBookingStatusResult:
    """Enforce booking status transitions and idempotently create a donation when attended."""
    clean_status = (target_status or "").strip().lower()
    if clean_status not in BOOKING_STATUSES:
        return AdminBookingStatusResult(
            ok=False, status_code=400, message="Invalid booking status."
        )

    with _sqlite_lock_for_current_engine():
        try:
            db.session.rollback()
            booking = (
                db.session.query(Booking)
                .filter(Booking.id == booking_id)
                .with_for_update()
                .first()
            )
            if booking is None:
                db.session.rollback()
                return AdminBookingStatusResult(
                    ok=False, status_code=404, message="Booking not found."
                )

            current_status = booking.status
            if current_status == clean_status:
                existing_don = (
                    Donation.query.filter_by(booking_id=booking.id).first()
                    if current_status == "attended"
                    else None
                )
                db.session.rollback()
                return AdminBookingStatusResult(
                    ok=True,
                    status_code=200,
                    message="Saved.",
                    booking=booking,
                    donation=existing_don,
                    donation_created=False,
                )

            allowed_targets = VALID_BOOKING_TRANSITIONS.get(current_status, set())
            if clean_status not in allowed_targets:
                db.session.rollback()
                return AdminBookingStatusResult(
                    ok=False,
                    status_code=409,
                    message=(
                        f"Cannot change booking status from '{current_status}' to '{clean_status}'."
                    ),
                )

            if clean_status != "attended":
                booking.status = clean_status
                db.session.commit()
                return AdminBookingStatusResult(
                    ok=True,
                    status_code=200,
                    message="Saved.",
                    booking=booking,
                    donation=None,
                    donation_created=False,
                )

            slot = db.session.get(DonationSlot, booking.slot_id)
            if slot is None:
                db.session.rollback()
                return AdminBookingStatusResult(
                    ok=False, status_code=404, message="Associated donation slot not found."
                )

            slot_date_ist = _ensure_utc(slot.starts_at).astimezone(IST).date()
            effective_date = min(slot_date_ist, today_ist())

            booking.status = "attended"
            donation, created = record_donation_for_booking(
                booking, donated_on=effective_date
            )
            locked_booking = db.session.get(Booking, booking_id)
            if locked_booking is not None and locked_booking.status != "attended":
                locked_booking.status = "attended"
                db.session.commit()
            elif not created:
                db.session.commit()

            refreshed_booking = db.session.get(Booking, booking_id)
            return AdminBookingStatusResult(
                ok=True,
                status_code=200,
                message="Saved.",
                booking=refreshed_booking,
                donation=donation,
                donation_created=created,
            )
        except ValueError as exc:
            db.session.rollback()
            return AdminBookingStatusResult(ok=False, status_code=400, message=str(exc))
        except Exception:
            db.session.rollback()
            raise
