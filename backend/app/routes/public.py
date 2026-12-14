"""Public blood request, camp hosting intake, open request listing, and aggregate stats routes."""

from datetime import date, datetime, timezone

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import case

from app.extensions import db
from app.models.camp import CampRequest
from app.models.common import BLOOD_GROUPS, URGENCY_LEVELS
from app.models.donor import Donor
from app.models.request import BloodRequest
from app.services.eligibility import today_ist
from app.services.email_service import send_camp_receipt_email, send_request_receipt_email
from app.services.security import (
    normalize_email,
    normalize_indian_phone,
    verify_same_origin_request,
)

public_bp = Blueprint("public", __name__)


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def _parse_bounded_positive_int(raw_val: object, minimum: int, maximum: int) -> int | None:
    if isinstance(raw_val, bool) or raw_val is None:
        return None
    if isinstance(raw_val, float):
        if not raw_val.is_integer():
            return None
        value = int(raw_val)
    elif isinstance(raw_val, int):
        value = raw_val
    elif isinstance(raw_val, str):
        cleaned = raw_val.strip()
        if not cleaned or not cleaned.isdigit():
            return None
        value = int(cleaned)
    else:
        return None
    return value if minimum <= value <= maximum else None


def _parse_units(raw_units: object) -> int | None:
    return _parse_bounded_positive_int(raw_units, 1, 20)


def _parse_expected_donors(raw_expected: object) -> int | None:
    return _parse_bounded_positive_int(raw_expected, 10, 5000)


def _parse_optional_non_past_date(raw_date: object) -> tuple[date | None, str | None]:
    """Parse optional YYYY-MM-DD non-past date; returns (date_or_none, error_reason)."""
    if raw_date is None:
        return None, None
    if not isinstance(raw_date, str):
        return None, "invalid"
    cleaned = raw_date.strip()
    if not cleaned:
        return None, None
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError:
        return None, "invalid"
    if parsed < today_ist():
        return None, "past"
    return parsed, None


def _handle_stats():
    donors_count = Donor.query.filter(Donor.email_verified.is_(True)).count()
    open_requests_count = BloodRequest.query.filter(BloodRequest.status == "open").count()
    return jsonify({"donors": donors_count, "open_requests": open_requests_count}), 200


def _handle_list_requests():
    urgency_rank = case(
        (BloodRequest.urgency == "critical", 0),
        (BloodRequest.urgency == "urgent", 1),
        else_=2,
    )
    rows = (
        BloodRequest.query.filter(BloodRequest.status == "open")
        .order_by(urgency_rank.asc(), BloodRequest.created_at.desc(), BloodRequest.id.desc())
        .all()
    )
    # Never expose patient_name, contact_name, contact_phone, contact_email, or notes publicly.
    payload = [
        {
            "id": r.id,
            "blood_group": r.blood_group,
            "hospital": r.hospital,
            "city": r.city,
            "units": r.units,
            "urgency": r.urgency,
            "needed_by": r.needed_by.isoformat() if r.needed_by else None,
            "created_at": _iso_utc(r.created_at),
        }
        for r in rows
    ]
    return jsonify({"requests": payload}), 200


def _handle_create_request(data: dict):
    if str(data.get("website") or "").strip():
        return jsonify({"error": "Invalid blood request submission."}), 400

    patient_name = data.get("patient_name").strip() if isinstance(data.get("patient_name"), str) else ""
    if len(patient_name) < 2 or len(patient_name) > 80:
        return jsonify({"error": "Enter the patient's name (2 to 80 characters).", "field": "patient_name"}), 400

    units = _parse_units(data.get("units"))
    if units is None:
        return jsonify({"error": "Units needed must be between 1 and 20.", "field": "units"}), 400

    blood_group = data.get("blood_group").strip() if isinstance(data.get("blood_group"), str) else ""
    if blood_group not in BLOOD_GROUPS:
        return jsonify({"error": "Pick the patient's blood group.", "field": "blood_group"}), 400

    hospital = data.get("hospital").strip() if isinstance(data.get("hospital"), str) else ""
    if len(hospital) < 2 or len(hospital) > 120:
        return jsonify({"error": "Enter the hospital name and branch.", "field": "hospital"}), 400

    city = data.get("city").strip() if isinstance(data.get("city"), str) else ""
    if len(city) < 2 or len(city) > 60:
        return jsonify({"error": "Enter the city.", "field": "city"}), 400

    urgency = data.get("urgency").strip().lower() if isinstance(data.get("urgency"), str) else ""
    if urgency not in URGENCY_LEVELS:
        return jsonify({"error": "Choose how urgent the request is.", "field": "urgency"}), 400

    needed_by, needed_err = _parse_optional_non_past_date(data.get("needed_by"))
    if needed_err is not None:
        msg = (
            "Needed-by date cannot be in the past."
            if needed_err == "past"
            else "Enter a valid YYYY-MM-DD needed-by date."
        )
        return jsonify({"error": msg, "field": "needed_by"}), 400

    contact_name = data.get("contact_name").strip() if isinstance(data.get("contact_name"), str) else ""
    if len(contact_name) < 2 or len(contact_name) > 80:
        return jsonify({"error": "Enter the contact person's name.", "field": "contact_name"}), 400

    contact_phone = normalize_indian_phone(data.get("contact_phone"))
    if not contact_phone:
        return jsonify(
            {"error": "Enter a valid 10-digit Indian mobile number.", "field": "contact_phone"}
        ), 400

    contact_email = normalize_email(data.get("contact_email"))
    if not contact_email:
        return jsonify({"error": "Enter a valid email address.", "field": "contact_email"}), 400

    raw_notes = data.get("notes")
    if raw_notes is None:
        notes = None
    elif isinstance(raw_notes, str):
        cleaned_notes = raw_notes.strip()
        if len(cleaned_notes) > 600:
            return jsonify({"error": "Notes cannot exceed 600 characters.", "field": "notes"}), 400
        notes = cleaned_notes or None
    else:
        return jsonify({"error": "Invalid notes format.", "field": "notes"}), 400

    blood_req = BloodRequest(
        patient_name=patient_name,
        blood_group=blood_group,
        units=units,
        hospital=hospital,
        city=city,
        urgency=urgency,
        needed_by=needed_by,
        contact_name=contact_name,
        contact_phone=contact_phone,
        contact_email=contact_email,
        notes=notes,
        status="pending",
    )
    db.session.add(blood_req)
    db.session.commit()

    email_result = send_request_receipt_email(
        to_email=contact_email,
        ref_code=blood_req.ref_code,
        blood_group=blood_group,
        units=units,
        hospital=hospital,
        city=city,
        urgency=urgency,
        needed_by=needed_by.isoformat() if needed_by else None,
        contact_name=contact_name,
    )

    return (
        jsonify(
            {
                "ref": blood_req.ref_code,
                "id": blood_req.id,
                "status": blood_req.status,
                "email_sent": bool(email_result.sent),
            }
        ),
        201,
    )


def _handle_create_camp(data: dict):
    if str(data.get("website") or "").strip():
        return jsonify({"error": "Invalid camp request submission."}), 400

    org_name = data.get("org_name").strip() if isinstance(data.get("org_name"), str) else ""
    if len(org_name) < 2 or len(org_name) > 120:
        return jsonify({"error": "Enter your organisation name (2 to 120 characters).", "field": "org_name"}), 400

    contact_name = data.get("contact_name").strip() if isinstance(data.get("contact_name"), str) else ""
    if len(contact_name) < 2 or len(contact_name) > 80:
        return jsonify({"error": "Enter the contact person's name (2 to 80 characters).", "field": "contact_name"}), 400

    phone = normalize_indian_phone(data.get("phone"))
    if not phone:
        return jsonify({"error": "Enter a valid 10-digit Indian mobile number.", "field": "phone"}), 400

    email = normalize_email(data.get("email"))
    if not email:
        return jsonify({"error": "Enter a valid email address.", "field": "email"}), 400

    city = data.get("city").strip() if isinstance(data.get("city"), str) else ""
    if len(city) < 2 or len(city) > 60:
        return jsonify({"error": "Enter the city (2 to 60 characters).", "field": "city"}), 400

    raw_addr = data.get("address")
    if raw_addr is None:
        address = None
    elif isinstance(raw_addr, str):
        cleaned_addr = raw_addr.strip()
        if len(cleaned_addr) > 200:
            return jsonify({"error": "Address cannot exceed 200 characters.", "field": "address"}), 400
        address = cleaned_addr or None
    else:
        return jsonify({"error": "Invalid address format.", "field": "address"}), 400

    expected_donors = _parse_expected_donors(data.get("expected_donors"))
    if expected_donors is None:
        return jsonify(
            {"error": "Expected donors must be a whole number between 10 and 5000.", "field": "expected_donors"}
        ), 400

    preferred_date, date_err = _parse_optional_non_past_date(data.get("preferred_date"))
    if date_err is not None:
        msg = (
            "Preferred date cannot be in the past."
            if date_err == "past"
            else "Enter a valid YYYY-MM-DD preferred date."
        )
        return jsonify({"error": msg, "field": "preferred_date"}), 400

    raw_notes = data.get("notes")
    if raw_notes is None:
        notes = None
    elif isinstance(raw_notes, str):
        cleaned_notes = raw_notes.strip()
        if len(cleaned_notes) > 800:
            return jsonify({"error": "Notes cannot exceed 800 characters.", "field": "notes"}), 400
        notes = cleaned_notes or None
    else:
        return jsonify({"error": "Invalid notes format.", "field": "notes"}), 400

    camp_req = CampRequest(
        org_name=org_name,
        contact_name=contact_name,
        phone=phone,
        email=email,
        city=city,
        address=address,
        expected_donors=expected_donors,
        preferred_date=preferred_date,
        notes=notes,
        status="new",
    )
    db.session.add(camp_req)
    db.session.commit()

    email_sent = False
    try:
        email_result = send_camp_receipt_email(
            to_email=email,
            ref_code=camp_req.ref_code,
            org_name=org_name,
            city=city,
            expected_donors=expected_donors,
            preferred_date=preferred_date.isoformat() if preferred_date else None,
            address=address,
            contact_name=contact_name,
        )
        email_sent = bool(email_result.sent)
    except Exception as exc:
        current_app.logger.error("Unexpected camp receipt email error (%s)", type(exc).__name__)

    return (
        jsonify(
            {
                "ref": camp_req.ref_code,
                "id": camp_req.id,
                "status": camp_req.status,
                "email_sent": email_sent,
            }
        ),
        201,
    )


@public_bp.route("/api/public", methods=["GET", "POST"])
def public_dispatch():
    """Dispatch public endpoints matching /api/public?action=stats|requests|request|camp."""
    action = (request.args.get("action") or "").strip().lower()

    if action == "stats":
        if request.method != "GET":
            return jsonify({"error": "Method not allowed."}), 405
        return _handle_stats()

    if action == "requests":
        if request.method != "GET":
            return jsonify({"error": "Method not allowed."}), 405
        return _handle_list_requests()

    if action in ("request", "camp"):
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

        if action == "request":
            return _handle_create_request(data)
        return _handle_create_camp(data)

    return jsonify({"error": "Unsupported public action."}), 400
