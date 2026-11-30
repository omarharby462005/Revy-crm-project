from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, utc_storage_now


class ActionApproval(db.Model):
    __tablename__ = "action_approvals"
    __table_args__ = MYSQL_TABLE

    id = db.Column(db.BigInteger, primary_key=True)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), nullable=False, index=True)
    booking_id = db.Column(db.BigInteger, db.ForeignKey("bookings.id"), index=True)
    pending_booking_id = db.Column(db.BigInteger, db.ForeignKey("bookings.id"), unique=True)
    requester_id = db.Column(db.BigInteger, db.ForeignKey("users.id"), nullable=False, index=True)
    submitted_team_id = db.Column(db.BigInteger, db.ForeignKey("teams.id"))
    request_key = db.Column(db.String(32), nullable=False, unique=True)
    operation = db.Column(db.String(20), nullable=False)
    state = db.Column(db.String(10), nullable=False, default="pending", index=True)
    proposal = db.Column(db.JSON, nullable=False)
    original = db.Column(db.JSON)
    note = db.Column(db.Text, nullable=False)
    submitted_at = db.Column(UTC_DATETIME, nullable=False, default=utc_storage_now)
    decisions = db.Column(db.JSON, nullable=False, default=list)

    lead = db.relationship("Lead")
    requester = db.relationship("User")
    booking = db.relationship("Booking", foreign_keys=[booking_id])
