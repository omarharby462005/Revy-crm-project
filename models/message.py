from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, utc_storage_now


class Message(db.Model):
    __tablename__ = "messages"
    __table_args__ = (
        db.UniqueConstraint("lead_id", "exchange_sequence", "sender", name="uq_messages_exchange_sender"),
        MYSQL_TABLE,
    )

    id = db.Column(db.BigInteger, primary_key=True)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), nullable=False)
    exchange_sequence = db.Column(db.BigInteger, nullable=False)
    sender = db.Column(db.Enum("lead", "bot", validate_strings=True), nullable=False)
    content = db.Column(db.Text, nullable=False)
    source = db.Column(db.Enum("whatsapp", "messenger", validate_strings=True), nullable=False)
    sent_at = db.Column(UTC_DATETIME, nullable=False)
    created_at = db.Column(UTC_DATETIME, nullable=False, default=utc_storage_now)

    lead = db.relationship("Lead", back_populates="messages")
