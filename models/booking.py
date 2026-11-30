from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, Timestamped


class Booking(Timestamped, db.Model):
    __tablename__ = "bookings"
    __table_args__ = (
        db.Index("ix_bookings_owner_status_start", "assigned_user_id", "status", "start_at"),
        MYSQL_TABLE,
    )

    id = db.Column(db.BigInteger, primary_key=True)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), nullable=False, index=True)
    assigned_user_id = db.Column(db.BigInteger, db.ForeignKey("users.id"))
    created_by = db.Column(db.BigInteger, db.ForeignKey("users.id"), index=True)
    external_booking_id = db.Column(db.String(150), unique=True)
    type = db.Column(db.Enum("call", "meeting", "message", "other", validate_strings=True), nullable=False)
    mode = db.Column(db.Enum("scheduled", "recorded", validate_strings=True), nullable=False,
                     default="scheduled", server_default="scheduled")
    reporting_classification = db.Column(db.Enum("whatsapp", "messenger", "demo", validate_strings=True))
    human_request_key = db.Column(db.String(32), unique=True)
    source = db.Column(db.Enum("ai_agent", "manual", validate_strings=True), nullable=False)
    status = db.Column(
        db.Enum("scheduled", "completed", "cancelled", "no_show", validate_strings=True),
        nullable=False,
        default="scheduled",
    )
    start_at = db.Column(UTC_DATETIME, nullable=False)
    description = db.Column(db.Text)
    outcome = db.Column(db.Text)
    completed_at = db.Column(UTC_DATETIME)

    lead = db.relationship("Lead")
    assigned_user = db.relationship("User", foreign_keys=[assigned_user_id])
    creator = db.relationship("User", foreign_keys=[created_by])
