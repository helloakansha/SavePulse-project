"""Automated route tests for Phase 3B donor dashboard, profile, availability, and deletion (/api/donor)."""

import os
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import (  # noqa: E402
    OTP,
    BloodRequest,
    Booking,
    CampRequest,
    Donation,
    DonationSlot,
    Donor,
    DonorResponse,
    RequestAlert,
)
from app.services.cookies import ADMIN_COOKIE_NAME, DONOR_COOKIE_NAME  # noqa: E402
from app.services.eligibility import today_ist  # noqa: E402
from app.services.jwt_service import create_admin_token, create_donor_token  # noqa: E402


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
        "name": "Priya Nair",
        "email": "priya@example.com",
        "phone": "+919876543210",
        "city": "Delhi",
        "sex": "female",
        "dob": date(1996, 5, 12),
        "weight_kg": 56,
        "blood_group": "B+",
        "available": True,
        "email_verified": True,
    }
    data.update(overrides)
    donor = Donor(**data)
    db.session.add(donor)
    db.session.commit()
    return donor


def test_dashboard_retrieval_and_privacy_isolation(client):
    test_client, app = client
    now = datetime.now(timezone.utc)

    with app.app_context():
        donor_a = _create_donor(email="a@example.com", city="Delhi", blood_group="B+", sex="female")
        donor_b = _create_donor(
            name="Rohan Kapoor",
            email="b@example.com",
            city="Mumbai",
            blood_group="O-",
            sex="male",
        )

        # Past donation for Donor A (130 days ago -> eligible since female gap is 120)
        last_don_date = today_ist() - timedelta(days=130)
        don_a = Donation(
            donor_id=donor_a.id,
            donated_on=last_don_date,
            units=Decimal("1.0"),
            place="AIIMS Blood Bank",
        )
        # Donation for Donor B (must never leak to Donor A)
        don_b = Donation(
            donor_id=donor_b.id,
            donated_on=today_ist() - timedelta(days=10),
            units=Decimal("1.5"),
            place="KEM Hospital",
        )

        # Slots: Mumbai slot and Delhi slot (Delhi should sort first for Donor A), plus inactive & full slot
        slot_mumbai = DonationSlot(
            place="Mumbai Camp",
            kind="Camp",
            city="Mumbai",
            starts_at=now + timedelta(hours=12),
            capacity=10,
            active=True,
        )
        slot_delhi = DonationSlot(
            place="Saket Camp",
            kind="Camp",
            city="Delhi",
            address="Saket Community Hall",
            starts_at=now + timedelta(days=2),
            capacity=5,
            active=True,
        )
        slot_past = DonationSlot(
            place="Past Camp",
            kind="Camp",
            city="Delhi",
            starts_at=now - timedelta(days=1),
            capacity=5,
            active=True,
        )
        slot_inactive = DonationSlot(
            place="Hidden Camp",
            kind="Camp",
            city="Delhi",
            starts_at=now + timedelta(days=3),
            capacity=5,
            active=False,
        )
        db.session.add_all([don_a, don_b, slot_mumbai, slot_delhi, slot_past, slot_inactive])
        db.session.flush()

        # Donor A has 1 upcoming booking at slot_delhi and 1 cancelled booking at slot_mumbai
        bk_a_upcoming = Booking(slot_id=slot_delhi.id, donor_id=donor_a.id, status="booked")
        bk_a_cancelled = Booking(slot_id=slot_mumbai.id, donor_id=donor_a.id, status="cancelled")
        bk_b_upcoming = Booking(slot_id=slot_mumbai.id, donor_id=donor_b.id, status="booked")

        # Blood requests:
        # 1) Compatible (B+ in Delhi), NOT responded -> contact_phone hidden
        req_unresponded = BloodRequest(
            patient_name="Secret Patient 1",
            blood_group="B+",
            units=2,
            hospital="City Children's Hospital",
            city="Delhi",
            urgency="critical",
            contact_name="Family 1",
            contact_phone="+919811111111",
            contact_email="fam1@example.com",
            status="open",
        )
        # 2) Compatible (AB+ in Delhi), responded -> contact_phone visible, patient_name still hidden
        req_responded = BloodRequest(
            patient_name="Secret Patient 2",
            blood_group="AB+",
            units=1,
            hospital="Max Saket",
            city="Delhi",
            urgency="urgent",
            contact_name="Family 2",
            contact_phone="+919822222222",
            contact_email="fam2@example.com",
            status="open",
        )
        # 3) Incompatible (A+ in Delhi) or pending or different city -> excluded
        req_incompat = BloodRequest(
            patient_name="Secret Patient 3",
            blood_group="A+",
            units=1,
            hospital="Apollo",
            city="Delhi",
            urgency="critical",
            contact_name="Family 3",
            contact_phone="+919833333333",
            contact_email="fam3@example.com",
            status="open",
        )
        req_mumbai = BloodRequest(
            patient_name="Secret Patient 4",
            blood_group="B+",
            units=1,
            hospital="Lilavati",
            city="Mumbai",
            urgency="critical",
            contact_name="Family 4",
            contact_phone="+919844444444",
            contact_email="fam4@example.com",
            status="open",
        )
        db.session.add_all(
            [bk_a_upcoming, bk_a_cancelled, bk_b_upcoming, req_unresponded, req_responded, req_incompat, req_mumbai]
        )
        db.session.flush()
        db.session.add(DonorResponse(request_id=req_responded.id, donor_id=donor_a.id))
        db.session.commit()

        token_a = create_donor_token(donor_a.id)
        donor_a_id = donor_a.id

    test_client.set_cookie(DONOR_COOKIE_NAME, token_a)
    res = test_client.get("/api/donor?action=dashboard")
    assert res.status_code == 200
    body = res.get_json()

    assert body["donor"]["id"] == donor_a_id
    assert body["donor"]["code"].startswith("SP-")
    assert body["can_give_to"] == ["B+", "AB+"]

    # Eligibility
    assert body["eligibility"]["can_give"] is True
    assert body["eligibility"]["gap_days"] == 120
    assert body["eligibility"]["last_donation"] == last_don_date.isoformat()
    assert body["eligibility"]["eligible_for_matching"] is True

    # Totals & donation history scoped strictly to Donor A
    assert body["totals"] == {"donations": 1, "units": 1, "lives": 3}
    assert len(body["donations"]) == 1
    assert body["donations"][0]["place"] == "AIIMS Blood Bank"

    # Upcoming booking scoped strictly to Donor A
    assert len(body["bookings"]) == 1
    assert body["bookings"][0]["place"] == "Saket Camp"

    # Open slots: Delhi sorted first, spots_left decremented, inactive & past excluded
    slot_places = [s["place"] for s in body["slots"]]
    assert slot_places == ["Saket Camp", "Mumbai Camp"]
    assert body["slots"][0]["spots_left"] == 4
    assert body["slots"][1]["spots_left"] == 9

    # Requests: compatible in Delhi only, PII protected until responded
    assert [r["hospital"] for r in body["requests"]] == ["City Children's Hospital", "Max Saket"]
    r_unresp, r_resp = body["requests"]
    assert r_unresp["responded"] is False
    assert "contact_phone" not in r_unresp
    assert "patient_name" not in r_unresp
    assert "contact_email" not in r_unresp
    assert r_resp["responded"] is True
    assert r_resp["contact_name"] == "Family 2"
    assert r_resp["contact_phone"] == "+919822222222"
    assert "patient_name" not in r_resp


def test_profile_update_validation_and_protected_fields(client):
    test_client, app = client

    with app.app_context():
        donor_a = _create_donor(email="prof_a@example.com")
        donor_b = _create_donor(email="prof_b@example.com", name="Donor B")
        token_a = create_donor_token(donor_a.id)
        donor_b_id = donor_b.id

    test_client.set_cookie(DONOR_COOKIE_NAME, token_a)

    # Valid profile update
    upd = test_client.post(
        "/api/donor?action=update",
        json={"name": "Priya Menon", "phone": "98123 45678", "city": "Bengaluru", "weight_kg": 60},
        headers={"Origin": "https://savepulse.vercel.app"},
    )
    assert upd.status_code == 200
    ubody = upd.get_json()
    assert ubody["ok"] is True
    assert ubody["donor"]["name"] == "Priya Menon"
    assert ubody["donor"]["phone"] == "+919812345678"
    assert ubody["donor"]["city"] == "Bengaluru"
    assert ubody["donor"]["weight_kg"] == 60

    # Protected & cross-donor tampering rejected
    for forbidden_payload in (
        {"donor_id": donor_b_id, "name": "Hacked"},
        {"id": donor_b_id},
        {"code": "SP-CUSTOM"},
        {"email": "new@example.com"},
        {"email_verified": False},
        {"blood_group": "O-"},
        {"sex": "male"},
        {"dob": "2000-01-01"},
    ):
        bad = test_client.post("/api/donor?action=update", json=forbidden_payload)
        assert bad.status_code == 400

    # Donor B untouched
    with app.app_context():
        assert db.session.get(Donor, donor_b_id).name == "Donor B"

    # Invalid values rejected
    for bad_payload in (
        {},
        {"unknown": "x"},
        {"name": "A"},
        {"phone": "123"},
        {"city": "Z"},
        {"weight_kg": 15},
        {"weight_kg": 300},
        {"weight_kg": True},
        {"available": "true"},
    ):
        assert test_client.post("/api/donor?action=update", json=bad_payload).status_code == 400


def test_availability_and_medical_eligibility_separation(client):
    test_client, app = client

    with app.app_context():
        # Underweight donor (40 kg < 45 kg threshold)
        underweight = _create_donor(email="under@example.com", weight_kg=40, available=False)
        # Donor in 90-day recovery cooldown
        cooling = _create_donor(email="cool@example.com", sex="male", weight_kg=70, available=False)
        db.session.add(
            Donation(
                donor_id=cooling.id,
                donated_on=today_ist() - timedelta(days=30),
                units=Decimal("1.0"),
                place="City Bank",
            )
        )
        db.session.commit()
        tok_under = create_donor_token(underweight.id)
        tok_cool = create_donor_token(cooling.id)

    # Enabling availability on <45kg donor saves preference, keeps medical eligibility False
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_under)
    r1 = test_client.post("/api/donor?action=update", json={"available": True})
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["donor"]["available"] is True
    assert d1["eligibility"]["weight_eligible"] is False
    assert d1["eligibility"]["can_give"] is False
    assert d1["eligibility"]["eligible_for_matching"] is False

    # Updating weight to >= 45 kg makes donor eligible
    r2 = test_client.post("/api/donor?action=update", json={"weight_kg": 48})
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2["eligibility"]["weight_eligible"] is True
    assert d2["eligibility"]["can_give"] is True
    assert d2["eligibility"]["eligible_for_matching"] is True

    # Enabling availability during 90-day cooldown keeps can_give False with exact next_date
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_cool)
    r3 = test_client.post("/api/donor?action=update", json={"available": True})
    assert r3.status_code == 200
    d3 = r3.get_json()
    assert d3["donor"]["available"] is True
    assert d3["eligibility"]["recovery_eligible"] is False
    assert d3["eligibility"]["can_give"] is False
    assert d3["eligibility"]["eligible_for_matching"] is False
    assert d3["eligibility"]["gap_days"] == 90
    assert d3["eligibility"]["next_date"] == (today_ist() + timedelta(days=60)).isoformat()


def test_unauthorized_and_csrf_protection(client):
    test_client, app = client

    # Unauthenticated requests rejected
    assert test_client.get("/api/donor?action=dashboard").status_code == 401
    assert test_client.post("/api/donor?action=update", json={"available": False}).status_code == 401
    assert test_client.post("/api/donor?action=delete", json={"confirm": "DELETE"}).status_code == 401

    # Admin token must not access donor endpoints
    with app.app_context():
        admin_tok = create_admin_token()
        unverified = _create_donor(email="unv@example.com", email_verified=False)
        unv_tok = create_donor_token(unverified.id)
        donor = _create_donor(email="authok@example.com")
        ok_tok = create_donor_token(donor.id)

    test_client.set_cookie(DONOR_COOKIE_NAME, admin_tok)
    assert test_client.get("/api/donor?action=dashboard").status_code == 401

    test_client.set_cookie(DONOR_COOKIE_NAME, unv_tok)
    assert test_client.get("/api/donor?action=dashboard").status_code == 401

    # Cross-origin CSRF blocked even with valid donor cookie
    test_client.set_cookie(DONOR_COOKIE_NAME, ok_tok)
    assert (
        test_client.post(
            "/api/donor?action=update",
            json={"available": False},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )


def test_account_deletion_preserves_platform_records(client):
    test_client, app = client

    with app.app_context():
        donor = _create_donor(email="bye@example.com")
        slot = DonationSlot(
            place="Red Cross",
            kind="Blood bank",
            city="Delhi",
            starts_at=datetime.now(timezone.utc) + timedelta(days=4),
            capacity=10,
        )
        req = BloodRequest(
            patient_name="Patient",
            blood_group="B+",
            units=1,
            hospital="AIIMS",
            city="Delhi",
            urgency="urgent",
            contact_name="Contact",
            contact_phone="+919800001111",
            contact_email="contact@example.com",
            status="open",
        )
        camp = CampRequest(
            org_name="College Drive",
            contact_name="Dean",
            phone="+919800002222",
            email="dean@example.com",
            city="Delhi",
            expected_donors=60,
        )
        db.session.add_all([slot, req, camp])
        db.session.flush()

        booking = Booking(slot_id=slot.id, donor_id=donor.id, status="attended")
        db.session.add(booking)
        db.session.flush()

        donation = Donation(
            donor_id=donor.id,
            booking_id=booking.id,
            donated_on=today_ist() - timedelta(days=5),
            units=Decimal("1.0"),
            place=slot.place,
        )
        otp = OTP(
            donor_id=donor.id,
            email=donor.email,
            code_hash="hmac-sha256$salt$digest",
            purpose="login",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        alert = RequestAlert(request_id=req.id, donor_id=donor.id)
        resp = DonorResponse(request_id=req.id, donor_id=donor.id)
        db.session.add_all([donation, otp, alert, resp])
        db.session.commit()

        donor_id = donor.id
        slot_id = slot.id
        req_id = req.id
        camp_id = camp.id
        tok = create_donor_token(donor_id)

    test_client.set_cookie(DONOR_COOKIE_NAME, tok)

    # Wrong confirmation must fail without deleting anything
    bad_del = test_client.post("/api/donor?action=delete", json={"confirm": "delete"})
    assert bad_del.status_code == 400
    assert bad_del.get_json()["field"] == "confirm"

    # Valid DELETE removes donor and donor-scoped records while preserving request/slot/camp records
    del_res = test_client.post(
        "/api/donor?action=delete",
        json={"confirm": "DELETE"},
        headers={"Origin": "https://savepulse.vercel.app"},
    )
    assert del_res.status_code == 200
    assert del_res.get_json() == {"ok": True}
    assert f"{DONOR_COOKIE_NAME}=;" in del_res.headers.get("Set-Cookie", "")
    assert "Max-Age=0" in del_res.headers.get("Set-Cookie", "")

    with app.app_context():
        assert db.session.get(Donor, donor_id) is None
        assert Donation.query.filter_by(donor_id=donor_id).count() == 0
        assert Booking.query.filter_by(donor_id=donor_id).count() == 0
        assert DonorResponse.query.filter_by(donor_id=donor_id).count() == 0
        assert RequestAlert.query.filter_by(donor_id=donor_id).count() == 0
        assert OTP.query.filter_by(email="bye@example.com").count() == 0

        # Platform records preserved
        assert db.session.get(BloodRequest, req_id) is not None
        assert db.session.get(DonationSlot, slot_id) is not None
        assert db.session.get(CampRequest, camp_id) is not None

    # Subsequent session calls fail
    assert test_client.get("/api/donor?action=dashboard").status_code == 401
    assert test_client.get("/api/auth?action=me").status_code == 401
