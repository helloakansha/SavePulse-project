"""Camp hosting request model submitted via /camp."""

import sqlalchemy as sa

from app.extensions import db
from app.models.common import CAMP_STATUSES


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


class CampRequest(db.Model):
    """Organisation inquiry to host a blood donation camp."""

    __tablename__ = "camp_requests"
    __table_args__ = (
        sa.CheckConstraint(
            "expected_donors BETWEEN 10 AND 5000", name="ck_camp_requests_expected_donors"
        ),
        sa.CheckConstraint(
            f"status IN ({_sql_in(CAMP_STATUSES)})", name="ck_camp_requests_status"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    org_name = db.Column(db.String(120), nullable=False)
    contact_name = db.Column(db.String(80), nullable=False)
    phone = db.Column(db.String(20), nullable=False)
    email = db.Column(db.String(255), nullable=False)
    city = db.Column(db.String(60), nullable=False, index=True)
    address = db.Column(db.String(200), nullable=True)
    expected_donors = db.Column(
        db.SmallInteger, nullable=False, default=50, server_default=sa.text("50")
    )
    preferred_date = db.Column(db.Date, nullable=True)
    notes = db.Column(db.String(800), nullable=True)
    status = db.Column(
        db.String(16), nullable=False, default="new", server_default="new", index=True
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

    @property
    def ref_code(self) -> str:
        return f"CP-{self.id:05d}" if self.id else "CP-00000"

    def __repr__(self) -> str:
        return f"<CampRequest id={self.id} org={self.org_name!r} status={self.status!r}>"
