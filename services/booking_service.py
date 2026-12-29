import hashlib
import json
import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from extensions import db
from services.notification_service import booking_changed, booking_created
from models import Activity, Booking, Lead
from models.base import utc_storage_now
from services.activity_service import validate_description
from services.lead_service import (
    LeadAccessError, LeadChangeError, _audit, _locked, change_ownership, has_eligible_ownership,
    lock_lead_for_edit, reopen_customer,
)
from utils.datetime_utils import ACTION_OVERDUE_AFTER, cairo_wall_time, from_utc_storage, to_utc_storage
from utils.permissions import can_mutate_locked_booking, scoped_query
from utils.phone_utils import normalize_egyptian_phone


AI_TYPES = ("call", "meeting")
TYPES = (*AI_TYPES, "message", "other")
CLASSIFICATIONS = {"message": ("whatsapp", "messenger"), "other": ("demo",)}


def is_overdue(booking, now):
    return booking.status == "scheduled" and booking.start_at <= now - ACTION_OVERDUE_AFTER

SOURCES = {"ai_agent": "AI Agent", "manual": "Manual"}
STATUSES = {"scheduled": "Scheduled", "completed": "Completed", "cancelled": "Cancelled",
            "no_show": "No Show"}
ACTIONS = {"description": "Edit description", "reschedule": "Reschedule", "cancelled": "Cancel action", "completed": "Mark completed",
           "no_show": "Mark no show"}


class BookingOwnerError(LeadChangeError):
    """Retry the original event after an administrator corrects ownership."""


def _storage_start(value, *, local=False):
    pattern = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    pattern += r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    if not local:
        pattern += r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
    try:
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError
        if not local and value.endswith("-00:00"):
            raise ValueError
        parsed = datetime.fromisoformat(value)
        start = to_utc_storage(cairo_wall_time(parsed) if local else parsed)
        if start.year < 1000:
            raise ValueError
    except (ValueError, OverflowError):
        raise LeadChangeError(
            "Enter a valid, unambiguous Cairo date and start time." if local else
            "Enter a valid appointment timestamp with a UTC offset."
        ) from None
    return start


def _future_start(value):
    start = _storage_start(value, local=True)
    if start <= utc_storage_now():
        raise LeadChangeError("Select a future appointment start time.")
    return start


def _fields(kind, description):
    if kind not in TYPES or not isinstance(description, str):
        raise LeadChangeError("Enter a valid booking type and description.")
    return validate_description(description)


def _new_booking(lead, actor, kind, start, description, external_id=None, *,
                 mode="scheduled", classification=None, request_key=None, fingerprint=None, outcome=None,
                 approval=None):
    source = "ai_agent" if external_id is not None else "manual"
    booking = Booking(lead_id=lead.id, assigned_user_id=lead.assigned_user_id,
                      created_by=actor.id if actor else None, external_booking_id=external_id,
                      type=kind, start_at=start, description=description, source=source, mode=mode,
                      reporting_classification=classification, human_request_key=request_key, outcome=outcome,
                      status="completed" if mode == "recorded" else "scheduled",
                      completed_at=utc_storage_now() if mode == "recorded" else None)
    db.session.add(booking)
    db.session.flush()
    _audit(lead, actor, "booking_created", {
        "booking_id": booking.id, "start_at": start.isoformat(), "type": kind,
        "description": description, "source": source, "assigned_user_id": booking.assigned_user_id,
        "mode": mode, "reporting_classification": classification, "request_fingerprint": fingerprint,
        "outcome": outcome,
        **({"approval": approval} if approval else {}),
    })
    if lead.converted_at is None:
        lead.converted_at = utc_storage_now()
        _audit(lead, actor, "lead_converted", {"booking_id": booking.id, "source": source,
                                               "converted_at": lead.converted_at.isoformat()})
    db.session.flush()
    reopen_customer(lead, actor, "ai_booking" if actor is None else "human_action", booking.id)
    if mode == "scheduled":
        booking_created(booking, lead, actor.id if actor else None)
    return booking


def create_manual_booking(actor_id, lead_id, kind, value, description="", *, approval_note="", request_key=None):
    description = _fields(kind, description)
    actor, lead = lock_lead_for_edit(actor_id, lead_id)
    _require_eligible_owner(lead)
    start = _future_start(value)
    if actor.role == "salesperson":
        from services.action_approval import submit

        return submit("schedule", actor, lead, proposal={
            "kind": kind, "start_at": start.isoformat(), "description": description, "mode": "scheduled",
            "classification": None, "outcome": "",
        }, note=approval_note, key=request_key)
    return _new_booking(lead, actor, kind, start, description)


def create_human_action(actor_id, lead_id, kind, value, description="", *, mode="scheduled",
                        classification=None, request_key, outcome="", approval_note="", replace_id=None):
    description = _fields(kind, description)
    classification = classification or None
    if mode not in ("scheduled", "recorded") or (
        classification is not None and classification not in CLASSIFICATIONS.get(kind, ())
    ):
        raise LeadChangeError("Select a valid action mode and classification.")
    if not isinstance(request_key, str) or not re.fullmatch(r"[a-f0-9]{32}", request_key):
        raise LeadChangeError("Reload the form to start a new action.")
    outcome = validate_description(outcome)
    if mode == "scheduled" and outcome:
        raise LeadChangeError("Record the outcome after the scheduled action takes place.")
    start = _storage_start(value, local=True)
    actor, lead = lock_lead_for_edit(actor_id, lead_id)
    if actor.role == "salesperson":
        from services.action_approval import submit

        _require_eligible_owner(lead)
        now = utc_storage_now()
        if (mode == "scheduled" and start <= now) or (mode == "recorded" and start > now):
            raise LeadChangeError("Choose a future start or a past occurrence, matching the action mode.")
        return submit("schedule" if mode == "scheduled" else "record", actor, lead, proposal={
            "kind": kind, "start_at": start.isoformat(), "description": description, "mode": mode,
            "classification": classification, "outcome": outcome,
        }, note=approval_note, key=request_key, replace_id=replace_id)
    if replace_id is not None:
        raise LeadChangeError("This request cannot be replaced.")
    fingerprint = hashlib.sha256(json.dumps(
        [actor.id, lead.id, kind, start.isoformat(), description, mode, classification, outcome],
        ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    lookup = select(Booking).where(Booking.human_request_key == request_key).with_for_update()

    def retry(existing):
        audit = db.session.scalar(select(Activity).where(
            Activity.lead_id == lead.id, Activity.type == "booking_created",
            Activity.event_metadata["booking_id"].as_integer() == existing.id,
        ).with_for_update())
        if (existing.lead_id == lead.id and existing.created_by == actor.id and audit
                and audit.event_metadata.get("request_fingerprint") == fingerprint):
            return existing
        raise LeadChangeError("This action request was already used with different details.")

    # The customer lock serializes same-lead submissions. The unique key also
    # protects against a request key submitted for two different customers.
    existing = db.session.scalar(select(Booking).where(Booking.human_request_key == request_key))
    if existing:
        return retry(existing)
    _require_eligible_owner(lead)
    now = utc_storage_now()
    if (mode == "scheduled" and start <= now) or (mode == "recorded" and start > now):
        raise LeadChangeError("Choose a future start or a past occurrence, matching the action mode.")
    try:
        with db.session.begin_nested():
            return _new_booking(lead, actor, kind, start, description, mode=mode,
                                classification=classification, request_key=request_key,
                                fingerprint=fingerprint, outcome=outcome)
    except IntegrityError as exc:
        if exc.orig.args[0] != 1062:
            raise
        existing = db.session.scalar(lookup)
        if existing is None:
            raise
        return retry(existing)


def _require_eligible_owner(lead):
    if not has_eligible_ownership(lead):
        raise BookingOwnerError("An administrator must correct the customer in Owner attention before retrying.")


def _confirm_retry(existing, lead, external_id, kind, start, description):
    if existing.lead_id == lead.id and existing.source == "ai_agent" and existing.external_booking_id == external_id:
        events = db.session.scalars(select(Activity).where(
            Activity.lead_id == lead.id, Activity.type == "booking_created",
            Activity.event_metadata["booking_id"].as_integer() == existing.id,
        ).with_for_update())
        if any(event.event_metadata.get("type") == kind
               and event.event_metadata.get("start_at") == start.isoformat()
               and event.event_metadata.get("description") == description for event in events):
            return existing, False
    raise LeadChangeError("External booking identifier conflicts with an existing booking.")


def ingest_ai_booking(phone, external_id, kind, appointment, description=""):
    """Accept a confirmed event in the caller's transaction, even on delayed delivery."""
    try:
        phone = normalize_egyptian_phone(phone)
    except (ValueError, TypeError, AttributeError):
        raise LeadChangeError("Enter a valid customer phone number.") from None
    if (not isinstance(external_id, str) or not 1 <= len(external_id) <= 150
            or external_id != external_id.strip() or not external_id.isprintable()):
        raise LeadChangeError("Enter a valid external booking identifier.")
    if kind not in AI_TYPES:
        raise LeadChangeError("Enter a valid AI booking type.")
    description = _fields(kind, description)
    start = _storage_start(appointment)
    lead = db.session.scalar(select(Lead).where(Lead.phone_number == phone)
                             .with_for_update().execution_options(populate_existing=True))
    if lead is None:
        raise LeadChangeError("Customer does not exist.")
    lookup = select(Booking).where(Booking.external_booking_id == external_id)
    existing = db.session.scalar(lookup)
    if existing is not None:
        existing = _locked(Booking, {existing.id})[existing.id]
        return _confirm_retry(existing, lead, external_id, kind, start, description)
    # The unique index also arbitrates the same identifier used concurrently on different leads.
    # A savepoint keeps that collision from rolling back the caller's transaction.
    try:
        with db.session.begin_nested():
            booking = _new_booking(lead, None, kind, start, description, external_id)
            _require_eligible_owner(lead)
    except IntegrityError:
        existing = db.session.scalar(lookup.with_for_update().execution_options(populate_existing=True))
        if existing is None:
            raise
        return _confirm_retry(existing, lead, external_id, kind, start, description)
    return booking, True


def claim_booking(actor_id, booking_id, *, team_id=None, employee_id=None):
    lead_id = db.session.scalar(select(Booking.lead_id).where(Booking.id == booking_id))
    if lead_id is None:
        raise LeadChangeError("This booking is no longer available to claim.")

    def verify(lead):
        booking = _locked(Booking, {booking_id}).get(booking_id)
        if (booking is None or booking.lead_id != lead.id or booking.source != "ai_agent"
                or booking.status != "scheduled" or booking.assigned_user_id is not None):
            raise LeadChangeError("This booking is no longer available to claim.")

    change_ownership(actor_id, [lead_id], "claim", team_id=team_id, employee_id=employee_id, verify_lead=verify)


def change_booking(actor_id, booking_id, operation, *, value="", outcome="", approval_note="", request_key=None,
                   replace_id=None, replace_pending=True):
    from services.action_approval import notify_stale, submit

    lead_id = db.session.scalar(select(Booking.lead_id).where(Booking.id == booking_id))
    if lead_id is None or operation not in ACTIONS:
        raise LeadAccessError("This booking action is unavailable.")
    actor, lead = lock_lead_for_edit(actor_id, lead_id)
    booking = _locked(Booking, {booking_id}).get(booking_id)
    if not can_mutate_locked_booking(actor, lead, booking, operation):
        raise LeadAccessError("This booking action is unavailable.")
    if operation == "description":
        if booking.source != "manual":
            raise LeadAccessError("AI action descriptions are read-only.")
        description = validate_description(value)
        if description != booking.description:
            booking.description = description
            db.session.flush()
            notify_stale(lead, booking)
        return booking
    start = _storage_start(value, local=True) if operation == "reschedule" else None
    if start == booking.start_at:
        return booking
    if start is not None and start <= utc_storage_now():
        raise LeadChangeError("Select a future appointment start time.")
    if operation in ("completed", "no_show") and booking.start_at > utc_storage_now():
        raise LeadChangeError("The appointment start time has not been reached.")
    outcome = validate_description(outcome)
    if actor.role == "salesperson":
        return submit(operation, actor, lead, proposal={
            "start_at": start.isoformat() if start else None, "outcome": outcome,
            "kind": booking.type,
        }, note=approval_note, key=request_key, booking=booking, replace_id=replace_id,
                      replace_pending=replace_pending)
    result = _apply_booking_change(actor, lead, booking, operation, start, outcome)
    notify_stale(lead, booking)
    return result


def _apply_booking_change(actor, lead, booking, operation, start, outcome, *, approval=None, performed_at=None):
    metadata = {"booking_id": booking.id}
    if approval:
        metadata["approval"] = approval
    if operation == "reschedule":
        metadata.update(previous=booking.start_at.isoformat(), new=start.isoformat())
        booking.start_at = start
        event = "booking_rescheduled"
    else:
        now = utc_storage_now()
        if operation != "cancelled" and booking.start_at > now:
            raise LeadChangeError("The appointment start time has not been reached.")
        booking.outcome = outcome
        booking.status = operation
        if operation == "completed":
            booking.completed_at = performed_at or now
        metadata.update(previous="scheduled", new=operation, outcome=booking.outcome,
                        type=booking.type, start_at=booking.start_at.isoformat())
        event = f"booking_{operation}"
    record = _audit(lead, actor, event, metadata)
    db.session.flush()
    booking_changed(booking, lead, event, record.id, actor.id)
    return booking


def booking_summaries(actor, leads):
    labels = {lead.id: "Not Booked" for lead in leads}
    if not labels:
        return labels
    bookings = db.session.scalars(scoped_query(actor, Booking).where(Booking.lead_id.in_(labels))
                                  .order_by(Booking.updated_at.desc(), Booking.id.desc()))
    scheduled = {}
    now = utc_storage_now()
    terminal = {"completed": "Completed", "cancelled": "Needs Rescheduling", "no_show": "No Show / Needs Follow-up"}
    for booking in bookings:
        lead_id = booking.lead_id
        if booking.status == "scheduled":
            count = scheduled.get(lead_id, 0) + 1
            scheduled[lead_id] = count
            if count == 1:
                label = f"Scheduled {booking.type.title()}"
                labels[lead_id] = label + (" (overdue)" if is_overdue(booking, now) else "")
            else:
                labels[lead_id] = "Multiple Scheduled Bookings"
        elif labels[lead_id] == "Not Booked":
            labels[lead_id] = terminal[booking.status]
    return labels


def action_history_summaries(actor, leads):
    labels = {lead.id: "No previous action" for lead in leads}
    if not labels:
        return labels
    now = utc_storage_now()
    rows = db.session.scalars(scoped_query(actor, Booking).where(Booking.lead_id.in_(labels))
                              .order_by(Booking.updated_at.desc(), Booking.id.desc()))
    seen = set()
    for booking in rows:
        if booking.lead_id in seen:
            continue
        seen.add(booking.lead_id)
        state = (("Overdue" if is_overdue(booking, now) else "Scheduled")
                 if booking.status == "scheduled" else
                 {"completed": "Completed", "cancelled": "Cancelled", "no_show": "No Show"}.get(
                     booking.status, booking.status.replace("_", " ").title()))
        when = from_utc_storage(booking.start_at).strftime("%d %b %Y, %H:%M Cairo")
        labels[booking.lead_id] = f"{state} {booking.type.title()} · {when}"
    # Older recorded actions are retained as Activities; use them only when no
    # Booking row exists for that lead.
    histories = db.session.scalars(scoped_query(actor, Activity).where(
        Activity.lead_id.in_(labels), Activity.type.in_(("phone_call", "meeting")),
        Activity.deleted_at.is_(None),
    ).order_by(Activity.occurred_at.desc(), Activity.id.desc()))
    for record in histories:
        if record.lead_id in seen:
            continue
        seen.add(record.lead_id)
        when = from_utc_storage(record.occurred_at).strftime("%d %b %Y, %H:%M Cairo")
        kind = "Call" if record.type == "phone_call" else "Meeting"
        labels[record.lead_id] = f"Completed {kind} · {when}"
    return labels
