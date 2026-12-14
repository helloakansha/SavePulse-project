"""Automated tests for Phase 4B admin request, slot, booking, and donation management."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import (  # noqa: E402
    BloodRequest,
    Booking,
    Donation,
    DonationSlot,
    Donor,
    DonorResponse,
    RequestAlert,
)
from app.services.admin_auth import hash_admin_password  # noqa: E402
from app.services.cookies import ADMIN_COOKIE_NAME, DONOR_COOKIE_NAME  # noqa: E402
from app.services.eligibility import today_ist  # noqa: E402
from app.services.jwt_service import create_admin_token, create_donor_token  # noqa: E402
from app.services.slots import IST, update_slot_capacity  # noqa: E402

TEST_ADMIN_PASSWORD = "ControlRoom-Secret-2026!"
SAME_ORIGIN_HEADERS = {"Origin": "https://savepulse.vercel.app"}


def _mock_brevo_success(message_id: str = "<adm-msg>") -> MagicMock:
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
            "ADMIN_PASSWORD_HASH": hash_admin_password(TEST_ADMIN_PASSWORD),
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
        "name": "Kabir Sharma",
        "email": "kabir@example.com",
        "phone": "+919876543210",
        "city": "Delhi",
        "sex": "male",
        "dob": date(1995, 3, 15),
        "weight_kg": 70,
        "blood_group": "O+",
        "available": True,
        "email_verified": True,
    }
    data.update(overrides)
    donor = Donor(**data)
    db.session.add(donor)
    db.session.commit()
    return donor


def _create_request(**overrides) -> BloodRequest:
    data = {
        "patient_name": "Aarav Mehta",
        "blood_group": "B+",
        "units": 2,
        "hospital": "AIIMS Delhi",
        "city": "Delhi",
        "urgency": "critical",
        "needed_by": today_ist() + timedelta(days=1),
        "contact_name": "Ritu Mehta",
        "contact_phone": "+919811122334",
        "contact_email": "ritu.mehta@example.com",
        "notes": "Ward 4 ICU",
        "status": "pending",
    }
    data.update(overrides)
    req = BloodRequest(**data)
    db.session.add(req)
    db.session.commit()
    return req


# ---------------- REQUEST MANAGEMENT, ALERTS & RESPONDERS ----------------


def test_admin_request_listing_and_pending_to_open_approval(client):
    test_client, app = client

    with app.app_context():
        d_match = _create_donor(email="match_o@example.com", blood_group="O-", city="Delhi")
        d_bpos = _create_donor(email="match_b@example.com", blood_group="B+", city="delhi")
        # Incompatible / other city / paused donors must NOT be alerted
        _create_donor(email="incompat_a@example.com", blood_group="A+", city="Delhi")
        _create_donor(email="other_city@example.com", blood_group="O-", city="Mumbai")
        _create_donor(email="paused@example.com", blood_group="O-", city="Delhi", available=False)

        req_pending = _create_request(status="pending")
        req_open = _create_request(
            patient_name="Priya Singh",
            blood_group="A+",
            hospital="Safdarjung",
            contact_email="priya@example.com",
            status="open",
        )
        db.session.add(DonorResponse(request_id=req_open.id, donor_id=d_match.id))
        db.session.commit()

        req_pending_id = req_pending.id
        req_open_id = req_open.id
        admin_tok = create_admin_token()
        donor_tok = create_donor_token(d_bpos.id)

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)

    # Admin request listing includes private patient/contact fields & response counts
    res_list = test_client.get("/api/admin?action=requests")
    assert res_list.status_code == 200
    items = res_list.get_json()["requests"]
    assert len(items) == 2
    by_id = {item["id"]: item for item in items}
    assert by_id[req_pending_id]["patient_name"] == "Aarav Mehta"
    assert by_id[req_pending_id]["contact_phone"] == "+919811122334"
    assert by_id[req_pending_id]["responses"] == 0
    assert by_id[req_open_id]["responses"] == 1

    # Pending request is hidden publicly before approval
    pub_before = test_client.get("/api/public?action=requests").get_json()["requests"]
    assert [r["id"] for r in pub_before] == [req_open_id]

    # Approve pending -> open: commits status first, emails 2 matching donors, reveals publicly
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
        approve_res = test_client.post(
            "/api/admin?action=request_status",
            json={"id": req_pending_id, "status": "open"},
            headers=SAME_ORIGIN_HEADERS,
        )

    assert approve_res.status_code == 200
    body = approve_res.get_json()
    assert body["ok"] is True
    assert body["status"] == "open"
    assert body["matched"] == 2
    assert body["alerted"] == 2
    assert body["notified_count"] == 2
    assert mock_post.call_count == 2

    # Public listing still omits patient PII while now showing the approved request
    pub_after = test_client.get("/api/public?action=requests").get_json()["requests"]
    assert {r["id"] for r in pub_after} == {req_pending_id, req_open_id}
    for pub_item in pub_after:
        assert "patient_name" not in pub_item
        assert "contact_phone" not in pub_item

    # Compatible donor dashboard also sees the approved open request
    test_client.set_cookie(DONOR_COOKIE_NAME, donor_tok)
    dash = test_client.get("/api/donor?action=dashboard").get_json()
    assert req_pending_id in {r["id"] for r in dash["requests"]}


def test_request_rejection_closing_and_invalid_transitions(client):
    test_client, app = client

    with app.app_context():
        _create_donor(email="elig@example.com", blood_group="O-", city="Delhi")
        req_rej = _create_request(status="pending", contact_email="r1@example.com")
        req_cls = _create_request(status="pending", contact_email="r2@example.com")
        req_open = _create_request(status="open", contact_email="r3@example.com")
        req_rej_id, req_cls_id, req_open_id = req_rej.id, req_cls.id, req_open.id
        admin_tok = create_admin_token()

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)

    # Rejecting or closing pending request sends ZERO matching emails
    with patch("app.services.email_service.requests.post") as mock_mail:
        r_reject = test_client.post(
            "/api/admin?action=request_status",
            json={"id": req_rej_id, "status": "rejected"},
            headers=SAME_ORIGIN_HEADERS,
        )
        r_close = test_client.post(
            "/api/admin?action=request_status",
            json={"id": req_cls_id, "status": "closed"},
            headers=SAME_ORIGIN_HEADERS,
        )
        # Invalid pending -> fulfilled rejected cleanly
        r_bad = test_client.post(
            "/api/admin?action=request_status",
            json={"id": 999999, "status": "open"},
            headers=SAME_ORIGIN_HEADERS,
        )
        mock_mail.assert_not_called()

    assert r_reject.status_code == 200
    assert r_reject.get_json()["alerted"] == 0
    assert r_close.status_code == 200
    assert r_bad.status_code == 404

    with app.app_context():
        req_p2 = _create_request(status="pending", contact_email="r4@example.com")
        req_p2_id = req_p2.id

    # Invalid transitions rejected with 409
    assert (
        test_client.post(
            "/api/admin?action=request_status",
            json={"id": req_p2_id, "status": "fulfilled"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 409
    )
    assert (
        test_client.post(
            "/api/admin?action=request_status",
            json={"id": req_open_id, "status": "pending"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 409
    )
    for term_id in (req_rej_id, req_cls_id):
        assert (
            test_client.post(
                "/api/admin?action=request_status",
                json={"id": term_id, "status": "open"},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 409
        )
        assert (
            test_client.post(
                "/api/admin?action=request_alert",
                json={"id": term_id},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 409
        )

    # Fulfill open request -> terminal & cannot receive alerts afterwards
    with patch("app.services.email_service.requests.post") as mock_mail2:
        ful_res = test_client.post(
            "/api/admin?action=request_status",
            json={"id": req_open_id, "status": "fulfilled"},
            headers=SAME_ORIGIN_HEADERS,
        )
        mock_mail2.assert_not_called()
    assert ful_res.status_code == 200
    assert (
        test_client.post(
            "/api/admin?action=request_alert",
            json={"id": req_open_id},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 409
    )
    assert (
        test_client.post(
            "/api/admin?action=request_status",
            json={"id": req_open_id, "status": "open"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 409
    )


def test_responders_privacy_and_manual_alert_dedup_and_email_failures(client):
    test_client, app = client

    with app.app_context():
        d1 = _create_donor(name="First Donor", email="d1@example.com", blood_group="O-", city="Delhi")
        _create_donor(name="Second Donor", email="d2@example.com", blood_group="O+", city="Delhi")
        req = _create_request(status="pending")
        d1_id = d1.id
        req_id = req.id
        admin_tok = create_admin_token()

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)

    # Cannot send manual alerts before request is open
    assert (
        test_client.post(
            "/api/admin?action=request_alert",
            json={"id": req_id},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 409
    )

    # Approve pending -> open while Brevo fails: request STILL opens cleanly without stale alerts
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_failure(503)):
        res_open = test_client.post(
            "/api/admin?action=request_status",
            json={"id": req_id, "status": "open"},
            headers=SAME_ORIGIN_HEADERS,
        )
    assert res_open.status_code == 200
    open_body = res_open.get_json()
    assert open_body["status"] == "open"
    assert open_body["matched"] == 2
    assert open_body["alerted"] == 0
    assert open_body["failed"] == 2
    assert open_body["notified_count"] == 0

    with app.app_context():
        assert RequestAlert.query.filter_by(request_id=req_id).count() == 0

    # Full failure on explicit request_alert returns 502 and leaves 0 RequestAlert rows
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_failure(500)):
        fail_alert = test_client.post(
            "/api/admin?action=request_alert",
            json={"id": req_id},
            headers=SAME_ORIGIN_HEADERS,
        )
    assert fail_alert.status_code == 502
    assert fail_alert.get_json()["notified_count"] == 0

    # Partial failure: first succeeds, second fails -> only first donor gets RequestAlert
    with patch(
        "app.services.email_service.requests.post",
        side_effect=[_mock_brevo_success("<ok-1>"), _mock_brevo_failure(500)],
    ):
        partial_res = test_client.post(
            "/api/admin?action=request_alert",
            json={"id": req_id},
            headers=SAME_ORIGIN_HEADERS,
        )
    assert partial_res.status_code == 200
    assert partial_res.get_json()["alerted"] == 1
    assert partial_res.get_json()["failed"] == 1
    assert partial_res.get_json()["notified_count"] == 1

    # Retrying alerts ONLY emails the second donor (no duplicate alert to first donor)
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success("<ok-2>")) as mock_retry:
        retry_res = test_client.post(
            "/api/admin?action=request_alert",
            json={"id": req_id},
            headers=SAME_ORIGIN_HEADERS,
        )
    assert retry_res.status_code == 200
    assert retry_res.get_json()["matched"] == 1
    assert retry_res.get_json()["alerted"] == 1
    assert retry_res.get_json()["notified_count"] == 2
    assert mock_retry.call_count == 1

    # Re-calling request_status with status='open' or request_alert sends 0 duplicate emails
    with patch("app.services.email_service.requests.post") as mock_noop:
        assert (
            test_client.post(
                "/api/admin?action=request_status",
                json={"id": req_id, "status": "open"},
                headers=SAME_ORIGIN_HEADERS,
            ).get_json()["alerted"]
            == 0
        )
        assert (
            test_client.post(
                "/api/admin?action=request_alert",
                json={"id": req_id},
                headers=SAME_ORIGIN_HEADERS,
            ).get_json()["matched"]
            == 0
        )
        mock_noop.assert_not_called()

    # Donor responds -> admin views responders without sensitive dob/weight_kg/consent_at leaked
    with app.app_context():
        db.session.add(DonorResponse(request_id=req_id, donor_id=d1_id))
        db.session.commit()

    resp_view = test_client.get(f"/api/admin?action=responders&id={req_id}")
    assert resp_view.status_code == 200
    responders = resp_view.get_json()["responders"]
    assert len(responders) == 1
    assert responders[0]["name"] == "First Donor"
    assert responders[0]["email"] == "d1@example.com"
    assert responders[0]["phone"] == "+919876543210"
    assert "dob" not in responders[0]
    assert "weight_kg" not in responders[0]
    assert "consent_at" not in responders[0]


# ---------------- SLOTS, CAPACITY, BOOKINGS & DONATIONS ----------------


def test_slot_create_validation_ist_listing_and_toggle(client):
    test_client, app = client
    future_ist = (datetime.now(timezone.utc) + timedelta(days=2)).astimezone(IST)
    naive_ist_str = future_ist.strftime("%Y-%m-%dT10:00")
    past_ist_str = (datetime.now(timezone.utc) - timedelta(days=1)).astimezone(IST).strftime("%Y-%m-%dT10:00")

    with app.app_context():
        d_holder = _create_donor(email="slothold@example.com")
        past_slot = DonationSlot(
            place="Past Camp",
            kind="Camp",
            city="Delhi",
            starts_at=datetime.now(timezone.utc) - timedelta(hours=3),
            capacity=5,
            active=False,
        )
        db.session.add(past_slot)
        db.session.commit()
        past_slot_id = past_slot.id
        admin_tok = create_admin_token()
        donor_tok = create_donor_token(d_holder.id)

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)

    # Validation errors on slot_create
    for bad_payload in (
        {"place": "X", "kind": "Camp", "city": "Delhi", "starts_at": naive_ist_str, "capacity": 10},
        {"place": "Valid Place", "kind": "Invalid", "city": "Delhi", "starts_at": naive_ist_str, "capacity": 10},
        {"place": "Valid Place", "kind": "Camp", "city": "D", "starts_at": naive_ist_str, "capacity": 10},
        {"place": "Valid Place", "kind": "Camp", "city": "Delhi", "starts_at": past_ist_str, "capacity": 10},
        {"place": "Valid Place", "kind": "Camp", "city": "Delhi", "starts_at": naive_ist_str, "capacity": 0},
        {"place": "Valid Place", "kind": "Camp", "city": "Delhi", "starts_at": naive_ist_str, "capacity": 501},
        {"place": "Valid Place", "kind": "Camp", "city": "Delhi", "starts_at": naive_ist_str, "capacity": 10, "repeat": 31},
    ):
        assert (
            test_client.post(
                "/api/admin?action=slot_create",
                json=bad_payload,
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 400
        )

    # Create 3 consecutive daily slots with naive IST datetime
    create_res = test_client.post(
        "/api/admin?action=slot_create",
        json={
            "place": "AIIMS Blood Bank",
            "kind": "Blood bank",
            "city": "Delhi",
            "address": "Ansari Nagar",
            "starts_at": naive_ist_str,
            "capacity": 4,
            "repeat": 3,
        },
        headers=SAME_ORIGIN_HEADERS,
    )
    assert create_res.status_code == 201
    created_data = create_res.get_json()
    assert created_data["created"] == 3
    first_slot_id = created_data["slots"][0]["id"]
    # 10:00 IST == 04:30 UTC
    assert created_data["slots"][0]["starts_at"].endswith("T04:30:00+00:00")

    # Donor books the first slot
    test_client.set_cookie(DONOR_COOKIE_NAME, donor_tok)
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()):
        bk_res = test_client.post(
            "/api/donor?action=book",
            json={"slot_id": first_slot_id},
            headers=SAME_ORIGIN_HEADERS,
        )
    assert bk_res.status_code == 201

    # Admin slots list reflects 1/4 booked, upcoming first
    list_res = test_client.get("/api/admin?action=slots")
    assert list_res.status_code == 200
    slots = list_res.get_json()["slots"]
    assert len(slots) == 4
    top_slot = slots[0]
    assert top_slot["id"] == first_slot_id
    assert top_slot["booked"] == 1
    assert top_slot["spots_left"] == 3
    assert slots[-1]["id"] == past_slot_id

    # Deactivate slot -> hidden from donor slots list, existing booking preserved
    toggle_off = test_client.post(
        "/api/admin?action=slot_toggle",
        json={"id": first_slot_id, "active": False},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert toggle_off.status_code == 200
    assert toggle_off.get_json()["active"] is False

    dash = test_client.get("/api/donor?action=dashboard").get_json()
    assert first_slot_id not in {s["id"] for s in dash["slots"]}
    assert len(dash["bookings"]) == 1

    # Reopening past slot is rejected (409); reopening future slot succeeds
    assert (
        test_client.post(
            "/api/admin?action=slot_toggle",
            json={"id": past_slot_id, "active": True},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 409
    )
    toggle_on = test_client.post(
        "/api/admin?action=slot_toggle",
        json={"id": first_slot_id, "active": True},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert toggle_on.status_code == 200
    assert toggle_on.get_json()["active"] is True


def test_slot_capacity_reduction_protection(client):
    _, app = client
    now = datetime.now(timezone.utc)

    with app.app_context():
        d1 = _create_donor(email="cap_a@example.com")
        d2 = _create_donor(email="cap_b@example.com")
        d3 = _create_donor(email="cap_c@example.com")
        slot = DonationSlot(
            place="Capacity Bank",
            kind="Hospital",
            city="Delhi",
            starts_at=now + timedelta(days=2),
            capacity=5,
            active=True,
        )
        db.session.add(slot)
        db.session.flush()
        # 2 booked + 1 attended = 3 consumed seats; 1 cancelled does NOT consume a seat
        db.session.add_all(
            [
                Booking(slot_id=slot.id, donor_id=d1.id, status="booked"),
                Booking(slot_id=slot.id, donor_id=d2.id, status="attended"),
                Booking(slot_id=slot.id, donor_id=d3.id, status="booked"),
            ]
        )
        db.session.commit()

        blocked = update_slot_capacity(slot.id, 2)
        assert blocked.ok is False
        assert blocked.status_code == 409
        assert db.session.get(DonationSlot, slot.id).capacity == 5

        exact = update_slot_capacity(slot.id, 3)
        assert exact.ok is True
        assert db.session.get(DonationSlot, slot.id).capacity == 3


def test_booking_admin_attendance_creates_single_donation_and_terminal_guards(client):
    test_client, app = client
    now = datetime.now(timezone.utc)

    with app.app_context():
        d1 = _create_donor(name="Attender One", email="att1@example.com", sex="male", city="Delhi")
        d2 = _create_donor(name="Canceller Two", email="can2@example.com", sex="female", city="Delhi")
        slot = DonationSlot(
            place="Max Blood Bank",
            kind="Blood bank",
            city="Delhi",
            starts_at=now + timedelta(days=1),
            capacity=2,
            active=True,
        )
        db.session.add(slot)
        db.session.flush()
        bk_attend = Booking(slot_id=slot.id, donor_id=d1.id, status="booked")
        bk_cancel = Booking(slot_id=slot.id, donor_id=d2.id, status="booked")
        db.session.add_all([bk_attend, bk_cancel])
        db.session.commit()

        slot_id = slot.id
        bk_attend_id = bk_attend.id
        bk_cancel_id = bk_cancel.id
        d1_id, d2_id = d1.id, d2.id
        admin_tok = create_admin_token()
        tok_d1 = create_donor_token(d1.id)

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)

    # Admin views slot bookings
    bk_list = test_client.get(f"/api/admin?action=bookings&slot_id={slot_id}")
    assert bk_list.status_code == 200
    rows = bk_list.get_json()["bookings"]
    assert [r["name"] for r in rows] == ["Attender One", "Canceller Two"]
    for row in rows:
        assert "dob" not in row
        assert "email" not in row

    # Mark first booking attended -> creates exactly ONE Donation
    res_att = test_client.post(
        "/api/admin?action=booking_status",
        json={"id": bk_attend_id, "status": "attended"},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert res_att.status_code == 200
    att_body = res_att.get_json()
    assert att_body["status"] == "attended"
    assert att_body["donation_created"] is True
    don_id = att_body["donation_id"]

    # Re-sending attended must NOT create a duplicate donation
    res_att_again = test_client.post(
        "/api/admin?action=booking_status",
        json={"id": bk_attend_id, "status": "attended"},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert res_att_again.status_code == 200
    assert res_att_again.get_json()["donation_created"] is False
    assert res_att_again.get_json()["donation_id"] == don_id

    # Terminal guard: attended booking cannot flip to cancelled, no_show, or booked
    for bad_target in ("cancelled", "no_show", "booked"):
        assert (
            test_client.post(
                "/api/admin?action=booking_status",
                json={"id": bk_attend_id, "status": bad_target},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 409
        )

    # Cancel second booking -> frees capacity and creates ZERO donations; cannot later become attended
    res_cancel = test_client.post(
        "/api/admin?action=booking_status",
        json={"id": bk_cancel_id, "status": "cancelled"},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert res_cancel.status_code == 200
    assert res_cancel.get_json()["donation_created"] is False
    assert (
        test_client.post(
            "/api/admin?action=booking_status",
            json={"id": bk_cancel_id, "status": "attended"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 409
    )

    with app.app_context():
        assert Donation.query.filter_by(booking_id=bk_attend_id).count() == 1
        assert Donation.query.filter_by(donor_id=d2_id).count() == 0
        assert Donation.query.filter_by(donor_id=d1_id).one().place == "Max Blood Bank"

    # Admin slots reflects 1/2 booked, 1 attended, 1 spot left
    slot_row = next(
        s for s in test_client.get("/api/admin?action=slots").get_json()["slots"] if s["id"] == slot_id
    )
    assert slot_row["booked"] == 1
    assert slot_row["attended"] == 1
    assert slot_row["spots_left"] == 1

    # Donor dashboard reflects completed donation history, totals, and recovery cooldown
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_d1)
    dash = test_client.get("/api/donor?action=dashboard").get_json()
    assert dash["bookings"] == []
    assert dash["totals"] == {"donations": 1, "units": 1, "lives": 3}
    assert len(dash["donations"]) == 1
    assert dash["donations"][0]["id"] == don_id
    assert dash["eligibility"]["can_give"] is False


def test_walkin_donation_validation_duplicates_and_donor_dashboard(client):
    test_client, app = client
    today = today_ist()
    yesterday = today - timedelta(days=1)

    with app.app_context():
        donor = _create_donor(email="walkin@example.com", dob=date(1994, 1, 10), sex="female")
        donor_id = donor.id
        admin_tok = create_admin_token()
        donor_tok = create_donor_token(donor.id)

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)
    test_client.set_cookie(DONOR_COOKIE_NAME, donor_tok)

    # Donors still cannot self-record walk-in donations via /api/donor
    assert (
        test_client.post(
            "/api/donor?action=donation",
            json={"donated_on": yesterday.isoformat(), "units": 1, "place": "Fake"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 400
    )

    # Validation checks
    assert (
        test_client.post(
            "/api/admin?action=donation",
            json={"donor_id": 999999, "donated_on": yesterday.isoformat(), "units": 1, "place": "AIIMS"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 404
    )
    for bad_payload in (
        {"donor_id": donor_id, "donated_on": (today + timedelta(days=1)).isoformat(), "units": 1, "place": "AIIMS"},
        {"donor_id": donor_id, "donated_on": "1990-01-01", "units": 1, "place": "AIIMS"},
        {"donor_id": donor_id, "donated_on": yesterday.isoformat(), "units": 0.3, "place": "AIIMS"},
        {"donor_id": donor_id, "donated_on": yesterday.isoformat(), "units": 1.2, "place": "AIIMS"},
        {"donor_id": donor_id, "donated_on": yesterday.isoformat(), "units": 1, "place": "X"},
    ):
        assert (
            test_client.post(
                "/api/admin?action=donation",
                json=bad_payload,
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 400
        )

    # Valid walk-in donation
    res_ok = test_client.post(
        "/api/admin?action=donation",
        json={"donor_id": donor_id, "donated_on": yesterday.isoformat(), "units": 1.5, "place": "Red Cross Camp"},
        headers=SAME_ORIGIN_HEADERS,
    )
    assert res_ok.status_code == 201
    don_data = res_ok.get_json()["donation"]
    assert don_data["donor_id"] == donor_id
    assert don_data["units"] == 1.5
    assert don_data["place"] == "Red Cross Camp"
    assert don_data["certificate_code"].startswith("CERT-")

    # Same-day duplicate walk-in rejected with 409
    assert (
        test_client.post(
            "/api/admin?action=donation",
            json={"donor_id": donor_id, "donated_on": yesterday.isoformat(), "units": 1.0, "place": "Another Place"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 409
    )

    # Donor dashboard & admin donors view reflect new walk-in donation
    dash = test_client.get("/api/donor?action=dashboard").get_json()
    assert dash["totals"] == {"donations": 1, "units": 1.5, "lives": 4}
    assert dash["eligibility"]["last_donation"] == yesterday.isoformat()
    assert dash["eligibility"]["can_give"] is False

    admin_donors = test_client.get("/api/admin?action=donors").get_json()["donors"]
    assert admin_donors[0]["donations"] == 1
    assert admin_donors[0]["last_donation"] == yesterday.isoformat()


def test_phase4b_auth_donor_jwt_rejection_csrf_and_content_type(client):
    test_client, app = client

    with app.app_context():
        donor = _create_donor(email="sec_donor@example.com")
        donor_tok = create_donor_token(donor.id)
        admin_tok = create_admin_token()

    get_endpoints = (
        "/api/admin?action=requests",
        "/api/admin?action=responders&id=1",
        "/api/admin?action=slots",
        "/api/admin?action=bookings&slot_id=1",
    )
    post_endpoints = (
        ("/api/admin?action=request_status", {"id": 1, "status": "open"}),
        ("/api/admin?action=request_alert", {"id": 1}),
        ("/api/admin?action=slot_create", {"place": "P", "kind": "Camp", "city": "Delhi", "starts_at": "2099-01-01T10:00", "capacity": 5}),
        ("/api/admin?action=slot_toggle", {"id": 1, "active": False}),
        ("/api/admin?action=booking_status", {"id": 1, "status": "cancelled"}),
        ("/api/admin?action=donation", {"donor_id": 1, "donated_on": "2026-01-01", "units": 1, "place": "AIIMS"}),
    )

    # 1. Missing admin cookie rejected (401)
    for url in get_endpoints:
        assert test_client.get(url).status_code == 401
    for url, payload in post_endpoints:
        assert test_client.post(url, json=payload).status_code == 401

    # 2. Donor JWT (even placed in sp_admin) rejected (401)
    test_client.set_cookie(DONOR_COOKIE_NAME, donor_tok)
    for url in get_endpoints:
        assert test_client.get(url).status_code == 401
    for url, payload in post_endpoints:
        test_client.set_cookie(ADMIN_COOKIE_NAME, donor_tok)
        assert test_client.post(url, json=payload).status_code == 401

    # 3. Valid admin cookie with evil Origin -> 403 CSRF, non-JSON -> 415
    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)
    for url, payload in post_endpoints:
        assert (
            test_client.post(
                url, json=payload, headers={"Origin": "https://evil.example"}
            ).status_code
            == 403
        )
        assert test_client.post(url, data="not-json").status_code == 415
