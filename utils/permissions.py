from functools import wraps

from flask import abort
from flask_login import current_user, login_required
from sqlalchemy import and_, false, or_, select, true

from extensions import db
from models import Activity, Booking, Lead, Notification, Task, Team, User
from models.base import utc_storage_now
from utils.datetime_utils import ACTION_OVERDUE_AFTER


_ROLES = {"admin", "manager", "salesperson"}
_MANUAL_ACTIVITY_TYPES = {"phone_call", "whatsapp_message", "messenger_message", "meeting", "demo", "note", "other"}


def _role(actor):
    if isinstance(actor, User) and actor.is_active and actor.id is not None and actor.role in _ROLES:
        return actor.role
    return None


def has_role(actor, *roles):
    return _role(actor) in roles


def require_roles(*roles):
    def decorate(view):
        @wraps(view)
        @login_required
        def guarded(*args, **kwargs):
            if not has_role(current_user, *roles):
                abort(403)
            return view(*args, **kwargs)

        return guarded

    return decorate


def can_manage_organization(actor):
    """Account creation, activation and all team and membership changes."""
    return has_role(actor, "admin")


def can_access_shared_inbox(actor):
    return has_role(actor, "admin", "manager")


def eligible_team_member(actor, team):
    return (
        team is not None and team.is_active
        and has_role(actor, "manager", "salesperson") and belongs_to_sales_team(actor, team)
    )


def belongs_to_sales_team(user, team):
    return (
        user is not None and team is not None and user.team_id == team.id
        and (user.role == "salesperson" or user.role == "manager" and team.manager_id == user.id)
    )


def can_manage_lead_ownership(actor, lead, action, team):
    """Check locked transaction records for a lead ownership change."""
    admin = has_role(actor, "admin")
    manager = has_role(actor, "manager") and eligible_team_member(actor, team)
    if not (admin or manager):
        return False
    if action == "claim":
        return team is not None and team.is_active and lead.team_id is None and lead.assigned_user_id is None
    if lead.team_id is None and lead.assigned_user_id is None:
        return False
    if action == "release":
        return admin or lead.team_id == team.id
    if team is None or not team.is_active:
        return False
    if action == "transfer":
        return admin and lead.team_id != team.id
    return action == "assign" and lead.team_id == team.id


def lead_needs_owner_attention():
    eligible_owner = and_(
        Lead.team.has(Team.is_active),
        Lead.assigned_user.has(and_(
            User.is_active, User.team_id == Lead.team_id, User.role.in_(("manager", "salesperson")),
        )),
        or_(Lead.assigned_user.has(User.role == "salesperson"),
            Lead.team.has(Team.manager_id == Lead.assigned_user_id)),
    )
    return or_(
        Lead.team.has(Team.is_active.is_(False)),
        and_(Lead.assigned_user_id.is_not(None), ~eligible_owner),
    )


def can_change_lead_status(actor, lead, team):
    return can_edit_lead_profile(actor, lead, team)


def can_edit_lead_profile(actor, lead, team):
    if has_role(actor, "admin"):
        return True
    return (
        eligible_team_member(actor, team) and lead.team_id == team.id
        and (actor.role == "manager" or lead.assigned_user_id == actor.id)
    )


def _active_team_id(actor):
    role = _role(actor)
    if role == "manager":
        team = actor.managed_team
        if team is not None and team.is_active and team.id == actor.team_id:
            return team.id
    if role == "salesperson":
        team = actor.team
        if team is not None and team.is_active:
            return team.id
    return None


def shared_leads():
    """Lead predicate for use inside an authorized Inbox query."""
    return and_(Lead.team_id.is_(None), Lead.assigned_user_id.is_(None))


def _team_members(team_id):
    return select(User.id).where(
        User.team_id == team_id,
        or_(User.role == "salesperson", and_(User.role == "manager", User.managed_team.has(Team.id == team_id))),
    )


def _lead_scope(actor, role, team_id):
    if role == "salesperson" and team_id is not None:
        return and_(Lead.team_id == team_id, Lead.assigned_user_id == actor.id)
    if role == "manager":
        if team_id is None:
            return shared_leads()
        own_team = and_(
            Lead.team_id == team_id,
            or_(Lead.assigned_user_id.is_(None), Lead.assigned_user_id.in_(_team_members(team_id))),
        )
        return or_(shared_leads(), own_team)
    return false()


def _booking_scope(actor, role, team_id):
    if role == "salesperson":
        if team_id is None:
            return false()
        return and_(
            Booking.assigned_user_id == actor.id,
            or_(Booking.status != "scheduled", Booking.lead.has(_lead_scope(actor, role, team_id))),
        )
    if role == "manager":
        shared = and_(Booking.assigned_user_id.is_(None), Booking.lead.has(shared_leads()))
        if team_id is None:
            return shared
        own_team = and_(
            Booking.lead.has(Lead.team_id == team_id),
            or_(Booking.assigned_user_id.is_(None), Booking.assigned_user_id.in_(_team_members(team_id))),
            or_(
                Booking.status != "scheduled",
                Booking.lead.has(or_(
                    Lead.assigned_user_id == Booking.assigned_user_id,
                    and_(Lead.assigned_user_id.is_(None), Booking.assigned_user_id.is_(None)),
                )),
            ),
        )
        return or_(shared, own_team)
    return false()


def _task_scope(actor, role, team_id):
    historical = and_(Task.status.in_(("completed", "cancelled")), Task.assigned_user_id == actor.id)
    active = Task.status.in_(("pending", "in_progress"))
    if team_id is None:
        personal_general = and_(active, Task.lead_id.is_(None), Task.assigned_user_id == actor.id)
        return or_(historical, personal_general)
    if role == "salesperson":
        return or_(
            historical,
            and_(
                active,
                Task.assigned_user_id == actor.id,
                or_(Task.lead_id.is_(None), Task.lead.has(_lead_scope(actor, role, team_id))),
            ),
        )
    if role == "manager":
        return or_(
            historical,
            and_(
                active,
                or_(
                    and_(Task.lead_id.is_(None), Task.assigned_user_id.in_(_team_members(team_id))),
                    and_(
                        Task.lead.has(and_(
                            Lead.team_id == team_id,
                            Lead.assigned_user_id.is_not_distinct_from(Task.assigned_user_id),
                        )),
                        or_(Task.assigned_user_id.is_(None), Task.assigned_user_id.in_(_team_members(team_id))),
                    ),
                ),
            ),
        )
    return false()


def can_assign_general_task(actor, employee, team):
    if employee is None:
        return False
    if employee.id == getattr(actor, "id", None):
        return has_role(actor, "admin", "manager", "salesperson")
    if has_role(actor, "admin"):
        return eligible_team_member(employee, team)
    return has_role(actor, "manager") and eligible_team_member(actor, team) and eligible_team_member(employee, team)


def can_manage_active_task(actor, task, team, lead=None, owner=None):
    if task is None or task.status not in ("pending", "in_progress"):
        return False
    if has_role(actor, "admin"):
        return True
    if task.lead_id is None and has_role(actor, "manager", "salesperson") and task.assigned_user_id == actor.id:
        return True
    if not eligible_team_member(actor, team):
        return False
    if task.lead_id is not None:
        return lead is not None and can_edit_lead_profile(actor, lead, team) and (
            task.assigned_user_id == lead.assigned_user_id
        )
    return has_role(actor, "manager") and belongs_to_sales_team(owner, team)


def _scope(actor, model):
    role = _role(actor)
    if role is None:
        return false()

    if model is Notification:
        recipient = Notification.user_id == actor.id
        team_id = _active_team_id(actor)
        inbox_manager = role == "manager" and team_id is not None
        lead_access = _scope(actor, Lead)
        if role == "manager":
            lead_access = and_(lead_access, or_(Lead.team_id.is_not(None), Lead.converted_at.is_(None),
                                               and_(inbox_manager, shared_leads())))
        valid_during_poll = []
        for kind, record, relationship, predicate in (
            ("booking_reminder", Booking, Notification.booking,
             and_(Booking.status == "scheduled", Booking.start_at > utc_storage_now())),
            ("task_overdue", Task, Notification.task,
             and_(Task.status.in_(("pending", "in_progress")), Task.due_at < utc_storage_now())),
        ):
            owner = record.assigned_user_id == actor.id
            if inbox_manager:
                owner = or_(owner, and_(record.assigned_user_id.is_(None), record.lead.has(Lead.team_id == team_id)))
            valid_during_poll.append(or_(Notification.type != kind, relationship.has(and_(predicate, owner))))
        overdue_owner = (true() if role == "admin" else
                         Booking.lead.has(Lead.team_id == team_id) if inbox_manager else
                         and_(role == "salesperson", Booking.assigned_user_id == actor.id))
        valid_overdue = Notification.booking.has(and_(
            _scope(actor, Booking), overdue_owner, Booking.status == "scheduled",
            Booking.start_at <= utc_storage_now() - ACTION_OVERDUE_AFTER,
        ))
        return and_(
            recipient,
            or_(Notification.type != "action_overdue", valid_overdue),
            or_(Notification.type.not_in(("action_approval", "customer_closed")), role != "manager",
                and_(inbox_manager, Notification.lead.has(Lead.team_id == team_id))),
            ~Notification.deduplication_key.startswith("obsolete:"),
            or_(Notification.type != "unclaimed_lead",
                and_(inbox_manager, Notification.lead.has(and_(shared_leads(), Lead.converted_at.is_(None))))),
            or_(Notification.type != "unclaimed_booking", and_(inbox_manager, Notification.booking.has(incoming_bookings()))),
            *valid_during_poll,
            or_(
                Notification.type == "reassignment",
                and_(
                    or_(Notification.lead_id.is_(None), Notification.lead.has(lead_access)),
                    or_(Notification.booking_id.is_(None), Notification.booking.has(_scope(actor, Booking))),
                    or_(Notification.task_id.is_(None), Notification.task.has(_scope(actor, Task))),
                ),
            ),
        )

    if role == "admin" and model in (User, Team, Lead, Booking, Task, Activity):
        return true()

    team_id = _active_team_id(actor)
    if model is Lead:
        return _lead_scope(actor, role, team_id)
    if model is Booking:
        return _booking_scope(actor, role, team_id)
    if model is Task:
        return _task_scope(actor, role, team_id)
    if model is Activity:
        return Activity.lead.has(_lead_scope(actor, role, team_id))
    if model is User:
        own_account = User.id == actor.id
        if role == "manager" and team_id is not None:
            return or_(own_account, User.id.in_(_team_members(team_id)))
        return own_account
    if model is Team and role == "manager" and team_id is not None:
        return Team.id == team_id
    return false()


def scoped_query(actor, model):
    """Start record lists, searches, polling and current-ownership queries here."""
    return select(model).where(_scope(actor, model))


def get_scoped_or_404(actor, model, record_id):
    record = db.session.scalar(scoped_query(actor, model).where(model.id == record_id))
    if record is None:
        abort(404)
    return record


def can_access_record(actor, record):
    if type(record) not in (User, Team, Lead, Booking, Task, Activity, Notification) or record.id is None:
        return False
    model = type(record)
    return db.session.scalar(scoped_query(actor, model).where(model.id == record.id)) is not None


def notification_display_text(actor, notification, *, scoped=False):
    """Return authorized title and message for a notification list or detail."""
    if (not isinstance(notification, Notification) or _role(actor) is None or notification.user_id != actor.id
            or not scoped and not can_access_record(actor, notification)):
        return None
    if notification.type == "reassignment":
        if notification.task_id is not None:
            return "Task assignment updated", "A task assignment changed."
        return "Lead assignment updated", "A lead assignment changed."
    return notification.title, notification.message


def can_claim_lead(actor, lead, destination_team_id=None):
    if not isinstance(lead, Lead) or not has_role(actor, "admin", "manager"):
        return False
    if has_role(actor, "manager"):
        team_id = _active_team_id(actor)
        if destination_team_id is None:
            destination_team_id = team_id
        if destination_team_id != team_id:
            return False
    if type(destination_team_id) is not int or destination_team_id < 1:
        return False
    active_destination = select(Team.id).where(Team.id == destination_team_id, Team.is_active).exists()
    return db.session.scalar(
        scoped_query(actor, Lead).where(Lead.id == lead.id, shared_leads(), active_destination)
    ) is not None


def can_assign_lead(actor, lead, assignee=None):
    if not isinstance(lead, Lead) or not has_role(actor, "admin", "manager") or lead.team_id is None:
        return False
    if db.session.scalar(
        scoped_query(actor, Lead).where(Lead.id == lead.id, Lead.team_id == lead.team_id)
    ) is None:
        return False
    if assignee is None:
        return True  # Place the lead in its existing team's pool.
    return has_role(assignee, "manager", "salesperson") and _active_team_id(assignee) == lead.team_id


def can_release_lead(actor, lead):
    return can_assign_lead(actor, lead)


def can_transfer_lead(actor, lead):
    return can_manage_organization(actor) and can_access_record(actor, lead)


def _can_change_scheduled_booking(actor, booking):
    role = _role(actor)
    if not isinstance(booking, Booking) or role is None:
        return False

    query = scoped_query(actor, Booking).where(
        Booking.id == booking.id, Booking.status == "scheduled", Booking.source.in_(("ai_agent", "manual"))
    )
    if role == "manager":
        team_id = _active_team_id(actor)
        if team_id is None:
            return False
        query = query.where(Booking.lead.has(and_(
            Lead.team_id == team_id, _lead_scope(actor, role, team_id)
        )))
    return db.session.scalar(query) is not None


def can_cancel_or_reschedule_booking(actor, booking):
    return _can_change_scheduled_booking(actor, booking)


def can_record_booking_outcome(actor, booking):
    """Authorize completion or no-show on a scheduled booking."""
    return _can_change_scheduled_booking(actor, booking)


def incoming_bookings():
    return and_(Booking.status == "scheduled", Booking.source == "ai_agent",
                Booking.assigned_user_id.is_(None), Booking.lead.has(shared_leads()))


def incoming_booking_exists():
    return select(Booking.id).where(
        Booking.lead_id == Lead.id, Booking.status == "scheduled",
        Booking.source == "ai_agent", Booking.assigned_user_id.is_(None),
    ).correlate(Lead).exists()


def workspace_lead_query(actor):
    query = scoped_query(actor, Lead)
    if has_role(actor, "manager"):
        query = query.where(or_(Lead.team_id.is_not(None), Lead.converted_at.is_(None),
                                and_(shared_leads(), _active_team_id(actor) is not None)))
    return query


def can_mutate_locked_booking(actor, lead, booking, operation):
    if booking is None or booking.lead_id != lead.id or booking.status != "scheduled":
        return False
    if has_role(actor, "admin"):
        return True
    if booking.assigned_user_id != lead.assigned_user_id:
        return False
    if has_role(actor, "manager"):
        return lead.team_id == actor.team_id
    return has_role(actor, "salesperson") and booking.assigned_user_id == actor.id


def can_modify_activity(actor, activity):
    return owns_visible_manual_activity(actor, activity) and can_access_record(actor, activity)


def owns_visible_manual_activity(actor, activity):
    """Check authorship after the caller verifies current lead access."""
    return (
        _role(actor) is not None
        and isinstance(activity, Activity)
        and activity.type in _MANUAL_ACTIVITY_TYPES
        and activity.deleted_at is None
        and activity.user_id == getattr(actor, "id", None)
    )
