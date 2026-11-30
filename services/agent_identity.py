from datetime import timedelta
import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import AgentIdentity, AgentPhoneChange, Lead
from services.agent_alignment import TIMESTAMP_TOLERANCE
from services.agent_conversation import _customer, exact_exchanges, phone_history
from services.agent_payload import identity
from utils.trace_logger import event


class IdentityError(ValueError):
    def __init__(self, code, lead_id=None):
        super().__init__(code)
        self.lead_id = lead_id


def _phone_owner(phone):
    return db.session.scalar(select(Lead.id).where(Lead.phone_number == phone).with_for_update())


def _identity(key):
    return db.session.get(AgentIdentity, key, with_for_update=True)


def resolve_identity(key, phone, exchanges, evidence, received_at, *, allow_change):
    mapping = _identity(key) if db.session.get(AgentIdentity, key) is not None else None
    if mapping is None:
        existing = db.session.scalar(select(Lead.id).where(Lead.phone_number == phone))
        if existing is not None:
            # Recheck after waiting for a concurrent customer and mapping creation.
            lead = db.session.get(Lead, existing, with_for_update=True)
            current = _identity(key)
            if current is None:
                raise IdentityError("identity_unverified", lead.id)
            mapping = current
        else:
            try:
                with db.session.begin_nested():
                    lead = _customer(phone, min((item[0] for item in exchanges), default=None), require_new=True)
                    db.session.add(AgentIdentity(conversation_id=key, lead_id=lead.id))
                    db.session.flush()
                    return lead
            except IntegrityError as exc:
                if exc.orig.args[0] != 1062:
                    raise
                mapping = _identity(key)
                if mapping is None:
                    raise IdentityError("identity_unverified", _phone_owner(phone)) from None
    lead = db.session.get(Lead, mapping.lead_id, with_for_update=True, populate_existing=True)
    if lead.phone_number == phone:
        return lead
    owner = _phone_owner(phone)
    if owner is not None and owner != lead.id:
        raise IdentityError("identity_conflict", lead.id)
    previous = phone_history(lead)
    if (not allow_change or phone in previous
            or not _fresh(lead, exchanges, evidence, previous, received_at)):
        raise IdentityError("phone_change_unverified", lead.id)
    try:
        with db.session.begin_nested():
            db.session.add(AgentPhoneChange(lead_id=lead.id, previous_phone=lead.phone_number,
                                            new_phone=phone, origin="agent_conversation"))
            lead.phone_number = phone
            db.session.flush()
    except IntegrityError as exc:
        if exc.orig.args[0] != 1062:
            raise
        raise IdentityError("identity_conflict", lead.id) from None
    event("IDENTITY", "phone_change_accepted", level=logging.DEBUG, lead_id=lead.id)
    return lead


def _fresh(lead, exchanges, evidence, phones, received_at):
    watermark = lead.last_message_at
    if watermark is None:
        return False
    known, conflict = exact_exchanges(lead, exchanges, evidence, phones)
    if conflict or any(
        key in known and bot is not None and known[key].bot_fingerprint not in (None, identity(bot))
        for _, key, _, bot in exchanges
    ):
        return False
    # Require continuity at the current watermark plus a genuinely new inbound
    # past the existing drift tolerance. Replies and attachments alone are not evidence.
    anchored = any(when == watermark and key in known and known[key].inbound_at == watermark
                   for when, key, _, _ in exchanges)
    if not anchored:
        return False
    earliest = received_at - timedelta(minutes=15)
    latest = received_at + timedelta(minutes=2)
    return any(
        when - watermark > TIMESTAMP_TOLERANCE and earliest <= when <= latest
        and key not in known and customer.strip()
        for when, key, customer, _ in exchanges
    )


def verify_identity(key, phone, lead_id):
    lead = db.session.get(Lead, lead_id, with_for_update=True, populate_existing=True)
    mapping = _identity(key)
    if lead is None or lead.phone_number != phone or (mapping and mapping.lead_id != lead_id):
        raise IdentityError("identity_conflict", lead_id)
    if mapping is None:
        db.session.add(AgentIdentity(conversation_id=key, lead_id=lead_id))
    db.session.flush()
