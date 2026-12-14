"""Admin authentication, dashboard overview, donor directory, requests, slots, bookings, donations, camps, and exports (/api/admin)."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    make_response,
    request,
    stream_with_context,
)
from sqlalchemy import case, func, or_

from app.extensions import db
from app.models.camp import CampRequest
from app.models.common import CAMP_STATUSES, REQUEST_STATUSES, SLOT_KINDS
from app.models.donor import Donor
from app.models.request import BloodRequest, DonorResponse
from app.models.slot import Booking, Donation, DonationSlot
from app.services.admin_auth import verify_admin_password
from app.services.cookies import (
    clear_admin_cookie,
    get_admin_token_from_request,
    set_admin_cookie,
)
from app.services.email_service import is_email_configured, send_camp_status_email
from app.services.exports import build_export_csv_stream
from app.services.jwt_service import TokenError, create_admin_token, verify_admin_token
from app.services.matching import alert_matching_donors
from app.services.security import verify_same_origin_request
from app.services.slots import (
    IST,
    SEAT_CONSUMING_STATUSES,
    DuplicateDonationError,
    EntityNotFoundError,
    _sqlite_lock_for_current_engine,
    create_slots_for_admin,
    record_walkin_donation,
    toggle_slot_active_for_admin,
    update_booking_status_for_admin,
)

admin_bp = Blueprint("admin", __name__)

DEFAULT_DONORS_LIMIT = 100
MAX_DONORS_LIMIT = 200
MAX_SEARCH_LENGTH = 100
_ADMIN_HASH_PLACEHOLDERS = ("replace-with-", "your-password")

VALID_REQUEST_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"open", "rejected", "closed"},
    "open": {"fulfilled", "closed", "rejected"},
    "fulfilled": set(),
    "closed": set(),
    "rejected": set(),
}

VALID_CAMP_TRANSITIONS: dict[str, set[str]] = {
    "new": {"contacted", "scheduled", "declined"},
    "contacted": {"scheduled", "declined"},
    "scheduled": {"done", "declined"},
    "done": set(),
    "declined": set(),
}


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _num_units(value: Decimal | float | int) -> int | float:
    dec = Decimal(str(value))
    return int(dec) if dec == dec.to_integral_value() else float(dec)


def _parse_positive_int(raw_val: object) -> int | None:
    if isinstance(raw_val, bool) or raw_val is None:
        return None
    if isinstance(raw_val, int):
        return raw_val if raw_val > 0 else None
    if isinstance(raw_val, str):
        cleaned = raw_val.strip()
        if cleaned.isdigit():
            val = int(cleaned)
            return val if val > 0 else None
    return None


def _parse_strict_int(raw_val: object) -> int | None:
    if isinstance(raw_val, bool) or raw_val is None:
        return None
    if isinstance(raw_val, float):
        return int(raw_val) if raw_val.is_integer() else None
    if isinstance(raw_val, int):
        return raw_val
    if isinstance(raw_val, str):
        cleaned = raw_val.strip()
        if cleaned and cleaned.isdigit():
            return int(cleaned)
    return None


def _parse_slot_starts_at(raw_val: object) -> datetime | None:
    if not isinstance(raw_val, str):
        return None
    cleaned = raw_val.strip()
    if not cleaned or ("T" not in cleaned.upper() and " " not in cleaned):
        return None
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # Slot creation inputs (<input type="datetime-local">) use India Standard Time.
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(timezone.utc)


def _is_admin_configured() -> bool:
    raw = current_app.config.get("ADMIN_PASSWORD_HASH")
    if not isinstance(raw, str):
        return False
    cleaned = raw.strip()
    if not cleaned or "$" not in cleaned:
        return False
    lowered = cleaned.lower()
    return not any(marker in lowered for marker in _ADMIN_HASH_PLACEHOLDERS)


def _require_admin():
    token = get_admin_token_from_request()
    if not token:
        return None, (jsonify({"admin": False, "error": "Admin authentication required."}), 401)

    try:
        claims = verify_admin_token(token)
    except TokenError:
        resp = make_response(
            jsonify({"admin": False, "error": "Invalid or expired admin session."}), 401
        )
        clear_admin_cookie(resp)
        return None, resp

    return claims, None


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_bounded_int(raw: str | None, default: int, min_val: int, max_val: int, name: str) -> tuple[int | None, str | None]:
    if raw is None or not raw.strip():
        return default, None
    cleaned = raw.strip()
    if not cleaned.isdigit():
        return None, f"Invalid {name} parameter."
    val = int(cleaned)
    if val < min_val or val > max_val:
        return None, f"{name} must be between {min_val} and {max_val}."
    return val, None


def _handle_me():
    _, err = _require_admin()
    if err is not None:
        return err
    return jsonify({"admin": True}), 200


def _handle_login(data: dict):
    if not _is_admin_configured():
        return jsonify({"error": "Admin login is not configured on the server."}), 503

    password = data.get("password")
    if not isinstance(password, str) or not password:
        return jsonify({"error": "Enter the admin password.", "field": "password"}), 400

    if not verify_admin_password(password):
        current_app.logger.warning("Failed admin login attempt.")
        return jsonify({"error": "Incorrect password.", "field": "password"}), 401

    token = create_admin_token()
    resp = make_response(jsonify({"ok": True, "admin": True}), 200)
    set_admin_cookie(resp, token)
    return resp


def _handle_logout():
    resp = make_response(jsonify({"ok": True}), 200)
    clear_admin_cookie(resp)
    return resp


def _handle_overview():
    now = datetime.now(timezone.utc)
    week_ago = now - timedelta(days=7)

    donors_count = Donor.query.count()
    donors_week = Donor.query.filter(Donor.created_at >= week_ago).count()
    donations_count = Donation.query.count()
    pending_requests = BloodRequest.query.filter_by(status="pending").count()
    open_requests = BloodRequest.query.filter_by(status="open").count()
    upcoming_bookings = (
        db.session.query(func.count(Booking.id))
        .join(DonationSlot, Booking.slot_id == DonationSlot.id)
        .filter(Booking.status == "booked", DonationSlot.starts_at >= now)
        .scalar()
        or 0
    )
    new_camps = CampRequest.query.filter_by(status="new").count()

    group_rows = (
        db.session.query(Donor.blood_group, func.count(Donor.id).label("n"))
        .group_by(Donor.blood_group)
        .order_by(func.count(Donor.id).desc(), Donor.blood_group.asc())
        .all()
    )
    groups = [{"blood_group": bg, "n": int(n)} for bg, n in group_rows]

    city_rows = (
        db.session.query(func.min(Donor.city).label("city"), func.count(Donor.id).label("n"))
        .group_by(func.lower(func.trim(Donor.city)))
        .order_by(func.count(Donor.id).desc(), func.min(Donor.city).asc())
        .limit(10)
        .all()
    )
    cities = [{"city": city, "n": int(n)} for city, n in city_rows]

    return (
        jsonify(
            {
                "email_ready": is_email_configured(),
                "donors": int(donors_count),
                "donors_week": int(donors_week),
                "donations": int(donations_count),
                "pending_requests": int(pending_requests),
                "open_requests": int(open_requests),
                "upcoming_bookings": int(upcoming_bookings),
                "new_camps": int(new_camps),
                "groups": groups,
                "cities": cities,
            }
        ),
        200,
    )


def _handle_donors():
    search = (request.args.get("search") or "").strip()
    if len(search) > MAX_SEARCH_LENGTH:
        return jsonify({"error": f"Search query cannot exceed {MAX_SEARCH_LENGTH} characters."}), 400

    limit, limit_err = _parse_bounded_int(
        request.args.get("limit"), DEFAULT_DONORS_LIMIT, 1, MAX_DONORS_LIMIT, "limit"
    )
    if limit_err:
        return jsonify({"error": limit_err}), 400

    page, page_err = _parse_bounded_int(
        request.args.get("page"), 1, 1, 10000, "page"
    )
    if page_err:
        return jsonify({"error": page_err}), 400

    donation_stats_sq = (
        db.session.query(
            Donation.donor_id.label("donor_id"),
            func.count(Donation.id).label("donations_count"),
            func.max(Donation.donated_on).label("last_donation"),
        )
        .group_by(Donation.donor_id)
        .subquery()
    )

    query = db.session.query(
        Donor,
        func.coalesce(donation_stats_sq.c.donations_count, 0).label("donations_count"),
        donation_stats_sq.c.last_donation.label("last_donation"),
    ).outerjoin(donation_stats_sq, Donor.id == donation_stats_sq.c.donor_id)

    if search:
        pattern = f"%{_escape_like(search)}%"
        query = query.filter(
            or_(
                Donor.name.ilike(pattern, escape="\\"),
                Donor.email.ilike(pattern, escape="\\"),
                Donor.phone.ilike(pattern, escape="\\"),
                Donor.city.ilike(pattern, escape="\\"),
                Donor.blood_group.ilike(pattern, escape="\\"),
            )
        )

    total = query.count()
    offset = (page - 1) * limit
    rows = (
        query.order_by(Donor.created_at.desc(), Donor.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    donors_payload = [
        {
            "id": donor.id,
            "code": donor.code,
            "name": donor.name,
            "created_at": _iso_utc(donor.created_at),
            "blood_group": donor.blood_group,
            "sex": donor.sex,
            "weight_kg": donor.weight_kg,
            "phone": donor.phone,
            "email": donor.email,
            "city": donor.city,
            "donations": int(donations_count or 0),
            "last_donation": last_donation.isoformat() if last_donation else None,
            "email_verified": bool(donor.email_verified),
            "available": bool(donor.available),
        }
        for donor, donations_count, last_donation in rows
    ]

    return (
        jsonify(
            {
                "donors": donors_payload,
                "total": int(total),
                "page": page,
                "limit": limit,
            }
        ),
        200,
    )


def _serialize_slot(slot: DonationSlot, *, booked: int, attended: int) -> dict:
    return {
        "id": slot.id,
        "place": slot.place,
        "kind": slot.kind,
        "city": slot.city,
        "address": slot.address,
        "starts_at": _iso_utc(slot.starts_at),
        "capacity": int(slot.capacity),
        "active": bool(slot.active),
        "booked": booked,
        "attended": attended,
        "spots_left": max(0, int(slot.capacity) - booked),
        "created_at": _iso_utc(slot.created_at),
    }


def _handle_requests():
    resp_counts_sq = (
        db.session.query(
            DonorResponse.request_id.label("request_id"),
            func.count(DonorResponse.id).label("responses_count"),
        )
        .group_by(DonorResponse.request_id)
        .subquery()
    )

    rows = (
        db.session.query(
            BloodRequest,
            func.coalesce(resp_counts_sq.c.responses_count, 0).label("responses_count"),
        )
        .outerjoin(resp_counts_sq, BloodRequest.id == resp_counts_sq.c.request_id)
        .order_by(BloodRequest.created_at.desc(), BloodRequest.id.desc())
        .all()
    )

    payload = [
        {
            "id": req.id,
            "ref": req.ref_code,
            "patient_name": req.patient_name,
            "blood_group": req.blood_group,
            "units": int(req.units),
            "hospital": req.hospital,
            "city": req.city,
            "urgency": req.urgency,
            "needed_by": req.needed_by.isoformat() if req.needed_by else None,
            "contact_name": req.contact_name,
            "contact_phone": req.contact_phone,
            "contact_email": req.contact_email,
            "notes": req.notes,
            "status": req.status,
            "notified_count": int(req.notified_count or 0),
            "responses": int(responses_count or 0),
            "created_at": _iso_utc(req.created_at),
            "updated_at": _iso_utc(req.updated_at),
        }
        for req, responses_count in rows
    ]
    return jsonify({"requests": payload}), 200


def _handle_request_status(data: dict):
    req_id = _parse_positive_int(data.get("id"))
    if req_id is None:
        return jsonify({"error": "A valid request id is required."}), 400

    raw_status = data.get("status")
    target_status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
    if target_status not in REQUEST_STATUSES:
        return jsonify({"error": "Invalid blood request status."}), 400

    with _sqlite_lock_for_current_engine():
        try:
            db.session.rollback()
            blood_req = (
                db.session.query(BloodRequest)
                .filter(BloodRequest.id == req_id)
                .with_for_update()
                .first()
            )
            if blood_req is None:
                db.session.rollback()
                return jsonify({"error": "Blood request not found."}), 404

            old_status = blood_req.status
            if old_status == target_status:
                ref_code = blood_req.ref_code
                notified = int(blood_req.notified_count or 0)
                db.session.rollback()
                return (
                    jsonify(
                        {
                            "ok": True,
                            "id": req_id,
                            "ref": ref_code,
                            "status": target_status,
                            "matched": 0,
                            "alerted": 0,
                            "failed": 0,
                            "email_failed": False,
                            "notified_count": notified,
                        }
                    ),
                    200,
                )

            if target_status not in VALID_REQUEST_TRANSITIONS.get(old_status, set()):
                db.session.rollback()
                return (
                    jsonify(
                        {
                            "error": (
                                f"Cannot change request status from '{old_status}' to '{target_status}'."
                            )
                        }
                    ),
                    409,
                )

            blood_req.status = target_status
            # Release database locks before triggering any external Brevo email calls.
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    summary = {"matched": 0, "alerted": 0, "failed": 0}
    if old_status == "pending" and target_status == "open":
        opened_req = db.session.get(BloodRequest, req_id)
        if opened_req is not None and opened_req.status == "open":
            summary = alert_matching_donors(opened_req)

    fresh_req = db.session.get(BloodRequest, req_id)
    return (
        jsonify(
            {
                "ok": True,
                "id": req_id,
                "ref": fresh_req.ref_code,
                "status": fresh_req.status,
                "matched": summary["matched"],
                "alerted": summary["alerted"],
                "failed": summary["failed"],
                "email_failed": summary["failed"] > 0,
                "notified_count": int(fresh_req.notified_count or 0),
            }
        ),
        200,
    )


def _handle_responders():
    req_id = _parse_positive_int(request.args.get("id"))
    if req_id is None:
        return jsonify({"error": "A valid request id is required."}), 400

    blood_req = db.session.get(BloodRequest, req_id)
    if blood_req is None:
        return jsonify({"error": "Blood request not found."}), 404

    rows = (
        db.session.query(DonorResponse, Donor)
        .join(Donor, DonorResponse.donor_id == Donor.id)
        .filter(DonorResponse.request_id == req_id)
        .order_by(DonorResponse.created_at.desc(), DonorResponse.id.desc())
        .all()
    )

    responders = [
        {
            "id": resp.id,
            "donor_id": donor.id,
            "name": donor.name,
            "blood_group": donor.blood_group,
            "city": donor.city,
            "phone": donor.phone,
            "email": donor.email,
            "created_at": _iso_utc(resp.created_at),
        }
        for resp, donor in rows
    ]
    return jsonify({"responders": responders}), 200


def _handle_request_alert(data: dict):
    req_id = _parse_positive_int(data.get("id"))
    if req_id is None:
        return jsonify({"error": "A valid request id is required."}), 400

    blood_req = db.session.get(BloodRequest, req_id)
    if blood_req is None:
        return jsonify({"error": "Blood request not found."}), 404

    if blood_req.status != "open":
        return (
            jsonify({"error": "Matching alerts can only be sent for open blood requests."}),
            409,
        )

    summary = alert_matching_donors(blood_req)
    fresh_req = db.session.get(BloodRequest, req_id)
    notified_count = int(fresh_req.notified_count or 0) if fresh_req else 0

    if summary["matched"] > 0 and summary["alerted"] == 0 and summary["failed"] > 0:
        return (
            jsonify(
                {
                    "error": (
                        "Could not deliver matching donor alert emails right now. Please try again shortly."
                    ),
                    "matched": summary["matched"],
                    "alerted": 0,
                    "failed": summary["failed"],
                    "notified_count": notified_count,
                }
            ),
            502,
        )

    return (
        jsonify(
            {
                "ok": True,
                "id": req_id,
                "matched": summary["matched"],
                "alerted": summary["alerted"],
                "failed": summary["failed"],
                "email_failed": summary["failed"] > 0,
                "notified_count": notified_count,
            }
        ),
        200,
    )


def _handle_slots():
    now = datetime.now(timezone.utc)
    booking_counts_sq = (
        db.session.query(
            Booking.slot_id.label("slot_id"),
            func.sum(
                case((Booking.status.in_(SEAT_CONSUMING_STATUSES), 1), else_=0)
            ).label("booked_count"),
            func.sum(case((Booking.status == "attended", 1), else_=0)).label("attended_count"),
        )
        .group_by(Booking.slot_id)
        .subquery()
    )

    rows = (
        db.session.query(
            DonationSlot,
            func.coalesce(booking_counts_sq.c.booked_count, 0).label("booked_count"),
            func.coalesce(booking_counts_sq.c.attended_count, 0).label("attended_count"),
        )
        .outerjoin(booking_counts_sq, DonationSlot.id == booking_counts_sq.c.slot_id)
        .all()
    )

    def _slot_sort_key(item):
        slot = item[0]
        start = _ensure_utc(slot.starts_at)
        is_past = start < now
        return (is_past, -start.timestamp() if is_past else start.timestamp(), slot.id)

    rows_sorted = sorted(rows, key=_slot_sort_key)
    slots_payload = [
        _serialize_slot(slot, booked=int(booked or 0), attended=int(attended or 0))
        for slot, booked, attended in rows_sorted
    ]
    return jsonify({"slots": slots_payload}), 200


def _handle_slot_create(data: dict):
    place = data.get("place").strip() if isinstance(data.get("place"), str) else ""
    if len(place) < 2 or len(place) > 120:
        return jsonify({"error": "Enter the blood bank or camp name (2 to 120 characters).", "field": "place"}), 400

    kind_map = {k.lower(): k for k in SLOT_KINDS}
    raw_kind = data.get("kind").strip().lower() if isinstance(data.get("kind"), str) else ""
    kind = kind_map.get(raw_kind)
    if kind is None:
        return jsonify({"error": "Type must be Blood bank, Camp, or Hospital.", "field": "kind"}), 400

    city = data.get("city").strip() if isinstance(data.get("city"), str) else ""
    if len(city) < 2 or len(city) > 60:
        return jsonify({"error": "Enter a valid city (2 to 60 characters).", "field": "city"}), 400

    raw_addr = data.get("address")
    if raw_addr is None:
        address = None
    elif isinstance(raw_addr, str):
        cleaned_addr = raw_addr.strip()
        if len(cleaned_addr) > 200:
            return jsonify({"error": "Address cannot exceed 200 characters.", "field": "address"}), 400
        address = cleaned_addr or None
    else:
        return jsonify({"error": "Invalid address.", "field": "address"}), 400

    starts_at_utc = _parse_slot_starts_at(data.get("starts_at"))
    if starts_at_utc is None or starts_at_utc <= datetime.now(timezone.utc):
        return jsonify({"error": "Choose a valid future date and time.", "field": "starts_at"}), 400

    capacity = _parse_strict_int(data.get("capacity"))
    if capacity is None or capacity < 1 or capacity > 500:
        return jsonify({"error": "Seats must be a whole number between 1 and 500.", "field": "capacity"}), 400

    raw_repeat = data.get("repeat")
    if raw_repeat is None or (isinstance(raw_repeat, str) and not raw_repeat.strip()):
        repeat = 1
    else:
        repeat = _parse_strict_int(raw_repeat)
        if repeat is None or repeat < 1 or repeat > 30:
            return jsonify({"error": "Repeat must be between 1 and 30 days.", "field": "repeat"}), 400

    slots = create_slots_for_admin(
        place=place,
        kind=kind,
        city=city,
        address=address,
        starts_at_utc=starts_at_utc,
        capacity=capacity,
        repeat=repeat,
    )
    return (
        jsonify(
            {
                "ok": True,
                "created": len(slots),
                "slots": [_serialize_slot(s, booked=0, attended=0) for s in slots],
            }
        ),
        201,
    )


def _handle_slot_toggle(data: dict):
    slot_id = _parse_positive_int(data.get("id"))
    if slot_id is None:
        return jsonify({"error": "A valid slot id is required."}), 400

    active = data.get("active")
    if not isinstance(active, bool):
        return jsonify({"error": "Active flag must be true or false."}), 400

    res = toggle_slot_active_for_admin(slot_id, active)
    if not res.ok:
        return jsonify({"error": res.message}), res.status_code

    return jsonify({"ok": True, "id": res.slot.id, "active": bool(res.slot.active)}), 200


def _handle_bookings():
    slot_id = _parse_positive_int(request.args.get("slot_id"))
    if slot_id is None:
        return jsonify({"error": "A valid slot_id is required."}), 400

    slot = db.session.get(DonationSlot, slot_id)
    if slot is None:
        return jsonify({"error": "Donation slot not found."}), 404

    rows = (
        db.session.query(Booking, Donor)
        .join(Donor, Booking.donor_id == Donor.id)
        .filter(Booking.slot_id == slot_id)
        .order_by(Booking.created_at.asc(), Booking.id.asc())
        .all()
    )

    bookings = [
        {
            "id": booking.id,
            "slot_id": booking.slot_id,
            "donor_id": donor.id,
            "name": donor.name,
            "blood_group": donor.blood_group,
            "phone": donor.phone,
            "status": booking.status,
            "created_at": _iso_utc(booking.created_at),
        }
        for booking, donor in rows
    ]
    return jsonify({"bookings": bookings}), 200


def _handle_booking_status(data: dict):
    booking_id = _parse_positive_int(data.get("id"))
    if booking_id is None:
        return jsonify({"error": "A valid booking id is required."}), 400

    raw_status = data.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        return jsonify({"error": "Booking status is required."}), 400

    res = update_booking_status_for_admin(booking_id, raw_status)
    if not res.ok:
        return jsonify({"error": res.message}), res.status_code

    return (
        jsonify(
            {
                "ok": True,
                "id": res.booking.id,
                "status": res.booking.status,
                "donation_created": bool(res.donation_created),
                "donation_id": res.donation.id if res.donation else None,
            }
        ),
        200,
    )


def _handle_donation(data: dict):
    donor_id = _parse_positive_int(data.get("donor_id"))
    if donor_id is None:
        return jsonify({"error": "A valid donor_id is required.", "field": "donor_id"}), 400

    raw_date = data.get("donated_on")
    if not isinstance(raw_date, str) or not raw_date.strip():
        return jsonify({"error": "Enter the donation date.", "field": "donated_on"}), 400
    try:
        donated_on = date.fromisoformat(raw_date.strip())
    except ValueError:
        return jsonify({"error": "Enter a valid YYYY-MM-DD donation date.", "field": "donated_on"}), 400

    raw_units = data.get("units")
    units_input = Decimal("1.0") if "units" not in data or raw_units is None else raw_units
    raw_place = data.get("place")
    place = raw_place if isinstance(raw_place, str) else ""

    try:
        donation = record_walkin_donation(
            donor_id=donor_id,
            donated_on=donated_on,
            place=place,
            units=units_input,
        )
    except EntityNotFoundError as exc:
        return jsonify({"error": str(exc), "field": "donor_id"}), 404
    except DuplicateDonationError as exc:
        return jsonify({"error": str(exc), "field": "donated_on"}), 409
    except ValueError as exc:
        msg = str(exc)
        field = None
        lowered = msg.lower()
        if "unit" in lowered:
            field = "units"
        elif "date" in lowered or "future" in lowered or "birth" in lowered:
            field = "donated_on"
        elif "place" in lowered:
            field = "place"
        payload = {"error": msg}
        if field:
            payload["field"] = field
        return jsonify(payload), 400

    return (
        jsonify(
            {
                "ok": True,
                "donation": {
                    "id": donation.id,
                    "donor_id": donation.donor_id,
                    "donated_on": donation.donated_on.isoformat(),
                    "units": _num_units(donation.units),
                    "place": donation.place,
                    "certificate_code": donation.certificate_code,
                },
            }
        ),
        201,
    )


def _handle_camps():
    rows = CampRequest.query.order_by(CampRequest.created_at.desc(), CampRequest.id.desc()).all()
    payload = [
        {
            "id": camp.id,
            "ref": camp.ref_code,
            "org_name": camp.org_name,
            "contact_name": camp.contact_name,
            "phone": camp.phone,
            "email": camp.email,
            "city": camp.city,
            "address": camp.address,
            "expected_donors": int(camp.expected_donors),
            "preferred_date": camp.preferred_date.isoformat() if camp.preferred_date else None,
            "notes": camp.notes,
            "status": camp.status,
            "created_at": _iso_utc(camp.created_at),
            "updated_at": _iso_utc(camp.updated_at),
        }
        for camp in rows
    ]
    return jsonify({"camps": payload}), 200


def _handle_camp_status(data: dict):
    camp_id = _parse_positive_int(data.get("id"))
    if camp_id is None:
        return jsonify({"error": "A valid camp id is required."}), 400

    raw_status = data.get("status")
    target_status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
    if target_status not in CAMP_STATUSES:
        return jsonify({"error": "Invalid camp request status."}), 400

    with _sqlite_lock_for_current_engine():
        try:
            db.session.rollback()
            camp_req = (
                db.session.query(CampRequest)
                .filter(CampRequest.id == camp_id)
                .with_for_update()
                .first()
            )
            if camp_req is None:
                db.session.rollback()
                return jsonify({"error": "Camp request not found."}), 404

            old_status = camp_req.status
            camp_ref = camp_req.ref_code
            org_name = camp_req.org_name
            camp_city = camp_req.city
            preferred_str = (
                camp_req.preferred_date.isoformat() if camp_req.preferred_date else None
            )
            contact_name = camp_req.contact_name
            contact_email = camp_req.email

            if old_status == target_status:
                db.session.rollback()
                return (
                    jsonify(
                        {
                            "ok": True,
                            "id": camp_id,
                            "ref": camp_ref,
                            "status": target_status,
                            "email_sent": False,
                            "email_failed": False,
                        }
                    ),
                    200,
                )

            if target_status not in VALID_CAMP_TRANSITIONS.get(old_status, set()):
                db.session.rollback()
                return (
                    jsonify(
                        {
                            "error": (
                                f"Cannot change camp status from '{old_status}' to '{target_status}'."
                            )
                        }
                    ),
                    409,
                )

            camp_req.status = target_status
            # Release database locks before calling external Brevo email API.
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    email_sent = False
    email_failed = False
    if target_status in ("scheduled", "declined"):
        try:
            email_res = send_camp_status_email(
                to_email=contact_email,
                ref_code=camp_ref,
                org_name=org_name,
                status=target_status,
                city=camp_city,
                preferred_date=preferred_str,
                contact_name=contact_name,
            )
            email_sent = bool(email_res.sent)
            email_failed = not email_sent
        except Exception as exc:
            current_app.logger.error(
                "Unexpected camp status email error (%s)", type(exc).__name__
            )
            email_failed = True

    return (
        jsonify(
            {
                "ok": True,
                "id": camp_id,
                "ref": camp_ref,
                "status": target_status,
                "email_sent": email_sent,
                "email_failed": email_failed,
            }
        ),
        200,
    )


def _handle_export():
    export_type = (request.args.get("type") or "").strip().lower()
    try:
        csv_generator, filename = build_export_csv_stream(export_type)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    return Response(
        stream_with_context(csv_generator()),
        status=200,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@admin_bp.route("/api/admin", methods=["GET", "POST"])
def admin_dispatch():
    """Dispatch Phase 4A–4D admin operations under /api/admin?action=..."""
    action = (request.args.get("action") or "").strip().lower()

    if action == "me":
        if request.method != "GET":
            return jsonify({"error": "Method not allowed."}), 405
        return _handle_me()

    if action in ("login", "logout"):
        if request.method != "POST":
            return jsonify({"error": "Method not allowed."}), 405

        origin_ok, origin_err = verify_same_origin_request()
        if not origin_ok:
            return jsonify({"error": origin_err or "Forbidden."}), 403

        if not request.is_json:
            return jsonify({"error": "Expected JSON request body."}), 415

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload."}), 400

        if action == "login":
            return _handle_login(data)
        return _handle_logout()

    get_actions = (
        "overview",
        "donors",
        "requests",
        "responders",
        "slots",
        "bookings",
        "camps",
        "export",
    )
    post_actions = (
        "request_status",
        "request_alert",
        "slot_create",
        "slot_toggle",
        "booking_status",
        "donation",
        "camp_status",
    )

    if action in get_actions:
        if request.method != "GET":
            return jsonify({"error": "Method not allowed."}), 405
        _, auth_err = _require_admin()
        if auth_err is not None:
            return auth_err
        if action == "overview":
            return _handle_overview()
        if action == "donors":
            return _handle_donors()
        if action == "requests":
            return _handle_requests()
        if action == "responders":
            return _handle_responders()
        if action == "slots":
            return _handle_slots()
        if action == "bookings":
            return _handle_bookings()
        if action == "camps":
            return _handle_camps()
        return _handle_export()

    if action in post_actions:
        if request.method != "POST":
            return jsonify({"error": "Method not allowed."}), 405

        origin_ok, origin_err = verify_same_origin_request()
        if not origin_ok:
            return jsonify({"error": origin_err or "Forbidden."}), 403

        _, auth_err = _require_admin()
        if auth_err is not None:
            return auth_err

        if not request.is_json:
            return jsonify({"error": "Expected JSON request body."}), 415

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload."}), 400

        if action == "request_status":
            return _handle_request_status(data)
        if action == "request_alert":
            return _handle_request_alert(data)
        if action == "slot_create":
            return _handle_slot_create(data)
        if action == "slot_toggle":
            return _handle_slot_toggle(data)
        if action == "booking_status":
            return _handle_booking_status(data)
        if action == "donation":
            return _handle_donation(data)
        return _handle_camp_status(data)

    return jsonify({"error": "Unsupported admin action."}), 400
