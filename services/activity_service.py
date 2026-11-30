from datetime import datetime
import re

from sqlalchemy import select
from sqlalchemy.orm import joinedload
from werkzeug.exceptions import NotFound

from extensions import db
from models import Activity, Booking, Task, Team, User
from services.action_queries import action_page, legacy_actions
from models.base import utc_storage_now
from services.lead_service import LeadChangeError, lock_lead_for_edit
from utils.datetime_utils import cairo_wall_time, from_utc_storage, to_utc_storage
from utils.permissions import owns_visible_manual_activity, scoped_query


PROCEDURES = ("phone_call", "whatsapp_message", "messenger_message", "meeting", "demo", "other")
SECTIONS = ("timeline", "actions", "notes", "tasks")
BOOKING_ACTIVITY_LABELS = {
    "booking_created": "Action created",
    "booking_rescheduled": "Action rescheduled",
    "booking_cancelled": "Action cancelled",
    "booking_completed": "Action completed",
    "booking_no_show": "Action marked as No Show",
    "lead_converted": "Lead converted into an opportunity",
}


def _audit_time(value, format_date, translate):
    if isinstance(value, str) and len(value) > 10 and value[10] in ("T", " "):
        try:
            timestamp = datetime.fromisoformat(value)
            stored = to_utc_storage(timestamp) if timestamp.tzinfo is not None else timestamp
            local = from_utc_storage(stored)
            clock = local.strftime("%H:%M")
            if local.second or local.microsecond:
                clock = local.time().isoformat(timespec="auto")
            return f"{format_date(local, '%d %b %Y')}, {clock} {translate('Cairo')}"
        except (ValueError, OverflowError):
            pass
    return None


def _booking_activity_details(record, data, translate, format_date):
    def time(value):
        return _audit_time(value, format_date, translate)

    if record.type == "booking_rescheduled":
        fields = (("Previous start", time(data.get("previous"))),
                  ("New start", time(data.get("new"))))
    elif record.type == "lead_converted":
        fields = (("Converted", time(data.get("converted_at"))),)
    else:
        recorded = record.type == "booking_created" and data.get("mode") == "recorded"
        kind = data.get("type")
        outcome = data.get("outcome")
        if not isinstance(outcome, str) or record.outcome or outcome == record.description:
            outcome = None
        fields = (
            ("Type", translate(kind.capitalize()) if kind in ("call", "meeting", "message", "other") else None),
            ("Occurrence" if recorded else "Original start" if record.type == "booking_created" else "Appointment start",
             time(data.get("start_at"))),
            ("Cancellation reason" if record.type == "booking_cancelled" else "Outcome",
             outcome if recorded or record.type != "booking_created" else None),
        )
    title = ("Action recorded as completed" if record.type == "booking_created" and data.get("mode") == "recorded"
             else BOOKING_ACTIVITY_LABELS[record.type])
    return translate(title), " · ".join(f"{translate(label)}: {value}" for label, value in fields if value)


def timeline_details(records, *, translate=lambda text: text, format_date=datetime.strftime):
    pairs = {}
    ownership = []
    for record in records:
        data = record.event_metadata
        if record.type in BOOKING_ACTIVITY_LABELS:
            pairs[record.id] = _booking_activity_details(
                record, data if isinstance(data, dict) else {}, translate, format_date,
            )
            continue
        if not isinstance(data, dict):
            continue
        if record.type == "lead_created" and data.get("creation_origin") == "manual":
            pairs[record.id] = (translate("Lead created manually"), "")
            continue
        if record.type == "task_completed" and isinstance(data.get("title"), str):
            pairs[record.id] = (translate("Task completed"), data["title"])
            continue
        previous, new = data.get("previous"), data.get("new")
        if record.type == "sales_status_changed" and isinstance(previous, str) and isinstance(new, str):
            pairs[record.id] = (None, " → ".join(translate(value.replace("_", " ").title()) for value in (previous, new)))
        if record.type in ("lead_assigned", "lead_claimed", "lead_released") and all(
            isinstance(item, dict) for item in (previous, new)
        ):
            ownership.append((record, data.get("action"), previous, new))

    def names(model, field):
        keys = {item[field] for _, _, previous, new in ownership for item in (previous, new)
                if type(item.get(field)) is int}
        return dict(db.session.execute(select(model.id, model.name).where(model.id.in_(keys))).all()) if keys else {}

    users, teams = names(User, "assigned_user_id"), names(Team, "team_id")

    def owner(item):
        team, user = item.get("team_id"), item.get("assigned_user_id")
        if type(user) is int:
            return (f"{users.get(user, translate('Unknown employee'))} · "
                    f"{teams.get(team, translate('Unknown team')) if type(team) is int else translate('No team')}")
        if type(team) is int:
            return f"{teams.get(team, translate('Unknown team'))} · {translate('Team pool')}"
        return translate("Shared Inbox")

    for record, action, previous, new in ownership:
        label = None
        if record.type == "lead_assigned":
            if action == "transfer":
                label = "Cross-team transfer"
            elif new.get("assigned_user_id") is None:
                label = "Moved to team pool"
            elif previous.get("assigned_user_id") is not None:
                label = "Lead reassigned"
        pairs[record.id] = (translate(label) if label else None, f"{owner(previous)} → {owner(new)}")
    return pairs


def validate_description(value, *, required=False):
    if required and not value.strip():
        raise LeadChangeError("Enter text before saving.")
    try:
        length = len(value.encode("utf-8"))
    except UnicodeError:
        raise LeadChangeError("Enter valid Unicode text.") from None
    if length > 65535:
        raise LeadChangeError("Text exceeds the 65,535-byte limit.")
    return value if value.strip() else None


def _occurrence(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?", value):
        raise LeadChangeError("Enter a valid Cairo date and time.")
    try:
        occurred_at = to_utc_storage(cairo_wall_time(datetime.fromisoformat(value)))
    except (ValueError, OverflowError) as exc:
        raise LeadChangeError(str(exc)) from None
    if occurred_at.year < 1000 or occurred_at > utc_storage_now():
        raise LeadChangeError("Select a valid past or current occurrence time.")
    return occurred_at


def save_activity(actor_id, lead_id, kind, values, activity_id=None):
    if kind not in ("note", "procedure"):
        raise LeadChangeError("Select a supported activity.")
    actor, _ = lock_lead_for_edit(actor_id, lead_id)
    record = _editable_activity(actor, lead_id, kind, activity_id) if activity_id is not None else None
    description = validate_description(values.get("description", ""), required=True)
    if kind == "note":
        activity_type, outcome = "note", None
        occurred_at = record.occurred_at if record else utc_storage_now()
    else:
        activity_type = values.get("type")
        if activity_type not in PROCEDURES:
            raise LeadChangeError("Select a supported procedure.")
        occurred_at = _occurrence(values.get("occurred_at", ""))
        outcome = values.get("outcome", "").strip() or None
        if outcome is not None and len(outcome) > 150:
            raise LeadChangeError("Outcome must be 150 characters or fewer.")
    if record is None:
        record = Activity(lead_id=lead_id, user_id=actor.id)
        db.session.add(record)
    record.type, record.description = activity_type, description
    record.outcome, record.occurred_at = outcome, occurred_at
    if activity_id is not None:
        record.updated_at = utc_storage_now()


def _editable_activity(actor, lead_id, kind, activity_id):
    if kind not in ("note", "procedure"):
        raise NotFound()
    record = db.session.scalar(select(Activity).where(
        Activity.id == activity_id, Activity.lead_id == lead_id,
    ).with_for_update().execution_options(populate_existing=True))
    if not owns_visible_manual_activity(actor, record) or (record.type == "note") != (kind == "note"):
        raise NotFound()
    return record


def delete_activity(actor_id, lead_id, kind, activity_id):
    actor, _ = lock_lead_for_edit(actor_id, lead_id)
    record = _editable_activity(actor, lead_id, kind, activity_id)
    record.deleted_at = utc_storage_now()


def profile_records(actor, lead_id, section):
    if section == "actions":
        return action_page(scoped_query(actor, Booking).where(Booking.lead_id == lead_id),
                           legacy_actions(actor, profile=True).where(Activity.lead_id == lead_id))
    if section == "bookings":
        query = scoped_query(actor, Booking).where(Booking.lead_id == lead_id).options(
            joinedload(Booking.assigned_user),
        ).order_by(Booking.start_at.desc(), Booking.id.desc())
    elif section == "tasks":
        query = scoped_query(actor, Task).where(Task.lead_id == lead_id).options(
            joinedload(Task.assigned_user),
        ).order_by(Task.due_at, Task.id)
    else:
        query = scoped_query(actor, Activity).where(
            Activity.lead_id == lead_id, Activity.deleted_at.is_(None),
        ).options(joinedload(Activity.user)).order_by(Activity.occurred_at.desc(), Activity.id.desc())
        if section == "procedures":
            query = query.where(Activity.type.in_(PROCEDURES))
        if section == "notes":
            query = query.where(Activity.type == "note")
    return db.paginate(query, per_page=12, max_per_page=12)
