"""Donor matching and deduplicated blood request alert service."""

from flask import current_app
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.donor import Donor
from app.models.request import BloodRequest, RequestAlert
from app.models.slot import Donation
from app.services.eligibility import (
    MIN_WEIGHT_KG,
    compute_donor_eligibility,
    get_compatible_donor_groups,
)
from app.services.email_service import send_blood_request_email

DEFAULT_ALERT_BATCH_LIMIT = 60


def find_matching_donors_for_request(
    blood_request: BloodRequest,
    *,
    exclude_already_alerted: bool = True,
    limit: int = DEFAULT_ALERT_BATCH_LIMIT,
) -> list[Donor]:
    """Find verified, available, city-matched, and preliminarily eligible donors for an open request."""
    if blood_request is None or blood_request.status != "open":
        return []
    if limit <= 0:
        return []

    compatible_groups = get_compatible_donor_groups(blood_request.blood_group)
    if not compatible_groups:
        return []

    city_lower = blood_request.city.strip().lower()
    query = Donor.query.filter(
        Donor.email_verified.is_(True),
        Donor.available.is_(True),
        Donor.blood_group.in_(compatible_groups),
        func.lower(Donor.city) == city_lower,
        Donor.weight_kg >= MIN_WEIGHT_KG,
    )

    if exclude_already_alerted:
        alerted_donor_ids = db.session.query(RequestAlert.donor_id).filter(
            RequestAlert.request_id == blood_request.id
        )
        query = query.filter(~Donor.id.in_(alerted_donor_ids))

    candidates = query.order_by(Donor.id.asc()).all()
    if not candidates:
        return []

    candidate_ids = [d.id for d in candidates]
    last_don_rows = (
        db.session.query(Donation.donor_id, func.max(Donation.donated_on))
        .filter(Donation.donor_id.in_(candidate_ids))
        .group_by(Donation.donor_id)
        .all()
    )
    last_don_map = {donor_id: donated_on for donor_id, donated_on in last_don_rows}

    matched: list[Donor] = []
    for donor in candidates:
        eligibility = compute_donor_eligibility(
            donor,
            last_donation=last_don_map.get(donor.id),
            last_donation_loaded=True,
        )
        if eligibility["eligible_for_matching"]:
            matched.append(donor)
            if len(matched) >= limit:
                break

    return matched


def alert_matching_donors(
    blood_request: BloodRequest,
    *,
    limit: int = DEFAULT_ALERT_BATCH_LIMIT,
) -> dict[str, int]:
    """Email up to `limit` unalerted matching donors for an open request without holding DB locks."""
    if blood_request is None or blood_request.status != "open":
        return {"matched": 0, "alerted": 0, "failed": 0}

    req_id = blood_request.id
    req_blood_group = blood_request.blood_group
    req_units = int(blood_request.units)
    req_hospital = blood_request.hospital
    req_city = blood_request.city
    req_urgency = blood_request.urgency
    needed_by_str = blood_request.needed_by.isoformat() if blood_request.needed_by else None
    req_ref_code = blood_request.ref_code

    matched_donors = find_matching_donors_for_request(
        blood_request,
        exclude_already_alerted=True,
        limit=limit,
    )
    if not matched_donors:
        # Close any implicit read transaction before returning.
        db.session.rollback()
        return {"matched": 0, "alerted": 0, "failed": 0}

    donor_targets = [(d.id, d.email, d.name) for d in matched_donors]
    # Release read snapshots before making external HTTP requests or claiming rows.
    db.session.commit()

    alerted = 0
    failed = 0

    for donor_id, donor_email, donor_name in donor_targets:
        # Stop cleanly if another transaction closed/fulfilled/rejected the request mid-batch.
        current_status = (
            db.session.query(BloodRequest.status).filter_by(id=req_id).scalar()
        )
        db.session.commit()
        if current_status != "open":
            break

        # Commit the deduplication claim BEFORE calling Brevo so no DB lock is held over HTTP.
        try:
            db.session.add(RequestAlert(request_id=req_id, donor_id=donor_id))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            continue

        result = None
        try:
            result = send_blood_request_email(
                to_email=donor_email,
                blood_group=req_blood_group,
                units=req_units,
                hospital=req_hospital,
                city=req_city,
                urgency=req_urgency,
                needed_by=needed_by_str,
                ref_code=req_ref_code,
                donor_name=donor_name,
            )
        except Exception as exc:
            current_app.logger.error(
                "Unexpected error delivering request alert (%s)", type(exc).__name__
            )

        if result is not None and result.sent:
            alerted += 1
        else:
            failed += 1
            # Remove the claim if delivery failed so the donor stays eligible for a later retry.
            try:
                RequestAlert.query.filter_by(
                    request_id=req_id,
                    donor_id=donor_id,
                ).delete(synchronize_session=False)
                db.session.commit()
            except Exception:
                db.session.rollback()

    total_alerted = RequestAlert.query.filter_by(request_id=req_id).count()
    fresh_req = db.session.get(BloodRequest, req_id)
    if fresh_req is not None:
        fresh_req.notified_count = total_alerted
    db.session.commit()

    return {"matched": len(donor_targets), "alerted": alerted, "failed": failed}
