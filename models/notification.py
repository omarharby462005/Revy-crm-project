from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, utc_storage_now


class Notification(db.Model):
    __tablename__ = "notifications"
    __table_args__ = (db.Index("ix_notifications_user_read", "user_id", "read_at"), MYSQL_TABLE)

    id = db.Column(db.BigInteger, primary_key=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey("users.id"), nullable=False)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), index=True)
    booking_id = db.Column(db.BigInteger, db.ForeignKey("bookings.id"), index=True)
    task_id = db.Column(db.BigInteger, db.ForeignKey("tasks.id"), index=True)
    type = db.Column(
        db.Enum(
            "unclaimed_lead", "unclaimed_booking", "assignment", "reassignment", "lead_returned",
            "closed_lead_returned", "assigned_ai_booking", "booking_rescheduled", "booking_cancelled",
            "booking_reminder", "task_assigned", "task_overdue", "action_overdue", "customer_reopened",
            "action_approval", "customer_closed", validate_strings=True,
        ),
        nullable=False,
    )
    title = db.Column(db.String(150), nullable=False)
    message = db.Column(db.Text, nullable=False)
    deduplication_key = db.Column(db.String(255), nullable=False, unique=True)
    read_at = db.Column(UTC_DATETIME)
    created_at = db.Column(UTC_DATETIME, nullable=False, default=utc_storage_now)

    user = db.relationship("User")
    lead = db.relationship("Lead")
    booking = db.relationship("Booking")
    task = db.relationship("Task")
