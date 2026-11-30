"""Add a dedicated session version to user accounts."""

import sqlalchemy as sa
from alembic import op


revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "users",
        sa.Column("session_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
    )


def downgrade():
    raise NotImplementedError("Downgrading would discard account session versions.")
