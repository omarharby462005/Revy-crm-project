from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, Timestamped


class Activity(Timestamped, db.Model):
    __tablename__ = "activities"
    __table_args__ = MYSQL_TABLE

    id = db.Column(db.BigInteger, primary_key=True)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), nullable=False, index=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey("users.id"), index=True)
    type = db.Column(
        db.Enum(
            "phone_call", "whatsapp_message", "messenger_message", "meeting", "demo", "note", "other",
            "lead_created", "lead_returned", "lead_claimed", "lead_assigned", "lead_released",
            "sales_status_changed", "booking_created", "booking_rescheduled", "booking_cancelled",
            "booking_completed", "booking_no_show", "lead_converted", "task_completed",
            validate_strings=True,
        ),
        nullable=False,
    )
    outcome = db.Column(db.String(150))
    description = db.Column(db.Text)
    event_metadata = db.Column("metadata", db.JSON(none_as_null=True))
    occurred_at = db.Column(UTC_DATETIME, nullable=False)
    deleted_at = db.Column(UTC_DATETIME)

    lead = db.relationship("Lead")
    user = db.relationship("User")
