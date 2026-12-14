"""Health check endpoints with credential-safe database verification."""

from flask import Blueprint, current_app, jsonify
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db

health_bp = Blueprint("health", __name__)


def verify_database_connection() -> dict[str, str | bool]:
    """Execute a lightweight SELECT 1 query without exposing connection details."""
    try:
        db.session.execute(text("SELECT 1"))
        return {"connected": True, "status": "up"}
    except (SQLAlchemyError, OSError) as exc:
        # Log only the exception class name so DSNs/credentials never appear in logs or output.
        current_app.logger.error("Database health check failed (%s)", type(exc).__name__)
        db.session.rollback()
        return {"connected": False, "status": "down"}


@health_bp.get("/health")
@health_bp.get("/api/health")
def health():
    """Return service and PostgreSQL connectivity status."""
    db_status = verify_database_connection()
    is_healthy = bool(db_status["connected"])
    return (
        jsonify(
            {
                "status": "ok" if is_healthy else "degraded",
                "service": "savepulse-backend",
                "environment": current_app.config.get("ENV_NAME", "unknown"),
                "database": db_status,
            }
        ),
        200 if is_healthy else 503,
    )
