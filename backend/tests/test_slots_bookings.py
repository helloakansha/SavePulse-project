"""Automated tests for Phase 3D donation slots, bookings, concurrency, and donation records."""

from concurrent.futures import ThreadPoolExecutor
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
from app.models import Booking, Donation, DonationSlot, Donor  # noqa: E402
from app.services.cookies import DONOR_COOKIE_NAME  # noqa: E402
from app.services.eligibility import today_ist  # noqa: E402
from app.services.jwt_service import create_admin_token, create_donor_token  # noqa: E402
from app.services.slots import (  # noqa: E402
    get_open_slots_for_city,
    record_donation_for_booking,
    record_walkin_donation,
)


def _mock_brevo_success(message_id: str = "<bk-msg-1>") -> MagicMock:
    resp = MagicMock()
    resp.status_code = 201
    resp.json.return_value = {"messageId": message_id}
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
        "name": "Asha Verma",
        "email": "asha@example.com",
        "phone": "+919876543210",
        "city": "Delhi",
        "sex": "female",
        "dob": date(1996, 5, 10),
        "weight_kg": 58,
        "blood_group": "B+",
        "available": True,
        "email_verified": True,
    }
    data.update(overrides)
    donor = Donor(**data)
    db.session.add(donor)
    db.session.commit()
    return donor


def test_slot_listing_and_capacity_calculations(client):
    _, app = client
    now = datetime.now(timezone.utc)

    with app.app_context():
        d_other = _create_donor(email="cap@example.com")
        d_other2 = _create_donor(email="cap2@example.com")

        s_delhi = DonationSlot(
            place="Delhi Open", kind="Camp", city="Delhi", starts_at=now + timedelta(days=2), capacity=3, active=True
        )
        s_mumbai = DonationSlot(
            place="Mumbai Open", kind="Blood bank", city="Mumbai", starts_at=now + timedelta(days=1), capacity=2, active=True
        )
        s_full = DonationSlot(
            place="Full Slot", kind="Hospital", city="Delhi", starts_at=now + timedelta(days=3), capacity=1, active=True
        )
        s_inactive = DonationSlot(
            place="Inactive Slot", kind="Camp", city="Delhi", starts_at=now + timedelta(days=2), capacity=5, active=False
        )
        s_past = DonationSlot(
            place="Past Slot", kind="Camp", city="Delhi", starts_at=now - timedelta(hours=2), capacity=5, active=True
        )
        db.session.add_all([s_delhi, s_mumbai, s_full, s_inactive, s_past])
        db.session.flush()

        # Consuming statuses: booked + attended; non-consuming: cancelled + no_show
        db.session.add_all(
            [
                Booking(slot_id=s_delhi.id, donor_id=d_other.id, status="attended"),
                Booking(slot_id=s_delhi.id, donor_id=d_other2.id, status="cancelled"),
                Booking(slot_id=s_full.id, donor_id=d_other2.id, status="booked"),
            ]
        )
        db.session.commit()

        open_slots = get_open_slots_for_city("Delhi")
        assert [(s.place, left) for s, left in open_slots] == [
            ("Delhi Open", 2),
            ("Mumbai Open", 2),
        ]


def test_successful_booking_duplicate_prevention_and_cancellation(client):
    test_client, app = client
    now = datetime.now(timezone.utc)

    with app.app_context():
        donor = _create_donor(email="booker@example.com", city="Delhi")
        s1 = DonationSlot(
            place="AIIMS Blood Bank",
            kind="Blood bank",
            city="Delhi",
            address="Ansari Nagar",
            starts_at=now + timedelta(days=2),
            capacity=2,
            active=True,
        )
        s2 = DonationSlot(
            place="Saket Camp",
            kind="Camp",
            city="Delhi",
            starts_at=now + timedelta(days=3),
            capacity=5,
            active=True,
        )
        db.session.add_all([s1, s2])
        db.session.commit()
        s1_id, s2_id = s1.id, s2.id
        tok = create_donor_token(donor.id)

    test_client.set_cookie(DONOR_COOKIE_NAME, tok)

    # Successful booking
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
        res = test_client.post(
            "/api/donor?action=book",
            json={"slot_id": s1_id},
            headers={"Origin": "https://savepulse.vercel.app"},
        )
    assert res.status_code == 201
    bdata = res.get_json()
    assert bdata["ok"] is True
    assert bdata["email_sent"] is True
    assert bdata["booking"]["slot_id"] == s1_id
    assert bdata["booking"]["status"] == "booked"
    booking_id = bdata["booking"]["id"]
    assert mock_post.call_count == 1

    # Duplicate active booking blocked (same slot & different slot)
    assert test_client.post("/api/donor?action=book", json={"slot_id": s1_id}).status_code == 409
    assert test_client.post("/api/donor?action=book", json={"slot_id": s2_id}).status_code == 409

    # Dashboard shows booking and decremented capacity (2 -> 1)
    dash = test_client.get("/api/donor?action=dashboard").get_json()
    assert len(dash["bookings"]) == 1
    assert dash["bookings"][0]["id"] == booking_id
    assert next(s["spots_left"] for s in dash["slots"] if s["id"] == s1_id) == 1

    # Cancel booking -> capacity released & donor can book again
    cancel_res = test_client.post(
        "/api/donor?action=cancel",
        json={"booking_id": booking_id},
        headers={"Origin": "https://savepulse.vercel.app"},
    )
    assert cancel_res.status_code == 200
    assert cancel_res.get_json()["status"] == "cancelled"

    # Re-cancelling fails
    assert test_client.post("/api/donor?action=cancel", json={"booking_id": booking_id}).status_code == 409

    # Capacity back to 2 and booking another slot succeeds
    dash_after = test_client.get("/api/donor?action=dashboard").get_json()
    assert dash_after["bookings"] == []
    assert next(s["spots_left"] for s in dash_after["slots"] if s["id"] == s1_id) == 2

    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()):
        rebook = test_client.post("/api/donor?action=book", json={"slot_id": s2_id})
    assert rebook.status_code == 201


def test_full_inactive_expired_and_eligibility_rejections(client):
    test_client, app = client
    now = datetime.now(timezone.utc)

    with app.app_context():
        d_full_holder = _create_donor(email="holder@example.com")
        d_eligible = _create_donor(email="elig@example.com")
        d_underweight = _create_donor(email="under@example.com", weight_kg=40)
        d_cooling = _create_donor(email="cool@example.com", sex="male")
        db.session.add(
            Donation(
                donor_id=d_cooling.id,
                donated_on=today_ist() - timedelta(days=20),
                units=Decimal("1.0"),
                place="City Bank",
            )
        )

        s_full = DonationSlot(
            place="Full", kind="Camp", city="Delhi", starts_at=now + timedelta(days=1), capacity=1, active=True
        )
        s_inactive = DonationSlot(
            place="Off", kind="Camp", city="Delhi", starts_at=now + timedelta(days=1), capacity=5, active=False
        )
        s_expired = DonationSlot(
            place="Old", kind="Camp", city="Delhi", starts_at=now - timedelta(minutes=5), capacity=5, active=True
        )
        s_open = DonationSlot(
            place="Open", kind="Camp", city="Delhi", starts_at=now + timedelta(days=2), capacity=5, active=True
        )
        db.session.add_all([s_full, s_inactive, s_expired, s_open])
        db.session.flush()
        db.session.add(Booking(slot_id=s_full.id, donor_id=d_full_holder.id, status="booked"))
        db.session.commit()

        s_full_id, s_inact_id, s_exp_id, s_open_id = s_full.id, s_inactive.id, s_expired.id, s_open.id
        tok_elig = create_donor_token(d_eligible.id)
        tok_under = create_donor_token(d_underweight.id)
        tok_cool = create_donor_token(d_cooling.id)

    test_client.set_cookie(DONOR_COOKIE_NAME, tok_elig)
    assert test_client.post("/api/donor?action=book", json={"slot_id": "abc"}).status_code == 400
    assert test_client.post("/api/donor?action=book", json={"slot_id": 999999}).status_code == 404
    assert test_client.post("/api/donor?action=book", json={"slot_id": s_full_id}).status_code == 409
    assert test_client.post("/api/donor?action=book", json={"slot_id": s_inact_id}).status_code == 409
    assert test_client.post("/api/donor?action=book", json={"slot_id": s_exp_id}).status_code == 409

    # Ineligible donors cannot book
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_under)
    assert test_client.post("/api/donor?action=book", json={"slot_id": s_open_id}).status_code == 400

    test_client.set_cookie(DONOR_COOKIE_NAME, tok_cool)
    assert test_client.post("/api/donor?action=book", json={"slot_id": s_open_id}).status_code == 400


def test_cross_donor_isolation_auth_and_csrf(client):
    test_client, app = client
    now = datetime.now(timezone.utc)

    with app.app_context():
        donor_a = _create_donor(email="owner@example.com")
        donor_b = _create_donor(email="other@example.com")
        slot = DonationSlot(
            place="Hospital Bank", kind="Hospital", city="Delhi", starts_at=now + timedelta(days=2), capacity=5
        )
        db.session.add(slot)
        db.session.flush()
        bk_a = Booking(slot_id=slot.id, donor_id=donor_a.id, status="booked")
        db.session.add(bk_a)
        db.session.commit()

        bk_a_id = bk_a.id
        tok_b = create_donor_token(donor_b.id)
        admin_tok = create_admin_token()

    # Unauthenticated & admin token rejected
    assert test_client.post("/api/donor?action=book", json={"slot_id": 1}).status_code == 401
    assert test_client.post("/api/donor?action=cancel", json={"booking_id": bk_a_id}).status_code == 401

    test_client.set_cookie(DONOR_COOKIE_NAME, admin_tok)
    assert test_client.post("/api/donor?action=book", json={"slot_id": 1}).status_code == 401

    # Donor B cannot cancel Donor A's booking
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_b)
    assert test_client.post("/api/donor?action=cancel", json={"booking_id": bk_a_id}).status_code == 404

    # CSRF origin check
    assert (
        test_client.post(
            "/api/donor?action=cancel",
            json={"booking_id": bk_a_id},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )

    with app.app_context():
        assert db.session.get(Booking, bk_a_id).status == "booked"


def test_concurrent_booking_prevents_overbooking(tmp_path):
    """Two simultaneous donors racing for a 1-capacity slot result in 1 booked and 1 full (409)."""
    db_file = tmp_path / "concurrent_slots.db"
    engine = sa.create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 10},
    )

    @sa.event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_conn, _conn_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    app = create_app(
        "testing",
        {
            "SQLALCHEMY_DATABASE_URI": "postgresql://test:test@127.0.0.1:59999/test_only",
            "SECRET_KEY": "test-app-secret-key-32-bytes-minimum-padding",
            "JWT_SECRET_KEY": "test-jwt-secret-key-32-bytes-minimum-padding",
            "BREVO_API_KEY": "test-brevo-api-key",
            "BREVO_SENDER_EMAIL": "alerts@savepulse.test",
            "FRONTEND_ORIGIN": "https://savepulse.vercel.app",
        },
    )

    with app.app_context():
        original_engine = db._app_engines[app][None]
        db._app_engines[app][None] = engine
        db.metadata.create_all(engine)

        try:
            d1 = _create_donor(email="race1@example.com")
            d2 = _create_donor(email="race2@example.com")
            slot = DonationSlot(
                place="Last Seat Camp",
                kind="Camp",
                city="Delhi",
                starts_at=datetime.now(timezone.utc) + timedelta(days=2),
                capacity=1,
                active=True,
            )
            db.session.add(slot)
            db.session.commit()
            slot_id = slot.id
            tok1 = create_donor_token(d1.id)
            tok2 = create_donor_token(d2.id)
            db.session.remove()

            def _attempt_book(tok: str) -> int:
                with app.test_client() as tc:
                    tc.set_cookie(DONOR_COOKIE_NAME, tok)
                    resp = tc.post("/api/donor?action=book", json={"slot_id": slot_id})
                    return resp.status_code

            with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    statuses = list(pool.map(_attempt_book, [tok1, tok2]))

            assert sorted(statuses) == [201, 409]
            assert Booking.query.filter_by(slot_id=slot_id, status="booked").count() == 1
        finally:
            db.session.remove()
            db._app_engines[app][None] = original_engine
            engine.dispose()


def test_donation_record_integrity_and_donor_write_restriction(client):
    test_client, app = client
    now = datetime.now(timezone.utc)

    with app.app_context():
        donor = _create_donor(email="donrec@example.com", sex="female")
        slot = DonationSlot(
            place="Red Cross Bank",
            kind="Blood bank",
            city="Delhi",
            starts_at=now - timedelta(days=2),
            capacity=5,
        )
        db.session.add(slot)
        db.session.flush()
        booking = Booking(slot_id=slot.id, donor_id=donor.id, status="attended")
        db.session.add(booking)
        db.session.commit()
        tok = create_donor_token(donor.id)

        # Donors cannot create or forge donation records via /api/donor
        test_client.set_cookie(DONOR_COOKIE_NAME, tok)
        assert (
            test_client.post(
                "/api/donor?action=donation",
                json={"donated_on": today_ist().isoformat(), "units": 1, "place": "Fake"},
            ).status_code
            == 400
        )

        # Service records donation idempotently for booking
        don1, created1 = record_donation_for_booking(booking, units=1.0)
        don2, created2 = record_donation_for_booking(booking, units=1.0)
        assert created1 is True
        assert created2 is False
        assert don1.id == don2.id
        assert Donation.query.filter_by(booking_id=booking.id).count() == 1

        # Validation on walk-in donation units & future dates
        with pytest.raises(ValueError):
            record_walkin_donation(donor.id, today_ist() + timedelta(days=1), "AIIMS", 1.0)
        with pytest.raises(ValueError):
            record_walkin_donation(donor.id, today_ist(), "AIIMS", 0.3)

        # Dashboard totals & eligibility reflect the recorded donation
        dash = test_client.get("/api/donor?action=dashboard").get_json()
        assert dash["totals"] == {"donations": 1, "units": 1, "lives": 3}
        assert len(dash["donations"]) == 1
        assert dash["donations"][0]["place"] == "Red Cross Bank"
        assert dash["eligibility"]["can_give"] is False
        assert dash["eligibility"]["gap_days"] == 120
