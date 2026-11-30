from sqlalchemy.dialects.mysql import MEDIUMBLOB

from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, utc_storage_now


class AgentReceipt(db.Model):
    __tablename__ = "agent_receipts"
    __table_args__ = (
        db.Index("ix_agent_receipts_state_id", "state", "id"),
        db.Index("ix_agent_receipts_lead_id", "lead_id", "id"),
        MYSQL_TABLE,
    )

    id = db.Column(db.BigInteger, primary_key=True)
    fingerprint = db.Column(db.String(64), nullable=False, unique=True)
    payload = db.Column(MEDIUMBLOB)
    payload_file = db.Column(db.String(64))
    conversation_snapshot = db.Column(db.JSON(none_as_null=True))
    state = db.Column(db.Enum("pending", "processed", "partial", "failed"), nullable=False, default="pending")
    received_at = db.Column(UTC_DATETIME, nullable=False, default=utc_storage_now)
    processed_at = db.Column(UTC_DATETIME)
    error_code = db.Column(db.String(64))
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"))
    booking_id = db.Column(db.BigInteger, db.ForeignKey("bookings.id"))
    booking_context = db.Column(db.Text)
