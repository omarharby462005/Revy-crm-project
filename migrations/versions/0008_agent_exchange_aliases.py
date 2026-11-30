"""Store redacted snapshot evidence and durable agent exchange aliases."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if "conversation_snapshot" not in {row["name"] for row in inspector.get_columns("agent_receipts")}:
        op.add_column("agent_receipts", sa.Column("conversation_snapshot", sa.JSON()))
    if "agent_exchange_aliases" not in inspector.get_table_names():
        op.create_table(
            "agent_exchange_aliases",
            sa.Column("lead_id", sa.BigInteger(), sa.ForeignKey("leads.id"), primary_key=True),
            sa.Column("fingerprint", sa.String(64), primary_key=True),
            sa.Column("exchange_id", sa.BigInteger(), sa.ForeignKey("agent_exchanges.id"), nullable=False),
            sa.Index("ix_agent_exchange_aliases_exchange_id", "exchange_id"),
            mysql_engine="InnoDB", mysql_charset="utf8mb4",
        )


def downgrade():
    raise NotImplementedError("Restore the verified 0007 backup in an isolated database.")
