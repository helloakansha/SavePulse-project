"""Donor authentication routes (/api/auth?action=register|login|resend|verify|me|logout)."""

import time
from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify, make_response, request
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.common import BLOOD_GROUPS, SEX_CHOICES
from app.models.donor import OTP, Donor
from app.services.cookies import (
    clear_donor_cookie,
    get_donor_token_from_request,
    set_donor_cookie,
)
from app.services.email_service import send_otp_email
from app.services.jwt_service import TokenError, create_donor_token, verify_donor_token
from app.services.otp import create_otp, invalidate_otps, verify_otp
from app.services.security import (
    normalize_email,
    normalize_indian_phone,
    parse_dob_within_donor_age,
    verify_same_origin_request,
)

auth_bp = Blueprint("auth", __name__)

DEFAULT_OTP_RATE_WINDOW_MINUTES = 10
DEFAULT_OTP_MAX_REQUESTS = 5


def serialize_auth_donor(donor: Donor) -> dict:
    """Return safe donor fields for /api/auth?action=me and verify responses."""
    return {
        "id": donor.id,
        "code": donor.code,
        "name": donor.name,
        "email": donor.email,
        "phone": donor.phone,
        "city": donor.city,
        "sex": donor.sex,
        "blood_group": donor.blood_group,
        "weight_kg": donor.weight_kg,
        "available": bool(donor.available),
        "email_verified": bool(donor.email_verified),
        "member_since": donor.created_at.isoformat() if donor.created_at else None,
    }


def _is_otp_rate_limited(email: str) -> bool:
    window_mins = int(
        current_app.config.get("OTP_RATE_WINDOW_MINUTES", DEFAULT_OTP_RATE_WINDOW_MINUTES)
    )
    max_requests = int(
        current_app.config.get("OTP_MAX_REQUESTS_PER_WINDOW", DEFAULT_OTP_MAX_REQUESTS)
    )
    if window_mins <= 0 or max_requests <= 0:
        return False

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=window_mins)
    recent_count = OTP.query.filter(OTP.email == email, OTP.created_at >= cutoff).count()
    return recent_count >= max_requests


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


def _handle_register(data: dict):
    if str(data.get("website") or "").strip():
        return jsonify({"error": "Invalid registration submission."}), 400

    name = data.get("name").strip() if isinstance(data.get("name"), str) else ""
    if len(name) < 2 or len(name) > 80:
        return jsonify({"error": "Enter your full name (2 to 80 characters).", "field": "name"}), 400

    email = normalize_email(data.get("email"))
    if not email:
        return jsonify({"error": "Enter a valid email address.", "field": "email"}), 400

    phone = normalize_indian_phone(data.get("phone"))
    if not phone:
        return jsonify(
            {"error": "Enter a valid 10-digit Indian mobile number.", "field": "phone"}
        ), 400

    city = data.get("city").strip() if isinstance(data.get("city"), str) else ""
    if len(city) < 2 or len(city) > 60:
        return jsonify({"error": "Enter your city.", "field": "city"}), 400

    sex = data.get("sex").strip().lower() if isinstance(data.get("sex"), str) else ""
    if sex not in SEX_CHOICES:
        return jsonify({"error": "Choose your sex.", "field": "sex"}), 400

    dob = parse_dob_within_donor_age(data.get("dob"))
    if not dob:
        return jsonify(
            {"error": "Donors must be between 18 and 65 years old.", "field": "dob"}
        ), 400

    weight_kg = _parse_weight_kg(data.get("weight_kg"))
    if weight_kg is None:
        return jsonify(
            {"error": "Enter a valid weight between 20 and 250 kg.", "field": "weight_kg"}
        ), 400

    blood_group = (
        data.get("blood_group").strip() if isinstance(data.get("blood_group"), str) else ""
    )
    if blood_group not in BLOOD_GROUPS:
        return jsonify({"error": "Pick your blood group.", "field": "blood_group"}), 400

    if data.get("consent") is not True:
        return jsonify(
            {
                "error": "Please tick the box to agree to the privacy notice.",
                "field": "consent",
            }
        ), 400

    existing = Donor.query.filter_by(email=email).first()
    if existing and existing.email_verified:
        return (
            jsonify(
                {
                    "error": "This email is already registered. Log in with a code instead.",
                    "field": "email",
                    "login": True,
                }
            ),
            409,
        )

    if _is_otp_rate_limited(email):
        return (
            jsonify(
                {
                    "error": "Too many verification code requests. Please wait a few minutes and try again."
                }
            ),
            429,
        )

    now = datetime.now(timezone.utc)
    created_new = existing is None
    try:
        if existing is not None:
            donor = existing
            donor.name = name
            donor.phone = phone
            donor.city = city
            donor.sex = sex
            donor.dob = dob
            donor.weight_kg = weight_kg
            donor.blood_group = blood_group
            donor.consent_at = now
        else:
            donor = Donor(
                name=name,
                email=email,
                phone=phone,
                city=city,
                sex=sex,
                dob=dob,
                weight_kg=weight_kg,
                blood_group=blood_group,
                available=True,
                email_verified=False,
                consent_at=now,
            )
            db.session.add(donor)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return (
            jsonify(
                {
                    "error": "This email is already registered. Log in with a code instead.",
                    "field": "email",
                    "login": True,
                }
            ),
            409,
        )

    _, code = create_otp(email=email, purpose="register", donor_id=donor.id)
    email_result = send_otp_email(
        to_email=email,
        code=code,
        purpose="register",
        to_name=donor.name,
    )

    if not email_result.sent:
        invalidate_otps(email=email, purpose="register", commit=False)
        if created_new:
            db.session.delete(donor)
        db.session.commit()
        return (
            jsonify(
                {
                    "error": "We could not send your verification email right now. Please try again shortly."
                }
            ),
            502,
        )

    expiry_minutes = int(current_app.config.get("OTP_EXPIRY_MINUTES", 10))
    return (
        jsonify(
            {
                "email": email,
                "message": (
                    f"We sent a 6-digit code to {email}. It works for {expiry_minutes} minutes. "
                    "Check spam if you can't see it."
                ),
            }
        ),
        201,
    )


def _fmt_ms(value: float | None) -> str:
    return f"{value:.2f}" if value is not None else "na"


def _log_login_step(step: str, elapsed_ms: float) -> None:
    current_app.logger.info("perf.donor_login.step step=%s elapsed_ms=%.2f", step, elapsed_ms)


def _handle_login(data: dict):
    t_login_start = time.perf_counter()
    donor_lookup_ms: float | None = None
    rate_limit_ms: float | None = None
    otp_create_commit_ms: float | None = None
    brevo_email_ms: float | None = None
    outcome = "error"
    status_code = 500

    try:
        email = normalize_email(data.get("email"))
        if not email:
            outcome = "invalid_email"
            status_code = 400
            return jsonify({"error": "Enter a valid email address.", "field": "email"}), 400

        t_step = time.perf_counter()
        donor = Donor.query.filter_by(email=email).first()
        donor_lookup_ms = (time.perf_counter() - t_step) * 1000.0
        _log_login_step("donor_lookup", donor_lookup_ms)

        if donor is None or not donor.email_verified:
            # Return a generic response without generating an OTP or sending email to prevent account enumeration.
            outcome = "ignored"
            status_code = 200
            return (
                jsonify(
                    {
                        "email": email,
                        "message": (
                            "If a verified account exists for that email, we sent a 6-digit login code."
                        ),
                    }
                ),
                200,
            )

        t_step = time.perf_counter()
        rate_limited = _is_otp_rate_limited(email)
        rate_limit_ms = (time.perf_counter() - t_step) * 1000.0
        _log_login_step("rate_limit", rate_limit_ms)

        if rate_limited:
            outcome = "rate_limited"
            status_code = 429
            return (
                jsonify(
                    {
                        "error": "Too many login code requests. Please wait a few minutes and try again."
                    }
                ),
                429,
            )

        t_step = time.perf_counter()
        _, code = create_otp(email=email, purpose="login", donor_id=donor.id)
        otp_create_commit_ms = (time.perf_counter() - t_step) * 1000.0
        _log_login_step("otp_create_commit", otp_create_commit_ms)

        t_step = time.perf_counter()
        email_result = send_otp_email(
            to_email=email,
            code=code,
            purpose="login",
            to_name=donor.name,
        )
        brevo_email_ms = (time.perf_counter() - t_step) * 1000.0
        _log_login_step("brevo_email", brevo_email_ms)

        if not email_result.sent:
            invalidate_otps(email=email, purpose="login", commit=True)
            outcome = "email_failed"
            status_code = 502
            return (
                jsonify(
                    {
                        "error": "We could not send your login email right now. Please try again shortly."
                    }
                ),
                502,
            )

        expiry_minutes = int(current_app.config.get("OTP_EXPIRY_MINUTES", 10))
        outcome = "ok"
        status_code = 200
        return (
            jsonify(
                {
                    "email": email,
                    "message": (
                        f"We sent a 6-digit code to {email}. It works for {expiry_minutes} minutes. "
                        "Check spam if you can't see it."
                    ),
                }
            ),
            200,
        )
    finally:
        total_ms = (time.perf_counter() - t_login_start) * 1000.0
        current_app.logger.info(
            "perf.donor_login.total outcome=%s status=%s donor_lookup_ms=%s rate_limit_ms=%s "
            "otp_create_commit_ms=%s brevo_email_ms=%s total_ms=%.2f",
            outcome,
            status_code,
            _fmt_ms(donor_lookup_ms),
            _fmt_ms(rate_limit_ms),
            _fmt_ms(otp_create_commit_ms),
            _fmt_ms(brevo_email_ms),
            total_ms,
        )


def _handle_resend(data: dict):
    email = normalize_email(data.get("email"))
    if not email:
        return jsonify({"error": "Enter a valid email address.", "field": "email"}), 400

    raw_purpose = data.get("purpose")
    explicit_purpose: str | None = None
    if raw_purpose is not None:
        cleaned_purpose = raw_purpose.strip().lower() if isinstance(raw_purpose, str) else ""
        if cleaned_purpose not in ("register", "login"):
            return jsonify({"error": "Invalid verification purpose."}), 400
        explicit_purpose = cleaned_purpose

    if _is_otp_rate_limited(email):
        return (
            jsonify(
                {
                    "error": "Too many verification code requests. Please wait a few minutes and try again."
                }
            ),
            429,
        )

    generic_response = {
        "email": email,
        "message": "If an eligible account exists for that email, we sent a new 6-digit code.",
    }

    donor = Donor.query.filter_by(email=email).first()
    if donor is None:
        return jsonify(generic_response), 200

    actual_purpose = "login" if donor.email_verified else "register"
    if explicit_purpose is not None and explicit_purpose != actual_purpose:
        # Keep response identical to prevent enumerating whether an email is verified or unverified.
        return jsonify(generic_response), 200

    _, code = create_otp(email=email, purpose=actual_purpose, donor_id=donor.id)
    email_result = send_otp_email(
        to_email=email,
        code=code,
        purpose=actual_purpose,
        to_name=donor.name,
    )

    if not email_result.sent:
        invalidate_otps(email=email, purpose=actual_purpose, commit=True)
        return (
            jsonify(
                {
                    "error": "We could not send your verification email right now. Please try again shortly."
                }
            ),
            502,
        )

    return jsonify(generic_response), 200


def _handle_verify(data: dict):
    email = normalize_email(data.get("email"))
    if not email:
        return jsonify({"error": "Enter a valid email address.", "field": "email"}), 400

    code = str(data.get("code") or "").strip()
    if not code:
        return jsonify({"error": "Enter the 6-digit code.", "field": "code"}), 400

    donor = Donor.query.filter_by(email=email).first()
    if donor is None:
        return jsonify({"error": "Invalid or expired code.", "field": "code"}), 401

    expected_purpose = "login" if donor.email_verified else "register"
    explicit_purpose = data.get("purpose")
    if explicit_purpose is not None and explicit_purpose != expected_purpose:
        return jsonify({"error": "Invalid verification purpose.", "field": "code"}), 400

    result = verify_otp(email=email, code=code, purpose=expected_purpose)
    if not result.ok:
        status_code = 429 if result.reason == "max_attempts" else 400
        return jsonify({"error": result.message, "field": "code"}), status_code

    if not donor.email_verified:
        donor.email_verified = True
        db.session.commit()

    token = create_donor_token(donor.id)
    response = make_response(jsonify({"ok": True, "donor": serialize_auth_donor(donor)}), 200)
    set_donor_cookie(response, token)
    return response


def _handle_me():
    token = get_donor_token_from_request()
    if not token:
        return jsonify({"donor": None, "error": "Authentication required."}), 401

    try:
        donor_id = verify_donor_token(token)
    except TokenError:
        resp = make_response(
            jsonify({"donor": None, "error": "Invalid or expired session."}), 401
        )
        clear_donor_cookie(resp)
        return resp

    donor = db.session.get(Donor, donor_id)
    if donor is None or not donor.email_verified:
        resp = make_response(jsonify({"donor": None, "error": "Session is no longer valid."}), 401)
        clear_donor_cookie(resp)
        return resp

    return jsonify({"donor": serialize_auth_donor(donor)}), 200


def _handle_logout():
    response = make_response(jsonify({"ok": True}), 200)
    clear_donor_cookie(response)
    return response


@auth_bp.route("/api/auth", methods=["GET", "POST"])
def auth_dispatch():
    """Dispatch donor authentication actions matching the frontend /api/auth?action=... contract."""
    action = (request.args.get("action") or "").strip().lower()

    if action == "me":
        if request.method != "GET":
            return jsonify({"error": "Method not allowed."}), 405
        return _handle_me()

    if action in ("register", "login", "resend", "verify", "logout"):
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

        if action == "register":
            return _handle_register(data)
        if action == "login":
            return _handle_login(data)
        if action == "resend":
            return _handle_resend(data)
        if action == "verify":
            return _handle_verify(data)
        return _handle_logout()

    return jsonify({"error": "Unsupported auth action."}), 400
