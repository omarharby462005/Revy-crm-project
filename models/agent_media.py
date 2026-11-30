from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, utc_storage_now


class AgentMedia(db.Model):
    __tablename__ = "agent_media"
    __table_args__ = (db.UniqueConstraint("lead_id", "media_id", name="uq_agent_media_customer_id"), MYSQL_TABLE)

    id = db.Column(db.BigInteger, primary_key=True)
    lead_id = db.Column(db.BigInteger, db.ForeignKey("leads.id"), nullable=False)
    media_id = db.Column(db.String(64, collation="utf8mb4_bin"), nullable=False)
    kind = db.Column(db.Enum("image", "audio"), nullable=False)
    filename = db.Column(db.String(120))
    mime_type = db.Column(db.String(64))
    checksum = db.Column(db.String(64), index=True)
    size = db.Column(db.Integer)
    created_at = db.Column(UTC_DATETIME, nullable=False, default=utc_storage_now)


class AgentMediaLink(db.Model):
    __tablename__ = "agent_media_links"
    __table_args__ = MYSQL_TABLE

    exchange_id = db.Column(db.BigInteger, db.ForeignKey("agent_exchanges.id"), primary_key=True)
    media_id = db.Column(db.BigInteger, db.ForeignKey("agent_media.id"), primary_key=True, index=True)
