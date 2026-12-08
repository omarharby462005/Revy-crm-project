"""Allow customer closure notifications."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import ENUM

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("notifications")
    current = next(column["type"] for column in columns if column["name"] == "type")
    if "customer_closed" not in current.enums:
        op.alter_column("notifications", "type", existing_type=current,
                        type_=ENUM(*current.enums, "customer_closed"), existing_nullable=False)


def downgrade():
    raise NotImplementedError("Restore the verified pre-0015 backup into a separate database.")
