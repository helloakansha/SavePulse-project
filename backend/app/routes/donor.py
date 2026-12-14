"""Authenticated donor dashboard, profile/availability updates, and account deletion routes."""

from datetime import datetime, timezone
from decimal import Decimal

from flask import Blueprint, jsonify, make_response, request
from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.donor import OTP, Donor
from app.models.request import BloodRequest, DonorResponse, RequestAlert
from app.models.slot import Booking, Donation, DonationSlot
from app.routes.auth import serialize_auth_donor
from app.services.cookies import clear_donor_cookie, get_donor_token_from_request
from app.services.eligibility import compute_donor_eligibility, get_compatible_recipients
from app.services.jwt_service import TokenError, verify_donor_token
from app.services.security import normalize_indian_phone, verify_same_origin_request
from app.services.slots import (
    book_slot_for_donor,
    cancel_booking_for_donor,
    get_open_slots_for_city,
)

donor_bp = Blueprint("donor", __name__)

_UPDATABLE_FIELDS = {"name", "phone", "city", "weight_kg", "available"}
_PROTECTED_FIELDS = {
    "id",
    "donor_id",
    "code",
    "email",
    "email_verified",
    "blood_group",
    "sex",
    "dob",
    "created_at",
    "updated_at",
    "consent_at",
    "role",
    "is_admin",
}


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def _num_units(value: Decimal | float | int) -> int | float:
    dec = Decimal(str(value))
    return int(dec) if dec == dec.to_integral_value() else float(dec)


def _parse_weight_kg(raw_weight: object) -> int | None:
    if isinstance(raw_weight, bool) or raw_weight is None:
        return None
    if isinstance(raw_weight, float):
        if not raw_weight.is_integer():
            return None
        weight = int(raw_weight)
    elif isinstance(raw_weight, int):
        weight = raw_weight
    elif isinstance(raw_weight, str):
        cleaned = raw_weight.strip()
        if not cleaned or not cleaned.isdigit():
            return None
        weight = int(cleaned)
    else:
        return None
    return weight if 20 <= weight <= 250 else None


def _require_authenticated_donor():
    token = get_donor_token_from_request()
    if not token:
        return None, (jsonify({"error": "Authentication required."}), 401)

    try:
        donor_id = verify_donor_token(token)
    except TokenError:
        resp = make_response(jsonify({"error": "Invalid or expired session."}), 401)
        clear_donor_cookie(resp)
        return None, resp

    donor = db.session.get(Donor, donor_id)
    if donor is None or not donor.email_verified:
        resp = make_response(jsonify({"error": "Session is no longer valid."}), 401)
        clear_donor_cookie(resp)
        return None, resp

    return donor, None


def _handle_dashboard(donor: Donor):
    now = datetime.now(timezone.utc)
    can_give_to = get_compatible_recipients(donor.blood_group)

    donation_rows = (
        Donation.query.filter(Donation.donor_id == donor.id)
        .order_by(Donation.donated_on.desc(), Donation.id.desc())
        .all()
    )
    last_donation = donation_rows[0].donated_on if donation_rows else None
    eligibility = compute_donor_eligibility(
        donor,
        last_donation=last_donation,
        last_donation_loaded=True,
    )

    total_units_dec = sum((Decimal(str(d.units)) for d in donation_rows), Decimal("0"))
    totals = {
        "donations": len(donation_rows),
        "units": _num_units(total_units_dec),
        "lives": int(round(total_units_dec * 3)),
    }

    upcoming_rows = (
        db.session.query(Booking, DonationSlot)
        .join(DonationSlot, Booking.slot_id == DonationSlot.id)
        .filter(
            Booking.donor_id == donor.id,
            Booking.status == "booked",
            DonationSlot.starts_at >= now,
        )
        .order_by(DonationSlot.starts_at.asc(), Booking.id.asc())
        .all()
    )
    bookings = [
        {
            "id": booking.id,
            "slot_id": slot.id,
            "place": slot.place,
            "kind": slot.kind,
            "starts_at": _iso_utc(slot.starts_at),
            "address": slot.address,
            "city": slot.city,
            "status": booking.status,
        }
        for booking, slot in upcoming_rows
    ]

    donor_city_lower = donor.city.strip().lower()
    urgency_rank = case(
        (BloodRequest.urgency == "critical", 0),
        (BloodRequest.urgency == "urgent", 1),
        else_=2,
    )
    open_requests = (
        BloodRequest.query.filter(
            BloodRequest.status == "open",
            BloodRequest.blood_group.in_(can_give_to),
            func.lower(BloodRequest.city) == donor_city_lower,
        )
        .order_by(urgency_rank.asc(), BloodRequest.created_at.desc(), BloodRequest.id.desc())
        .all()
    )

    responded_ids: set[int] = set()
    if open_requests:
        req_ids = [r.id for r in open_requests]
        responded_rows = (
            db.session.query(DonorResponse.request_id)
            .filter(
                DonorResponse.donor_id == donor.id,
                DonorResponse.request_id.in_(req_ids),
            )
            .all()
        )
        responded_ids = {row[0] for row in responded_rows}

    requests_payload = []
    for req in open_requests:
        responded = req.id in responded_ids
        item = {
            "id": req.id,
            "blood_group": req.blood_group,
            "hospital": req.hospital,
            "city": req.city,
            "urgency": req.urgency,
            "units": req.units,
            "needed_by": req.needed_by.isoformat() if req.needed_by else None,
            "created_at": _iso_utc(req.created_at),
            "responded": responded,
        }
        if responded:
            item["contact_name"] = req.contact_name
            item["contact_phone"] = req.contact_phone
        requests_payload.append(item)

    slot_rows = get_open_slots_for_city(donor.city)
    slots_payload = [
        {
            "id": slot.id,
            "place": slot.place,
            "kind": slot.kind,
            "starts_at": _iso_utc(slot.starts_at),
            "address": slot.address,
            "city": slot.city,
            "spots_left": spots_left,
        }
        for slot, spots_left in slot_rows
    ]

    donations_payload = [
        {
            "id": d.id,
            "donated_on": d.donated_on.isoformat(),
            "place": d.place,
            "units": _num_units(d.units),
            "certificate_code": d.certificate_code,
        }
        for d in donation_rows
    ]

    return (
        jsonify(
            {
                "donor": serialize_auth_donor(donor),
                "can_give_to": can_give_to,
                "eligibility": eligibility,
                "totals": totals,
                "bookings": bookings,
                "requests": requests_payload,
                "slots": slots_payload,
                "donations": donations_payload,
            }
        ),
        200,
    )


def _handle_update(donor: Donor, data: dict):
    for key in data:
        if key in _PROTECTED_FIELDS:
            return jsonify({"error": f"Field '{key}' cannot be modified."}), 400

    present_keys = [k for k in data if k in _UPDATABLE_FIELDS]
    if not present_keys:
        return jsonify({"error": "No valid profile fields provided."}), 400

    if "available" in data:
        if not isinstance(data["available"], bool):
            return jsonify({"error": "Availability must be true or false.", "field": "available"}), 400

    if "name" in data:
        name = data["name"].strip() if isinstance(data["name"], str) else ""
        if len(name) < 2 or len(name) > 80:
            return jsonify({"error": "Enter your name (2 to 80 characters).", "field": "name"}), 400
    else:
        name = None

    if "phone" in data:
        phone = normalize_indian_phone(data["phone"])
        if not phone:
            return jsonify(
                {"error": "Enter a valid 10-digit Indian mobile number.", "field": "phone"}
            ), 400
    else:
        phone = None

    if "city" in data:
        city = data["city"].strip() if isinstance(data["city"], str) else ""
        if len(city) < 2 or len(city) > 60:
            return jsonify({"error": "Enter your city.", "field": "city"}), 400
    else:
        city = None

    if "weight_kg" in data:
        weight_kg = _parse_weight_kg(data["weight_kg"])
        if weight_kg is None:
            return jsonify(
                {"error": "Enter a valid weight between 20 and 250 kg.", "field": "weight_kg"}
            ), 400
    else:
        weight_kg = None

    if "available" in data:
        donor.available = data["available"]
    if name is not None:
        donor.name = name
    if phone is not None:
        donor.phone = phone
    if city is not None:
        donor.city = city
    if weight_kg is not None:
        donor.weight_kg = weight_kg

    db.session.commit()

    return (
        jsonify(
            {
                "ok": True,
                "donor": serialize_auth_donor(donor),
                "eligibility": compute_donor_eligibility(donor),
            }
        ),
        200,
    )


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


def _handle_respond(donor: Donor, data: dict):
    request_id = _parse_positive_int(data.get("request_id"))
    if request_id is None:
        return jsonify({"error": "A valid request_id is required."}), 400

    blood_req = db.session.get(BloodRequest, request_id)
    if blood_req is None:
        return jsonify({"error": "Blood request not found."}), 404

    if blood_req.status != "open":
        return jsonify({"error": "This blood request is no longer open."}), 409

    compatible_groups = get_compatible_recipients(donor.blood_group)
    if blood_req.blood_group not in compatible_groups:
        return jsonify({"error": "Your blood group is not compatible with this request."}), 403

    if blood_req.city.strip().lower() != donor.city.strip().lower():
        return jsonify({"error": "This blood request is outside your registered city."}), 403

    eligibility = compute_donor_eligibility(donor)
    if not eligibility["can_give"]:
        return jsonify(
            {
                "error": "You are not currently eligible to donate based on age, weight, or recovery gap."
            }
        ), 400

    existing = DonorResponse.query.filter_by(
        request_id=blood_req.id, donor_id=donor.id
    ).first()
    if existing is not None:
        return jsonify({"error": "You have already offered to help with this request."}), 409

    try:
        db.session.add(DonorResponse(request_id=blood_req.id, donor_id=donor.id))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "You have already offered to help with this request."}), 409

    return (
        jsonify(
            {
                "ok": True,
                "contact_name": blood_req.contact_name,
                "contact_phone": blood_req.contact_phone,
            }
        ),
        201,
    )


def _handle_book(donor: Donor, data: dict):
    slot_id = _parse_positive_int(data.get("slot_id"))
    if slot_id is None:
        return jsonify({"error": "A valid slot_id is required."}), 400

    res = book_slot_for_donor(donor, slot_id)
    if not res.ok:
        return jsonify({"error": res.message}), res.status_code

    return (
        jsonify(
            {
                "ok": True,
                "email_sent": res.email_sent,
                "booking": {
                    "id": res.booking.id,
                    "slot_id": res.slot.id,
                    "place": res.slot.place,
                    "kind": res.slot.kind,
                    "starts_at": _iso_utc(res.slot.starts_at),
                    "address": res.slot.address,
                    "city": res.slot.city,
                    "status": res.booking.status,
                },
            }
        ),
        res.status_code,
    )


def _handle_cancel(donor: Donor, data: dict):
    booking_id = _parse_positive_int(data.get("booking_id"))
    if booking_id is None:
        return jsonify({"error": "A valid booking_id is required."}), 400

    res = cancel_booking_for_donor(donor, booking_id)
    if not res.ok:
        return jsonify({"error": res.message}), res.status_code

    return (
        jsonify(
            {
                "ok": True,
                "booking_id": res.booking.id,
                "status": res.booking.status,
            }
        ),
        res.status_code,
    )


def _handle_delete(donor: Donor, data: dict):
    confirm = data.get("confirm").strip() if isinstance(data.get("confirm"), str) else ""
    if confirm != "DELETE":
        return jsonify({"error": "Type DELETE to confirm account deletion.", "field": "confirm"}), 400

    try:
        # Respect RESTRICT FKs via intentional dependency-ordered deletion inside one transaction,
        # while preserving platform blood_requests, donation_slots, and camp_requests records.
        Donation.query.filter_by(donor_id=donor.id).delete(synchronize_session=False)
        Booking.query.filter_by(donor_id=donor.id).delete(synchronize_session=False)
        DonorResponse.query.filter_by(donor_id=donor.id).delete(synchronize_session=False)
        RequestAlert.query.filter_by(donor_id=donor.id).delete(synchronize_session=False)
        OTP.query.filter((OTP.donor_id == donor.id) | (OTP.email == donor.email)).delete(
            synchronize_session=False
        )
        db.session.delete(donor)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    response = make_response(jsonify({"ok": True}), 200)
    clear_donor_cookie(response)
    return response


@donor_bp.route("/api/donor", methods=["GET", "POST"])
def donor_dispatch():
    """Dispatch authenticated donor dashboard, profile/availability update, and account delete actions."""
    action = (request.args.get("action") or "").strip().lower()

    if action == "dashboard":
        if request.method != "GET":
            return jsonify({"error": "Method not allowed."}), 405
        donor, auth_err = _require_authenticated_donor()
        if auth_err is not None:
            return auth_err
        return _handle_dashboard(donor)

    if action in ("update", "delete", "respond", "book", "cancel"):
        if request.method != "POST":
            return jsonify({"error": "Method not allowed."}), 405

        origin_ok, origin_err = verify_same_origin_request()
        if not origin_ok:
            return jsonify({"error": origin_err or "Forbidden."}), 403

        donor, auth_err = _require_authenticated_donor()
        if auth_err is not None:
            return auth_err

        if not request.is_json:
            return jsonify({"error": "Expected JSON request body."}), 415

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload."}), 400

        if action == "update":
            return _handle_update(donor, data)
        if action == "respond":
            return _handle_respond(donor, data)
        if action == "book":
            return _handle_book(donor, data)
        if action == "cancel":
            return _handle_cancel(donor, data)
        return _handle_delete(donor, data)

    return jsonify({"error": "Unsupported donor action."}), 400
