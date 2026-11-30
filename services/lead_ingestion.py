import re
from datetime import datetime, timedelta

from sqlalchemy import case, delete, select
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import Activity, Lead, Message
from services.notification_service import lead_created, lead_returned
from services.lead_service import MANUAL_SOURCES, reopen_customer
from utils.datetime_utils import to_utc_storage
from utils.phone_utils import normalize_egyptian_phone


RETENTION = 10
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class ExchangeError(ValueError):
    pass


def _exchange(payload):
    try:
        phone = normalize_egyptian_phone(payload["phone_number"])
        sequence, source, messages = payload["exchange_sequence"], payload["source"], payload["messages"]
        if type(sequence) is not int or not 1 <= sequence < 2**63 or source not in MANUAL_SOURCES:
            raise ValueError
        if not isinstance(messages, list) or len(messages) != 2:
            raise ValueError
        pair = {}
        for message in messages:
            sender, content = message["sender"], message["content"]
            if sender not in ("lead", "bot") or sender in pair:
                raise ValueError
            if not isinstance(content, str) or not content.strip() or len(content.encode("utf-8")) > 65535:
                raise ValueError
            raw_timestamp = message["timestamp"]
            if not _TIMESTAMP.fullmatch(raw_timestamp):
                raise ValueError
            timestamp = to_utc_storage(datetime.fromisoformat(raw_timestamp))
            if timestamp.year < 1000:
                raise ValueError
            pair[sender] = (content, timestamp)
        if pair["bot"][1] < pair["lead"][1]:
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        raise ExchangeError("Invalid completed exchange.") from None
    return phone, sequence, source, pair


def ingest_exchange(payload):
    """Accept one completed exchange in the caller's transaction. Returns (lead, accepted)."""
    phone, sequence, source, pair = _exchange(payload)
    inbound = pair["lead"][1]
    query = select(Lead).where(Lead.phone_number == phone)
    created = False
    if sequence == 1 and db.session.scalar(select(Lead.id).where(Lead.phone_number == phone)) is None:
        try:
            with db.session.begin_nested():
                lead = Lead(phone_number=phone, source=source, first_message_at=inbound, last_message_at=inbound)
                db.session.add(lead)
                db.session.flush()
            created = True
        except IntegrityError as exc:
            if exc.orig.args[0] != 1062:
                raise
    if not created:
        lead = db.session.scalar(query.with_for_update().execution_options(populate_existing=True))
        if lead is None:
            raise ExchangeError("The first exchange must have sequence 1.")

    scoped = select(Message).where(Message.lead_id == lead.id)
    if sequence <= lead.last_exchange_sequence:
        retained = db.session.scalars(
            scoped.where(Message.exchange_sequence == sequence).with_for_update()
        ).all()
        if not retained and sequence <= lead.last_exchange_sequence - RETENTION:
            return lead, False
        actual = {item.sender: (item.content, item.sent_at, item.source) for item in retained}
        if actual != {sender: (*value, source) for sender, value in pair.items()}:
            raise ExchangeError("The retained exchange conflicts with this retry.")
        return lead, False
    if sequence != lead.last_exchange_sequence + 1 or (lead.last_message_at is not None and inbound < lead.last_message_at):
        raise ExchangeError("Exchange sequence gap or out-of-order inbound timestamp.")

    if created:
        db.session.add(Activity(lead_id=lead.id, type="lead_created", occurred_at=inbound))
        lead_created(lead)
    elif lead.last_message_at is None:
        lead.first_message_at = inbound
    elif inbound - lead.last_message_at > timedelta(days=14):
        lead.return_count += 1
        lead.last_returned_at = inbound
        db.session.add(Activity(lead_id=lead.id, type="lead_returned", occurred_at=inbound,
                                event_metadata={"team_id": lead.team_id, "assigned_user_id": lead.assigned_user_id}))
        lead_returned(lead, sequence)
    for sender in ("lead", "bot"):
        content, sent_at = pair[sender]
        db.session.add(Message(lead_id=lead.id, exchange_sequence=sequence, sender=sender,
                               content=content, source=source, sent_at=sent_at))
    lead.message_count += 1
    lead.last_exchange_sequence = sequence
    lead.last_message_at = inbound
    reopen_customer(lead, None, "ai_exchange", sequence)
    if sequence > RETENTION:
        db.session.execute(delete(Message).where(Message.lead_id == lead.id,
                                                 Message.exchange_sequence <= sequence - RETENTION))
    db.session.flush()
    return lead, True


def conversation_order():
    return Message.exchange_sequence, case((Message.sender == "lead", 0), else_=1)
