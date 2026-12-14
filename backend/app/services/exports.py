"""Admin CSV export generation with formula-injection protection and streaming."""

import csv
from datetime import date, datetime, timezone
from decimal import Decimal
import io

from sqlalchemy import func

from app.extensions import db
from app.models.camp import CampRequest
from app.models.donor import Donor
from app.models.request import BloodRequest, DonorResponse
from app.models.slot import Booking, Donation, DonationSlot
from app.services.eligibility import today_ist

ALLOWED_EXPORT_TYPES = ("donors", "donations", "bookings", "requests", "camps")
MAX_EXPORT_ROWS = 50000
_DANGEROUS_LEADING_CHARS = ("=", "+", "-", "@", "\t", "\r")


def _iso_utc(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def _num_units(value: Decimal | float | int | None) -> int | float | str:
    if value is None:
        return ""
    dec = Decimal(str(value))
    return int(dec) if dec == dec.to_integral_value() else float(dec)


def sanitize_csv_cell(value: object) -> str | int | float:
    """Escape cell values to prevent spreadsheet formula injection while keeping valid numbers."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if value < 0:
            return f"'{value}"
        return value
    if isinstance(value, Decimal):
        if value < 0:
            return f"'{value}"
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, datetime):
        return _iso_utc(value)
    if isinstance(value, date):
        return value.isoformat()

    text = str(value).replace("\x00", "")
    stripped = text.lstrip(" \t\r\n")
    if text and (
        text[0] in _DANGEROUS_LEADING_CHARS
        or (stripped and stripped[0] in ("=", "+", "-", "@"))
    ):
        return f"'{text}"
    return text


def _csv_chunk(writer_rows: list[list[object]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    for row in writer_rows:
        writer.writerow([sanitize_csv_cell(cell) for cell in row])
    return buf.getvalue()


def _iter_donors_rows():
    yield [
        "code",
        "name",
        "blood_group",
        "sex",
        "weight_kg",
        "phone",
        "email",
        "city",
        "email_verified",
        "available",
        "donations",
        "last_donation",
        "created_at",
    ]
    donation_stats_sq = (
        db.session.query(
            Donation.donor_id.label("donor_id"),
            func.count(Donation.id).label("donations_count"),
            func.max(Donation.donated_on).label("last_donation"),
        )
        .group_by(Donation.donor_id)
        .subquery()
    )
    query = (
        db.session.query(
            Donor,
            func.coalesce(donation_stats_sq.c.donations_count, 0),
            donation_stats_sq.c.last_donation,
        )
        .outerjoin(donation_stats_sq, Donor.id == donation_stats_sq.c.donor_id)
        .order_by(Donor.created_at.desc(), Donor.id.desc())
        .limit(MAX_EXPORT_ROWS)
        .yield_per(500)
    )
    for donor, donations_count, last_donation in query:
        yield [
            donor.code,
            donor.name,
            donor.blood_group,
            donor.sex,
            int(donor.weight_kg),
            donor.phone,
            donor.email,
            donor.city,
            bool(donor.email_verified),
            bool(donor.available),
            int(donations_count or 0),
            last_donation,
            donor.created_at,
        ]


def _iter_donations_rows():
    yield [
        "certificate_code",
        "donor_code",
        "donor_name",
        "blood_group",
        "city",
        "donated_on",
        "units",
        "place",
        "source",
        "created_at",
    ]
    query = (
        db.session.query(Donation, Donor)
        .join(Donor, Donation.donor_id == Donor.id)
        .order_by(Donation.donated_on.desc(), Donation.id.desc())
        .limit(MAX_EXPORT_ROWS)
        .yield_per(500)
    )
    for donation, donor in query:
        yield [
            donation.certificate_code,
            donor.code,
            donor.name,
            donor.blood_group,
            donor.city,
            donation.donated_on,
            _num_units(donation.units),
            donation.place,
            "slot" if donation.booking_id is not None else "walk_in",
            donation.created_at,
        ]


def _iter_bookings_rows():
    yield [
        "booking_id",
        "slot_id",
        "slot_place",
        "slot_kind",
        "slot_city",
        "slot_starts_at",
        "donor_code",
        "donor_name",
        "blood_group",
        "phone",
        "status",
        "created_at",
    ]
    query = (
        db.session.query(Booking, DonationSlot, Donor)
        .join(DonationSlot, Booking.slot_id == DonationSlot.id)
        .join(Donor, Booking.donor_id == Donor.id)
        .order_by(Booking.created_at.desc(), Booking.id.desc())
        .limit(MAX_EXPORT_ROWS)
        .yield_per(500)
    )
    for booking, slot, donor in query:
        yield [
            int(booking.id),
            int(slot.id),
            slot.place,
            slot.kind,
            slot.city,
            slot.starts_at,
            donor.code,
            donor.name,
            donor.blood_group,
            donor.phone,
            booking.status,
            booking.created_at,
        ]


def _iter_requests_rows():
    yield [
        "ref",
        "patient_name",
        "blood_group",
        "units",
        "urgency",
        "hospital",
        "city",
        "needed_by",
        "contact_name",
        "contact_phone",
        "contact_email",
        "status",
        "notified_count",
        "responses",
        "notes",
        "created_at",
    ]
    resp_counts_sq = (
        db.session.query(
            DonorResponse.request_id.label("request_id"),
            func.count(DonorResponse.id).label("responses_count"),
        )
        .group_by(DonorResponse.request_id)
        .subquery()
    )
    query = (
        db.session.query(
            BloodRequest,
            func.coalesce(resp_counts_sq.c.responses_count, 0),
        )
        .outerjoin(resp_counts_sq, BloodRequest.id == resp_counts_sq.c.request_id)
        .order_by(BloodRequest.created_at.desc(), BloodRequest.id.desc())
        .limit(MAX_EXPORT_ROWS)
        .yield_per(500)
    )
    for req, responses_count in query:
        yield [
            req.ref_code,
            req.patient_name,
            req.blood_group,
            int(req.units),
            req.urgency,
            req.hospital,
            req.city,
            req.needed_by,
            req.contact_name,
            req.contact_phone,
            req.contact_email,
            req.status,
            int(req.notified_count or 0),
            int(responses_count or 0),
            req.notes,
            req.created_at,
        ]


def _iter_camps_rows():
    yield [
        "ref",
        "org_name",
        "contact_name",
        "phone",
        "email",
        "city",
        "address",
        "expected_donors",
        "preferred_date",
        "status",
        "notes",
        "created_at",
    ]
    query = (
        CampRequest.query.order_by(CampRequest.created_at.desc(), CampRequest.id.desc())
        .limit(MAX_EXPORT_ROWS)
        .yield_per(500)
    )
    for camp in query:
        yield [
            camp.ref_code,
            camp.org_name,
            camp.contact_name,
            camp.phone,
            camp.email,
            camp.city,
            camp.address,
            int(camp.expected_donors),
            camp.preferred_date,
            camp.status,
            camp.notes,
            camp.created_at,
        ]


_EXPORT_BUILDERS = {
    "donors": _iter_donors_rows,
    "donations": _iter_donations_rows,
    "bookings": _iter_bookings_rows,
    "requests": _iter_requests_rows,
    "camps": _iter_camps_rows,
}


def build_export_csv_stream(export_type: str):
    """Return (csv_text_generator, safe_filename) for a validated admin export type."""
    clean_type = (export_type or "").strip().lower()
    if clean_type not in _EXPORT_BUILDERS:
        raise ValueError("Unsupported export type.")

    row_iter = _EXPORT_BUILDERS[clean_type]
    filename = f"savepulse-{clean_type}-{today_ist().isoformat()}.csv"

    def generate():
        batch: list[list[object]] = []
        for row in row_iter():
            batch.append(row)
            if len(batch) >= 200:
                yield _csv_chunk(batch)
                batch.clear()
        if batch:
            yield _csv_chunk(batch)

    return generate, filename
