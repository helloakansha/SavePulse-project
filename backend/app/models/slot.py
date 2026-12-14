"""Donation slots, donor slot bookings, and completed donation records."""

import sqlalchemy as sa

from app.extensions import db
from app.models.common import BOOKING_STATUSES, SLOT_KINDS, generate_certificate_code


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


class DonationSlot(db.Model):
    """Scheduled donation window at a blood bank, camp, or hospital."""

    __tablename__ = "donation_slots"
    __table_args__ = (
        sa.CheckConstraint(f"kind IN ({_sql_in(SLOT_KINDS)})", name="ck_donation_slots_kind"),
        sa.CheckConstraint("capacity BETWEEN 1 AND 500", name="ck_donation_slots_capacity"),
        sa.Index("ix_donation_slots_active_starts", "active", "starts_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    place = db.Column(db.String(120), nullable=False)
    kind = db.Column(db.String(20), nullable=False)
    city = db.Column(db.String(60), nullable=False, index=True)
    address = db.Column(db.String(200), nullable=True)
    starts_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    capacity = db.Column(db.SmallInteger, nullable=False, default=10, server_default=sa.text("10"))
    active = db.Column(
        db.Boolean, nullable=False, default=True, server_default=sa.text("true"), index=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )

    bookings = db.relationship("Booking", back_populates="slot", passive_deletes=True)

    def __repr__(self) -> str:
        return f"<DonationSlot id={self.id} place={self.place!r} starts_at={self.starts_at!r}>"


class Booking(db.Model):
    """Donor's slot reservation; at most one active 'booked' row per donor."""

    __tablename__ = "bookings"
    __table_args__ = (
        sa.CheckConstraint(
            f"status IN ({_sql_in(BOOKING_STATUSES)})", name="ck_bookings_status"
        ),
        sa.Index(
            "uq_active_booking_per_donor",
            "donor_id",
            unique=True,
            postgresql_where=sa.text("status = 'booked'"),
            sqlite_where=sa.text("status = 'booked'"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    slot_id = db.Column(
        db.Integer,
        db.ForeignKey("donation_slots.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    donor_id = db.Column(
        db.Integer,
        db.ForeignKey("donors.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    status = db.Column(
        db.String(16), nullable=False, default="booked", server_default="booked", index=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
    )

    slot = db.relationship("DonationSlot", back_populates="bookings")
    donor = db.relationship("Donor", back_populates="bookings")
    donation = db.relationship("Donation", back_populates="booking", uselist=False)

    def __repr__(self) -> str:
        return f"<Booking id={self.id} slot_id={self.slot_id} donor_id={self.donor_id} status={self.status!r}>"


class Donation(db.Model):
    """Completed blood donation record (via slot attendance or walk-in)."""

    __tablename__ = "donations"
    __table_args__ = (
        sa.CheckConstraint("units >= 0.5 AND units <= 3.0", name="ck_donations_units"),
    )

    id = db.Column(db.Integer, primary_key=True)
    donor_id = db.Column(
        db.Integer,
        db.ForeignKey("donors.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    booking_id = db.Column(
        db.Integer,
        db.ForeignKey("bookings.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
    )
    donated_on = db.Column(db.Date, nullable=False, index=True)
    units = db.Column(
        db.Numeric(3, 1), nullable=False, default=1.0, server_default=sa.text("1.0")
    )
    place = db.Column(db.String(120), nullable=False)
    certificate_code = db.Column(
        db.String(32), nullable=False, unique=True, default=generate_certificate_code
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )

    donor = db.relationship("Donor", back_populates="donations")
    booking = db.relationship("Booking", back_populates="donation")

    def __repr__(self) -> str:
        return f"<Donation id={self.id} donor_id={self.donor_id} donated_on={self.donated_on!r}>"
