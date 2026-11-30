"""Store independent employee language preferences."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("users")
    if not any(column["name"] == "language" for column in columns):
        op.add_column("users", sa.Column("language", sa.String(2), nullable=False, server_default="en"))


def downgrade():
    raise NotImplementedError("Restore the verified 0010 backup into a separate database.")
