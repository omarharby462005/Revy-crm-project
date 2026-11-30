"""Allow an acquisition platform before the first inbound exchange."""

from alembic import op


revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE leads "
        "ADD CONSTRAINT ck_leads_inbound_timestamps CHECK ("
        "(first_message_at IS NULL AND last_message_at IS NULL) OR "
        "(first_message_at IS NOT NULL AND last_message_at IS NOT NULL AND first_message_at <= last_message_at)"
        "), ALTER CHECK ck_leads_inbound_pair NOT ENFORCED"
    )


def downgrade():
    raise NotImplementedError("The prior check can reject AI leads with a known platform and no inbound exchange.")
