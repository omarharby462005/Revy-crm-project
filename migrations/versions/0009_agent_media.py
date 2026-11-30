"""Add attachment metadata, exchange links, and private receipt spool references."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import DATETIME

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    options = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}
    tables = set(inspector.get_table_names())
    if "payload_file" not in {column["name"] for column in inspector.get_columns("agent_receipts")}:
        op.add_column("agent_receipts", sa.Column("payload_file", sa.String(64)))
    if "agent_media" not in tables:
        op.create_table(
            "agent_media",
            sa.Column("id", sa.BigInteger(), primary_key=True),
            sa.Column("lead_id", sa.BigInteger(), sa.ForeignKey("leads.id"), nullable=False),
            sa.Column("media_id", sa.String(64, collation="utf8mb4_bin"), nullable=False),
            sa.Column("kind", sa.Enum("image", "audio"), nullable=False),
            sa.Column("filename", sa.String(120)), sa.Column("mime_type", sa.String(64)),
            sa.Column("checksum", sa.String(64)), sa.Column("size", sa.Integer()),
            sa.Column("created_at", DATETIME(fsp=6), nullable=False),
            sa.UniqueConstraint("lead_id", "media_id", name="uq_agent_media_customer_id"),
            sa.Index("ix_agent_media_checksum", "checksum"), **options,
        )
    if "agent_media_links" not in tables:
        op.create_table(
            "agent_media_links",
            sa.Column("exchange_id", sa.BigInteger(), sa.ForeignKey("agent_exchanges.id"), primary_key=True),
            sa.Column("media_id", sa.BigInteger(), sa.ForeignKey("agent_media.id"), primary_key=True),
            sa.Index("ix_agent_media_links_media_id", "media_id"), **options,
        )


def downgrade():
    raise NotImplementedError("Restore the verified 0008 database and private volume together.")
