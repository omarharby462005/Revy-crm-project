import re
from datetime import datetime

from sqlalchemy import select

from extensions import db
from models import Notification, Task, Team, User
from services.notification_service import invalidate, task_assigned
from models.base import utc_storage_now
from services.activity_service import validate_description
from services.lead_service import LeadAccessError, LeadChangeError, _audit, _locked, has_eligible_ownership, lock_lead_for_edit
from utils.datetime_utils import cairo_wall_time, from_utc_storage, to_utc_storage
from utils.permissions import can_assign_general_task, can_manage_active_task


ACTIVE = ("pending", "in_progress")
PRIORITIES = {"low": "Low", "normal": "Normal", "high": "High"}
STATUSES = {"pending": "Pending", "in_progress": "In Progress", "completed": "Completed", "cancelled": "Cancelled"}
TRANSITIONS = {
    "pending": {"in_progress": "Start task", "completed": "Complete", "cancelled": "Cancel task"},
    "in_progress": {"completed": "Complete", "cancelled": "Cancel task"},
}


def task_fields(values, previous=None):
    title = values.get("title", "").strip()
    priority = values.get("priority", "normal")
    if not title or len(title) > 200:
        raise LeadChangeError("Enter a title of 1 to 200 characters.")
    if priority not in PRIORITIES:
        raise LeadChangeError("Select a valid priority.")
    raw = f"{values.get('date', '')}T{values.get('time', '')}"
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?", raw):
            raise ValueError
        wall = datetime.fromisoformat(raw)
        # An existing deadline may fall within the repeated hour. Preserve its exact UTC instant.
        previous_wall = from_utc_storage(previous).replace(tzinfo=None) if previous is not None else None
        if previous_wall is not None and wall in (
            previous_wall, previous_wall.replace(microsecond=previous_wall.microsecond // 1000 * 1000),
        ):
            deadline = previous
        else:
            deadline = to_utc_storage(cairo_wall_time(wall))
            if deadline.year < 1000 or deadline <= utc_storage_now():
                raise ValueError
    except (ValueError, OverflowError):
        raise LeadChangeError("Enter a valid, unambiguous future Cairo deadline.") from None
    return title, validate_description(values.get("description", "")), priority, deadline


def _general_locks(actor_id, current_id, target_id):
    users = _locked(User, {key for key in (actor_id, current_id, target_id) if key is not None})
    actor, owner, target = (users.get(key) for key in (actor_id, current_id, target_id))
    teams = _locked(Team, {user.team_id for user in users.values() if user.team_id is not None})
    return actor, owner, target, teams


def create_task(actor_id, values, *, lead_id=None, employee_id=None):
    title, description, priority, due_at = task_fields(values)
    if lead_id is not None:
        if employee_id is not None:
            raise LeadChangeError("Customer tasks inherit the customer owner.")
        _, lead = lock_lead_for_edit(actor_id, lead_id)
        if not has_eligible_ownership(lead):
            raise LeadChangeError("Resolve the customer ownership before creating a task.")
        employee_id = lead.assigned_user_id
    else:
        employee_id = actor_id if employee_id is None else employee_id
        actor, _, target, teams = _general_locks(actor_id, None, employee_id)
        if not can_assign_general_task(actor, target, teams.get(target.team_id) if target else None):
            raise LeadChangeError("Select an eligible employee.")
    task = Task(lead_id=lead_id, assigned_user_id=employee_id, created_by=actor_id,
                title=title, description=description, priority=priority, due_at=due_at, status="pending")
    db.session.add(task)
    db.session.flush()
    task_assigned(task, lead if lead_id is not None else None, actor_id)
    return task


def update_task(actor_id, task_id, action, *, values=None, employee_id=None):
    snapshot = db.session.execute(select(Task.lead_id, Task.assigned_user_id).where(Task.id == task_id)).one_or_none()
    if snapshot is None:
        raise LeadAccessError("Task unavailable.")
    lead_id, current_id = snapshot
    lead = owner = target = None
    if lead_id is not None:
        actor, lead = lock_lead_for_edit(actor_id, lead_id)
        team = _locked(Team, {actor.team_id}).get(actor.team_id) if actor.team_id else None
    else:
        actor, owner, target, teams = _general_locks(actor_id, current_id, employee_id)
        team = teams.get(actor.team_id) if actor else None
    task = _locked(Task, {task_id}).get(task_id)
    if task is None or task.lead_id != lead_id:
        raise LeadAccessError("Task unavailable.")
    if (lead_id is None and task.assigned_user_id != current_id) or task.status not in ACTIVE:
        raise LeadChangeError("Task changed. Reload before trying again.")
    if not can_manage_active_task(actor, task, team, lead, owner):
        raise LeadAccessError("Task unavailable.")
    previous_due, previous_owner = task.due_at, task.assigned_user_id
    if action == "edit":
        if values.get("lead_id"):
            raise LeadChangeError("The customer association is fixed after creation.")
        if employee_id is not None:
            if lead_id is not None:
                raise LeadChangeError("Customer tasks inherit the customer owner.")
            if not can_assign_general_task(actor, target, teams.get(target.team_id) if target else None):
                raise LeadChangeError("Select an eligible employee.")
            task.assigned_user_id = target.id
        task.title, task.description, task.priority, task.due_at = task_fields(values, task.due_at)
    elif action in TRANSITIONS[task.status]:
        task.status = action
        if action == "completed":
            task.completed_at = utc_storage_now()
            if lead is not None:
                _audit(lead, actor, "task_completed", {"title": task.title, "team_id": lead.team_id, "task_id": task.id})
    else:
        raise LeadChangeError("This task action is unavailable.")
    db.session.flush()
    if task.due_at != previous_due or task.status not in ACTIVE:
        invalidate("task_overdue", Notification.task_id == task.id)
    elif task.assigned_user_id != previous_owner and previous_owner is not None:
        invalidate("task_overdue", (Notification.task_id == task.id) & (Notification.user_id == previous_owner))
    if task.assigned_user_id != previous_owner:
        task_assigned(task, lead, actor_id, previous_owner)
    return task
