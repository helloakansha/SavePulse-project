"""Isolated verification tests for SavePulse SQLAlchemy models and Flask-Migrate metadata."""

import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.autogenerate import api as alembic_api
from alembic.migration import MigrationContext
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.extensions import db, migrate  # noqa: E402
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

EXPECTED_TABLES = {
    "donors",
    "otp_codes",
    "blood_requests",
    "request_alerts",
    "donor_responses",
    "donation_slots",
    "bookings",
    "donations",
    "camp_requests",
}


@pytest.fixture(scope="module")
def app():
    """Create a Flask test app without touching production Neon credentials."""
    test_pg = os.environ.get("TEST_DATABASE_URL") or "postgresql://test:test@127.0.0.1:59999/test_only"
    return create_app("testing", {"SQLALCHEMY_DATABASE_URI": test_pg})


@pytest.fixture()
def db_session():
    """Provide an isolated relational DB session (PostgreSQL if TEST_DATABASE_URL set, else SQLite in-memory)."""
    test_pg = os.environ.get("TEST_DATABASE_URL")
    if test_pg:
        engine = sa.create_engine(test_pg)
        db.metadata.drop_all(engine)
        db.metadata.create_all(engine)
    else:
        engine = sa.create_engine("sqlite:///:memory:")

        @sa.event.listens_for(engine, "connect")
        def _enable_sqlite_fk(dbapi_conn, _conn_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        db.metadata.create_all(engine)

    with Session(engine) as session:
        yield session
        session.rollback()

    if test_pg:
        db.metadata.drop_all(engine)
    engine.dispose()


def _make_donor(**overrides) -> Donor:
    data = {
        "name": "Asha Verma",
        "email": "asha@example.com",
        "phone": "+919876543210",
        "city": "Delhi",
        "sex": "female",
        "dob": date(1998, 5, 14),
        "weight_kg": 56,
        "blood_group": "B+",
    }
    data.update(overrides)
    return Donor(**data)


def test_flask_migrate_detects_all_tables(app):
    assert set(migrate.db.metadata.tables.keys()) == EXPECTED_TABLES


def test_postgresql_ddl_compiles_cleanly(app):
    pg_dialect = postgresql.dialect()
    for table in db.metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=pg_dialect))
        assert f"CREATE TABLE {table.name}" in ddl
        for index in table.indexes:
            idx_ddl = str(CreateIndex(index).compile(dialect=pg_dialect))
            assert "CREATE" in idx_ddl
            if index.name == "uq_active_booking_per_donor":
                assert "WHERE status = 'booked'" in idx_ddl


def test_alembic_autogenerate_detects_all_tables():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn)
        migration_script = alembic_api.produce_migrations(ctx, db.metadata)
        created_tables = {
            op.table_name
            for op in migration_script.upgrade_ops.ops
            if op.__class__.__name__ == "CreateTableOp"
        }
        assert created_tables == EXPECTED_TABLES
    engine.dispose()


def test_relationships_and_defaults(db_session):
    donor = _make_donor()
    db_session.add(donor)
    db_session.flush()

    assert donor.id is not None
    assert donor.code.startswith("SP-")
    assert donor.available is True
    assert donor.email_verified is False

    otp = OTP(
        donor_id=donor.id,
        email=donor.email,
        code_hash="scrypt:hashed-otp",
        purpose="register",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    slot = DonationSlot(
        place="AIIMS Blood Bank",
        kind="Blood bank",
        city="Delhi",
        address="Ansari Nagar",
        starts_at=datetime.now(timezone.utc) + timedelta(days=1),
        capacity=15,
    )
    req = BloodRequest(
        patient_name="Aarav",
        blood_group="B+",
        units=2,
        hospital="City Children's Hospital",
        city="Delhi",
        urgency="critical",
        contact_name="Rohan",
        contact_phone="+919811112222",
        contact_email="rohan@example.com",
    )
    camp = CampRequest(
        org_name="Tech Park Drive",
        contact_name="Meera",
        phone="+919800001111",
        email="meera@example.com",
        city="Bengaluru",
        expected_donors=80,
    )
    db_session.add_all([otp, slot, req, camp])
    db_session.flush()

    booking = Booking(slot_id=slot.id, donor_id=donor.id)
    alert = RequestAlert(request_id=req.id, donor_id=donor.id)
    response = DonorResponse(request_id=req.id, donor_id=donor.id)
    db_session.add_all([booking, alert, response])
    db_session.flush()

    donation = Donation(
        donor_id=donor.id,
        booking_id=booking.id,
        donated_on=date.today(),
        units=Decimal("1.0"),
        place=slot.place,
    )
    db_session.add(donation)
    db_session.commit()

    assert donor.otps == [otp]
    assert donor.bookings == [booking]
    assert donor.donations == [donation]
    assert donor.responses == [response]
    assert donor.alerts == [alert]
    assert slot.bookings == [booking]
    assert booking.donation == donation
    assert req.ref_code.startswith("BR-")
    assert camp.ref_code.startswith("CP-")


def test_unique_and_partial_booking_constraints(db_session):
    d1 = _make_donor(email="one@example.com", code="SP-00001")
    d2 = _make_donor(email="one@example.com", code="SP-00002")
    db_session.add(d1)
    db_session.commit()

    db_session.add(d2)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    d1 = db_session.query(Donor).filter_by(email="one@example.com").one()
    s1 = DonationSlot(
        place="Saket Camp",
        kind="Camp",
        city="Delhi",
        starts_at=datetime.now(timezone.utc) + timedelta(days=2),
        capacity=20,
    )
    s2 = DonationSlot(
        place="Hauz Khas Bank",
        kind="Blood bank",
        city="Delhi",
        starts_at=datetime.now(timezone.utc) + timedelta(days=3),
        capacity=10,
    )
    db_session.add_all([s1, s2])
    db_session.flush()

    # Donor cannot hold two active 'booked' bookings simultaneously
    b1 = Booking(slot_id=s1.id, donor_id=d1.id, status="booked")
    db_session.add(b1)
    db_session.commit()

    b2 = Booking(slot_id=s2.id, donor_id=d1.id, status="booked")
    db_session.add(b2)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # After cancelling first booking, donor can book another slot (or even the same slot)
    b1 = db_session.query(Booking).filter_by(donor_id=d1.id).one()
    b1.status = "cancelled"
    db_session.commit()

    b3 = Booking(slot_id=s2.id, donor_id=d1.id, status="booked")
    db_session.add(b3)
    db_session.commit()
    assert b3.id is not None

    # RequestAlert & DonorResponse deduplication
    req = BloodRequest(
        patient_name="Patient",
        blood_group="O+",
        units=1,
        hospital="Apollo",
        city="Delhi",
        urgency="urgent",
        contact_name="Karan",
        contact_phone="+919822223333",
        contact_email="karan@example.com",
    )
    db_session.add(req)
    db_session.flush()

    db_session.add(RequestAlert(request_id=req.id, donor_id=d1.id))
    db_session.commit()
    db_session.add(RequestAlert(request_id=req.id, donor_id=d1.id))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    db_session.add(DonorResponse(request_id=req.id, donor_id=d1.id))
    db_session.commit()
    db_session.add(DonorResponse(request_id=req.id, donor_id=d1.id))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_check_constraints_reject_invalid_values(db_session):
    bad_donor = _make_donor(email="bad@example.com", blood_group="X+")
    db_session.add(bad_donor)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    bad_weight = _make_donor(email="light@example.com", weight_kg=10)
    db_session.add(bad_weight)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    bad_req = BloodRequest(
        patient_name="P",
        blood_group="A+",
        units=99,
        hospital="H",
        city="Delhi",
        urgency="urgent",
        contact_name="C",
        contact_phone="9876543210",
        contact_email="c@example.com",
    )
    db_session.add(bad_req)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_deletion_protections(db_session):
    donor = _make_donor(email="protect@example.com")
    slot = DonationSlot(
        place="Red Cross",
        kind="Blood bank",
        city="Mumbai",
        starts_at=datetime.now(timezone.utc) + timedelta(days=5),
        capacity=12,
    )
    db_session.add_all([donor, slot])
    db_session.flush()

    booking = Booking(slot_id=slot.id, donor_id=donor.id, status="attended")
    db_session.add(booking)
    db_session.flush()

    donation = Donation(
        donor_id=donor.id,
        booking_id=booking.id,
        donated_on=date.today(),
        units=Decimal("1.0"),
        place=slot.place,
    )
    db_session.add(donation)
    db_session.commit()

    # Deleting Donor with existing Donation must be blocked by RESTRICT
    db_session.delete(donor)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # Deleting DonationSlot with existing Booking must be blocked by RESTRICT
    slot = db_session.query(DonationSlot).filter_by(place="Red Cross").one()
    db_session.delete(slot)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # Deleting Booking sets donation.booking_id to NULL instead of deleting Donation
    booking = db_session.query(Booking).one()
    donation_id = db_session.query(Donation).one().id
    db_session.delete(booking)
    db_session.commit()

    persisted_donation = db_session.get(Donation, donation_id)
    assert persisted_donation is not None
    assert persisted_donation.booking_id is None
