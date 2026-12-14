"""Authenticated donor donation certificate download route (/api/certificate)."""

from flask import Blueprint, Response, jsonify, request

from app.models.slot import Donation
from app.routes.donor import _require_authenticated_donor
from app.services.certificate import (
    generate_donation_certificate_pdf,
    safe_certificate_filename,
)

certificate_bp = Blueprint("certificate", __name__)


def _parse_positive_int(raw_val: object) -> int | None:
    if not isinstance(raw_val, str):
        return None
    cleaned = raw_val.strip()
    if not cleaned or not cleaned.isdigit():
        return None
    val = int(cleaned)
    return val if val > 0 else None


@certificate_bp.route("/api/certificate", methods=["GET"])
def download_certificate():
    """Return a donor-owned PDF appreciation certificate for a confirmed donation record."""
    donor, auth_err = _require_authenticated_donor()
    if auth_err is not None:
        return auth_err

    donation_id = _parse_positive_int(request.args.get("id"))
    if donation_id is None:
        return jsonify({"error": "A valid donation id is required."}), 400

    # Scope query strictly by the authenticated donor ID to prevent cross-donor enumeration.
    donation = Donation.query.filter_by(id=donation_id, donor_id=donor.id).first()
    if donation is None:
        return jsonify({"error": "Donation certificate not found."}), 404

    pdf_bytes = generate_donation_certificate_pdf(
        donor_name=donor.name,
        donor_code=donor.code,
        blood_group=donor.blood_group,
        donated_on=donation.donated_on,
        units=donation.units,
        place=donation.place,
        certificate_code=donation.certificate_code,
    )
    filename = safe_certificate_filename(donation.certificate_code)

    return Response(
        pdf_bytes,
        status=200,
        mimetype="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )
