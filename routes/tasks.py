from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode

from flask import Blueprint, abort, request, url_for
from flask_login import current_user
from sqlalchemy import case, or_, select
from sqlalchemy.orm import joinedload

from extensions import db
from models import Lead, Task, Team, User
from models.base import utc_storage_now
from routes.bookings import _customers, _phone_search
from routes.dashboard import render_workspace
from routes.leads import ALL_ROLES, _id, _save, prevent_caching
from services.task_service import ACTIVE, PRIORITIES, STATUSES, TRANSITIONS, create_task, update_task
from utils.datetime_utils import cairo_day_start, from_utc_storage
from utils.permissions import (
    can_assign_general_task, can_edit_lead_profile, can_manage_active_task, get_scoped_or_404,
    has_role, require_roles, scoped_query, workspace_lead_query,
)


tasks = Blueprint("tasks", __name__)
tasks.after_request(prevent_caching)
VIEWS = {"active": "Active", "all": "All", "overdue": "Overdue", "today": "Due today",
         "completed": "Completed", "cancelled": "Cancelled"}
SORTS = {"priority": "Work priority", "earliest": "Earliest due", "latest": "Latest due", "newest": "Newest task"}
CATEGORIES = ("general", "customer")
VIEW_STATUSES = {view: ACTIVE for view in ("active", "overdue", "today")} | {
    "all": tuple(STATUSES), "completed": ("completed",), "cancelled": ("cancelled",),
}
FILTERS = ("view", "status", "priority", "category", "from_date", "to_date", "employee", "team", "q", "sort")


def _employees():
    return db.session.scalars(scoped_query(current_user, User).options(joinedload(User.team))
                              .order_by(User.name, User.id)).all()


def _destinations():
    return [employee for employee in _employees() if can_assign_general_task(current_user, employee, employee.team)]


def _profile_ids(ids):
    return set(db.session.scalars(workspace_lead_query(current_user).where(Lead.id.in_(ids)).with_only_columns(Lead.id)))


def _context(lead_id=None):
    from utils.return_context import return_url

    token = request.args.get("origin")
    destination = return_url("action", token, lead_id=lead_id)
    if destination:
        return destination, {"origin": token}
    if request.args.get("origin") == "profile" and lead_id and lead_id in _profile_ids([lead_id]):
        token = request.args.get("return_origin")
        back = return_url("action", token, lead_id=lead_id, profile_only=True)
        context = {"origin": "profile", **({"return_origin": token} if back else {})}
        return back or url_for("leads.detail", lead_id=lead_id, section="tasks"), context
    raw = request.args.get("filters", "")
    if raw and len(raw) <= 1000:
        try:
            pairs = parse_qsl(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=len(FILTERS) + 1)
            values = dict(pairs)
            if len(values) == len(pairs) and values.keys() <= {*FILTERS, "page"}:
                return url_for(".index", **values), {"filters": urlencode(values)}
        except ValueError:
            pass
    return url_for(".index"), {}


def _task_access(task):
    return can_manage_active_task(current_user, task, current_user.team, task.lead, task.assigned_user)


@tasks.get("/workspace/tasks")
@require_roles(*ALL_ROLES)
def index():
    actor = current_user
    now = utc_storage_now()
    today = from_utc_storage(now).date()
    admin = has_role(actor, "admin")
    manages = has_role(actor, "admin", "manager")
    filters = {key: request.args.get(key, "").strip() for key in FILTERS}
    filters["view"] = filters["view"] or "active"
    filters["q"] = filters["q"][:150]
    if filters["view"] not in VIEWS:
        abort(404)
    for key, choices in (("status", STATUSES), ("priority", PRIORITIES),
                         ("category", CATEGORIES), ("sort", SORTS)):
        if filters[key] and filters[key] not in choices:
            abort(400, "Invalid task filter.")
    tab_filters = {
        view: filters | {"view": view, "status": filters["status"] if filters["status"] in VIEW_STATUSES[view] else ""}
        for view in VIEWS
    }
    employees = _employees() if manages else []
    teams = db.session.scalars(scoped_query(actor, Team).order_by(Team.name, Team.id)).all() if admin else []
    query = scoped_query(actor, Task)
    active = Task.status.in_(ACTIVE)
    overdue = active & (Task.due_at < now)
    view_filter = {
        "active": active, "overdue": overdue,
        "today": active & (Task.due_at >= cairo_day_start(today)) & (Task.due_at < cairo_day_start(today + timedelta(days=1))),
        "completed": Task.status == "completed", "cancelled": Task.status == "cancelled",
    }
    if filters["view"] != "all":
        query = query.where(view_filter[filters["view"]])
    for key, choices in (("status", STATUSES), ("priority", PRIORITIES)):
        if filters[key] in choices:
            query = query.where(getattr(Task, key) == filters[key])
    if filters["category"] in ("general", "customer"):
        query = query.where(Task.lead_id.is_(None) if filters["category"] == "general" else Task.lead_id.is_not(None))
    if filters["employee"] == "unassigned" and manages:
        query = query.where(Task.assigned_user_id.is_(None))
    elif filters["employee"]:
        if filters["employee"] not in {str(employee.id) for employee in employees}:
            abort(404)
        query = query.where(Task.assigned_user_id == int(filters["employee"]))
    if filters["team"]:
        if filters["team"] not in {str(team.id) for team in teams}:
            abort(404)
        team_id = int(filters["team"])
        query = query.where(or_(Task.lead.has(Lead.team_id == team_id),
                                Task.lead_id.is_(None) & Task.assigned_user.has(User.team_id == team_id)))
    if filters["q"]:
        title = Task.title.contains(filters["q"], autoescape=True)
        phone = _phone_search(filters["q"])
        visible_phone = workspace_lead_query(actor).where(Lead.phone_number.contains(phone, autoescape=True)) if phone else None
        query = query.where(or_(title, Task.lead_id.in_(visible_phone.with_only_columns(Lead.id))) if phone else title)
    error = None
    try:
        first = date.fromisoformat(filters["from_date"]) if filters["from_date"] else None
        last = date.fromisoformat(filters["to_date"]) if filters["to_date"] else None
        if (first and first.year < 1001) or (last and last.year < 1001) or (first and last and first > last):
            raise ValueError
        if first:
            query = query.where(Task.due_at >= cairo_day_start(first))
        if last:
            query = query.where(Task.due_at < cairo_day_start(last + timedelta(days=1)))
    except (ValueError, OverflowError):
        error = "Select a valid Cairo date range."
        query = query.where(False)
    order = {"earliest": (Task.due_at,), "latest": (Task.due_at.desc(),), "newest": (Task.created_at.desc(),)}
    priority = case((Task.priority == "high", 0), (Task.priority == "normal", 1), else_=2)
    default = (overdue.desc(), priority, Task.due_at)
    page = db.paginate(query.options(joinedload(Task.lead).joinedload(Lead.team), joinedload(Task.assigned_user))
                       .order_by(*order.get(filters["sort"], default), Task.id), per_page=10, max_per_page=10)
    visible = _profile_ids({task.lead_id for task in page.items if task.lead_id})
    actor_team = actor.team
    actions = {task.id: TRANSITIONS[task.status] for task in page.items
               if can_manage_active_task(actor, task, actor_team, task.lead, task.assigned_user)}
    title = "Tasks" if admin else "Team Tasks" if manages else "My Tasks"
    return render_workspace("tasks/list.html", "tasks", title, page=page, now=now, cairo=from_utc_storage,
                            filters=filters, views=VIEWS, sorts=SORTS, priorities=PRIORITIES, statuses=STATUSES,
                            employees=employees, teams=teams, manages=manages, visible=visible, error=error,
                            context=urlencode(filters | {"page": page.page}), active=ACTIVE,
                            tab_filters=tab_filters, actions=actions)


@tasks.route("/workspace/tasks/new", methods=["GET", "POST"])
@require_roles(*ALL_ROLES)
def create():
    values = request.form if request.method == "POST" else {}
    raw_id = values.get("lead_id", "") if request.method == "POST" else request.args.get("lead_id", "")
    lead = None
    if raw_id:
        try:
            key = _id(raw_id)
        except ValueError:
            abort(404)
        lead = db.session.scalar(_customers().where(Lead.id == key))
        if lead is None or not can_edit_lead_profile(current_user, lead, lead.team):
            abort(404)
    back, context = _context(lead.id if lead else None)
    search = request.args.get("q", "").strip()[:64]
    phone = _phone_search(search)
    customers = db.session.scalars(_customers().where(Lead.phone_number.contains(phone, autoescape=True))
                                   .order_by(Lead.phone_number).limit(15)).all() if phone and lead is None else []
    employees = _destinations() if not lead and has_role(current_user, "admin", "manager") else []

    def form(error=None):
        return render_workspace("tasks/form.html", "tasks", "Create task", mode="create", values=values,
                                lead=lead, back=back, context=context, search=search, customers=customers,
                                employees=employees, priorities=PRIORITIES, error=error)

    if request.method == "POST":
        return _save(lambda: create_task(current_user.id, values, lead_id=lead.id if lead else None,
                                         employee_id=_id(values["employee_id"]) if values.get("employee_id") else None),
                     back, form, section="tasks")
    return form()


@tasks.get("/workspace/tasks/<int:task_id>")
@require_roles(*ALL_ROLES)
def detail(task_id):
    task = get_scoped_or_404(current_user, Task, task_id)
    back, context = _context(task.lead_id)
    return render_workspace("tasks/detail.html", "tasks", "Task details", task=task, back=back, context=context,
                            profile=task.lead_id in _profile_ids([task.lead_id]) if task.lead_id else False,
                            cairo=from_utc_storage, now=utc_storage_now(), active=ACTIVE,
                            actions=TRANSITIONS[task.status] if _task_access(task) else {})


@tasks.route("/workspace/tasks/<int:task_id>/<action>", methods=["GET", "POST"])
@require_roles(*ALL_ROLES)
def mutate(task_id, action):
    task = get_scoped_or_404(current_user, Task, task_id)
    if action not in {"edit", "in_progress", "completed", "cancelled"}:
        abort(404)
    permitted = _task_access(task)
    if request.method == "GET" and (not permitted or action != "edit" and action not in TRANSITIONS[task.status]):
        abort(404)
    if request.method == "POST" and task.status in ACTIVE and not permitted:
        abort(404)
    if request.method == "POST" and task.status not in ACTIVE:
        abort(409, "Task changed. Reload before trying again.")
    destination, context = _context(task.lead_id)
    back = destination if context.get("origin") else url_for(".detail", task_id=task.id, **context)
    local = from_utc_storage(task.due_at)
    values = request.form if request.method == "POST" else {
        "title": task.title, "description": task.description or "", "priority": task.priority,
        "date": local.date().isoformat(), "time": local.time().isoformat(timespec="milliseconds"),
        "employee_id": "",
    }
    employees = _destinations() if action == "edit" and not task.lead_id and has_role(current_user, "admin", "manager") else []
    title = "Edit task" if action == "edit" else {"in_progress": "Start task", "completed": "Complete task",
                                                 "cancelled": "Cancel task"}[action]

    def form(error=None):
        return render_workspace("tasks/form.html", "tasks", title, mode=action, values=values,
                                task=task, lead=task.lead, employees=employees,
                                priorities=PRIORITIES, back=back, error=error)

    if request.method == "POST":
        return _save(lambda: update_task(current_user.id, task_id, action, values=values,
                                         employee_id=_id(values["employee_id"]) if values.get("employee_id") else None),
                     destination, form, section="tasks")
    return form()
