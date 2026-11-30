from sqlalchemy.dialects.mysql import VARBINARY

from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, utc_storage_now


class AgentIdentity(db.Model):
    __tablename__ = "agent_identities"
    __table_args__ = MYSQL_TABLE

    conversation_id = db.Column(VARBINARY(255), primary_key=True)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), nullable=False, index=True)


class AgentPhoneChange(db.Model):
    __tablename__ = "agent_phone_changes"
    __table_args__ = MYSQL_TABLE

    id = db.Column(db.BigInteger, primary_key=True)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), nullable=False, index=True)
    previous_phone = db.Column(db.String(24), nullable=False)
    new_phone = db.Column(db.String(24), nullable=False)
    changed_at = db.Column(UTC_DATETIME, nullable=False, default=utc_storage_now)
    origin = db.Column(db.String(30), nullable=False)
