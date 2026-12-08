from datetime import date, datetime, timedelta
from uuid import uuid4

from flask import Blueprint, abort, redirect, request, url_for
from flask_login import current_user
from sqlalchemy.orm import selectinload

from extensions import db
from models import ActionApproval, Booking, Lead, Team, User
from routes.dashboard import render_workspace
from routes.leads import _save
from services.action_approval import (approval_deadline_passed, approval_query, approval_state, decide,
                                     edit_request, effective_state, expired_meeting, withdraw_request)
from services.action_queries import customer_search
from utils.datetime_utils import cairo_day_start, from_utc_storage
from utils.localization import localized_date
from models.base import utc_storage_now
from utils.permissions import can_edit_lead_profile, can_mutate_locked_booking, require_roles, scoped_query
from utils.return_context import return_url


approvals = Blueprint("approvals", __name__)


@approvals.app_template_filter("approval_time")
def approval_time(value):
    return localized_date(from_utc_storage(datetime.fromisoformat(value)), "%d %b %Y, %H:%M")


def may_resubmit(row, actor, pending):
    if actor.role != "salesperson" or row.state != "denied" or row.requester_id != actor.id:
        return False
    if not can_edit_lead_profile(actor, row.lead, actor.team):
        return False
    start = row.proposal.get("start_at")
    if row.operation in ("schedule", "reschedule") and (
        not start or (row.proposal["kind"] != "meeting" and datetime.fromisoformat(start) <= utc_storage_now())
    ):
        return False
    if row.operation in ("schedule", "record"):
        return True
    return (row.booking_id not in pending and row.booking is not None
            and can_mutate_locked_booking(actor, row.lead, row.booking, row.operation)
            and all(row.original.get(key) == value for key, value in effective_state(row.booking).items())
            and (row.operation not in ("completed", "no_show") or row.booking.start_at <= utc_storage_now()))


def may_replace(row, actor):
    return (actor.role == "salesperson" and row.requester_id == actor.id and row.state == "pending"
            and row.operation in ("schedule", "reschedule")
            and (row.proposal["kind"] == "meeting"
                 or datetime.fromisoformat(row.proposal["start_at"]) > utc_storage_now())
            and can_edit_lead_profile(actor, row.lead, actor.team))


def may_manage_request(row, actor):
    return (actor.role == "salesperson" and row.requester_id == actor.id and row.state == "pending"
            and can_edit_lead_profile(actor, row.lead, actor.team)
            and (row.proposal["kind"] == "meeting" or not approval_deadline_passed(row)))


approvals.app_template_global("approval_state")(approval_state)
approvals.app_template_global("may_replace_approval")(may_replace)
approvals.app_template_global("approval_deadline_passed")(approval_deadline_passed)
approvals.app_template_global("may_manage_request")(may_manage_request)


def profile_return(token, lead_id):
    return return_url("action", token, lead_id=lead_id, profile_only=True)


@approvals.get("/workspace/approvals/<int:request_id>/details")
@require_roles("admin", "manager", "salesperson")
def details(request_id):
    row = db.session.scalar(approval_query(current_user).where(ActionApproval.id == request_id))
    if row is None:
        abort(404)
    origin = request.args.get("origin")
    back = return_url("action", origin, lead_id=row.lead_id)
    return render_workspace("bookings/detail.html", "approvals", "Action details",
                            approval=row, back=back or url_for(".index", state="all"),
                            origin=origin if back else None,
                            authorization_records=[("leads", row.lead_id)])


@approvals.route("/workspace/approvals/<int:request_id>/<any(edit,withdraw):operation>", methods=["GET", "POST"])
@require_roles("salesperson")
def manage(request_id, operation):
    row = db.session.scalar(approval_query(current_user).where(ActionApproval.id == request_id))
    if row is None:
        abort(404)
    origin = request.args.get("origin")
    back = return_url("action", origin, lead_id=row.lead_id) or url_for(".index", state="all")
    if request.method == "GET" and not may_manage_request(row, current_user):
        abort(404)
    values = dict(row.proposal, note=row.note, request_key=uuid4().hex)
    if values.get("start_at"):
        local = from_utc_storage(datetime.fromisoformat(values["start_at"]))
        values.update(date=local.date().isoformat(), time=local.time().isoformat())
    if request.method == "POST":
        values = request.form

    def form(error=None):
        return render_workspace("approvals/manage.html", "approvals",
                                "Edit Request" if operation == "edit" else "Withdraw Request",
                                approval=row, operation=operation, values=values,
                                back=back, error=error, authorization_records=[("leads", row.lead_id)])

    if request.method == "GET":
        return form()
    if operation == "edit":
        return _save(lambda: edit_request(current_user.id, request_id, values, values.get("request_key")),
                     back, form, section="approvals")
    recovery = (url_for("bookings.lifecycle", booking_id=row.booking_id, operation="cancelled", origin=origin)
                if row.state == "approved" and row.operation == "schedule" and row.booking_id else back)
    return _save(lambda: withdraw_request(current_user.id, request_id), recovery, section="approvals")


@approvals.get("/workspace/approvals/<int:request_id>/resubmit")
@require_roles("salesperson")
def resubmit(request_id):
    row = db.session.scalar(approval_query(current_user).where(ActionApproval.id == request_id))
    if row is None:
        abort(404)
    pending = db.session.scalar(db.select(ActionApproval.pending_booking_id).where(
        ActionApproval.pending_booking_id == row.booking_id)) if row.booking_id else None
    replacing = may_replace(row, current_user)
    if not replacing and not may_resubmit(row, current_user, {pending}):
        abort(404)
    origin = request.args.get("origin")
    params = {"retry": row.id, "origin": origin}
    if replacing:
        params["replace"] = row.id
    if row.operation in ("schedule", "record"):
        return redirect(url_for("bookings.create", lead_id=row.lead_id, **params))
    return redirect(url_for("bookings.lifecycle", booking_id=row.booking_id, operation=row.operation, **params))


@approvals.get("/workspace/approvals")
@require_roles("admin", "manager", "salesperson")
def index():
    state = request.args.get("state", "pending")
    if state not in ("pending", "approved", "denied", "expired", "all"):
        abort(400)
    query = approval_query(current_user)
    options = {}
    if current_user.role == "manager":
        people = scoped_query(current_user, User).where(User.team_id == current_user.team_id)
        options["employee"] = people
    elif current_user.role == "admin":
        options = {"employee": db.select(User).where(User.role.in_(("salesperson", "manager"))),
                   "team": db.select(Team), "manager": db.select(User).where(User.role == "manager")}
    choices_by_filter = {
        key: [(str(row.id), row.name) for row in db.session.scalars(statement.order_by(
            (Team if key == "team" else User).name, (Team if key == "team" else User).id))]
        for key, statement in options.items()
    }
    filters = {key: request.args.get(key, "").strip() for key in
               ("q", "operation", "kind", "employee", "team", "manager", "from_date", "to_date")}
    if filters["q"]:
        query = query.where(customer_search(filters["q"][:150]))
    for key, choices, column in (
        ("operation", ("schedule", "record", "reschedule", "cancelled", "completed", "no_show"), ActionApproval.operation),
        ("kind", ("call", "meeting", "message", "other"), ActionApproval.proposal["kind"].as_string()),
    ):
        if filters[key]:
            if filters[key] not in choices:
                abort(400)
            query = query.where(column == filters[key])
    for key, column in (("employee", ActionApproval.requester_id), ("team", Lead.team_id),
                        ("manager", Team.manager_id)):
        if filters[key]:
            value = filters[key]
            if value not in {choice[0] for choice in choices_by_filter.get(key, ())}:
                abort(400)
            predicate = column == int(value)
            query = query.where(Lead.team.has(predicate) if key == "manager" else predicate)
    try:
        if filters["from_date"]:
            query = query.where(ActionApproval.submitted_at >= cairo_day_start(date.fromisoformat(filters["from_date"])))
        if filters["to_date"]:
            query = query.where(ActionApproval.submitted_at < cairo_day_start(
                date.fromisoformat(filters["to_date"]) + timedelta(days=1)))
    except (ValueError, OverflowError):
        abort(400)
    if state in ("pending", "approved", "denied"):
        query = query.where(ActionApproval.state == state)
        if state == "pending":
            query = query.where(~expired_meeting(utc_storage_now()))
    if state == "expired":
        query = query.where(expired_meeting(utc_storage_now()))
    page = db.paginate(query.options(selectinload(ActionApproval.lead), selectinload(ActionApproval.requester),
                                     selectinload(ActionApproval.booking))
                       .order_by(ActionApproval.submitted_at.desc(), ActionApproval.id.desc()),
                       per_page=20, max_per_page=20)
    reviewer_ids = {decision["reviewer"] for row in page.items for decision in row.decisions}
    reviewers = dict(db.session.execute(db.select(User.id, User.name).where(User.id.in_(reviewer_ids))).all())
    visible_bookings = set(db.session.scalars(scoped_query(current_user, Booking).with_only_columns(Booking.id)
                         .where(Booking.id.in_([row.booking_id for row in page.items if row.booking_id]))))
    pending = set(db.session.scalars(db.select(ActionApproval.pending_booking_id).where(
        ActionApproval.pending_booking_id.in_([row.booking_id for row in page.items if row.booking_id]))))
    retry_ids = {row.id for row in page.items if may_resubmit(row, current_user, pending)}
    origin = request.args.get("origin")
    destinations = {row.lead_id: profile_return(origin, row.lead_id) for row in page.items} if origin else {}
    profile_back = next((path for path in destinations.values() if path), None)
    return render_workspace("approvals/index.html", "approvals",
                            "My Approvals" if current_user.role == "salesperson" else "Approvals", state=state, page=page,
                            filters=filters, reviewers=reviewers, visible_bookings=visible_bookings,
                            filter_choices=choices_by_filter, retry_ids=retry_ids,
                            profile_origin=origin if profile_back else None, profile_back=profile_back,
                            profile_origin_ids={key for key, path in destinations.items() if path},
                            cairo=from_utc_storage,
                            authorization_records=[("leads", row.lead_id) for row in page.items]
                            + [("bookings", key) for key in visible_bookings])


@approvals.post("/workspace/approvals/<int:request_id>/decision")
@require_roles("admin", "manager")
def decision(request_id):
    lead_id = db.session.scalar(approval_query(current_user).with_only_columns(ActionApproval.lead_id)
                                .where(ActionApproval.id == request_id))
    return _save(lambda: decide(current_user.id, request_id, request.form.get("decision"),
                                request.form.get("note", ""), override=request.form.get("override") == "1"),
                 return_url("action", request.form.get("origin"), lead_id=lead_id) or url_for(".index"), section="approvals")
