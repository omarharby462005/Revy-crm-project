"""Store action proposals independently of effective bookings."""

import sqlalchemy as sa
from sqlalchemy.dialects.mysql import DATETIME
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    if "action_approvals" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "action_approvals",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("lead_id", sa.BigInteger(), sa.ForeignKey("leads.id"), nullable=False),
        sa.Column("booking_id", sa.BigInteger(), sa.ForeignKey("bookings.id")),
        sa.Column("pending_booking_id", sa.BigInteger(), sa.ForeignKey("bookings.id"), unique=True),
        sa.Column("requester_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("submitted_team_id", sa.BigInteger(), sa.ForeignKey("teams.id")),
        sa.Column("request_key", sa.String(32), nullable=False, unique=True),
        sa.Column("operation", sa.String(20), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("proposal", sa.JSON(), nullable=False),
        sa.Column("original", sa.JSON()),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("submitted_at", DATETIME(fsp=6), nullable=False),
        sa.Column("decisions", sa.JSON(), nullable=False),
        sa.Index("ix_action_approvals_lead_id", "lead_id"),
        sa.Index("ix_action_approvals_booking_id", "booking_id"),
        sa.Index("ix_action_approvals_requester_id", "requester_id"),
        sa.Index("ix_action_approvals_state", "state"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4",
    )


def downgrade():
    raise NotImplementedError("Restore the verified pre-Phase-14 backup into a separate database.")
