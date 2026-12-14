"""Donor and OTP models for donor registration, login, and profile management."""

import sqlalchemy as sa

from app.extensions import db
from app.models.common import BLOOD_GROUPS, OTP_PURPOSES, SEX_CHOICES, generate_donor_code


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


class Donor(db.Model):
    """Registered voluntary blood donor."""

    __tablename__ = "donors"
    __table_args__ = (
        sa.CheckConstraint(f"sex IN ({_sql_in(SEX_CHOICES)})", name="ck_donors_sex"),
        sa.CheckConstraint("weight_kg BETWEEN 20 AND 250", name="ck_donors_weight_kg"),
        sa.CheckConstraint(
            f"blood_group IN ({_sql_in(BLOOD_GROUPS)})", name="ck_donors_blood_group"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(
        db.String(20), nullable=False, unique=True, default=generate_donor_code
    )
    name = db.Column(db.String(80), nullable=False)
    email = db.Column(db.String(255), nullable=False, unique=True, index=True)
    phone = db.Column(db.String(20), nullable=False)
    city = db.Column(db.String(60), nullable=False, index=True)
    sex = db.Column(db.String(10), nullable=False)
    dob = db.Column(db.Date, nullable=False)
    weight_kg = db.Column(db.SmallInteger, nullable=False)
    blood_group = db.Column(db.String(3), nullable=False, index=True)
    available = db.Column(
        db.Boolean, nullable=False, default=True, server_default=sa.text("true"), index=True
    )
    email_verified = db.Column(
        db.Boolean, nullable=False, default=False, server_default=sa.text("false"), index=True
    )
    consent_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
    )

    # Do not enable delete cascades on donations or bookings to prevent accidental history loss.
    otps = db.relationship("OTP", back_populates="donor", passive_deletes=True)
    bookings = db.relationship("Booking", back_populates="donor", passive_deletes=True)
    donations = db.relationship("Donation", back_populates="donor", passive_deletes=True)
    responses = db.relationship("DonorResponse", back_populates="donor", passive_deletes=True)
    alerts = db.relationship("RequestAlert", back_populates="donor", passive_deletes=True)

    def __repr__(self) -> str:
        return f"<Donor id={self.id} code={self.code!r} group={self.blood_group!r}>"


class OTP(db.Model):
    """Hashed 6-digit email verification / login one-time passcodes."""

    __tablename__ = "otp_codes"
    __table_args__ = (
        sa.CheckConstraint(f"purpose IN ({_sql_in(OTP_PURPOSES)})", name="ck_otp_codes_purpose"),
        sa.CheckConstraint("attempts >= 0", name="ck_otp_codes_attempts"),
        sa.Index("ix_otp_codes_email_created", "email", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    donor_id = db.Column(
        db.Integer,
        db.ForeignKey("donors.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    email = db.Column(db.String(255), nullable=False, index=True)
    code_hash = db.Column(db.String(255), nullable=False)
    purpose = db.Column(
        db.String(20), nullable=False, default="auth", server_default="auth"
    )
    attempts = db.Column(
        db.SmallInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )

    donor = db.relationship("Donor", back_populates="otps")

    def __repr__(self) -> str:
        return f"<OTP id={self.id} email={self.email!r} purpose={self.purpose!r}>"
