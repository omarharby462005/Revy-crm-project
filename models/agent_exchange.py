from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME


class AgentExchange(db.Model):
    __tablename__ = "agent_exchanges"
    __table_args__ = (
        db.UniqueConstraint("lead_id", "fingerprint", name="uq_agent_exchange_fingerprint"),
        db.Index("ix_agent_exchanges_lead_inbound", "lead_id", "inbound_at", "id"),
        MYSQL_TABLE,
    )

    id = db.Column(db.BigInteger, primary_key=True)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), nullable=False)
    fingerprint = db.Column(db.String(64), nullable=False)
    inbound_at = db.Column(UTC_DATETIME, nullable=False)
    bot_fingerprint = db.Column(db.String(64))
    lead_text = db.Column(db.Text)
    bot_text = db.Column(db.Text)
