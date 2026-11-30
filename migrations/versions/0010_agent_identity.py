"""Add verified external conversation identities and audited phone changes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import DATETIME, VARBINARY

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    options = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}
    if "agent_identities" not in tables:
        op.create_table(
            "agent_identities", sa.Column("conversation_id", VARBINARY(255), primary_key=True),
            sa.Column("lead_id", sa.BigInteger(), sa.ForeignKey("leads.id"), nullable=False),
            sa.Index("ix_agent_identities_lead_id", "lead_id"), **options,
        )
    if "agent_phone_changes" not in tables:
        op.create_table(
            "agent_phone_changes", sa.Column("id", sa.BigInteger(), primary_key=True),
            sa.Column("lead_id", sa.BigInteger(), sa.ForeignKey("leads.id"), nullable=False),
            sa.Column("previous_phone", sa.String(24), nullable=False),
            sa.Column("new_phone", sa.String(24), nullable=False),
            sa.Column("changed_at", DATETIME(fsp=6), nullable=False),
            sa.Column("origin", sa.String(30), nullable=False),
            sa.Index("ix_agent_phone_changes_lead_id", "lead_id"), **options,
        )


def downgrade():
    raise NotImplementedError("Restore the verified 0009 database and private media volume together.")
