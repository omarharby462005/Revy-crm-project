from flask import Blueprint, abort, request
from flask_login import current_user, login_required

from extensions import db
from models import Team, User
from services.action_approval import pending_approvals
from routes.dashboard import render_workspace
from services.analytics_metrics import METRICS
from services.reporting_workspace import PRESETS, SECTIONS, chart_series, filter_options, follow_up_customers, live_kpis, operational_details, selections
from utils.datetime_utils import from_utc_storage
from utils.localization import translate


reporting = Blueprint("reporting", __name__)


@reporting.after_request
def no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def _data(overview=False):
    try:
        return selections(current_user, request.args, overview=overview)
    except PermissionError:
        abort(403)
    except ValueError as exc:
        abort(400, str(exc))


def _context(period, report, filters):
    teams, employees = filter_options(current_user, period, filters["team"])
    performance = report["historical"]["performance"] if report["historical"] else {}
    names = {"team": dict(teams), "employee": dict(employees)}
    if current_user.role == "admin":
        # A scoped comparison may include an employee who has since transferred.
        for dimension, model in (("team", Team), ("employee", User)):
            missing = {key for key in performance.get(dimension, {}) if isinstance(key, int)} - names[dimension].keys()
            if missing:
                names[dimension].update(db.session.execute(db.select(model.id, model.name).where(model.id.in_(missing))).all())
    comparisons = {dimension: [(names[dimension].get(key, translate(key.replace("_", " ").title()) if isinstance(key, str) else ""),
                               values) for key, values in rows.items() if isinstance(key, str) or key in names[dimension]]
                   for dimension, rows in performance.items()}
    return dict(report=report, period=period, filters=filters, presets=PRESETS, report_sections=SECTIONS,
                metrics=METRICS, charts=chart_series(report), comparisons=comparisons,
                teams=teams, employees=employees, cairo=from_utc_storage,
                statistics_context=(report["scope"], report["team_id"], report["employee_id"],
                                    bool(report["snapshot"]), bool(report["historical"])))


def overview():
    period, report, filters, cards = _data(True)
    upcoming, priorities, pool, hot_leads = operational_details(current_user, period, report["source"])
    context = _context(period, report, filters)
    kpi_rows = live_kpis(current_user)
    if current_user.role == "admin":
        team_names = dict(context["teams"])
        for row in kpi_rows:
            row["recipient_label"] = team_names.get(row["configuration"]["team_id"], "Team")
    raw_page = request.args.get("follow_up_page", "1")
    if not raw_page.isascii() or not raw_page.isdecimal() or len(raw_page) > 6 or not 1 <= int(raw_page) <= 100_000:
        abort(404)
    follow_page = int(raw_page)
    follow_ups, follow_total = (follow_up_customers(current_user, follow_page)
                               if current_user.role == "salesperson" else ([], 0))
    pending = db.session.scalars(pending_approvals(current_user).limit(8)).all()
    context.update(pending_actions=pending, follow_ups=follow_ups, follow_total=follow_total, follow_page=follow_page, cards=cards, schedule=upcoming, priorities=priorities, pool=pool, kpi_rows=kpi_rows,
                   hot_leads=hot_leads)
    title = "My Day" if current_user.role == "salesperson" else "Overview"
    records = [("bookings", row.id) for row in upcoming] + [("tasks", row.id) for row in priorities]
    records.extend(("leads", lead.id) for lead, _ in follow_ups)
    records.extend(("leads", row.lead_id) for row in pending)
    return render_workspace("dashboard/index.html", "overview", title, statistics=True,
                            authorization_records=records, authorization_periods=kpi_rows, **context)


@reporting.get("/workspace/analytics")
@login_required
def analytics():
    period, report, filters, _ = _data()
    title = "My Performance" if current_user.role == "salesperson" else "Analytics"
    return render_workspace("dashboard/analytics.html", "analytics", title, statistics=True,
                            **_context(period, report, filters))
