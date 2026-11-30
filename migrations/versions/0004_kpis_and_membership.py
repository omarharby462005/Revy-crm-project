"""Add KPI definitions, periods and verified organizational history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import DATETIME

from utils.datetime_utils import to_utc_storage, utc_now


revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    options = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}
    stamp = DATETIME(fsp=6)
    number = sa.Numeric(24, 9)
    op.create_table(
        "kpis",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("description", sa.Text),
        sa.Column("measurement_type", sa.Enum("automatic", "manual"), nullable=False),
        sa.Column("metric_key", sa.String(64)),
        sa.Column("target_value", number, nullable=False),
        sa.Column("comparison_operator", sa.Enum("gte", "lte"), nullable=False),
        sa.Column("unit", sa.String(24), nullable=False),
        sa.Column("team_id", sa.BigInteger, sa.ForeignKey("teams.id")),
        sa.Column("user_id", sa.BigInteger, sa.ForeignKey("users.id")),
        sa.Column("start_at", stamp, nullable=False),
        sa.Column("period_type", sa.Enum("weekly", "monthly", "custom"), nullable=False),
        sa.Column("period_length", sa.Integer, nullable=False),
        sa.Column("is_recurring", sa.Boolean, nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False),
        sa.Column("ended_at", stamp),
        sa.Column("created_by", sa.BigInteger, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", stamp, nullable=False),
        sa.Column("updated_at", stamp, nullable=False),
        sa.CheckConstraint("(team_id IS NULL) <> (user_id IS NULL)", name="ck_kpis_recipient"),
        sa.CheckConstraint("period_length > 0 AND target_value >= 0", name="ck_kpis_values"),
        **options,
    )
    op.create_index("ix_kpis_team_id", "kpis", ["team_id"])
    op.create_index("ix_kpis_user_id", "kpis", ["user_id"])
    op.create_table(
        "kpi_periods",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("kpi_id", sa.BigInteger, sa.ForeignKey("kpis.id", ondelete="CASCADE"), nullable=False),
        sa.Column("period_start", stamp, nullable=False),
        sa.Column("period_end", stamp, nullable=False),
        sa.Column("target_value", number, nullable=False),
        sa.Column("metric_configuration", sa.JSON, nullable=False),
        sa.Column("measurement_evidence", sa.JSON),
        sa.Column("actual_value", number),
        sa.Column("finalized_at", stamp),
        sa.Column("created_at", stamp, nullable=False),
        sa.Column("updated_at", stamp, nullable=False),
        sa.UniqueConstraint("kpi_id", "period_start", name="uq_kpi_period_start"),
        sa.CheckConstraint("period_start < period_end", name="ck_kpi_period_bounds"),
        **options,
    )
    op.create_table(
        "team_membership_history",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("user_id", sa.BigInteger, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("team_id", sa.BigInteger, sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("role", sa.Enum("manager", "salesperson"), nullable=False),
        sa.Column("started_at", stamp, nullable=False),
        sa.Column("ended_at", stamp),
        sa.Column("changed_by", sa.BigInteger, sa.ForeignKey("users.id")),
        sa.Column("created_at", stamp, nullable=False),
        sa.Column("open_membership", sa.Integer, sa.Computed("IF(ended_at IS NULL, 1, NULL)", persisted=True)),
        sa.UniqueConstraint("user_id", "open_membership", name="uq_membership_open"),
        sa.CheckConstraint("ended_at IS NULL OR started_at <= ended_at", name="ck_membership_bounds"),
        **options,
    )
    op.create_index("ix_membership_user_time", "team_membership_history", ["user_id", "started_at", "ended_at"])
    op.create_index("ix_membership_team_role_time", "team_membership_history",
                    ["team_id", "role", "started_at", "ended_at"])
    now = to_utc_storage(utc_now())
    op.get_bind().execute(sa.text("""
        INSERT INTO team_membership_history (user_id, team_id, role, started_at, created_at)
        SELECT u.id, t.id, u.role, :now, :now
        FROM users u JOIN teams t ON t.id = u.team_id
        WHERE u.is_active AND t.is_active
          AND (u.role = 'salesperson' OR (u.role = 'manager' AND t.manager_id = u.id))
    """), {"now": now})


def downgrade():
    raise NotImplementedError("Restore the verified 0003 backup into an isolated schema.")
