from flask import Blueprint, abort, request, url_for
from flask_login import current_user
from utils.localization import translate
from sqlalchemy import or_, select

from extensions import db
from models import Team, User
from routes.dashboard import render_workspace
from routes.organization_forms import action_form, positive_id
from services.team_service import save_team, set_team_active
from services.user_service import (
    EMPLOYEE_ROLES, assign_salesperson, create_employee, edit_employee, reset_employee_password,
    set_employee_active,
)
from utils.permissions import get_scoped_or_404, require_roles, scoped_query


organization = Blueprint("organization", __name__)
ROLE_OPTIONS = (("manager", "Manager"), ("salesperson", "Salesperson"))
PASSWORD_FIELDS = (
    ("password", "Password", "password", (), True),
    ("confirmation", "Confirm password", "password", (), True),
)
SORT_OPTIONS = (
    ("name", "Name A–Z"), ("name-desc", "Name Z–A"),
    ("email", "Username A–Z"), ("role", "Role"), ("status", "Active first"),
)


@organization.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def _values(defaults):
    if request.method == "GET":
        return defaults
    return {key: request.form.get(key, "") for key in defaults}


def _employee(employee_id):
    employee = get_scoped_or_404(current_user, User, employee_id)
    if employee.role not in EMPLOYEE_ROLES:
        abort(404)
    return employee


def _team_options():
    teams = db.session.scalars(scoped_query(current_user, Team).order_by(Team.name, Team.id))
    return [("", "No team")] + [
        (str(team.id), team.name if team.is_active else f"{team.name} (inactive)") for team in teams
    ]


@organization.get("/workspace/employees")
@require_roles("admin")
def employees():
    q = request.args.get("q", "").strip()[:150]
    role, state = request.args.get("role", ""), request.args.get("status", "")
    team = request.args.get("team", "")
    sort = request.args.get("sort", "name")
    query = scoped_query(current_user, User).where(User.role.in_(EMPLOYEE_ROLES))
    if q:
        query = query.where(or_(User.name.contains(q, autoescape=True), User.email.contains(q, autoescape=True)))
    if role in EMPLOYEE_ROLES:
        query = query.where(User.role == role)
    if state in ("active", "inactive"):
        query = query.where(User.is_active == (state == "active"))
    if team == "none":
        query = query.where(User.team_id.is_(None))
    elif team.isascii() and team.isdecimal() and len(team) <= 18:
        query = query.where(User.team_id == int(team))
    order = {
        "name": User.name, "name-desc": User.name.desc(), "email": User.email,
        "role": User.role, "status": User.is_active.desc(),
    }.get(sort, User.name)
    page = db.paginate(query.order_by(order, User.name, User.id), per_page=10, max_per_page=10)
    return render_workspace(
        "organization/employees.html", "employees", "Employees", page=page,
        filters={"q": q, "role": role, "status": state, "team": team, "sort": sort},
        role_options=ROLE_OPTIONS, sort_options=SORT_OPTIONS,
        team_options=[("", "All teams"), ("none", "No team"), *_team_options()[1:]],
    )


@organization.route("/workspace/employees/new", methods=["GET", "POST"])
@organization.route("/workspace/employees/<int:employee_id>/edit", methods=["GET", "POST"])
@require_roles("admin")
def employee_form(employee_id=None):
    employee = _employee(employee_id) if employee_id is not None else None
    values = _values({
        "name": employee.name if employee else "",
        "email": employee.email if employee else "",
        "role": employee.role if employee else "salesperson",
        "team_id": str(employee.team_id) if employee and employee.team_id else "",
    })
    fields = (
        ("name", "Name", "text", (), True),
        ("email", "Username", "text", (), True),
        ("role", "Role", "select", ROLE_OPTIONS, True),
        ("team_id", "Salesperson team", "select", _team_options(), False),
    )

    def save():
        team_id = positive_id("team_id", optional=True)
        identity = {key: values[key] for key in ("name", "email", "role")}
        if employee is not None:
            edit_employee(employee_id, **identity, team_id=team_id, changed_by=current_user.id)
        else:
            create_employee(
                **identity, team_id=team_id, password=request.form.get("password", ""),
                confirmation=request.form.get("confirmation", ""), changed_by=current_user.id,
            )

    return action_form(
        "employees", "Edit employee" if employee is not None else "Create employee",
        url_for(".employees"), save, values=values,
        fields=fields if employee is not None else (*fields, *PASSWORD_FIELDS),
        details="Assign managers through Teams.",
        duplicate_message="An account with that username already exists.",
    )


@organization.route("/workspace/employees/<int:employee_id>/<action>", methods=["GET", "POST"])
@require_roles("admin")
def employee_action(employee_id, action):
    employee = _employee(employee_id)
    back = url_for(".employees")
    if action == "password":
        return action_form(
            "employees", "Reset password", back,
            lambda: reset_employee_password(
                employee_id, request.form.get("password", ""), request.form.get("confirmation", ""),
            ),
            fields=PASSWORD_FIELDS, details=translate(
                "Set a new password for {name}. Existing sessions will end.").format(name=employee.name),
        )
    if action not in ("deactivate", "reactivate"):
        abort(404)
    active = action == "reactivate"
    return action_form(
        "employees", f"{action.capitalize()} employee", back,
        lambda: set_employee_active(employee_id, active, changed_by=current_user.id), confirmation=action.capitalize(),
        details=translate("{name}'s existing sessions will end. Their historical records will be preserved.")
        .format(name=employee.name),
    )


@organization.get("/workspace/teams")
@require_roles("admin")
def teams():
    teams = db.session.scalars(scoped_query(current_user, Team).order_by(Team.name, Team.id)).all()
    return render_workspace("organization/teams.html", "teams", "Teams", teams=teams)


@organization.route("/workspace/teams/new", methods=["GET", "POST"])
@organization.route("/workspace/teams/<int:team_id>/edit", methods=["GET", "POST"])
@require_roles("admin")
def team_form(team_id=None):
    team = get_scoped_or_404(current_user, Team, team_id) if team_id is not None else None
    values = _values({
        "name": team.name if team else "", "color": team.color if team else "#4F46E5",
        "manager_id": str(team.manager_id) if team else "",
    })
    query = select(User).where(User.role == "manager", or_(
        User.team_id.is_(None), User.id == (team.manager_id if team else None)
    ))
    if team is None or team.is_active:
        query = query.where(User.is_active)
    managers = db.session.scalars(query.order_by(User.name, User.id))
    options = [("", "Select a manager"), *((str(user.id), f"{user.name} · {user.email}") for user in managers)]
    fields = (
        ("name", "Team name", "text", (), True),
        ("color", "Team color", "color", (), True),
        ("manager_id", "Manager", "select", options, True),
    )
    return action_form(
        "teams", "Edit team" if team is not None else "Create team", url_for(".teams"),
        lambda: save_team(name=values["name"], color=values["color"], manager_id=positive_id("manager_id"),
                          team_id=team_id, changed_by=current_user.id),
        values=values, fields=fields, details="Each team has one manager. A manager can manage one team.",
        duplicate_message="The team name or manager conflicts with an existing team.",
    )


def _members(team):
    if team is None:
        return []
    query = scoped_query(current_user, User).where(User.team_id == team.id, User.role.in_(EMPLOYEE_ROLES))
    return db.session.scalars(query.order_by(User.role, User.name, User.id)).all()


@organization.get("/workspace/teams/<int:team_id>")
@require_roles("admin")
def members(team_id):
    team = get_scoped_or_404(current_user, Team, team_id)
    return render_workspace(
        "organization/members.html", "teams", team.name, team=team, members=_members(team), can_edit=True,
    )


@organization.get("/workspace/my-team")
@require_roles("manager")
def my_team():
    team = db.session.scalar(scoped_query(current_user, Team))
    return render_workspace("organization/members.html", "my-team", "My Team", team=team, members=_members(team),
                            can_edit=False)


@organization.route("/workspace/teams/<int:team_id>/<action>", methods=["GET", "POST"])
@require_roles("admin")
def team_action(team_id, action):
    team = get_scoped_or_404(current_user, Team, team_id)
    back = url_for(".members", team_id=team_id)
    if action == "assign":
        query = select(User).where(
            User.role == "salesperson", or_(User.team_id.is_(None), User.team_id != team_id),
        )
        if team.is_active:
            query = query.where(User.is_active)
        people = db.session.scalars(query.order_by(User.name, User.id))
        options = [("", "Select a salesperson"), *((str(user.id), f"{user.name} · {user.email}") for user in people)]
        return action_form(
            "teams", "Assign salesperson", back,
            lambda: assign_salesperson(positive_id("employee_id"), team_id, changed_by=current_user.id),
            fields=(("employee_id", "Salesperson", "select", options, True),),
            values=_values({"employee_id": ""}),
            details=translate("Assign or transfer a salesperson to {name}.").format(name=team.name),
        )
    if action not in ("deactivate", "reactivate"):
        abort(404)
    return action_form(
        "teams", f"{action.capitalize()} team", back,
        lambda: set_team_active(team_id, action == "reactivate", changed_by=current_user.id),
        confirmation=action.capitalize(),
        details=translate("Change the status of {name}. Membership and historical records will be preserved.")
        .format(name=team.name),
    )
