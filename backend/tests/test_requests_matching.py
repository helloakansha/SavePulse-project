"""Automated tests for Phase 3C public blood requests, donor matching, and donor responses."""

import os
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import BloodRequest, Donation, Donor, DonorResponse, RequestAlert  # noqa: E402
from app.services.cookies import DONOR_COOKIE_NAME  # noqa: E402
from app.services.eligibility import (  # noqa: E402
    compute_donor_eligibility,
    get_compatible_donor_groups,
    get_compatible_recipients,
    today_ist,
)
from app.services.jwt_service import create_admin_token, create_donor_token  # noqa: E402
from app.services.matching import alert_matching_donors, find_matching_donors_for_request  # noqa: E402


def _mock_brevo_success(message_id: str = "<msg-ok>") -> MagicMock:
    resp = MagicMock()
    resp.status_code = 201
    resp.json.return_value = {"messageId": message_id}
    return resp


def _mock_brevo_failure(status_code: int = 500) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    return resp


@pytest.fixture()
def client():
    """Isolated Flask test client with in-memory DB unless TEST_DATABASE_URL is provided."""
    test_pg = os.environ.get("TEST_DATABASE_URL")
    app = create_app(
        "testing",
        {
            "SQLALCHEMY_DATABASE_URI": test_pg or "postgresql://test:test@127.0.0.1:59999/test_only",
            "SECRET_KEY": "test-app-secret-key-32-bytes-minimum-padding",
            "JWT_SECRET_KEY": "test-jwt-secret-key-32-bytes-minimum-padding",
            "JWT_ACCESS_EXPIRES": timedelta(days=7),
            "COOKIE_SECURE": False,
            "COOKIE_SAMESITE": "Lax",
            "BREVO_API_KEY": "test-brevo-api-key",
            "BREVO_SENDER_EMAIL": "alerts@savepulse.test",
            "BREVO_SENDER_NAME": "SavePulse Test",
            "FRONTEND_ORIGIN": "https://savepulse.vercel.app",
        },
    )

    if test_pg:
        with app.app_context():
            db.drop_all()
            db.create_all()
        with app.test_client() as test_client:
            yield test_client, app
        with app.app_context():
            db.session.remove()
            db.drop_all()
    else:
        mem_engine = sa.create_engine("sqlite:///:memory:")

        @sa.event.listens_for(mem_engine, "connect")
        def _enable_sqlite_fk(dbapi_conn, _conn_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        with app.app_context():
            original_engine = db._app_engines[app][None]
            db._app_engines[app][None] = mem_engine
            db.metadata.create_all(mem_engine)
            try:
                with app.test_client() as test_client:
                    yield test_client, app
            finally:
                db.session.remove()
                db._app_engines[app][None] = original_engine
                mem_engine.dispose()


def _create_donor(**overrides) -> Donor:
    data = {
        "name": "Donor One",
        "email": "donor1@example.com",
        "phone": "+919876543210",
        "city": "Delhi",
        "sex": "male",
        "dob": date(1996, 5, 10),
        "weight_kg": 68,
        "blood_group": "O+",
        "available": True,
        "email_verified": True,
    }
    data.update(overrides)
    donor = Donor(**data)
    db.session.add(donor)
    db.session.commit()
    return donor


def _valid_public_request(**overrides) -> dict:
    payload = {
        "patient_name": "Aarav Verma",
        "units": 2,
        "blood_group": "B+",
        "hospital": "City Children's Hospital",
        "city": "Delhi",
        "urgency": "critical",
        "needed_by": (today_ist() + timedelta(days=2)).isoformat(),
        "contact_name": "Rohan Verma",
        "contact_phone": "98111 22334",
        "contact_email": "Rohan.Verma@Example.com",
        "notes": "Thalassaemia ward 3",
        "website": "",
    }
    payload.update(overrides)
    return payload


# ---------------- PUBLIC REQUESTS & STATS ----------------


def test_public_request_creation_and_validation(client):
    test_client, app = client

    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
        res = test_client.post(
            "/api/public?action=request",
            json=_valid_public_request(),
            headers={"Origin": "https://savepulse.vercel.app"},
        )

    assert res.status_code == 201
    body = res.get_json()
    assert body["ref"] == "BR-00001"
    assert body["status"] == "pending"
    assert body["email_sent"] is True
    assert mock_post.call_count == 1

    with app.app_context():
        req = BloodRequest.query.one()
        assert req.patient_name == "Aarav Verma"
        assert req.contact_phone == "+919811122334"
        assert req.contact_email == "rohan.verma@example.com"
        assert req.status == "pending"

    # Validation cases
    bad_cases = [
        (_valid_public_request(website="http://bot.example"), None),
        (_valid_public_request(patient_name="X"), "patient_name"),
        (_valid_public_request(units=0), "units"),
        (_valid_public_request(units=21), "units"),
        (_valid_public_request(blood_group="X-"), "blood_group"),
        (_valid_public_request(hospital="H"), "hospital"),
        (_valid_public_request(city="C"), "city"),
        (_valid_public_request(urgency="now"), "urgency"),
        (_valid_public_request(needed_by=(today_ist() - timedelta(days=1)).isoformat()), "needed_by"),
        (_valid_public_request(contact_name="A"), "contact_name"),
        (_valid_public_request(contact_phone="12345"), "contact_phone"),
        (_valid_public_request(contact_email="bad-email"), "contact_email"),
        (_valid_public_request(notes="n" * 601), "notes"),
    ]
    for payload, expected_field in bad_cases:
        bad = test_client.post("/api/public?action=request", json=payload)
        assert bad.status_code == 400
        if expected_field:
            assert bad.get_json()["field"] == expected_field


def test_public_request_listing_privacy_and_stats(client):
    test_client, app = client

    with app.app_context():
        _create_donor(email="v1@example.com", email_verified=True)
        _create_donor(email="v2@example.com", email_verified=True)
        _create_donor(email="unv@example.com", email_verified=False)

        r_pending = BloodRequest(
            patient_name="Hidden Pending",
            blood_group="A+",
            units=1,
            hospital="Pending Hospital",
            city="Delhi",
            urgency="critical",
            contact_name="P",
            contact_phone="+919800000001",
            contact_email="p@example.com",
            status="pending",
        )
        r_planned = BloodRequest(
            patient_name="Private Patient Planned",
            blood_group="B+",
            units=1,
            hospital="Planned Hospital",
            city="Mumbai",
            urgency="planned",
            contact_name="C1",
            contact_phone="+919800000002",
            contact_email="c1@example.com",
            notes="Private ward note",
            status="open",
        )
        r_critical = BloodRequest(
            patient_name="Private Patient Critical",
            blood_group="O-",
            units=3,
            hospital="AIIMS",
            city="Delhi",
            urgency="critical",
            contact_name="C2",
            contact_phone="+919800000003",
            contact_email="c2@example.com",
            status="open",
        )
        r_closed = BloodRequest(
            patient_name="Closed Patient",
            blood_group="AB+",
            units=1,
            hospital="Closed Hospital",
            city="Delhi",
            urgency="critical",
            contact_name="C3",
            contact_phone="+919800000004",
            contact_email="c3@example.com",
            status="closed",
        )
        db.session.add_all([r_pending, r_planned, r_critical, r_closed])
        db.session.commit()

    stats_res = test_client.get("/api/public?action=stats")
    assert stats_res.status_code == 200
    assert stats_res.get_json() == {"donors": 2, "open_requests": 2}

    list_res = test_client.get("/api/public?action=requests")
    assert list_res.status_code == 200
    reqs = list_res.get_json()["requests"]
    assert [r["hospital"] for r in reqs] == ["AIIMS", "Planned Hospital"]

    for item in reqs:
        assert "patient_name" not in item
        assert "contact_name" not in item
        assert "contact_phone" not in item
        assert "contact_email" not in item
        assert "notes" not in item


# ---------------- COMPATIBILITY & MATCHING ----------------


def test_blood_group_abo_rh_compatibility():
    # Negative vs positive Rh constraints
    assert set(get_compatible_donor_groups("O-")) == {"O-"}
    assert set(get_compatible_donor_groups("O+")) == {"O-", "O+"}
    assert set(get_compatible_donor_groups("B-")) == {"O-", "B-"}
    assert set(get_compatible_donor_groups("B+")) == {"O-", "O+", "B-", "B+"}
    assert set(get_compatible_donor_groups("A-")) == {"O-", "A-"}
    assert set(get_compatible_donor_groups("A+")) == {"O-", "O+", "A-", "A+"}
    assert set(get_compatible_donor_groups("AB-")) == {"O-", "A-", "B-", "AB-"}
    assert set(get_compatible_donor_groups("AB+")) == {
        "O-", "O+", "A-", "A+", "B-", "B+", "AB-", "AB+"
    }

    # Symmetry check with donor -> recipient
    assert "B-" not in get_compatible_recipients("B+")
    assert "O-" not in get_compatible_recipients("O+")
    assert "AB+" in get_compatible_recipients("O-")


def test_matching_eligibility_availability_and_duplicate_alert_prevention(client):
    _, app = client

    with app.app_context():
        # Eligible matched donors in Delhi for B+ patient (accepts O-, O+, B-, B+)
        d_match_o_neg = _create_donor(email="oneg@example.com", blood_group="O-", city="delhi")
        d_match_b_pos = _create_donor(email="bpos@example.com", blood_group="B+", city="Delhi")

        # Excluded donors
        _create_donor(email="incompat@example.com", blood_group="A+", city="Delhi")
        _create_donor(email="othercity@example.com", blood_group="O-", city="Mumbai")
        _create_donor(email="unavail@example.com", blood_group="O-", city="Delhi", available=False)
        _create_donor(email="unver@example.com", blood_group="O-", city="Delhi", email_verified=False)
        _create_donor(email="light@example.com", blood_group="O-", city="Delhi", weight_kg=42)
        d_cooldown = _create_donor(email="cool@example.com", blood_group="B-", city="Delhi", sex="female")
        db.session.add(
            Donation(
                donor_id=d_cooldown.id,
                donated_on=today_ist() - timedelta(days=50),
                units=Decimal("1.0"),
                place="AIIMS",
            )
        )

        # Disclaimer never claims donor is "medically cleared"
        elig = compute_donor_eligibility(d_match_o_neg)
        assert "medically cleared" not in elig["disclaimer"].lower()

        req_open = BloodRequest(
            patient_name="Patient",
            blood_group="B+",
            units=2,
            hospital="Safdarjung Hospital",
            city="Delhi",
            urgency="critical",
            contact_name="Contact",
            contact_phone="+919876500001",
            contact_email="req@example.com",
            status="open",
        )
        req_closed = BloodRequest(
            patient_name="Closed",
            blood_group="B+",
            units=1,
            hospital="AIIMS",
            city="Delhi",
            urgency="urgent",
            contact_name="Contact2",
            contact_phone="+919876500002",
            contact_email="req2@example.com",
            status="fulfilled",
        )
        db.session.add_all([req_open, req_closed])
        db.session.commit()

        # Closed/fulfilled request matches nobody and sends no alerts
        assert find_matching_donors_for_request(req_closed) == []
        with patch("app.services.email_service.requests.post") as mock_closed:
            closed_summary = alert_matching_donors(req_closed)
            assert closed_summary == {"matched": 0, "alerted": 0, "failed": 0}
            mock_closed.assert_not_called()

        matched = find_matching_donors_for_request(req_open)
        assert {d.id for d in matched} == {d_match_o_neg.id, d_match_b_pos.id}

        # First alert batch sends 2 emails and records 2 RequestAlert rows
        with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
            summary_1 = alert_matching_donors(req_open)
        assert summary_1 == {"matched": 2, "alerted": 2, "failed": 0}
        assert mock_post.call_count == 2
        assert req_open.notified_count == 2
        assert RequestAlert.query.filter_by(request_id=req_open.id).count() == 2

        # Second call does NOT duplicate alerts for already-alerted donors
        with patch("app.services.email_service.requests.post") as mock_post_2:
            summary_2 = alert_matching_donors(req_open)
        assert summary_2 == {"matched": 0, "alerted": 0, "failed": 0}
        mock_post_2.assert_not_called()

        # Failed delivery for a new matching donor does not create a RequestAlert row
        d_new = _create_donor(email="newmatch@example.com", blood_group="O+", city="Delhi")
        with patch("app.services.email_service.requests.post", return_value=_mock_brevo_failure(500)):
            fail_summary = alert_matching_donors(req_open)
        assert fail_summary == {"matched": 1, "alerted": 0, "failed": 1}
        assert RequestAlert.query.filter_by(request_id=req_open.id, donor_id=d_new.id).first() is None
        assert req_open.notified_count == 2


# ---------------- DONOR RESPONSES ----------------


def test_donor_response_success_duplicate_and_isolation(client):
    test_client, app = client

    with app.app_context():
        donor_a = _create_donor(email="resp_a@example.com", blood_group="O-", city="Delhi")
        donor_b = _create_donor(email="resp_b@example.com", blood_group="O+", city="Delhi")
        req = BloodRequest(
            patient_name="Private Patient",
            blood_group="B+",
            units=1,
            hospital="Max Saket",
            city="Delhi",
            urgency="critical",
            contact_name="Ananya",
            contact_phone="+919899988877",
            contact_email="ananya@example.com",
            status="open",
        )
        db.session.add(req)
        db.session.commit()
        req_id = req.id
        tok_a = create_donor_token(donor_a.id)
        tok_b = create_donor_token(donor_b.id)
        donor_a_id = donor_a.id

    # Donor A responds successfully -> contact details revealed
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_a)
    res = test_client.post(
        "/api/donor?action=respond",
        json={"request_id": req_id},
        headers={"Origin": "https://savepulse.vercel.app"},
    )
    assert res.status_code == 201
    body = res.get_json()
    assert body == {
        "ok": True,
        "contact_name": "Ananya",
        "contact_phone": "+919899988877",
    }

    # Duplicate response blocked
    dup = test_client.post("/api/donor?action=respond", json={"request_id": req_id})
    assert dup.status_code == 409

    # Cross-donor privacy: Donor B has NOT responded, so Donor B's dashboard must still hide contact info
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_b)
    dash_b = test_client.get("/api/donor?action=dashboard").get_json()
    assert len(dash_b["requests"]) == 1
    assert dash_b["requests"][0]["responded"] is False
    assert "contact_phone" not in dash_b["requests"][0]

    with app.app_context():
        assert DonorResponse.query.filter_by(request_id=req_id, donor_id=donor_a_id).count() == 1


def test_donor_response_rejects_closed_incompatible_ineligible_and_unauth(client):
    test_client, app = client

    with app.app_context():
        d_ok = _create_donor(email="d_ok@example.com", blood_group="A+", city="Delhi")
        d_under = _create_donor(email="d_under@example.com", blood_group="O-", city="Delhi", weight_kg=40)
        d_mumbai = _create_donor(email="d_mum@example.com", blood_group="O-", city="Mumbai")

        req_closed = BloodRequest(
            patient_name="P1",
            blood_group="A+",
            units=1,
            hospital="H1",
            city="Delhi",
            urgency="urgent",
            contact_name="C1",
            contact_phone="+919811111111",
            contact_email="c1@example.com",
            status="closed",
        )
        req_b_pos = BloodRequest(
            patient_name="P2",
            blood_group="B+",
            units=1,
            hospital="H2",
            city="Delhi",
            urgency="critical",
            contact_name="C2",
            contact_phone="+919822222222",
            contact_email="c2@example.com",
            status="open",
        )
        db.session.add_all([req_closed, req_b_pos])
        db.session.commit()

        req_closed_id = req_closed.id
        req_b_pos_id = req_b_pos.id
        tok_ok = create_donor_token(d_ok.id)
        tok_under = create_donor_token(d_under.id)
        tok_mumbai = create_donor_token(d_mumbai.id)
        admin_tok = create_admin_token()

    # Unauthenticated & admin token rejected
    assert test_client.post("/api/donor?action=respond", json={"request_id": req_b_pos_id}).status_code == 401
    test_client.set_cookie(DONOR_COOKIE_NAME, admin_tok)
    assert test_client.post("/api/donor?action=respond", json={"request_id": req_b_pos_id}).status_code == 401

    # CSRF origin check
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_ok)
    assert (
        test_client.post(
            "/api/donor?action=respond",
            json={"request_id": req_b_pos_id},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )

    # Nonexistent / closed / incompatible blood group
    assert test_client.post("/api/donor?action=respond", json={"request_id": 999999}).status_code == 404
    assert test_client.post("/api/donor?action=respond", json={"request_id": req_closed_id}).status_code == 409
    assert test_client.post("/api/donor?action=respond", json={"request_id": req_b_pos_id}).status_code == 403

    # Wrong city
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_mumbai)
    assert test_client.post("/api/donor?action=respond", json={"request_id": req_b_pos_id}).status_code == 403

    # Underweight (< 45 kg) ineligible donor
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_under)
    assert test_client.post("/api/donor?action=respond", json={"request_id": req_b_pos_id}).status_code == 400
