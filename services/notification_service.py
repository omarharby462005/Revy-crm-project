from datetime import timedelta

from flask import abort, url_for
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import ActionApproval, Booking, Lead, Notification, Task, Team, User
from models.base import utc_storage_now
from utils.datetime_utils import ACTION_OVERDUE_AFTER, from_utc_storage
from utils.permissions import (
    eligible_team_member, has_role, incoming_bookings, notification_display_text, scoped_query,
    shared_leads, workspace_lead_query,
)


TYPES = tuple(Notification.type.type.enums)
BOOKING_WINDOW = timedelta(minutes=30)
TASK_ACTIVE = ("pending", "in_progress")
POLL_LIMIT = 20


def _managers(team_id=None):
    query = select(User.id).join(Team, Team.manager_id == User.id).where(
        Team.is_active, User.team_id == Team.id, User.is_active, User.role == "manager",
    )
    if team_id is not None:
        query = query.where(Team.id == team_id)
    return list(db.session.scalars(query.order_by(User.id)))


def _admins():
    return db.session.scalars(select(User.id).where(User.is_active, User.role == "admin").order_by(User.id)).all()


def customer_closed(lead, actor, event):
    managers = _managers(lead.team_id) if lead.team_id is not None else []
    _emit("customer_closed", event.id, [*managers, *_admins()],
          "Closed Won" if lead.sales_status == "closed_won" else "Closed Lost",
          f"{lead.customer_name or lead.phone_number} · {actor.name}", actor=actor.id, lead=lead.id,
          created_at=event.occurred_at)


def customer_recipients(lead):
    if lead.assigned_user_id is not None:
        employee = db.session.get(User, lead.assigned_user_id)
        return [employee.id] if eligible_team_member(employee, db.session.get(Team, lead.team_id) if lead.team_id else None) else []
    return _managers(lead.team_id) if lead.team_id is not None else []


def _incoming(lead):
    return _managers() if lead.team_id is None and lead.assigned_user_id is None else []


def _emit(kind, occurrence, recipients, title, message, *, actor=None, lead=None, booking=None, task=None,
          created_at=None):
    recipients = sorted(set(recipients) - {actor})
    if not recipients:
        return
    identities = {key: f"{kind}:{occurrence}:user:{key}" for key in recipients}
    existing = set(db.session.scalars(select(Notification.deduplication_key).where(
        Notification.deduplication_key.in_(identities.values()),
    )))
    for key, identity in identities.items():
        if identity in existing:
            continue
        try:
            with db.session.begin_nested():
                db.session.add(Notification(user_id=key, lead_id=lead, booking_id=booking, task_id=task,
                                            type=kind, title=title, message=message, deduplication_key=identity,
                                            created_at=created_at))
                db.session.flush()
        except IntegrityError as exc:
            if exc.orig.args[0] != 1062:
                raise


def lead_created(lead):
    _emit("unclaimed_lead", lead.id, _managers(), "New incoming customer",
          "A customer is waiting in Incoming Leads.", lead=lead.id)


def lead_returned(lead, sequence):
    closed = lead.sales_status in ("closed_won", "closed_lost")
    recipients = customer_recipients(lead) or _incoming(lead) or _admins()
    _emit("closed_lead_returned" if closed else "lead_returned", f"{lead.id}:{sequence}", recipients,
          "Closed customer returned" if closed else "Customer returned",
          "A customer has resumed their conversation.", lead=lead.id)


def customer_reopened(lead, audit_id, actor):
    team = db.session.get(Team, lead.team_id) if lead.team_id is not None else None
    if lead.team_id is None and lead.assigned_user_id is None:
        recipients = _managers()
    elif team is None or not team.is_active:
        recipients = _admins()
    elif lead.assigned_user_id is None:
        recipients = _managers(team.id) or _admins()
    else:
        recipients = customer_recipients(lead) or _admins()
    _emit("customer_reopened", audit_id, recipients, "Customer reopened",
          "A customer is ready for follow-up.", actor=actor, lead=lead.id)


def ownership_changed(lead, previous_recipients, audit_id, previous_team_id=None):
    pending = db.session.scalars(select(ActionApproval.id).where(
        ActionApproval.lead_id == lead.id, ActionApproval.state == "pending",
    )).all()
    if pending:
        review = (_managers(lead.team_id) if lead.team_id is not None else []) or _admins()
        _emit("action_approval", f"ownership:{audit_id}", [*review, *customer_recipients(lead)],
              "Approval responsibility updated", "This customer has action requests awaiting review.",
              lead=lead.id)
    if previous_team_id != lead.team_id:
        lost_managers = set(_managers(previous_team_id)) if previous_team_id is not None else set()
        invalidate("action_overdue", and_(Notification.user_id.in_(lost_managers), Notification.booking.has(
            and_(Booking.lead_id == lead.id, Booking.status == "scheduled"),
        )))
    recipients = customer_recipients(lead)
    lost = set(previous_recipients) - set(recipients)
    release = _incoming(lead) if not recipients else []
    if lost:
        sales = select(User.id).where(User.id.in_(lost), User.role == "salesperson")
        invalidate("action_overdue", and_(Notification.user_id.in_(sales), Notification.booking.has(
            and_(Booking.lead_id == lead.id, Booking.status == "scheduled"),
        )))
        invalidate("booking_reminder", and_(Notification.user_id.in_(lost), Notification.booking.has(
            and_(Booking.lead_id == lead.id, Booking.status == "scheduled"),
        )))
        invalidate("task_overdue", and_(Notification.user_id.in_(lost), Notification.task.has(
            and_(Task.lead_id == lead.id, Task.status.in_(TASK_ACTIVE)),
        )))
        _emit("reassignment", f"lead:{audit_id}", lost - set(release), "Assignment updated",
              "An assignment changed.", lead=lead.id)
    if recipients:
        _emit("assignment", f"lead:{audit_id}", recipients, "Customer assigned",
              "A customer is ready for follow-up.", lead=lead.id)
    elif release:
        _emit("reassignment", f"release:{audit_id}", release, "Assignment updated", "An assignment changed.",
              lead=lead.id)


def _appointment_text(booking):
    return f"{booking.type.title()} · {from_utc_storage(booking.start_at):%d %b %Y, %H:%M} Cairo."


def booking_created(booking, lead, actor):
    if booking.source == "ai_agent" and lead.team_id is None and lead.assigned_user_id is None:
        _emit("unclaimed_booking", booking.id, _managers(), "New incoming booking",
              _appointment_text(booking), booking=booking.id)
    else:
        kind = "assigned_ai_booking" if booking.source == "ai_agent" else "assignment"
        _emit(kind, f"booking:{booking.id}", customer_recipients(lead), "Booking assigned",
              _appointment_text(booking), actor=actor, booking=booking.id)


def booking_changed(booking, lead, event, audit_id, actor):
    for kind in ("booking_reminder", "action_overdue"):
        invalidate(kind, Notification.booking_id == booking.id)
    if event in ("booking_rescheduled", "booking_cancelled"):
        _emit(event, audit_id, customer_recipients(lead), "Booking rescheduled" if event.endswith("rescheduled") else "Booking cancelled",
              _appointment_text(booking), actor=actor, booking=booking.id)


def _task_owners(task, lead):
    if lead is not None:
        return customer_recipients(lead) if lead.assigned_user_id == task.assigned_user_id else []
    employee = db.session.get(User, task.assigned_user_id) if task.assigned_user_id else None
    return [employee.id] if has_role(employee, "admin", "manager", "salesperson") else []


def task_assigned(task, lead, actor, previous=None):
    recipients = _task_owners(task, lead)
    last_event = db.session.scalar(select(Notification.id).where(
        Notification.task_id == task.id, Notification.type.in_(("task_assigned", "reassignment")),
    ).order_by(Notification.id.desc()).limit(1).with_for_update())
    occurrence = f"{task.id}:{last_event or 0}:{task.assigned_user_id}"
    if previous is not None and previous != task.assigned_user_id:
        employee = db.session.get(User, previous)
        if has_role(employee, "admin", "manager", "salesperson"):
            _emit("reassignment", f"task:{occurrence}", [previous], "Assignment updated",
                  "An assignment changed.", task=task.id)
    _emit("task_assigned", occurrence, recipients, "Task assigned", task.title,
          actor=actor, task=task.id)


def invalidate(kind, match):
    # Retain historical rows while freeing the old revision key. A return to the same
    # appointment or deadline can then produce a new alert without reusing its history.
    db.session.execute(update(Notification).where(
        Notification.type == kind, match, ~Notification.deduplication_key.startswith("obsolete:"),
    ).values(deduplication_key=func.concat("obsolete:", Notification.id),
             read_at=func.coalesce(Notification.read_at, utc_storage_now())).execution_options(synchronize_session=False))


def _eligible_work(actor, model):
    owner = model.assigned_user_id == actor.id
    if has_role(actor, "manager") and eligible_team_member(actor, actor.managed_team):
        owner = or_(owner, and_(model.assigned_user_id.is_(None), model.lead.has(Lead.team_id == actor.team_id)))
    return scoped_query(actor, model).where(owner)


def _overdue_actions(actor):
    query = scoped_query(actor, Booking)
    if has_role(actor, "admin"):
        return query
    if has_role(actor, "manager") and eligible_team_member(actor, actor.managed_team):
        return query.where(Booking.lead.has(Lead.team_id == actor.team_id))
    return query.where(Booking.assigned_user_id == actor.id) if has_role(actor, "salesperson") else query.where(False)


def generate_due(actor_id):
    now = utc_storage_now()
    actor = db.session.scalar(select(User).where(User.id == actor_id).with_for_update()
                              .execution_options(populate_existing=True))
    if not has_role(actor, "admin", "manager", "salesperson"):
        return
    for model, kind, conditions in (
        (Booking, "booking_reminder", (Booking.status == "scheduled", Booking.start_at > now,
                                       Booking.start_at <= now + BOOKING_WINDOW)),
        (Booking, "action_overdue", (Booking.status == "scheduled", Booking.start_at <= now - ACTION_OVERDUE_AFTER)),
        (Task, "task_overdue", (Task.status.in_(TASK_ACTIVE), Task.due_at < now)),
    ):
        reference = Notification.booking_id if model is Booking else Notification.task_id
        already = select(Notification.id).where(
            Notification.user_id == actor.id, Notification.type == kind, reference == model.id,
            ~Notification.deduplication_key.startswith("obsolete:"),
        ).exists()
        query = _overdue_actions(actor) if kind == "action_overdue" else _eligible_work(actor, model)
        records = db.session.scalars(query.where(*conditions, ~already)
                                     .order_by(model.id).limit(POLL_LIMIT).with_for_update()
                                     .execution_options(populate_existing=True)).all()
        for record in records:
            if model is Booking:
                _emit(kind, f"{record.id}:{record.start_at.isoformat()}", [actor.id], "Action overdue" if kind == "action_overdue" else "Upcoming action",
                      _appointment_text(record), booking=record.id)
            else:
                _emit(kind, f"{record.id}:{record.due_at.isoformat()}", [actor.id], "Task overdue", record.title,
                      task=record.id)


def unread_count(actor):
    query = scoped_query(actor, Notification).where(Notification.read_at.is_(None)).with_only_columns(func.count())
    return db.session.scalar(query)


def feed(actor, *, unread=False, kind=None):
    query = scoped_query(actor, Notification)
    if unread:
        query = query.where(Notification.read_at.is_(None))
    if kind:
        query = query.where(Notification.type == kind)
    return query.order_by(Notification.created_at.desc(), Notification.id.desc())


def mark_read(actor, notification_id=None):
    query = scoped_query(actor, Notification)
    if notification_id is None:
        db.session.execute(update(Notification).where(
            query.whereclause, Notification.read_at.is_(None),
        ).values(read_at=utc_storage_now()).execution_options(synchronize_session=False))
        return None
    if notification_id is not None:
        query = query.where(Notification.id == notification_id)
    rows = db.session.scalars(query.with_for_update().execution_options(populate_existing=True)).all()
    if notification_id is not None and not rows:
        abort(404)
    now = utc_storage_now()
    for row in rows:
        if row.read_at is None:
            row.read_at = now
    return rows[0] if notification_id is not None else None


def _destinations(actor, rows):
    ordinary = [row for row in rows if row.type != "reassignment"]
    destinations = {}
    for model, name, endpoint in ((Booking, "booking_id", "bookings.detail"),
                                  (Task, "task_id", "tasks.detail"), (Lead, "lead_id", "leads.detail")):
        ids = {getattr(row, name) for row in ordinary if getattr(row, name) is not None and row.id not in destinations}
        if not ids:
            continue
        query = workspace_lead_query(actor) if model is Lead else scoped_query(actor, model)
        if model is Booking and has_role(actor, "manager"):
            query = query.where(or_(~Booking.lead.has(shared_leads()), incoming_bookings()))
        allowed = set(db.session.scalars(query.where(model.id.in_(ids)).with_only_columns(model.id)))
        for row in ordinary:
            key = getattr(row, name)
            if key in allowed and row.id not in destinations:
                destinations[row.id] = url_for(endpoint, **{name: key})
    releases = [row for row in rows if row.type == "reassignment"
                and row.deduplication_key.startswith("reassignment:release:")]
    if releases and has_role(actor, "manager") and eligible_team_member(actor, actor.managed_team):
        leads = dict(db.session.execute(scoped_query(actor, Lead).where(
            Lead.id.in_({row.lead_id for row in releases}), shared_leads(),
        ).with_only_columns(Lead.id, Lead.converted_at)).all())
        for row in releases:
            if row.lead_id in leads:
                destinations[row.id] = url_for("leads.inbox", classification="opportunity" if leads[row.lead_id] else "lead")
    reopened = [row for row in rows if row.type == "customer_reopened"]
    if reopened and has_role(actor, "manager"):
        shared = dict(db.session.execute(workspace_lead_query(actor).where(
            Lead.id.in_({row.lead_id for row in reopened}), shared_leads(),
        ).with_only_columns(Lead.id, Lead.converted_at)).all())
        for row in reopened:
            if row.lead_id in shared:
                destinations[row.id] = url_for("leads.inbox", classification="opportunity" if shared[row.lead_id] else "lead")
    return destinations


def destination(actor, row):
    return _destinations(actor, [row]).get(row.id)


def display(actor, rows):
    # All callers use feed(), which applies recipient and current-record permissions.
    targets = _destinations(actor, rows)
    entries = []
    for row in rows:
        copy = notification_display_text(actor, row, scoped=True)
        if copy is not None:
            entries.append((row, (copy[0], copy[1][:240]), targets.get(row.id)))
    return entries
