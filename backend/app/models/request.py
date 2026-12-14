"""Blood request, alert log, and donor response models."""

import sqlalchemy as sa

from app.extensions import db
from app.models.common import BLOOD_GROUPS, REQUEST_STATUSES, URGENCY_LEVELS


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


class BloodRequest(db.Model):
    """Emergency or planned patient blood requirement submitted via /request."""

    __tablename__ = "blood_requests"
    __table_args__ = (
        sa.CheckConstraint(
            f"blood_group IN ({_sql_in(BLOOD_GROUPS)})", name="ck_blood_requests_blood_group"
        ),
        sa.CheckConstraint("units BETWEEN 1 AND 20", name="ck_blood_requests_units"),
        sa.CheckConstraint(
            f"urgency IN ({_sql_in(URGENCY_LEVELS)})", name="ck_blood_requests_urgency"
        ),
        sa.CheckConstraint(
            f"status IN ({_sql_in(REQUEST_STATUSES)})", name="ck_blood_requests_status"
        ),
        sa.CheckConstraint("notified_count >= 0", name="ck_blood_requests_notified_count"),
        sa.Index("ix_blood_requests_status_city", "status", "city"),
    )

    id = db.Column(db.Integer, primary_key=True)
    patient_name = db.Column(db.String(80), nullable=False)
    blood_group = db.Column(db.String(3), nullable=False, index=True)
    units = db.Column(db.SmallInteger, nullable=False, default=1, server_default=sa.text("1"))
    hospital = db.Column(db.String(120), nullable=False)
    city = db.Column(db.String(60), nullable=False, index=True)
    urgency = db.Column(
        db.String(16), nullable=False, default="urgent", server_default="urgent"
    )
    needed_by = db.Column(db.Date, nullable=True)
    contact_name = db.Column(db.String(80), nullable=False)
    contact_phone = db.Column(db.String(20), nullable=False)
    contact_email = db.Column(db.String(255), nullable=False)
    notes = db.Column(db.String(600), nullable=True)
    status = db.Column(
        db.String(16), nullable=False, default="pending", server_default="pending", index=True
    )
    notified_count = db.Column(
        db.Integer, nullable=False, default=0, server_default=sa.text("0")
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

    alerts = db.relationship("RequestAlert", back_populates="request", passive_deletes=True)
    responses = db.relationship("DonorResponse", back_populates="request", passive_deletes=True)

    @property
    def ref_code(self) -> str:
        return f"BR-{self.id:05d}" if self.id else "BR-00000"

    def __repr__(self) -> str:
        return f"<BloodRequest id={self.id} group={self.blood_group!r} status={self.status!r}>"


class RequestAlert(db.Model):
    """Deduplication log of alert emails sent to matching donors for a request."""

    __tablename__ = "request_alerts"
    __table_args__ = (
        sa.UniqueConstraint("request_id", "donor_id", name="uq_request_alert_request_donor"),
    )

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(
        db.Integer,
        db.ForeignKey("blood_requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    donor_id = db.Column(
        db.Integer,
        db.ForeignKey("donors.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sent_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )

    request = db.relationship("BloodRequest", back_populates="alerts")
    donor = db.relationship("Donor", back_populates="alerts")

    def __repr__(self) -> str:
        return f"<RequestAlert request_id={self.request_id} donor_id={self.donor_id}>"


class DonorResponse(db.Model):
    """Record of a donor offering to help a blood request ('I can help')."""

    __tablename__ = "donor_responses"
    __table_args__ = (
        sa.UniqueConstraint("request_id", "donor_id", name="uq_donor_response_request_donor"),
    )

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(
        db.Integer,
        db.ForeignKey("blood_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    donor_id = db.Column(
        db.Integer,
        db.ForeignKey("donors.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )

    request = db.relationship("BloodRequest", back_populates="responses")
    donor = db.relationship("Donor", back_populates="responses")

    def __repr__(self) -> str:
        return f"<DonorResponse request_id={self.request_id} donor_id={self.donor_id}>"
