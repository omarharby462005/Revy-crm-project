"""Add durable agent receipts and reconciliation without rewriting customer history."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import DATETIME, MEDIUMBLOB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"]: column for column in inspector.get_columns("leads")}
    sources = columns["source"]["type"].enums
    checks = {row["name"]: row["sqltext"] for row in inspector.get_check_constraints("leads")}
    if sources == ["whatsapp", "messenger"] and "ck_leads_inbound_pair" in checks:
        op.execute("""
            ALTER TABLE leads
              DROP CHECK ck_leads_inbound_pair,
              MODIFY source ENUM('whatsapp','messenger','agent') NOT NULL,
              ADD CONSTRAINT ck_leads_inbound_pair CHECK (
                ((creation_origin = 'manual' OR source = 'agent')
                    AND first_message_at IS NULL AND last_message_at IS NULL)
                OR (first_message_at IS NOT NULL AND last_message_at IS NOT NULL
                    AND first_message_at <= last_message_at)
              )
        """)
    elif sources != ["whatsapp", "messenger", "agent"] or "agent" not in checks.get("ck_leads_inbound_pair", ""):
        raise RuntimeError("Unexpected customer schema. Review the verified 0006 backup.")
    tables = set(inspector.get_table_names())
    if "agent_exchanges" not in tables:
        op.create_table(
            "agent_exchanges",
            sa.Column("id", sa.BigInteger(), primary_key=True),
            sa.Column("lead_id", sa.BigInteger(), sa.ForeignKey("leads.id"), nullable=False),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("inbound_at", DATETIME(fsp=6), nullable=False),
            sa.Column("bot_fingerprint", sa.String(64)),
            sa.Column("lead_text", sa.Text()), sa.Column("bot_text", sa.Text()),
            sa.UniqueConstraint("lead_id", "fingerprint", name="uq_agent_exchange_fingerprint"),
            sa.Index("ix_agent_exchanges_lead_inbound", "lead_id", "inbound_at", "id"),
            mysql_engine="InnoDB", mysql_charset="utf8mb4",
        )
    if "agent_receipts" not in tables:
        op.create_table(
            "agent_receipts",
            sa.Column("id", sa.BigInteger(), primary_key=True),
            sa.Column("fingerprint", sa.String(64), nullable=False, unique=True),
            sa.Column("payload", MEDIUMBLOB()),
            sa.Column("state", sa.Enum("pending", "processed", "partial", "failed"), nullable=False),
            sa.Column("received_at", DATETIME(fsp=6), nullable=False),
            sa.Column("processed_at", DATETIME(fsp=6)),
            sa.Column("error_code", sa.String(64)),
            sa.Column("lead_id", sa.BigInteger(), sa.ForeignKey("leads.id")),
            sa.Column("booking_id", sa.BigInteger(), sa.ForeignKey("bookings.id")),
            sa.Column("booking_context", sa.Text()),
            sa.Index("ix_agent_receipts_state_id", "state", "id"),
            sa.Index("ix_agent_receipts_lead_id", "lead_id", "id"),
            mysql_engine="InnoDB", mysql_charset="utf8mb4",
        )


def downgrade():
    raise NotImplementedError("Restore the verified 0006 backup in an isolated database.")
