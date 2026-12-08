import re
from uuid import uuid4
from datetime import date, datetime, timedelta

from flask import Blueprint, abort, request, url_for
from flask_login import current_user
from sqlalchemy import func, not_, or_
from sqlalchemy.orm import selectinload

from extensions import db
from models import ActionApproval, Activity, Booking, Lead
from models.base import utc_storage_now
from routes.dashboard import render_workspace
from routes.leads import ALL_ROLES, TEAM_ROLES, _id, _options, _save, prevent_caching
from services.agent_service import booking_contexts
from services.action_approval import approval_query, deadline_start, expired_meeting, pending_approvals
from services.booking_service import (
    ACTIONS, SOURCES, STATUSES, TYPES, change_booking, claim_booking, create_human_action, is_overdue,
)
from services.action_queries import LEGACY_TYPES, action_page, booking_team, customer_search, legacy_actions, legacy_team, legacy_type, manager_action_scope
from services.calendar_service import calendar_date, calendar_return, return_query
from services.lead_service import interest_band, interest_score
from utils.datetime_utils import CAIRO, cairo_day_start, from_utc_storage, utc_now
from utils.permissions import (
    can_cancel_or_reschedule_booking, can_edit_lead_profile,
    can_record_booking_outcome, eligible_team_member, get_scoped_or_404, has_role,
    incoming_bookings, require_roles, scoped_query, shared_leads, workspace_lead_query,
)


from utils.phone_utils import normalize_egyptian_phone
from utils.return_context import return_url


bookings = Blueprint("bookings", __name__)
bookings.after_request(prevent_caching)
APPROVAL_STATUSES = {"pending": "Pending Approval", "denied": "Denied", "expired": "Expired"}


def _phone_search(value):
    try:
        return normalize_egyptian_phone(value)
    except ValueError:
        partial = value.translate(str.maketrans("", "", " ()-"))
        if 4 <= len(partial) <= 16 and partial.lstrip("+").isascii() and partial.lstrip("+").isdecimal():
            return partial
    return None


def _list(incoming=False):
    actor = current_user
    admin = has_role(actor, "admin")
    manages = has_role(actor, *TEAM_ROLES)
    teams, employees = _options() if manages and not incoming else ([], [])
    query = scoped_query(actor, Booking)
    if incoming:
        query = query.where(incoming_bookings())
    elif has_role(actor, "manager"):
        query = query.where(manager_action_scope(actor))
    filters = {key: request.args.get(key, "").strip() for key in
               ("q", "type", "source", "status", "from_date", "to_date", "employee", "team", "sort")}
    error = None
    history = legacy_actions(actor)
    proposals = approval_query(actor)
    proposal_time = func.coalesce(deadline_start(), ActionApproval.original["start_at"].as_string())
    now = utc_storage_now()
    selected_status = filters["status"]
    expired = expired_meeting(now)
    if selected_status in APPROVAL_STATUSES:
        query = query.where(False)
        proposals = proposals.where(expired if selected_status == "expired" else
                                    (ActionApproval.state == selected_status) & ~expired)
    elif selected_status:
        proposals = proposals.where(False)
    else:
        proposals = proposals.where(ActionApproval.state == "pending")
    if filters["q"]:
        match = customer_search(filters["q"][:150])
        query = query.where(Booking.lead.has(match))
        history = history.where(Activity.lead.has(match))
    if filters["type"]:
        history = history.where(legacy_type() == filters["type"])
    if filters["source"] not in ("", "manual") or filters["status"] not in ("", "completed"):
        history = history.where(False)
    for key, choices in (("type", TYPES), ("source", SOURCES), ("status", STATUSES)):
        if filters[key] in choices:
            query = query.where(getattr(Booking, key) == filters[key])
    try:
        for key in ("from_date", "to_date"):
            if not filters[key]:
                continue
            day = date.fromisoformat(filters[key])
            if day.year < 1001:
                raise ValueError
            if key == "to_date":
                day += timedelta(days=1)
            instant = cairo_day_start(day)
            query = query.where(Booking.start_at >= instant if key == "from_date" else Booking.start_at < instant)
            history = history.where(Activity.occurred_at >= instant if key == "from_date" else Activity.occurred_at < instant)
            proposals = proposals.where(proposal_time >= instant.isoformat() if key == "from_date"
                                        else proposal_time < instant.isoformat())
        if filters["from_date"] and filters["to_date"] and filters["from_date"] > filters["to_date"]:
            raise ValueError
    except (ValueError, OverflowError):
        error = "Select a valid Cairo date range."
    if filters["team"]:
        if not admin or filters["team"] not in {str(team.id) for team in teams}:
            abort(404)
        query = query.where(booking_team() == int(filters["team"]))
        history = history.where(legacy_team() == int(filters["team"]))
    if filters["employee"]:
        if filters["employee"] not in {str(user.id) for user in employees}:
            abort(404)
        query = query.where(Booking.assigned_user_id == int(filters["employee"]))
        history = history.where(Activity.user_id == int(filters["employee"]))
    if error:
        query = query.where(False)
        history = history.where(False)
    order = {"latest": Booking.start_at.desc(), "created": Booking.created_at.desc()}
    page = action_page(query, history, per_page=10, sort=filters["sort"]) if not incoming else db.paginate(query.options(selectinload(Booking.lead).selectinload(Lead.team),
                                     selectinload(Booking.assigned_user))
                       .order_by(order.get(filters["sort"], Booking.start_at), Booking.id),
                       per_page=10, max_per_page=10)
    visible_leads = set()
    if page.items and not incoming:
        visible_leads = {lead.id for lead in db.session.scalars(workspace_lead_query(actor).where(
            Lead.id.in_([booking.lead_id for booking in page.items]),
        ))}
    title = "Shared Inbox" if incoming else "My Actions" if not manages else "Actions"
    pending = proposals.order_by(ActionApproval.submitted_at.desc(), ActionApproval.id.desc())
    if filters["q"]:
        pending = pending.where(customer_search(filters["q"][:150]))
    if filters["type"]:
        pending = pending.where(ActionApproval.proposal["kind"].as_string() == filters["type"])
    if filters["team"]:
        pending = pending.where(Lead.team_id == int(filters["team"]))
    if filters["employee"]:
        pending = pending.where(Lead.assigned_user_id == int(filters["employee"]))
    if filters["source"]:
        source = ActionApproval.booking.has(Booking.source == filters["source"])
        pending = pending.where(or_(source, ActionApproval.booking_id.is_(None))
                                if filters["source"] == "manual" else source)
    pending_rows = [] if incoming or error else db.session.scalars(pending.options(
        selectinload(ActionApproval.lead)).limit(20)).all()
    return render_workspace("bookings/list.html", "inbox" if incoming else "bookings", title,
                            incoming=incoming, admin=admin, page=page, filters=filters, error=error,
                            pending_actions=pending_rows,
                            authorization_records=[("leads", row.lead_id) for row in pending_rows],
                            teams=teams, employees=employees, sources=SOURCES, statuses=STATUSES | APPROVAL_STATUSES,
                            types=TYPES, legacy_types=LEGACY_TYPES,
                            overdue_ids={item.id for item in page.items if isinstance(item, Booking)
                                         and is_overdue(item, utc_storage_now())},
                            visible_leads=visible_leads, interest_score=interest_score, interest_band=interest_band,
                            cairo=from_utc_storage, endpoint=".incoming" if incoming else ".index")


@bookings.get("/workspace/actions")
@bookings.get("/workspace/bookings")
@require_roles(*ALL_ROLES)
def index():
    return _list()


@bookings.get("/workspace/inbox/bookings")
@require_roles(*TEAM_ROLES)
def incoming():
    return _list(incoming=True)


def _customers():
    query = scoped_query(current_user, Lead)
    if has_role(current_user, "manager"):
        query = query.where(Lead.team_id.is_not(None))
    return query


def _calendar_context():
    settings = calendar_return(request.args.get("calendar", ""), current_user, utc_now().astimezone(CAIRO).date())
    return (url_for("calendar.index", **settings), {"calendar": return_query(settings)}) if settings else (None, {})


def _retry_values(values, *, lead_id=None, booking_id=None, operation=None):
    retry = request.args.get("retry")
    if not retry:
        return values
    from routes.approvals import may_replace, may_resubmit
    from services.action_approval import approval_query

    try:
        key = _id(retry)
    except ValueError:
        abort(404)
    row = db.session.scalar(approval_query(current_user).where(ActionApproval.id == key))
    if row is None or (booking_id is None and (row.lead_id != lead_id or row.operation not in ("schedule", "record"))):
        abort(404)
    if booking_id is not None and (row.booking_id != booking_id or row.operation != operation):
        abort(404)
    pending = db.session.scalar(db.select(ActionApproval.pending_booking_id).where(
        ActionApproval.pending_booking_id == booking_id)) if booking_id is not None else None
    if not (may_resubmit(row, current_user, {pending}) or may_replace(row, current_user)):
        abort(404)
    proposal = row.proposal
    values.update(type=proposal["kind"], action_mode=proposal.get("mode"), classification=proposal.get("classification"),
                  description=proposal.get("description") or "", outcome=proposal.get("outcome") or "")
    if proposal.get("start_at"):
        start = from_utc_storage(datetime.fromisoformat(proposal["start_at"]))
        values.update(date=start.date().isoformat(), time=start.time().isoformat())
    return values


@bookings.route("/workspace/actions/new", methods=["GET", "POST"])
@bookings.route("/workspace/bookings/new", methods=["GET", "POST"])
@require_roles(*ALL_ROLES)
def create():
    calendar_back, calendar_args = _calendar_context()
    date_value, time_value = "", ""
    if calendar_back:
        try:
            date_value = calendar_date(request.args.get("date", "")).isoformat()
        except ValueError:
            pass
        requested_time = request.args.get("time", "")
        if re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", requested_time):
            time_value = requested_time
        if date_value:
            calendar_args["date"] = date_value
        if time_value:
            calendar_args["time"] = time_value
    values = request.form if request.method == "POST" else {"date": date_value, "time": time_value,
                                                            "request_key": uuid4().hex}
    raw_id = values.get("lead_id", "") if request.method == "POST" else request.args.get("lead_id", "")
    lead = None
    if raw_id:
        try:
            lead_id = _id(raw_id)
        except ValueError:
            abort(404)
        lead = db.session.scalar(_customers().where(Lead.id == lead_id))
        if lead is None or not can_edit_lead_profile(current_user, lead, lead.team):
            abort(404)
    if request.method == "GET":
        values = _retry_values(values, lead_id=lead.id if lead else None)
    search = request.args.get("q", "").strip()[:64]
    customers = db.session.scalars(_customers().where(customer_search(search))
                                   .order_by(Lead.phone_number).limit(15)).all() if search else []
    origin = request.args.get("origin")
    origin_back = return_url("action", origin, lead_id=lead.id if lead else None)
    if origin_back:
        calendar_args["origin"] = origin
    back = calendar_back or origin_back or (url_for("leads.detail", lead_id=lead.id, section="actions") if lead else url_for(".index"))

    def form(error=None):
        return render_workspace("bookings/form.html", "calendar" if calendar_back else "bookings",
                                "Create action", mode="create", back=back, lead=lead, values=values,
                                types=TYPES, search=search, customers=customers, error=error, calendar_args=calendar_args)

    if request.method == "POST":
        if lead is None:
            return form("Select an existing customer."), 422
        return _save(lambda: create_human_action(
            current_user.id, lead.id, values.get("type"), _appointment(values), values.get("description", ""),
            mode=values.get("action_mode", "scheduled"), classification=values.get("classification"),
            request_key=values.get("request_key"),
            outcome=values.get("outcome", ""), approval_note=values.get("approval_note", ""),
            replace_id=_id(request.args["replace"]) if request.args.get("replace") else None),

                     back, form, section="calendar" if calendar_back else "bookings")
    return form()


def _appointment(values):
    return f"{values.get('date', '')}T{values.get('time', '')}"


@bookings.get("/workspace/actions/history/<int:activity_id>")
@require_roles(*ALL_ROLES)
def history_detail(activity_id):
    record = db.session.scalar(legacy_actions(current_user, profile=True).where(
        Activity.id == activity_id,
        Activity.lead_id.in_(workspace_lead_query(current_user).with_only_columns(Lead.id)),
    ))
    if record is None:
        abort(404)
    calendar_back, _ = _calendar_context()
    back = (calendar_back or return_url("action", request.args.get("origin"), lead_id=record.lead_id)
            or url_for("leads.detail", lead_id=record.lead_id, section="actions"))
    return render_workspace("bookings/history.html", "calendar" if calendar_back else "bookings",
                            "Action details", record=record, lead=record.lead, back=back,
                            action_type=LEGACY_TYPES[record.type], cairo=from_utc_storage,
                            authorization_records=[("activities", record.id)])


@bookings.get("/workspace/actions/<int:booking_id>")
@bookings.get("/workspace/bookings/<int:booking_id>")
@require_roles(*ALL_ROLES)
def detail(booking_id):
    query = scoped_query(current_user, Booking).where(Booking.id == booking_id)
    if has_role(current_user, "manager"):
        query = query.where(or_(not_(Booking.lead.has(shared_leads())), incoming_bookings()))
    booking = db.session.scalar(query)
    if booking is None:
        abort(404)
    profile = db.session.scalar(workspace_lead_query(current_user).where(Lead.id == booking.lead_id)) is not None
    actions = {}
    if can_cancel_or_reschedule_booking(current_user, booking):
        actions.update({key: ACTIONS[key] for key in ("reschedule", "cancelled")})
    if booking.source == "manual" and can_cancel_or_reschedule_booking(current_user, booking):
        actions["description"] = ACTIONS["description"]
    if booking.start_at <= utc_storage_now() and can_record_booking_outcome(current_user, booking):
        actions.update({key: ACTIONS[key] for key in ("completed", "no_show")})
    claimable = has_role(current_user, *TEAM_ROLES) and db.session.scalar(
        scoped_query(current_user, Booking).where(Booking.id == booking_id, incoming_bookings())) is not None
    calendar_back, calendar_args = _calendar_context()
    origin = request.args.get("origin")
    origin_back = return_url("action", origin, lead_id=booking.lead_id)
    if origin_back:
        calendar_args["origin"] = origin
    back = calendar_back or origin_back or url_for(".incoming" if claimable else ".index")
    pending = db.session.scalar(pending_approvals(current_user, booking_id=booking.id).limit(1)) if profile else None
    return render_workspace("bookings/detail.html", "calendar" if calendar_back else "inbox" if claimable else "bookings",
                            "Action details", back=back, calendar_args=calendar_args,
                            booking=booking, profile=profile, actions=actions, claimable=claimable,
                            pending_request=pending, origin=origin if origin_back else None,
                            sources=SOURCES, statuses=STATUSES, cairo=from_utc_storage,
                            overdue=is_overdue(booking, utc_storage_now()),
                            ai_contexts=booking_contexts(booking.lead_id) if profile and booking.source == "ai_agent" else ())


@bookings.route("/workspace/actions/<int:booking_id>/<operation>", methods=["GET", "POST"])
@bookings.route("/workspace/bookings/<int:booking_id>/<operation>", methods=["GET", "POST"])
@require_roles(*ALL_ROLES)
def lifecycle(booking_id, operation):
    booking = get_scoped_or_404(current_user, Booking, booking_id)
    allowed = can_cancel_or_reschedule_booking if operation in ("reschedule", "cancelled", "description") else can_record_booking_outcome
    if (operation not in ACTIONS or not allowed(current_user, booking)
            or (operation == "description" and booking.source != "manual")):
        abort(404)
    calendar_back, calendar_args = _calendar_context()
    origin = request.args.get("origin")
    if return_url("action", origin, lead_id=booking.lead_id):
        calendar_args["origin"] = origin
    back = (return_url("action", origin, lead_id=booking.lead_id, profile_only=True)
            or url_for(".detail", booking_id=booking_id, **calendar_args))
    local = from_utc_storage(booking.start_at)
    values = request.form if request.method == "POST" else {
        "date": local.date().isoformat(), "time": local.time().isoformat(), "description": booking.description or "",
        "request_key": uuid4().hex,
    }
    if request.method == "GET":
        values = _retry_values(values, booking_id=booking_id, operation=operation)

    def form(error=None):
        return render_workspace("bookings/form.html", "calendar" if calendar_back else "bookings",
                                ACTIONS[operation], mode=operation,
                                booking=booking, back=back, values=values, error=error)

    if request.method == "POST":
        return _save(lambda: change_booking(current_user.id, booking_id, operation,
                                            value=values.get("description", "") if operation == "description" else _appointment(values),
                                            outcome=values.get("outcome", ""),
                                            approval_note=values.get("approval_note", ""),
                                            request_key=values.get("request_key"),
                                            replace_id=_id(request.args["replace"]) if request.args.get("replace") else None,
                                            replace_pending=False),
                     calendar_back or back, form, section="calendar" if calendar_back else "bookings")
    return form()


@bookings.route("/workspace/inbox/bookings/<int:booking_id>/claim", methods=["GET", "POST"])
@require_roles(*TEAM_ROLES)
def claim(booking_id):
    calendar_back, calendar_args = _calendar_context()
    origin = request.args.get("origin")
    booking_query = scoped_query(current_user, Booking).where(Booking.id == booking_id, incoming_bookings())
    lead_id = db.session.scalar(booking_query.with_only_columns(Booking.lead_id)) if origin else None
    destination = calendar_back or return_url("action", origin, lead_id=lead_id) or url_for(".incoming")
    section = "calendar" if calendar_back else "inbox"
    if request.method == "POST":
        def operation():
            team, employee = request.form.get("team_id"), request.form.get("employee_id")
            claim_booking(current_user.id, booking_id, team_id=_id(team) if team else None,
                          employee_id=_id(employee) if employee else None)

        return _save(operation, destination, section=section)
    booking = db.session.scalar(booking_query)
    if booking is None:
        abort(404)
    teams, employees = _options()
    teams = [team for team in teams if team.is_active]
    employees = [employee for employee in employees if any(eligible_team_member(employee, team) for team in teams)]
    back = url_for(".detail", booking_id=booking_id, **calendar_args) if calendar_back else destination
    return render_workspace("bookings/form.html", section, "Claim booking", mode="claim", booking=booking,
                            back=back, teams=teams, employees=employees, can_pick_team=has_role(current_user, "admin"),
                            values={})
