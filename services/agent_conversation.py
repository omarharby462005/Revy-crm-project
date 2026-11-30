from datetime import datetime, timedelta
import logging
from types import SimpleNamespace

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import Activity, AgentExchange, AgentExchangeAlias, AgentMedia, AgentMediaLink, AgentPhoneChange, AgentReceipt, Lead, Message
from services.agent_alignment import SNAPSHOT_LIMIT, TIMESTAMP_TOLERANCE, align_snapshots, snapshot_entries
from models.base import utc_storage_now
from services.agent_payload import exchange_identity, identity
from services.agent_media import remove_pruned_links
from services.agent_files import media_available
from services.lead_ingestion import RETENTION
from services.lead_service import reopen_customer
from services.notification_service import lead_created, lead_returned
from utils.permissions import workspace_lead_query
from utils.trace_logger import event


def _customer(phone, inbound, *, require_new=False):
    lookup = select(Lead).where(Lead.phone_number == phone)
    locked = lookup.with_for_update().execution_options(populate_existing=True)
    if not require_new and db.session.scalar(lookup.with_only_columns(Lead.id)) is not None:
        lead = db.session.scalar(locked)
        event("IDENTITY", "existing_customer_selected", level=logging.DEBUG, lead_id=lead.id if lead else None)
        return lead
    try:
        with db.session.begin_nested():
            lead = Lead(phone_number=phone, source="agent", first_message_at=inbound, last_message_at=inbound)
            db.session.add(lead)
            db.session.flush()
    except IntegrityError as exc:
        if require_new or exc.orig.args[0] != 1062:
            raise
        lead = db.session.scalar(locked)
        event("IDENTITY", "existing_customer_selected", level=logging.DEBUG, lead_id=lead.id if lead else None)
        return lead
    db.session.add(Activity(lead_id=lead.id, type="lead_created", occurred_at=inbound or utc_storage_now()))
    lead_created(lead)
    event("IDENTITY", "new_customer_prepared", level=logging.DEBUG, lead_id=lead.id)
    return lead


def phone_history(lead):
    return {lead.phone_number, *db.session.scalars(select(AgentPhoneChange.previous_phone).where(
        AgentPhoneChange.lead_id == lead.id,
    ).with_for_update())}


def _keys(lead, when, customer, media, phones):
    stable = exchange_identity(["lead", lead.id], when, customer, media)
    return stable, {stable, *(exchange_identity(phone, when, customer, media) for phone in phones)}


def exact_exchanges(lead, exchanges, evidence, phones):
    keysets = {key: _keys(lead, when, customer, evidence.get(key), phones)[1]
               for when, key, customer, _ in exchanges}
    keys = set().union(*keysets.values())
    known = {row.fingerprint: row for row in db.session.scalars(select(AgentExchange).where(
        AgentExchange.lead_id == lead.id, AgentExchange.fingerprint.in_(keys),
    ).with_for_update())}
    for fingerprint, row in db.session.execute(select(AgentExchangeAlias.fingerprint, AgentExchange).join(
        AgentExchange, AgentExchange.id == AgentExchangeAlias.exchange_id,
    ).where(AgentExchangeAlias.lead_id == lead.id, AgentExchange.lead_id == lead.id,
            AgentExchangeAlias.fingerprint.in_(keys)).with_for_update()):
        known.setdefault(fingerprint, row)
    results, conflict = {}, False
    for key, candidates in keysets.items():
        matched = {known[candidate].id: known[candidate] for candidate in candidates if candidate in known}
        if len(matched) > 1:
            conflict = True
        elif matched:
            results[key] = next(iter(matched.values()))
    return results, conflict


def reconcile(phone, exchanges, *, allow_alignment=True, media_evidence=None, resolved_lead=None):
    lead = resolved_lead or _customer(phone, min((item[0] for item in exchanges), default=None))
    phones = phone_history(lead)
    snapshot = snapshot_entries(exchanges)
    media_evidence = media_evidence or {}
    for item in snapshot:
        if item["key"] in media_evidence:
            item["text"] = identity(["media", media_evidence[item["key"]]])
    known, ambiguous = exact_exchanges(lead, exchanges, media_evidence, phones)
    if ambiguous:
        return lead, True, []
    stable_keys = {key: _keys(lead, when, customer, media_evidence.get(key), ())[0]
                   for when, key, customer, _ in exchanges}
    previous = db.session.scalars(select(AgentReceipt.conversation_snapshot).where(
        AgentReceipt.lead_id == lead.id, AgentReceipt.conversation_snapshot.is_not(None),
    ).order_by(AgentReceipt.id.desc()).limit(SNAPSHOT_LIMIT).with_for_update()).all() if allow_alignment else []
    aligned = align_snapshots(snapshot, previous, {key: row.id for key, row in known.items()})
    targets = {row.id: row for row in db.session.scalars(select(AgentExchange).where(
        AgentExchange.lead_id == lead.id, AgentExchange.id.in_(aligned.values()),
    ).with_for_update())}
    incoming = {key: (when, customer, identity(bot) if bot is not None else None)
                for when, key, customer, bot in exchanges}
    competition = []
    if aligned:
        windows = [AgentExchange.inbound_at.between(
            when - min(TIMESTAMP_TOLERANCE, when - datetime.min),
            when + min(TIMESTAMP_TOLERANCE, datetime.max - when),
        ) for when, _, _ in (incoming[key] for key in aligned)]
        competition = db.session.execute(select(AgentExchange.id, AgentExchange.inbound_at, AgentExchange.fingerprint)
                                         .where(AgentExchange.lead_id == lead.id, or_(*windows))
                                         .with_for_update()).all()
    for key, target in aligned.items():
        row = targets.get(target)
        when, customer, reply = incoming[key]
        if (row is None or abs(when - row.inbound_at) > TIMESTAMP_TOLERANCE
                or (row.bot_fingerprint and reply not in (None, row.bot_fingerprint))
                or any(other_id != target and abs(other_at - when) <= TIMESTAMP_TOLERANCE
                       and other_key in _keys(lead, other_at, customer, media_evidence.get(key), phones)[1]
                       for other_id, other_at, other_key in competition)):
            continue
        db.session.add(AgentExchangeAlias(lead_id=lead.id, fingerprint=stable_keys[key], exchange_id=row.id))
        known[key] = row
    legacy = {}
    for row in db.session.scalars(select(Message).where(Message.lead_id == lead.id).with_for_update()):
        legacy.setdefault(row.exchange_sequence, {})[row.sender] = row
    legacy_by_key = {(pair["lead"].sent_at, pair["lead"].content): pair["bot"].content
                     for pair in legacy.values() if "lead" in pair and "bot" in pair}
    conflict = False
    for when, key, customer_text, bot in sorted(exchanges, key=lambda item: (item[0], item[1], item[3] is not None, item[3] or "")):
        row = known.get(key)
        reply_hash = identity(bot) if bot is not None else None
        if row is None:
            row = AgentExchange(lead_id=lead.id, inbound_at=when, fingerprint=stable_keys[key], lead_text=customer_text)
            known[key] = row
            db.session.add(row)
            if (when, customer_text) in legacy_by_key and not media_evidence.get(key):
                row.bot_fingerprint = identity(legacy_by_key[when, customer_text])
                row.lead_text = None
            else:
                if lead.last_message_at is None:
                    lead.first_message_at = lead.last_message_at = when
                if when >= lead.last_message_at:
                    if when - lead.last_message_at > timedelta(days=14):
                        lead.return_count += 1
                        lead.last_returned_at = when
                        db.session.add(Activity(lead_id=lead.id, type="lead_returned", occurred_at=when,
                                                event_metadata={"team_id": lead.team_id,
                                                                "assigned_user_id": lead.assigned_user_id}))
                        lead_returned(lead, key)
                    lead.last_message_at = when
                    reopen_customer(lead, None, "agent_exchange", key)
        if reply_hash is None:
            continue
        if row.bot_fingerprint is None:
            row.bot_fingerprint, row.bot_text = reply_hash, bot
            row.lead_text = customer_text
            lead.message_count += 1
        elif row.bot_fingerprint != reply_hash:
            conflict = True
    db.session.flush()
    for completed, limit in ((True, RETENTION), (False, RETENTION)):
        predicate = AgentExchange.bot_fingerprint.is_not(None) if completed else AgentExchange.bot_fingerprint.is_(None)
        visible = AgentExchange.lead_text.is_not(None)
        ids = db.session.scalars(select(AgentExchange.id).where(
            AgentExchange.lead_id == lead.id, predicate, visible,
        ).order_by(AgentExchange.inbound_at.desc(), AgentExchange.id.desc()).limit(limit).with_for_update()).all()
        db.session.execute(update(AgentExchange).where(
            AgentExchange.lead_id == lead.id, predicate, visible, AgentExchange.id.not_in(ids),
        ).values(lead_text=None, bot_text=None))
    remove_pruned_links(lead.id)
    return lead, conflict, [item | {"id": known[item["key"]].id} for item in snapshot]


def profile_conversation(actor, lead, legacy):
    if not db.session.scalar(workspace_lead_query(actor).where(Lead.id == lead.id).with_only_columns(Lead.id)):
        return []
    pairs = {}
    for message in legacy:
        pairs.setdefault(message.exchange_sequence, []).append(message)
    complete = [(next(row.sent_at for row in pair if row.sender == "lead"), pair) for pair in pairs.values()]
    pending = []
    rows = db.session.scalars(select(AgentExchange).where(
        AgentExchange.lead_id == lead.id, AgentExchange.lead_text.is_not(None),
    ).order_by(AgentExchange.inbound_at, AgentExchange.id)).all()
    attachments = {}
    for exchange_id, media in db.session.execute(
        select(AgentMediaLink.exchange_id, AgentMedia).join(AgentMedia, AgentMedia.id == AgentMediaLink.media_id)
        .where(AgentMedia.lead_id == lead.id, AgentMediaLink.exchange_id.in_([row.id for row in rows]))
        .order_by(AgentMedia.id)
    ):
        media.available = media_available(media)
        attachments.setdefault(exchange_id, []).append(media)
    for row in rows:
        customer = SimpleNamespace(sender="lead", content=row.lead_text, sent_at=row.inbound_at,
                                   source="agent", pending=row.bot_fingerprint is None,
                                   attachments=attachments.get(row.id, ()))
        if row.bot_fingerprint is None:
            pending.append((row.inbound_at, [customer]))
        else:
            reply = SimpleNamespace(sender="bot", content=row.bot_text, sent_at=None, source="agent")
            complete.append((row.inbound_at, [customer, reply]))
    selected = sorted(complete, key=lambda pair: pair[0])[-RETENTION:] + pending
    return [message for _, pair in sorted(selected, key=lambda pair: pair[0]) for message in pair]
