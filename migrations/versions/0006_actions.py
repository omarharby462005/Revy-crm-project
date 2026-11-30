"""Extend bookings for Actions and add customer profile fields."""

from alembic import op
from sqlalchemy import inspect


revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def _columns(table):
    return {column["name"]: column for column in inspect(op.get_bind()).get_columns(table)}


def upgrade():
    names = {"customer_name", "company_name"}
    present = names & _columns("leads").keys()
    if not present:
        op.execute("ALTER TABLE leads ADD customer_name VARCHAR(150), ADD company_name VARCHAR(150)")
    elif present != names:
        raise RuntimeError("Unexpected partial customer profile schema")

    columns = _columns("bookings")
    added = {"mode", "reporting_classification", "human_request_key"}
    legacy = ["call", "meeting"]
    if columns["type"]["type"].enums == legacy and not (added & columns.keys()):
        op.execute("""
            ALTER TABLE bookings
              MODIFY type ENUM('call','meeting','message','other') NOT NULL,
              ADD mode ENUM('scheduled','recorded') NOT NULL DEFAULT 'scheduled',
              ADD reporting_classification ENUM('whatsapp','messenger','demo'),
              ADD human_request_key VARCHAR(32),
              ADD UNIQUE (human_request_key)
        """)
    elif columns["type"]["type"].enums != legacy + ["message", "other"] or not added <= columns.keys():
        raise RuntimeError("Unexpected partial Actions schema")

    kinds = _columns("notifications")["type"]["type"].enums
    expected = ["unclaimed_lead", "unclaimed_booking", "assignment", "reassignment", "lead_returned",
                "closed_lead_returned", "assigned_ai_booking", "booking_rescheduled", "booking_cancelled",
                "booking_reminder", "task_assigned", "task_overdue", "action_overdue", "customer_reopened"]
    if kinds == expected[:-2]:
        enum = ",".join(f"'{kind}'" for kind in expected)
        op.execute(f"ALTER TABLE notifications MODIFY type ENUM({enum}) NOT NULL")
    elif kinds != expected:
        raise RuntimeError("Unexpected notification types")


def downgrade():
    raise NotImplementedError("Recover from the verified 0005 backup in an isolated database.")
