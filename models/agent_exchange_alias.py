from extensions import db
from .base import MYSQL_TABLE


class AgentExchangeAlias(db.Model):
    __tablename__ = "agent_exchange_aliases"
    __table_args__ = MYSQL_TABLE

    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), primary_key=True)
    fingerprint = db.Column(db.String(64), primary_key=True)
    exchange_id = db.Column(db.BigInteger, db.ForeignKey("agent_exchanges.id"), nullable=False, index=True)
