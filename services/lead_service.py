from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import Activity, Booking, Lead, Message, Team, Task, User
from models.base import utc_storage_now
from services.notification_service import customer_closed, customer_recipients, customer_reopened, lead_created, ownership_changed
from utils.permissions import (
    belongs_to_sales_team, can_edit_lead_profile, can_manage_lead_ownership, eligible_team_member, get_scoped_or_404,
    has_role,
)
from utils.phone_utils import normalize_egyptian_phone


SOURCES = tuple(Lead.source.type.enums)
MANUAL_SOURCES = ("whatsapp", "messenger")
STATUS_OPTIONS = tuple((value, value.replace("_", " ").title()) for value in Lead.sales_status.type.enums)
OPEN_STATUSES = tuple(value for value, _ in STATUS_OPTIONS if value not in ("closed_won", "closed_lost"))
BATCH_LIMIT = 50


class LeadChangeError(ValueError):
    pass


class LeadAccessError(LeadChangeError):
    pass


class DuplicateLeadError(LeadChangeError):
    def __init__(self, lead_id):
        super().__init__("A lead already exists for this phone number.")
        self.lead_id = lead_id


def create_manual_lead(actor_id, *, phone_number, source, description=""):
    """Create an unclaimed CRM lead in the caller's transaction."""
    from services.activity_service import validate_description

    actor = db.session.get(User, actor_id, with_for_update=True, populate_existing=True)
    if not has_role(actor, "admin"):
        raise LeadAccessError("Only administrators can create leads.")
    try:
        phone = normalize_egyptian_phone(phone_number)
    except (TypeError, ValueError):
        raise LeadChangeError("Enter a valid Egyptian phone number.") from None
    if source not in MANUAL_SOURCES:
        raise LeadChangeError("Select WhatsApp or Messenger.")
    if not isinstance(description, str):
        raise LeadChangeError("Enter a valid description.")
    description = validate_description(description)
    now = utc_storage_now()
    try:
        with db.session.begin_nested():
            lead = Lead(phone_number=phone, source=source, description=description, creation_origin="manual",
                        created_at=now, updated_at=now)
            db.session.add(lead)
            db.session.flush()
    except IntegrityError as exc:
        if exc.orig.args[0] != 1062:
            raise
        existing = db.session.scalar(select(Lead.id).where(Lead.phone_number == phone).with_for_update())
        raise DuplicateLeadError(existing) from None
    db.session.add(Activity(lead_id=lead.id, user_id=actor.id, type="lead_created", occurred_at=now,
                            event_metadata={"creation_origin": "manual"}))
    lead_created(lead)
    db.session.flush()
    return lead


def interest_score(message_count, return_count):
    return 100 if return_count > 0 else min(message_count * 5, 100)


def interest_band(score):
    if score >= 80:
        return "Hot"
    if score >= 50:
        return "Warm"
    return "Cold"


def interest_expression():
    return case(
        (Lead.return_count > 0, 100),
        (Lead.message_count >= 20, 100),
        else_=Lead.message_count * 5,
    )


def retained_messages(actor, lead_id):
    lead = get_scoped_or_404(actor, Lead, lead_id)
    return db.session.scalars(
        select(Message).where(Message.lead_id == lead.id).order_by(
            Message.exchange_sequence, case((Message.sender == "lead", 0), else_=1),
        )
    ).all()


def _locked(model, ids, record_filter=None):
    if not ids:
        return {}
    query = select(model).where(model.id.in_(ids))
    if record_filter is not None:
        query = query.where(record_filter)
    rows = db.session.scalars(
        query.order_by(model.id).with_for_update()
        .execution_options(populate_existing=True)
    )
    return {row.id: row for row in rows}


def _audit(lead, actor, kind, metadata):
    if kind in {"sales_status_changed", "booking_created", "booking_rescheduled", "booking_cancelled",
                "booking_completed", "booking_no_show", "lead_converted", "task_completed"}:
        metadata = {**metadata, "ownership": {"team_id": lead.team_id, "assigned_user_id": lead.assigned_user_id}}
    record = Activity(lead_id=lead.id, user_id=actor.id if actor else None, type=kind,
                      occurred_at=utc_storage_now(), event_metadata=metadata)
    db.session.add(record)
    return record


def change_ownership(actor_id, lead_ids, action, *, team_id=None, employee_id=None, record_filter=None,
                     verify_lead=None):
    """Lock users, destination team and sorted leads. Commit or roll back in the caller."""
    if (
        not lead_ids or len(lead_ids) > BATCH_LIMIT or len(set(lead_ids)) != len(lead_ids)
        or any(type(key) is not int or not 0 < key < 2**63 for key in lead_ids)
        or action not in {"claim", "assign", "release", "transfer"}
    ):
        raise LeadChangeError("Select up to 50 distinct leads.")
    users = _locked(User, {key for key in (actor_id, employee_id) if key is not None})
    actor = users.get(actor_id)
    if not has_role(actor, "admin", "manager"):
        raise LeadChangeError("This ownership action is unavailable.")
    is_manager = has_role(actor, "manager")
    if is_manager:
        if team_id is not None and team_id != actor.team_id:
            raise LeadChangeError("Managers can only manage their own team.")
        team_id = actor.team_id
    elif action in {"claim", "transfer"} and team_id is None:
        raise LeadChangeError("Select an active destination team.")

    # Admin assignment can operate on an existing team without requesting a transfer.
    if not is_manager and action == "assign" and team_id is None:
        raise LeadChangeError("Select the leads' current team.")
    if action == "release" and employee_id is not None:
        raise LeadChangeError("Release clears the assigned employee.")
    team = _locked(Team, {team_id} if team_id is not None else set()).get(team_id)
    employee = users.get(employee_id)
    if employee_id is not None and not eligible_team_member(employee, team):
        raise LeadChangeError("Select an eligible active employee in the destination team.")
    leads = _locked(Lead, set(lead_ids), record_filter)
    if len(leads) != len(lead_ids):
        raise LeadChangeError("One or more selected leads are no longer eligible for this action.")
    current_owners = _locked(User, {lead.assigned_user_id for lead in leads.values()
                                    if is_manager and lead.assigned_user_id is not None})
    for lead in leads.values():
        consistent = (not is_manager or lead.assigned_user_id is None
                      or belongs_to_sales_team(current_owners.get(lead.assigned_user_id), team))
        if not consistent or not can_manage_lead_ownership(actor, lead, action, team):
            raise LeadChangeError("One or more selected leads are no longer eligible for this action.")
        if verify_lead is not None:
            verify_lead(lead)

    for lead in leads.values():
        previous = {"team_id": lead.team_id, "assigned_user_id": lead.assigned_user_id}
        current = {
            "team_id": None if action == "release" else team.id,
            "assigned_user_id": employee_id,
        }
        if previous == current:
            continue
        previous_recipients = customer_recipients(lead)
        lead.team_id, lead.assigned_user_id = current["team_id"], employee_id
        db.session.execute(update(Booking).where(
            Booking.lead_id == lead.id, Booking.status == "scheduled",
        ).values(assigned_user_id=employee_id))
        db.session.execute(update(Task).where(
            Task.lead_id == lead.id, Task.status.in_(("pending", "in_progress")),
        ).values(assigned_user_id=employee_id))
        metadata = {"action": action, "previous": previous, "new": current}
        if action == "claim":
            record = _audit(lead, actor, "lead_claimed", metadata)
        if action in {"assign", "transfer"} or (action == "claim" and employee_id is not None):
            record = _audit(lead, actor, "lead_assigned", metadata)
        if action == "release":
            record = _audit(lead, actor, "lead_released", metadata)
        db.session.flush()
        ownership_changed(lead, previous_recipients, record.id, previous["team_id"])
    db.session.flush()


def reopen_customer(lead, actor, trigger, reference=None):
    if lead.sales_status not in ("closed_won", "closed_lost"):
        return
    event = _audit(lead, actor, "sales_status_changed", {
        "previous": lead.sales_status, "new": "follow_up", "trigger": trigger, "reference": reference,
    })
    lead.sales_status = "follow_up"
    db.session.flush()
    customer_reopened(lead, event.id, actor.id if actor else None)


def change_sales_status(actor_id, lead_id, status, *, operation="lead"):
    actor, lead = lock_lead_for_edit(actor_id, lead_id)
    converted = lead.converted_at is not None
    open_status = lead.sales_status in OPEN_STATUSES
    valid = (
        operation == "lead" and not converted and open_status and status in OPEN_STATUSES
        or operation == "opportunity" and converted and open_status and status in OPEN_STATUSES
        or operation == "close" and converted and open_status and status in ("closed_won", "closed_lost")
        or operation == "reopen" and not open_status and status == "follow_up"
    )
    if not valid:
        raise LeadChangeError("This lead is unavailable for a status change.")
    if operation == "reopen" and not has_eligible_ownership(lead, allow_shared=False):
        raise LeadChangeError("Resolve the current ownership before reopening this opportunity.")
    if operation == "reopen":
        reopen_customer(lead, actor, "manual")
        return
    if lead.sales_status != status:
        event = _audit(lead, actor, "sales_status_changed", {"previous": lead.sales_status, "new": status})
        lead.sales_status = status
        db.session.flush()
        if actor.role == "salesperson" and status in ("closed_won", "closed_lost"):
            customer_closed(lead, actor, event)


def has_eligible_ownership(lead, *, allow_shared=True):
    if lead.team_id is None:
        return allow_shared and lead.assigned_user_id is None
    team = _locked(Team, {lead.team_id}).get(lead.team_id)
    if team is None or not team.is_active:
        return False
    if lead.assigned_user_id is None:
        return True
    owner = _locked(User, {lead.assigned_user_id}).get(lead.assigned_user_id)
    return eligible_team_member(owner, team)


def lock_lead_for_edit(actor_id, lead_id):
    """Refresh permissions in the same transaction as the write."""
    actor = _locked(User, {actor_id}).get(actor_id)
    team_id = actor.team_id if actor is not None else None
    team = _locked(Team, {team_id} if team_id is not None else set()).get(team_id)
    lead = _locked(Lead, {lead_id}).get(lead_id)
    if lead is not None and has_role(actor, "manager") and lead.assigned_user_id is not None:
        owner = _locked(User, {lead.assigned_user_id}).get(lead.assigned_user_id)
        if not belongs_to_sales_team(owner, team):
            raise LeadAccessError("This lead is unavailable for editing.")
    if lead is None or not can_edit_lead_profile(actor, lead, team):
        raise LeadAccessError("This lead is unavailable for editing.")
    return actor, lead
