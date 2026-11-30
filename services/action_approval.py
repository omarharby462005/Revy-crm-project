from datetime import datetime
import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import ActionApproval, Activity, Booking, Lead, User
from models.base import utc_storage_now
from services.activity_service import validate_description
from services.lead_service import LeadAccessError, LeadChangeError, _locked, lock_lead_for_edit
from services.notification_service import _admins, _emit, _managers
from utils.permissions import can_mutate_locked_booking, scoped_query


def approval_query(actor):
    query = select(ActionApproval).join(Lead).where(
        Lead.id.in_(scoped_query(actor, Lead).with_only_columns(Lead.id)))
    if actor.role == "manager":
        return query.where(Lead.team_id == actor.team_id, actor.team_id is not None)
    if actor.role == "salesperson":
        return query.where(ActionApproval.requester_id == actor.id)
    return query


def pending_approvals(actor, *, lead_id=None, booking_id=None):
    query = approval_query(actor).where(ActionApproval.state == "pending")
    if lead_id is not None:
        query = query.where(ActionApproval.lead_id == lead_id)
    if booking_id is not None:
        query = query.where(ActionApproval.booking_id == booking_id)
    return query.order_by(ActionApproval.submitted_at.desc(), ActionApproval.id.desc())


def effective_state(booking):
    return {"status": booking.status, "start_at": booking.start_at.isoformat(),
            "description": booking.description, "outcome": booking.outcome}


def _effective_revision(booking):
    serial = db.session.scalar(select(Activity.id).where(
        Activity.lead_id == booking.lead_id,
        Activity.type.in_(("booking_created", "booking_rescheduled", "booking_completed",
                           "booking_cancelled", "booking_no_show")),
        Activity.event_metadata["booking_id"].as_integer() == booking.id,
    ).order_by(Activity.id.desc()).limit(1).with_for_update())
    return effective_state(booking) | {"event": serial}


def _note(value):
    note = validate_description(value)
    if not note or len(note) > 4000:
        raise LeadChangeError("Enter a note of 1 to 4,000 characters explaining this request or decision.")
    return note


def _reviewers(lead):
    return (_managers(lead.team_id) if lead.team_id is not None else []) or _admins()


def notify_stale(lead, booking):
    row = db.session.scalar(select(ActionApproval).where(ActionApproval.pending_booking_id == booking.id))
    if row is not None:
        _emit("action_approval", f"{row.id}:stale", [row.requester_id, *_reviewers(lead)],
              "Action request needs review", "The effective action changed while this request was pending.",
              lead=lead.id)


def submit(action, actor, lead, *, proposal, note, key, booking=None):
    note = _note(note)
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
        raise LeadChangeError("Reload the form to start a new request.")
    booking_id = booking.id if booking else None

    def replay(existing):
        if (existing.lead_id, existing.requester_id, existing.operation, existing.proposal, existing.note) != (
            lead.id, actor.id, action, proposal, note,
        ) or (booking is not None and existing.booking_id != booking_id):
            raise LeadChangeError("This request key was already used with different details.")
        return existing

    lookup = select(ActionApproval).where(ActionApproval.request_key == key)
    existing = db.session.scalar(lookup)
    if existing is not None:
        return replay(existing)
    row = ActionApproval(lead_id=lead.id, requester_id=actor.id, submitted_team_id=lead.team_id,
                         request_key=key, operation=action, booking_id=booking_id,
                         pending_booking_id=booking_id, proposal=proposal, note=note,
                         original=_effective_revision(booking) if booking else None)
    try:
        with db.session.begin_nested():
            db.session.add(row)
            db.session.flush()
    except IntegrityError as exc:
        if exc.orig.args[0] != 1062:
            raise
        existing = db.session.scalar(lookup.with_for_update())
        if existing is not None:
            return replay(existing)
        raise LeadChangeError("This action already has a pending modification.") from None
    _emit("action_approval", f"{row.id}:submitted", _reviewers(lead), "Action approval requested",
          f"{action.replace('_', ' ').capitalize()} · {note}", actor=actor.id, lead=lead.id)
    return row


def decide(actor_id, request_id, decision, note, *, override=False):
    from services.booking_service import _apply_booking_change, _new_booking, _require_eligible_owner

    if decision not in ("approved", "denied"):
        raise LeadChangeError("Choose approval or denial.")
    note = _note(note)
    row = _locked(ActionApproval, {request_id}).get(request_id)
    if row is None:
        raise LeadAccessError("This approval request is unavailable.")
    actor, lead = lock_lead_for_edit(actor_id, row.lead_id)
    if actor.role not in ("admin", "manager") or (
        actor.role == "manager" and (actor.team_id is None or actor.team_id != lead.team_id or override)
    ):
        raise LeadAccessError("This approval request is unavailable.")
    if override:
        if (actor.role != "admin" or row.state == "pending" or row.state == decision or not row.decisions
                or row.decisions[0].get("reviewer_role") != "manager"):
            raise LeadChangeError("This decision cannot be overridden.")
    elif row.state != "pending":
        raise LeadChangeError("This request has already been decided.")
    booking = _locked(Booking, {row.booking_id} if row.booking_id else set()).get(row.booking_id)
    if override and booking is not None and db.session.scalar(select(ActionApproval.id).where(
        ActionApproval.pending_booking_id == booking.id, ActionApproval.id != row.id,
    ).with_for_update()):
        raise LeadChangeError("Resolve the current modification request before overriding this decision.")
    result = None
    if row.state == "approved":
        if row.operation not in ("schedule", "reschedule"):
            raise LeadChangeError("Reversing this recorded outcome would change historical reporting. Use a corrective operation.")
        if (booking is None or booking.status != "scheduled"
                or effective_state(booking) != row.decisions[-1].get("result")
                or booking.updated_at.isoformat() != row.decisions[-1].get("revision")):
            raise LeadChangeError("This effective action cannot be reversed safely. Use a corrective operation.")
        if row.operation == "schedule":
            if booking.start_at <= utc_storage_now():
                raise LeadChangeError("The appointment has started. Use a corrective operation.")
            result = _apply_booking_change(actor, lead, booking, "cancelled", None, note)
        else:
            start = datetime.fromisoformat(row.original["start_at"])
            if start <= utc_storage_now():
                raise LeadChangeError("The former appointment time has passed. Use a corrective operation.")
            result = _apply_booking_change(actor, lead, booking, "reschedule", start, "")
    elif decision == "approved":
        author = db.session.get(User, row.requester_id)
        attribution = {"request_id": row.id, "employee_id": row.requester_id, "team_id": row.submitted_team_id}
        proposal = row.proposal
        if row.operation in ("schedule", "record"):
            _require_eligible_owner(lead)
            if db.session.scalar(select(Booking.id).where(Booking.human_request_key == row.request_key)):
                raise LeadChangeError("This request key already belongs to an effective action.")
            start = datetime.fromisoformat(proposal["start_at"])
            if row.operation == "schedule" and start <= utc_storage_now():
                raise LeadChangeError("The proposed start has passed. Submit a new request.")
            result = _new_booking(lead, author, proposal["kind"], start, proposal["description"],
                                  mode=proposal["mode"], classification=proposal["classification"],
                                  outcome=proposal["outcome"], approval=attribution, request_key=row.request_key)
            row.booking_id = result.id
        else:
            if (booking is None or not can_mutate_locked_booking(actor, lead, booking, row.operation)
                    or _effective_revision(booking) != row.original):
                raise LeadChangeError("The effective action has changed. Submit a new request.")
            start = datetime.fromisoformat(proposal["start_at"]) if proposal.get("start_at") else None
            if start is not None and start <= utc_storage_now():
                raise LeadChangeError("The proposed start has passed. Submit a new request.")
            result = _apply_booking_change(author, lead, booking, row.operation, start, proposal["outcome"],
                                           approval=attribution, performed_at=row.submitted_at)
    row.state, row.pending_booking_id = decision, None
    row.decisions = [*row.decisions, {
        "state": decision, "reviewer": actor.id, "reviewer_role": actor.role, "note": note,
        "at": utc_storage_now().isoformat(), "override": override,
        "result": effective_state(result) if result else None,
        "revision": result.updated_at.isoformat() if result else None,
    }]
    db.session.flush()
    recipients = [row.requester_id, lead.assigned_user_id] if lead.assigned_user_id else [row.requester_id]
    if override:
        recipients.extend(_reviewers(lead))
    _emit("action_approval", f"{row.id}:decision:{len(row.decisions)}", recipients,
          "Action request approved" if decision == "approved" else "Action request denied",
          f"{row.operation.replace('_', ' ').capitalize()} · {actor.name} · {note}", actor=actor.id, lead=lead.id)
    return row
