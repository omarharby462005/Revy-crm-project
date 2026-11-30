from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, Timestamped


class Task(Timestamped, db.Model):
    __tablename__ = "tasks"
    __table_args__ = (
        db.Index("ix_tasks_owner_status_due", "assigned_user_id", "status", "due_at"),
        MYSQL_TABLE,
    )

    id = db.Column(db.BigInteger, primary_key=True)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), index=True)
    assigned_user_id = db.Column(db.BigInteger, db.ForeignKey("users.id"))
    created_by = db.Column(db.BigInteger, db.ForeignKey("users.id"), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    priority = db.Column(db.Enum("low", "normal", "high", validate_strings=True), nullable=False, default="normal")
    status = db.Column(
        db.Enum("pending", "in_progress", "completed", "cancelled", validate_strings=True),
        nullable=False,
        default="pending",
    )
    due_at = db.Column(UTC_DATETIME, nullable=False)
    completed_at = db.Column(UTC_DATETIME)

    lead = db.relationship("Lead")
    assigned_user = db.relationship("User", foreign_keys=[assigned_user_id])
    creator = db.relationship("User", foreign_keys=[created_by])
