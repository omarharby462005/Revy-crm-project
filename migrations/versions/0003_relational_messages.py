"""Replace verified retained exchanges with relational messages."""
import json
import re
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import DATETIME
from utils.datetime_utils import to_utc_storage, utc_now


revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _expected(connection):
    expected = []
    rows = connection.execute(sa.text(
        "SELECT id, chat_history, message_count, last_exchange_sequence FROM leads ORDER BY id"
    ))
    for lead_id, raw, count, watermark in rows:
        try:
            pairs = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if (
                not isinstance(pairs, list) or count < 0 or watermark < count
                or len(pairs) != min(count, 10)
                or (not count and watermark)
            ):
                raise ValueError
            previous = None
            for offset, pair in enumerate(pairs, watermark - len(pairs) + 1):
                if not isinstance(pair, dict) or set(pair) != {
                    "sequence", "timestamp", "source", "user_message", "agent_reply",
                }:
                    raise ValueError
                number = pair["sequence"]
                source = pair["source"]
                if not _TIMESTAMP.fullmatch(pair["timestamp"]):
                    raise ValueError
                sent_at = datetime.fromisoformat(pair["timestamp"])
                if (
                    type(number) is not int or number != offset or number < 1
                    or source not in ("whatsapp", "messenger") or sent_at.utcoffset() is None
                ):
                    raise ValueError
                sent_at = sent_at.astimezone(UTC).replace(tzinfo=None)
                if sent_at.year < 1000 or (previous is not None and sent_at < previous):
                    raise ValueError
                previous = sent_at
                for sender, key in (("lead", "user_message"), ("bot", "agent_reply")):
                    content = pair[key]
                    if not isinstance(content, str) or not content.strip() or len(content.encode("utf-8")) > 65535:
                        raise ValueError
                    expected.append((lead_id, number, sender, content, source, sent_at))
        except (KeyError, ValueError, TypeError, OverflowError):
            raise RuntimeError(f"Unsafe legacy exchange history for lead {lead_id}. Original JSON retained.") from None
    return expected


def upgrade():
    connection = op.get_bind()
    expected = _expected(connection)
    if not sa.inspect(connection).has_table("messages"):
        op.create_table(
            "messages",
            sa.Column("id", sa.BigInteger(), primary_key=True),
            sa.Column("lead_id", sa.BigInteger(), sa.ForeignKey("leads.id"), nullable=False),
            sa.Column("exchange_sequence", sa.BigInteger(), nullable=False),
            sa.Column("sender", sa.Enum("lead", "bot"), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("source", sa.Enum("whatsapp", "messenger"), nullable=False),
            sa.Column("sent_at", DATETIME(fsp=6), nullable=False),
            sa.Column("created_at", DATETIME(fsp=6), nullable=False),
            sa.UniqueConstraint("lead_id", "exchange_sequence", "sender", name="uq_messages_exchange_sender"),
            mysql_engine="InnoDB",
            mysql_charset="utf8mb4",
        )

    def actual():
        return [tuple(row) for row in connection.execute(sa.text(
            "SELECT lead_id, exchange_sequence, sender, content, source, sent_at FROM messages "
            "ORDER BY lead_id, exchange_sequence, FIELD(sender, 'lead', 'bot')"
        ))]

    existing = actual()
    if not existing and expected:
        insert = sa.text(
            "INSERT INTO messages (lead_id, exchange_sequence, sender, content, source, sent_at, created_at) "
            "VALUES (:lead_id, :sequence, :sender, :content, :source, :sent_at, :created_at)"
        )
        now = to_utc_storage(utc_now())
        keys = ("lead_id", "sequence", "sender", "content", "source", "sent_at", "created_at")
        for offset in range(0, len(expected), 500):
            connection.execute(insert, [dict(zip(keys, (*row, now))) for row in expected[offset:offset + 500]])
    if actual() != expected:
        raise RuntimeError("Message backfill did not match legacy history. Original JSON retained.")
    # This DDL commits the verified insert on MySQL. Quiesce writers for the entire upgrade.
    op.drop_column("leads", "chat_history")


def downgrade():
    raise NotImplementedError("Restore the verified 0002 backup to recover legacy conversation storage.")
