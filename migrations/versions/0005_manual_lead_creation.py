"""Record lead creation origin and allow manual leads without inbound activity."""

from alembic import op
from sqlalchemy import inspect


revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    inspector = inspect(op.get_bind())
    columns = {column["name"]: column for column in inspector.get_columns("leads")}
    checks = {item["name"] for item in inspector.get_check_constraints("leads")}
    nullable = [columns[key]["nullable"] for key in ("first_message_at", "last_message_at")]
    origin = columns.get("creation_origin")
    if origin or any(nullable) or "ck_leads_inbound_pair" in checks:
        if (origin and not origin["nullable"] and origin["type"].enums == ["manual", "ai"]
                and all(nullable) and "ck_leads_inbound_pair" in checks):
            # MySQL committed the complete ALTER before Alembic could stamp the revision.
            return
        raise RuntimeError("Unexpected partial lead schema. Recover from the verified backup.")
    # One atomic MySQL DDL statement. Existing rows receive the AI origin.
    op.execute("""
        ALTER TABLE leads
          ADD COLUMN creation_origin ENUM('manual', 'ai') NOT NULL DEFAULT 'ai',
          MODIFY COLUMN first_message_at DATETIME(6) NULL,
          MODIFY COLUMN last_message_at DATETIME(6) NULL,
          ADD CONSTRAINT ck_leads_inbound_pair CHECK (
            (creation_origin = 'manual' AND first_message_at IS NULL AND last_message_at IS NULL)
            OR (first_message_at IS NOT NULL AND last_message_at IS NOT NULL
                AND first_message_at <= last_message_at)
          )
    """)


def downgrade():
    raise NotImplementedError("Restore the verified 0004 backup into an isolated schema. "
                              "Downgrading would discard lead origin or require fabricated timestamps.")
