from flask import Blueprint, abort, flash, redirect, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import OperationalError

from extensions import db
from models import Team, User
from routes.dashboard import render_workspace
from services import kpi_service as service
from services.analytics_metrics import automatic_kpi_options
from services.reporting_workspace import positive_id
from utils.datetime_utils import from_utc_storage
from utils.permissions import require_roles


kpis = Blueprint("kpis", __name__, url_prefix="/workspace/kpis")
PAGE_SIZE = 20
STATES = ("future", "running", "completed", "ended")
MEASUREMENTS = ("automatic", "manual")
MODES = {"current": "Current period only", "future": "Future periods only", "both": "Current and future periods"}


@kpis.after_request
def no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def _title():
    return "KPI Management" if current_user.role == "admin" else "My KPIs"


def _page(template, **context):
    return render_workspace(template, "kpis", _title(), cairo=from_utc_storage, **context)


def _id(value):
    try:
        return positive_id(value)
    except ValueError as exc:
        abort(400, str(exc))


def _query(allowed):
    if request.args.keys() - set(allowed) or any(len(request.args.getlist(key)) != 1 for key in request.args):
        abort(400)
    page = _id(request.args["page"]) if request.args.get("page") else 1
    if page > 1_000_000:
        abort(400)
    return page


def _recipients(active=False):
    teams = db.select(Team.id, Team.name)
    employees = db.select(User.id, User.name, User.role).where(User.role.in_(("manager", "salesperson")))
    if active:
        teams = teams.where(Team.is_active)
        employees = employees.where(User.is_active)
    result = {"team": db.session.execute(teams.order_by(Team.name)).all(), "manager": [], "salesperson": []}
    for key, name, role in db.session.execute(employees.order_by(User.name)):
        result[role].append((key, name))
    return result


def _definitions(**options):
    return service.list_definitions(current_user, recipient_kind=True, **options)


def _assignment(kpi_id):
    if not 0 < kpi_id < 2**63:
        abort(404)
    rows = _definitions(kpi_id=kpi_id, limit=1)
    if not rows:
        abort(404)
    return rows[0]


def _period_page(kpi_id=None, page=1, *, current=False):
    return service.list_periods(current_user, kpi_id=kpi_id, current_only=current, limit=PAGE_SIZE + 1,
                                offset=(page - 1) * PAGE_SIZE)


@kpis.get("")
@login_required
def index():
    admin = current_user.role == "admin"
    page = _query(("page", "state", "measurement", "kind", "recipient") if admin else ("page",))
    recipients = _recipients() if admin else {}
    filters = {key: request.args.get(key, "") for key in ("state", "measurement", "kind", "recipient")}
    for key, choices in (("state", STATES), ("measurement", MEASUREMENTS), ("kind", recipients)):
        if filters[key] and filters[key] not in choices:
            abort(400)
    recipient = _id(filters["recipient"]) if filters["recipient"] else None
    if recipient and not any(key == recipient for key, _ in recipients.get(filters["kind"], ())):
        abort(400)
    definitions = _definitions(filters=filters | {"recipient": recipient} if admin else None,
                               offset=(page - 1) * PAGE_SIZE, limit=PAGE_SIZE + 1)
    visible = definitions[:PAGE_SIZE]
    if admin:
        people = {key: (group, name) for group in ("manager", "salesperson") for key, name in recipients[group]}
        team_names = dict(recipients["team"])
        for row in visible:
            conf = row["configuration"]
            row["kind"], row["recipient"] = (("team", team_names.get(conf["team_id"], "Team")) if conf["team_id"]
                                            else people.get(conf["user_id"], ("employee", "Employee")))
    saved = service.list_periods(current_user, current_only=True, actionable=True, limit=PAGE_SIZE + 1,
                                 kpi_ids=[row["id"] for row in visible])
    progress = service.batch_progress(current_user, [row["id"] for row in saved[:PAGE_SIZE]]) if saved else []
    if admin:
        names = {row["id"]: row["recipient"] for row in visible}
        for row in progress:
            row["recipient_label"] = names[row["kpi_id"]]
    return _page("kpis/index.html", statistics=True, assignments=visible, progress=progress,
                 filters=filters, recipients=recipients, states=STATES, measurements=MEASUREMENTS,
                 page=page, more=len(definitions) > PAGE_SIZE,
                 authorization_periods=progress, authorization_assignments=visible)


@kpis.get("/history")
@kpis.get("/<int:kpi_id>")
@login_required
def history(kpi_id=None):
    if kpi_id is not None and not 0 < kpi_id < 2**63:
        abort(404)
    page = _query(("page",))
    periods = _period_page(kpi_id, page)
    if kpi_id is not None and not periods:
        _assignment(kpi_id)
    return _page("kpis/history.html", periods=periods[:PAGE_SIZE], page=page, more=len(periods) > PAGE_SIZE,
                 assignment_id=kpi_id, statistics=True, authorization_periods=periods[:PAGE_SIZE])


@kpis.get("/periods/<int:period_id>")
@login_required
def period_detail(period_id):
    try:
        period = service.get_progress(current_user, period_id)
    except (PermissionError, service.KpiError):
        abort(404)
    return _page("kpis/history.html", periods=[period], single=True, page=1, more=False,
                 assignment_id=period["kpi_id"], statistics=True, authorization_periods=[period])


def _commit(operation, render_error, back):
    try:
        operation()
        db.session.commit()
    except PermissionError:
        db.session.rollback()
        abort(403)
    except (ValueError, TypeError) as exc:
        db.session.rollback()
        return render_error(str(exc) if isinstance(exc, ValueError) else "Enter valid KPI values."), 422
    except OperationalError as exc:
        db.session.rollback()
        if exc.orig.args[0] not in (1205, 1213):
            raise
        return render_error("Another change is in progress. Try again."), 409
    flash("KPI changes saved.", "success")
    return redirect(back, code=303)


def _configuration(values):
    return {**{key: values.get(key, "") for key in ("name", "description", "measurement_type", "unit",
                                                   "target_value", "comparison_operator")},
            "metric_key": (values.get("metric_key") or None) if values.get("measurement_type") == "automatic" else None}


def _form(values, *, assignment=None, error=None):
    return _page("kpis/form.html", values=values, assignment=assignment, error=error,
                 recipients=_recipients(active=True) if assignment is None else {}, catalog=automatic_kpi_options(),
                 modes=MODES)


@kpis.route("/new", methods=["GET", "POST"])
@require_roles("admin")
def create():
    values = request.form if request.method == "POST" else {
        "kind": "team", "measurement_type": "automatic", "period_type": "weekly",
        "comparison_operator": "gte", "unit": "count",
    }
    if request.method == "GET":
        return _form(values)

    def save():
        kind = values.get("kind")
        if kind not in ("team", "manager", "salesperson"):
            raise ValueError("Select a recipient type.")
        keys = [positive_id(item) for item in values.getlist("recipients")]
        if kind != "team":
            # Lock the requested employees before checking the submitted role and assigning.
            people = db.session.scalars(db.select(User).where(User.id.in_(keys)).order_by(User.id)
                                        .with_for_update().execution_options(populate_existing=True)).all()
            if any(user.role != kind for user in people):
                raise ValueError("Select employees with the specified role.")
        cadence = values.get("period_type")
        service.bulk_assign(current_user, team_ids=keys if kind == "team" else (),
                            user_ids=keys if kind != "team" else (), start_date=values.get("start_date"),
                            period_type=cadence, period_length=positive_id(values.get("period_length", "")) if cadence == "custom" else 1,
                            is_recurring=values.get("recurring") == "1", **_configuration(values))

    return _commit(save, lambda error: _form(values, error=error), url_for(".index"))


@kpis.route("/<int:kpi_id>/edit", methods=["GET", "POST"])
@require_roles("admin")
def edit(kpi_id):
    assignment = _assignment(kpi_id)
    mode = request.form.get("mode") if request.method == "POST" else request.args.get("mode", "future")
    if mode not in MODES:
        abort(400)
    if request.method == "POST":
        return _commit(lambda: service.edit_kpi(current_user, kpi_id, apply_to=mode, **_configuration(request.form)),
                       lambda error: _form(request.form, assignment=assignment, error=error), url_for(".index"))
    current = service.list_periods(current_user, kpi_id=kpi_id, current_only=True, limit=1)
    config = current[0] if mode == "current" and current else assignment
    return _form({**config["configuration"], "target_value": config["target"], "mode": mode}, assignment=assignment)


@kpis.post("/<int:kpi_id>/materialize")
@login_required
def materialize(kpi_id):
    return _commit(lambda: service.materialize_periods(current_user, kpi_id),
                   lambda error: _page("kpis/action.html", action_title="Generate due periods", error=error),
                   url_for(".history", kpi_id=kpi_id))


@kpis.route("/<int:kpi_id>/<any(deactivate,delete):operation>", methods=["GET", "POST"])
@require_roles("admin")
def assignment_action(kpi_id, operation):
    actions = {"deactivate": ("End assignment", "Future recurrence stops. Existing periods are retained.", service.deactivate_kpi),
               "delete": ("Permanently delete KPI", "This permanently deletes the assignment and all associated period history.", service.delete_kpi)}
    assignment = _assignment(kpi_id)
    title, description, action = actions[operation]

    def form(error=None):
        return _page("kpis/action.html", action_title=title, description=description,
                     item=assignment["configuration"]["name"], error=error, destructive=True)

    if request.method == "GET":
        return form()
    if request.form.get("confirm") != operation:
        return form("Confirm the requested action."), 422
    return _commit(lambda: action(current_user, kpi_id), form, url_for(".index"))


@kpis.route("/periods/<int:period_id>/<any(progress,finalize):operation>", methods=["GET", "POST"])
@require_roles("admin")
def period_action(period_id, operation):
    try:
        period = service.get_progress(current_user, period_id)
    except (PermissionError, service.KpiError):
        abort(404)
    manual = operation == "progress"
    if period["finalized_at"] or (manual and period["configuration"]["measurement_type"] != "manual") or (
        not manual and period["state"] != "ended"
    ):
        abort(409)

    def form(error=None):
        return _page("kpis/action.html", action_title="Record manual progress" if manual else "Finalize period",
                     description=None if manual else "The saved result and evidence will be frozen.",
                     item=period["configuration"]["name"], error=error, manual=manual,
                     unit=period["configuration"]["unit"], actual=request.form.get("actual", period["actual"]))

    if request.method == "GET":
        return form()
    action = (lambda: service.record_manual_progress(current_user, period_id, request.form.get("actual"))) if manual else (
        lambda: service.finalize_period(current_user, period_id)
    )
    return _commit(action, form, url_for(".period_detail", period_id=period_id))
