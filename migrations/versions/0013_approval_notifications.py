"""Allow approval workflow notifications."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import ENUM

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("notifications")
    current = next(column["type"] for column in columns if column["name"] == "type")
    if "action_approval" not in current.enums:
        op.alter_column("notifications", "type", existing_type=current,
                        type_=ENUM(*current.enums, "action_approval"), existing_nullable=False)


def downgrade():
    raise NotImplementedError("Restore the verified pre-Phase-14 backup into a separate database.")
