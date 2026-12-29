from flask import Blueprint, abort, flash, redirect, request, url_for
from flask_login import current_user
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import selectinload

from extensions import db
from models import Activity, Booking, Lead, Team, User
from routes.dashboard import render_workspace
from services.action_approval import pending_approvals
from services.activity_service import (
    PROCEDURES, SECTIONS, delete_activity, profile_records, save_activity, timeline_details, validate_description,
)
from services.agent_conversation import profile_conversation
from services.agent_service import booking_contexts
from services.booking_service import action_history_summaries, booking_summaries, is_overdue
from services.hot_leads import has_meeting, meeting_summaries
from services.lead_service import (
    BATCH_LIMIT, OPEN_STATUSES, SOURCES, STATUS_OPTIONS, DuplicateLeadError, LeadAccessError, LeadChangeError,
    change_ownership, change_sales_status, create_manual_lead,
    interest_band, interest_expression, interest_score, lock_lead_for_edit, retained_messages,
)
from utils.datetime_utils import from_utc_storage, to_utc_storage, utc_now
from utils.localization import localized_date, translate
from utils.return_context import return_url
from utils.permissions import (
    can_cancel_or_reschedule_booking, can_edit_lead_profile, can_manage_lead_ownership, can_record_booking_outcome,
    eligible_team_member, get_scoped_or_404, has_role,
    incoming_booking_exists, lead_needs_owner_attention, owns_visible_manual_activity, require_roles, scoped_query,
    shared_leads, workspace_lead_query,
)
from services.action_queries import LEGACY_TYPES, customer_search


leads = Blueprint("leads", __name__)
SORT = (("recent", "Latest interaction"), ("oldest", "Oldest interaction"),
        ("interest", "Highest interest"), ("interest-low", "Lowest interest"), ("phone", "Phone number"))
TEAM_ROLES = ("admin", "manager")
ALL_ROLES = (*TEAM_ROLES, "salesperson")


@leads.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def _id(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 19 or not 0 < int(value) < 2**63:
        raise LeadChangeError("Invalid selection.")
    return int(value)


def _options():
    actor = current_user
    teams = db.session.scalars(scoped_query(actor, Team).order_by(Team.name, Team.id)).all()
    employees = db.session.scalars(scoped_query(actor, User).where(
        User.role.in_(("manager", "salesperson")), User.team_id.in_([team.id for team in teams]),
    ).order_by(User.name, User.id)).all()
    return teams, employees


def _ownership_actions(actor, lead, teams):
    actions = {}
    for action in ("claim", "assign", "transfer"):
        choices = [team for team in teams if can_manage_lead_ownership(actor, lead, action, team)]
        if choices:
            actions[action] = choices
    source = next((team for team in teams if team.id == lead.team_id), None)
    if can_manage_lead_ownership(actor, lead, "release", source):
        actions["release"] = []
    return actions


LIST_FILTERS = ("q", "source", "interest", "status", "returning", "sort", "team", "employee",
                "classification", "ownership")


def _legacy_filters():
    return {key: request.args[key] for key in (*LIST_FILTERS, "page")
            if key != "classification" and key in request.args}


OPPORTUNITY_TABS = {"active": "Active", "closed_won": "Closed Won", "closed_lost": "Closed Lost", "all": "All"}


def _page(inbox=False, attention=False, hot=False, forgotten=False):
    actor = current_user
    admin = has_role(actor, "admin")
    manages = has_role(actor, *TEAM_ROLES)
    teams, employees = _options() if manages else ([], [])
    filters = {key: request.args.get(key, "").strip() for key in LIST_FILTERS}
    filters["q"] = filters["q"][:150]
    score = interest_expression()
    query = scoped_query(actor, Lead)
    if hot:
        query = query.where(has_meeting(), Lead.sales_status.in_(OPEN_STATUSES))
    if forgotten:
        future_action = select(Booking.id).where(
            Booking.lead_id == Lead.id,
            Booking.type.in_(('call', 'meeting')),
            Booking.status == 'scheduled',
            Booking.start_at > to_utc_storage(utc_now()),
        ).exists()
        query = query.where(Lead.sales_status.in_(OPEN_STATUSES), ~future_action)
    if attention:
        query = query.where(lead_needs_owner_attention())
    if filters["classification"] == "opportunity":
        query = query.where(Lead.converted_at.is_not(None))
    elif filters["classification"] == "lead":
        query = query.where(Lead.converted_at.is_(None))
    elif filters["classification"]:
        abort(404)
    if filters["ownership"]:
        if not admin or inbox or filters["ownership"] != "unassigned":
            abort(404)
        query = query.where(shared_leads())
    if inbox:
        query = workspace_lead_query(actor).where(query.whereclause, shared_leads())
    elif not admin:
        query = query.where(Lead.team_id.is_not(None))

    if filters["q"]:
        query = query.where(customer_search(filters["q"], include_description=True))
    if filters["source"] in SOURCES:
        query = query.where(Lead.source == filters["source"])
    if filters["status"] == "active":
        query = query.where(Lead.sales_status.in_(OPEN_STATUSES))
    elif filters["status"] in dict(STATUS_OPTIONS):
        query = query.where(Lead.sales_status == filters["status"])
    elif not (inbox or attention or hot or forgotten):
        query = query.where(Lead.sales_status.in_(OPEN_STATUSES))
    if filters["returning"] in ("yes", "no"):
        query = query.where(Lead.return_count > 0 if filters["returning"] == "yes" else Lead.return_count == 0)
    if filters["interest"] in ("Cold", "Warm", "Hot"):
        lower, upper = {"Cold": (0, 49), "Warm": (50, 79), "Hot": (80, 100)}[filters["interest"]]
        query = query.where(score.between(lower, upper))
    if filters["team"]:
        if inbox or not admin or filters["team"] not in {str(team.id) for team in teams}:
            abort(404)
        query = query.where(Lead.team_id == int(filters["team"]))
    if filters["employee"]:
        if inbox or not manages:
            abort(404)
        if filters["employee"] == "pool":
            query = query.where(Lead.team_id.is_not(None), Lead.assigned_user_id.is_(None))
        elif filters["employee"] in {str(user.id) for user in employees}:
            query = query.where(Lead.assigned_user_id == int(filters["employee"]))
        else:
            abort(404)
    order = {
        "oldest": Lead.last_message_at, "interest": score.desc(), "interest-low": score,
        "phone": Lead.phone_number,
    }.get(filters["sort"], Lead.last_message_at.desc())
    ordering = (Lead.last_message_at.is_(None), order) if filters["sort"] in ("", "recent", "oldest") else (order,)
    page = db.paginate(
        query.options(selectinload(Lead.team), selectinload(Lead.assigned_user)).order_by(*ordering, Lead.id),
        per_page=10, max_per_page=10,
    )

    view = "hot-leads" if hot else "forgotten-leads" if forgotten else "inbox" if inbox else "leads"
    endpoint = (".hot_leads" if hot else ".forgotten_leads" if forgotten else ".inbox" if inbox else
                ".owner_attention" if attention else ".leads_index")
    title = ("Hot Leads" if hot else "Forgotten Leads" if forgotten else "Owner attention" if attention else "Shared Inbox" if inbox else
             "Leads" if admin else "Team Leads" if manages else "My Leads")
    incoming_ids = set()
    if manages and page.items:
        incoming_ids = set(db.session.scalars(select(Lead.id).where(
            Lead.id.in_([lead.id for lead in page.items]), shared_leads(), incoming_booking_exists(),
        )))
    return render_workspace(
        "leads/list.html", view, title, page=page, inbox=inbox, attention=attention, admin=admin,
        manages=manages, teams=teams, employees=employees, filters=filters, endpoint=endpoint,
        sort_options=SORT, statuses=STATUS_OPTIONS, open_statuses=OPEN_STATUSES,
        hot=hot, forgotten=forgotten, meetings=meeting_summaries(actor, [lead.id for lead in page.items]) if hot else {},
        action_labels=action_history_summaries(actor, page.items) if forgotten else {},
        labels=dict(STATUS_OPTIONS), booking_labels=booking_summaries(actor, page.items),
        interest_score=interest_score, interest_band=interest_band, cairo=from_utc_storage,
        incoming_ids=incoming_ids,
        actions={lead.id: _ownership_actions(actor, lead, teams) for lead in page.items},
        can_write=can_edit_lead_profile,
        eligible_employees=[employee for employee in employees if any(
            eligible_team_member(employee, team) for team in teams
        )],
    )


@leads.get("/workspace/opportunities")
@require_roles(*ALL_ROLES)
def opportunities():
    tab = request.args.get("tab", "active")
    if tab not in OPPORTUNITY_TABS and not (tab == "unassigned" and has_role(current_user, "admin")):
        abort(404)
    filters = _legacy_filters()
    filters["classification"] = "opportunity"
    if tab == "unassigned":
        filters["ownership"] = "unassigned"
    elif tab != "all":
        filters["status"] = tab
    return redirect(url_for(".leads_index", **filters))


@leads.get("/workspace/inbox")
@require_roles(*TEAM_ROLES)
def inbox():
    tab = request.args.get("tab")
    if tab is not None:
        if tab not in ("leads", "opportunities"):
            abort(404)
        filters = _legacy_filters()
        return redirect(url_for(".inbox", classification="lead" if tab == "leads" else "opportunity", **filters))
    return _page(inbox=True)


@leads.get("/workspace/leads")
@require_roles(*ALL_ROLES)
def leads_index():
    return _page()


@leads.get("/workspace/hot-leads")
@require_roles(*ALL_ROLES)
def hot_leads():
    return _page(hot=True)


@leads.get("/workspace/forgotten-leads")
@require_roles(*TEAM_ROLES)
def forgotten_leads():
    return _page(forgotten=True)


@leads.get("/workspace/leads/owner-attention")
@require_roles("admin")
def owner_attention():
    return _page(attention=True)


@leads.route("/workspace/leads/new", methods=["GET", "POST"])
@require_roles("admin")
def create():
    back = url_for(".leads_index")
    fields = ("phone_number", "source", "description")
    values = {field: request.form.get(field, "") for field in fields}
    duplicate_id = None

    def form(error=None):
        return render_workspace("leads/create.html", "leads", "Create lead", values=values, back=back,
                                error=error, duplicate_id=duplicate_id)

    def save():
        nonlocal duplicate_id
        if request.form.keys() - {*fields, "csrf_token"} or any(
            len(request.form.getlist(key)) != 1 for key in request.form
        ):
            raise LeadChangeError("The form contains unsupported fields.")
        try:
            create_manual_lead(current_user.id, **values)
        except DuplicateLeadError as exc:
            duplicate_id = exc.lead_id
            raise

    return _save(save, url_for(".inbox", q=values["phone_number"]), form) if request.method == "POST" else form()


@leads.get("/workspace/leads/<int:lead_id>")
@require_roles(*ALL_ROLES)
def detail(lead_id):
    lead = db.session.scalar(workspace_lead_query(current_user).where(Lead.id == lead_id))
    if lead is None:
        abort(404)
    section = request.args.get("section", "timeline")
    if section not in (*SECTIONS, "procedures", "bookings"):
        abort(404)
    if section in ("procedures", "bookings"):
        section = "actions"
    page = profile_records(current_user, lead.id, section)
    score = interest_score(lead.message_count, lead.return_count)
    writable = can_edit_lead_profile(current_user, lead, lead.team)
    attention = lead.converted_at is not None and has_role(current_user, "admin") and db.session.scalar(
        select(Lead.id).where(Lead.id == lead_id, lead_needs_owner_attention()),
    ) is not None
    ownership_available = has_role(current_user, *TEAM_ROLES)
    teams, _ = _options() if ownership_available else ([], [])
    incoming = lead.converted_at is not None and lead.team_id is None and db.session.scalar(
        select(Lead.id).where(Lead.id == lead.id, incoming_booking_exists()),
    ) is not None
    actions = _ownership_actions(current_user, lead, teams) if ownership_available else {}
    section_name = "leads"
    back = ".leads_index"
    if lead.team_id is None and has_role(current_user, "manager"):
        back = ".inbox"
    list_origin = request.args.get("list_origin") or request.args.get("hot_origin")
    list_back = return_url("action", list_origin, lead_id=lead_id)
    list_views = {url_for(".hot_leads"): ("hot-leads", "Hot Leads"),
                  url_for(".leads_index"): ("leads", "Leads"), url_for(".inbox"): ("inbox", "Inbox"),
                  url_for(".owner_attention"): ("leads", "Owner attention")}
    origin_view = list_views.get(list_back.split("?", 1)[0]) if list_back else None
    if not origin_view:
        list_origin = list_back = None
        origin_view = (section_name, "Inbox" if back == ".inbox" else "Leads")
    return render_workspace(
        "leads/detail.html", origin_view[0], "Lead profile",
        lead=lead, score=score, band=interest_band(score), list_origin=list_origin, back_label=origin_view[1],
        labels=dict(STATUS_OPTIONS), statuses=STATUS_OPTIONS, open_statuses=OPEN_STATUSES, cairo=from_utc_storage,
        pending_actions=db.session.scalars(pending_approvals(current_user, lead_id=lead.id).limit(10)).all(),
        messages=profile_conversation(current_user, lead, retained_messages(current_user, lead_id)),
        ai_contexts=booking_contexts(lead_id), page=page, panel=section, sections=SECTIONS,
        writable=writable, actions=actions, attention=attention, now=to_utc_storage(utc_now()),
        transitions=timeline_details(page.items, translate=translate, format_date=localized_date)
        if section == "timeline" else {},
        may_edit=owns_visible_manual_activity, legacy_types=LEGACY_TYPES, is_overdue=is_overdue,
        back=list_back or url_for(back, classification="opportunity" if lead.converted_at else "lead"), incoming=incoming, booking_summary=booking_summaries(current_user, [lead])[lead.id],
        can_reschedule=can_cancel_or_reschedule_booking, can_record_outcome=can_record_booking_outcome,
    )


@leads.route("/workspace/leads/<int:lead_id>/description", methods=["GET", "POST"])
@require_roles(*ALL_ROLES)
def description(lead_id):
    lead = get_scoped_or_404(current_user, Lead, lead_id)
    if not can_edit_lead_profile(current_user, lead, lead.team):
        abort(404)
    back = _profile_return(lead_id)
    values = request.form if request.method == "POST" else {
        "description": lead.description or "", "customer_name": lead.customer_name or "",
        "company_name": lead.company_name or "",
    }

    def form(error=None):
        return render_workspace("leads/profile_form.html", "leads", "Edit customer information",
                                lead=lead, kind="description", back=back, values=values, error=error)

    def update_description():
        _, locked = lock_lead_for_edit(current_user.id, lead_id)
        locked.description = validate_description(values.get("description", ""))
        for field in ("customer_name", "company_name"):
            if field in values:
                value = values[field].strip()
                if len(value) > 150 or any(ord(character) < 32 for character in value):
                    raise LeadChangeError("Enter names of 150 characters or fewer without control characters.")
                setattr(locked, field, value or None)

    return _save(update_description, back, form) if request.method == "POST" else form()


@leads.route("/workspace/leads/<int:lead_id>/activities/<kind>/new", methods=["GET", "POST"])
@leads.route("/workspace/leads/<int:lead_id>/activities/<kind>/<int:activity_id>/<operation>",
             methods=["GET", "POST"])
@require_roles(*ALL_ROLES)
def activity_form(lead_id, kind, activity_id=None, operation="edit"):
    lead = get_scoped_or_404(current_user, Lead, lead_id)
    if kind == "procedure" and activity_id is None:
        abort(404)
    if (kind not in ("procedure", "note") or operation not in ("edit", "delete")
            or not can_edit_lead_profile(current_user, lead, lead.team)):
        abort(404)
    record = None
    if activity_id is not None:
        record = db.session.scalar(select(Activity).where(Activity.id == activity_id, Activity.lead_id == lead_id))
        if not owns_visible_manual_activity(current_user, record) or (record.type == "note") != (kind == "note"):
            abort(404)
    back = _profile_return(lead_id, section="notes" if kind == "note" else "procedures")
    values = request.form if request.method == "POST" else {
        "description": record.description if record else "",
        "outcome": record.outcome or "" if record else "",
        "type": record.type if record else PROCEDURES[0],
        "occurred_at": from_utc_storage(record.occurred_at if record else to_utc_storage(utc_now()))
        .strftime("%Y-%m-%dT%H:%M:%S"),
    }
    title = f"{'Delete' if operation == 'delete' else 'Edit' if record else 'Add'} {kind}"

    def form(error=None):
        return render_workspace("leads/profile_form.html", "leads", title, lead=lead, kind=kind, back=back,
                                values=values, procedures=PROCEDURES, deleting=operation == "delete", error=error)

    def mutate():
        if operation == "delete":
            delete_activity(current_user.id, lead_id, kind, activity_id)
        else:
            save_activity(current_user.id, lead_id, kind, values, activity_id)

    return _save(mutate, back, form) if request.method == "POST" else form()


def _profile_return(lead_id, **args):
    origin = request.args.get("origin") or request.form.get("origin")
    return (return_url("action", origin, lead_id=lead_id)
            or url_for(".detail", lead_id=lead_id, **args))


def _save(operation, back, render_error=None, *, section="leads", success_back=None):
    try:
        operation()
        db.session.commit()
    except LeadChangeError as exc:
        db.session.rollback()
        if render_error is not None:
            if isinstance(exc, LeadAccessError):
                abort(404)
            return render_error(str(exc)), 422
        return render_workspace("leads/conflict.html", section, "Change unavailable",
                                message=str(exc), back=back), 409
    except OperationalError as exc:
        db.session.rollback()
        if exc.orig.args[0] not in (1205, 1213):
            raise
        return render_workspace("leads/conflict.html", section, "Change unavailable",
                                message="Another change is in progress. Reload and try again.", back=back), 409
    flash("Changes saved.", "success")
    return redirect(success_back() if success_back else back, code=303)


@leads.post("/workspace/leads/ownership", defaults={"attention": False, "opportunity": False})
@leads.post("/workspace/leads/owner-attention/ownership", defaults={"attention": True, "opportunity": False})
@leads.post("/workspace/opportunities/ownership", defaults={"opportunity": True, "attention": False})
@require_roles(*TEAM_ROLES)
def ownership(attention=False, opportunity=False):
    if attention and not has_role(current_user, "admin"):
        abort(403)
    action = request.form.get("action")
    back = (url_for(".inbox") if action == "claim" else
            url_for(".owner_attention" if attention else ".leads_index"))

    def operation():
        raw_ids = request.form.getlist("lead_id")
        if len(raw_ids) > BATCH_LIMIT:
            raise LeadChangeError("Select up to 50 leads.")
        if attention and action not in {"assign", "transfer", "release"}:
            raise LeadChangeError("This correction is unavailable.")
        team, employee = request.form.get("team_id"), request.form.get("employee_id")
        scope = _ownership_scope(attention, opportunity)

        change_ownership(
            current_user.id, [_id(value) for value in raw_ids], action,
            team_id=_id(team) if team else None, employee_id=_id(employee) if employee else None,
            record_filter=scope,
        )

    ids = request.form.getlist("lead_id")
    origin = request.form.get("origin")
    lead_id = int(ids[0]) if len(ids) == 1 and ids[0].isascii() and ids[0].isdecimal() and len(ids[0]) <= 19 else None
    fallback = return_url("action", request.form.get("list_origin")) or back
    destination = lambda: return_url("action", origin, lead_id=lead_id) or fallback
    return _save(operation, destination(), success_back=destination if origin else None)


@leads.get("/workspace/leads/<int:lead_id>/<action>", defaults={"attention": False, "opportunity": False})
@leads.get("/workspace/leads/owner-attention/<int:lead_id>/<action>", defaults={"attention": True, "opportunity": False})
@leads.get("/workspace/opportunities/<int:lead_id>/<action>", defaults={"opportunity": True, "attention": False})
@require_roles(*TEAM_ROLES)
def ownership_form(lead_id, action, attention=False, opportunity=False):
    admin = has_role(current_user, "admin")
    if attention and not admin:
        abort(403)
    scope = _ownership_scope(attention, opportunity)
    record = db.session.scalar(scoped_query(current_user, Lead).where(Lead.id == lead_id, scope))
    if record is None or (attention and action == "claim"):
        abort(404)
    teams, employees = _options()
    actions = _ownership_actions(current_user, record, teams)
    if action not in actions:
        abort(404)
    choices = actions[action]
    back = (url_for(".inbox") if action == "claim" else
            url_for(".owner_attention" if attention else ".leads_index"))
    origin = request.args.get("origin")
    list_origin = request.args.get("list_origin")
    back = return_url("action", origin, lead_id=lead_id) or back
    return render_workspace(
        "leads/ownership.html", "inbox" if action == "claim" else "leads",
        {"claim": "Claim lead", "assign": "Assign or reassign lead", "transfer": "Transfer lead",
         "release": "Release to Shared Inbox"}[action],
        lead=record, action=action, admin=admin, attention=attention, opportunity=opportunity, back=back,
        origin=origin, list_origin=list_origin,
        teams=choices,
        employees=[user for user in employees if any(eligible_team_member(user, team) for team in choices)],
    )


def _ownership_scope(attention, opportunity):
    if attention:
        return lead_needs_owner_attention()
    return Lead.converted_at.is_not(None) if opportunity else Lead.id.is_not(None)


@leads.post("/workspace/leads/<int:lead_id>/status")
@require_roles(*ALL_ROLES)
def sales_status(lead_id):
    get_scoped_or_404(current_user, Lead, lead_id)
    origin = return_url("action", request.args.get("origin"), lead_id=lead_id)
    return _save(lambda: change_sales_status(current_user.id, lead_id, request.form.get("status")),
                 origin or (_profile_return(lead_id) if request.form.get("from_profile") == "1"
                            else url_for(".leads_index")))


@leads.route("/workspace/opportunities/<int:lead_id>/status/<operation>", methods=["GET", "POST"])
@require_roles(*ALL_ROLES)
def opportunity_status(lead_id, operation):
    lead = get_scoped_or_404(current_user, Lead, lead_id)
    if (operation not in ("opportunity", "close", "reopen") or (operation == "opportunity" and not lead.converted_at)
            or not can_edit_lead_profile(current_user, lead, lead.team)
            or (operation == "reopen") == (lead.sales_status in OPEN_STATUSES)):
        abort(404)
    back = _profile_return(lead_id)
    options = [(key, label) for key, label in STATUS_OPTIONS if (key in OPEN_STATUSES) == (operation != "close")]
    if operation == "reopen":
        options = [("follow_up", "Follow up")]
    title = {"opportunity": "Update sales status", "close": "Close customer", "reopen": "Reopen customer"}[operation]

    def form(error=None):
        return render_workspace("leads/opportunity_status.html", "leads", title, lead=lead,
                                options=options, error=error, back=back)

    if request.method == "POST":
        if (operation == "opportunity" and request.form.get("from_list") == "1"
                and not return_url("action", request.args.get("origin"), lead_id=lead_id)):
            back = url_for(".leads_index", classification="opportunity")
        return _save(lambda: change_sales_status(current_user.id, lead_id, request.form.get("status"),
                                                 operation=operation), back, form, section="leads")
    return form()
