from sqlalchemy.orm import validates

from extensions import db
from utils.phone_utils import normalize_egyptian_phone
from .base import MYSQL_TABLE, UTC_DATETIME, Timestamped


class Lead(Timestamped, db.Model):
    __tablename__ = "leads"
    __table_args__ = (
        db.Index("ix_leads_team_status_converted", "team_id", "sales_status", "converted_at"),
        db.Index("ix_leads_owner_status_converted", "assigned_user_id", "sales_status", "converted_at"),
        db.CheckConstraint(
            "(first_message_at IS NULL AND last_message_at IS NULL) "
            "OR (first_message_at IS NOT NULL AND last_message_at IS NOT NULL AND first_message_at <= last_message_at)",
            name="ck_leads_inbound_timestamps",
        ),
        MYSQL_TABLE,
    )

    id = db.Column(db.BigInteger, primary_key=True)
    phone_number = db.Column(db.String(16), nullable=False, unique=True)
    customer_name = db.Column(db.String(150))
    company_name = db.Column(db.String(150))
    description = db.Column(db.Text)
    source = db.Column(db.Enum("whatsapp", "messenger", "agent", validate_strings=True), nullable=False)
    message_count = db.Column(db.BigInteger, nullable=False, default=0)
    last_exchange_sequence = db.Column(db.BigInteger, nullable=False, default=0)
    return_count = db.Column(db.Integer, nullable=False, default=0)
    sales_status = db.Column(
        db.Enum(
            "not_contacted", "no_answer", "contacted", "interested", "follow_up", "not_interested",
            "closed_won", "closed_lost", validate_strings=True,
        ),
        nullable=False,
        default="not_contacted",
        index=True,
    )
    team_id = db.Column(db.BigInteger, db.ForeignKey("teams.id"))
    assigned_user_id = db.Column(db.BigInteger, db.ForeignKey("users.id"))
    first_message_at = db.Column(UTC_DATETIME)
    last_message_at = db.Column(UTC_DATETIME)
    creation_origin = db.Column(db.Enum("manual", "ai", validate_strings=True), nullable=False,
                               default="ai", server_default="ai")
    last_returned_at = db.Column(UTC_DATETIME)
    converted_at = db.Column(UTC_DATETIME, index=True)

    team = db.relationship("Team")
    assigned_user = db.relationship("User")
    messages = db.relationship("Message", back_populates="lead", lazy="raise", passive_deletes="all")

    @validates("phone_number")
    def normalize_phone_number(self, key, value):
        return normalize_egyptian_phone(value)

    @validates("creation_origin")
    def preserve_creation_origin(self, key, value):
        if self.creation_origin is not None and self.creation_origin != value:
            raise ValueError("Lead creation origin cannot change.")
        return value
