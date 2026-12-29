from flask import Blueprint, abort, make_response, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from extensions import db
from models import ActionApproval
from services.action_approval import approval_query, expired_meeting
from models.base import utc_storage_now
from services.workspace_authorization import RECORDS, refresh_grant
from utils.permissions import has_role


dashboard = Blueprint("dashboard", __name__)

NAVIGATION = {
    "admin": (
        ("overview", "Overview", "grid"), ("inbox", "Inbox", "inbox"),
        ("leads", "Leads", "people"),
        ("hot-leads", "Hot Leads", "people"),
        ("forgotten-leads", "Forgotten Leads", "people"),
        ("approvals", "Approvals", "check"),
        ("bookings", "Actions", "clock"), ("calendar", "Calendar", "calendar"),
        ("tasks", "Tasks", "check"), ("teams", "Teams", "people"),
        ("employees", "Employees", "person"), ("integration", "Agent integration", "inbox"), ("analytics", "Analytics", "chart"),
        ("kpis", "KPI Management", "award"),
        ("settings", "Settings", "settings"),
    ),
    "manager": (
        ("overview", "Overview", "grid"), ("inbox", "Inbox", "inbox"),
        ("leads", "Team Leads", "people"),
        ("hot-leads", "Hot Leads", "people"),
        ("forgotten-leads", "Forgotten Leads", "people"),
        ("approvals", "Approvals", "check"),
        ("bookings", "Actions", "clock"), ("calendar", "Team Calendar", "calendar"),
        ("tasks", "Team Tasks", "check"), ("my-team", "My Team", "people"),
        ("analytics", "Analytics", "chart"), ("kpis", "My KPIs", "award"),
    ),
    "salesperson": (
        ("overview", "My Day", "grid"), ("leads", "My Leads", "people"),
        ("hot-leads", "Hot Leads", "people"),
        ("approvals", "My Approvals", "check"),
        ("bookings", "My Actions", "clock"),
        ("calendar", "My Calendar", "calendar"), ("tasks", "My Tasks", "check"),
        ("analytics", "My Performance", "chart"), ("kpis", "My KPIs", "award"), ("settings", "Settings", "settings"),
    ),
}

ROLE_LABELS = {"admin": "Administrator", "manager": "Manager", "salesperson": "Salesperson"}
SECTIONS = {item[0] for items in NAVIGATION.values() for item in items}
THEMES = ("light", "dark", "system")


def _navigation():
    if not has_role(current_user, *NAVIGATION):
        abort(403)
    return NAVIGATION[current_user.role]


def render_workspace(template, section, title, *, statistics=False, **context):
    navigation = _navigation()
    live_sections = {"inbox", "leads", "hot-leads", "forgotten-leads", "bookings", "calendar", "tasks", "notifications", "approvals"}
    live = section in live_sections or statistics
    fragment = live and request.method == "GET" and request.headers.get("X-CRM-Fragment") == "1"
    live_record = any(key.endswith("_id") for key in (request.view_args or {})) or bool(request.args.get("lead_id"))
    grant = None
    if live:
        records = list(context.pop("authorization_records", ()))
        items = getattr(context.get("page"), "items", ())
        for record in [*items, *(context.get(key) for key in ("lead", "booking", "task"))]:
            table = getattr(record, "__tablename__", None)
            if table in RECORDS:
                records.append((table, record.id))
        grant = refresh_grant(current_user, context.get("statistics_context"), records,
                              context.pop("authorization_periods", ()),
                              context.pop("authorization_assignments", ()), fragment=fragment)
        if grant is None:
            abort(403)
    pending_count = None if fragment else db.session.scalar(
        approval_query(current_user).where(ActionApproval.state == "pending", ~expired_meeting(utc_storage_now()))
        .with_only_columns(db.func.count()))
    page = render_template(
        template, section=section, title=title, navigation=navigation,
        role_label=ROLE_LABELS[current_user.role], live=live, live_fragment=fragment, live_record=live_record,
        statistics=statistics, workspace_grant=grant, pending_approval_count=pending_count, **context,
    )
    if fragment and len(page.encode("utf-8")) > 512_000:
        return make_response("", 204)
    return page


@dashboard.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@dashboard.get("/")
@login_required
def index():
    from routes.reporting import overview

    return overview()


@dashboard.get("/workspace/<section>")
@login_required
def workspace(section):
    if section not in SECTIONS:
        abort(404)
    for key, label, icon in _navigation():
        if key == section:
            if section == "overview":
                return redirect(url_for("dashboard.index"))
            return render_workspace("dashboard/workspace.html", key, label, section_icon=icon)
    abort(403)


@dashboard.get("/design-system")
@login_required
def design_system():
    return render_workspace("dashboard/design_system.html", "design-system", "Design system")


@dashboard.post("/preferences/theme")
@login_required
def change_theme():
    navigation = _navigation()
    theme = request.form.get("theme")
    if theme not in THEMES:
        abort(400)
    current_user.theme = theme
    db.session.commit()

    section = request.form.get("section")
    if section == "design-system":
        target = url_for("dashboard.design_system")
    elif section != "overview" and any(section == key for key, _, _ in navigation):
        target = url_for("dashboard.workspace", section=section)
    else:
        target = url_for("dashboard.index")
    return redirect(target, code=303)
