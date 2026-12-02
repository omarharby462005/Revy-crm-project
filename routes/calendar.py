from datetime import date, datetime, timedelta
from types import SimpleNamespace

from flask import Blueprint, abort, request, url_for
from flask_login import current_user
from sqlalchemy.orm import selectinload

from extensions import db
from models import ActionApproval, Booking, Lead
from services.action_approval import pending_approvals
from routes.dashboard import render_workspace
from routes.leads import ALL_ROLES, prevent_caching
from services.booking_service import SOURCES, STATUSES
from services.calendar_service import (
    CARD_WIDTH, HOURS, HOUR_WIDTH, TRACK_WIDTH, appointment, calendar_period, calendar_records,
    calendar_settings, personal_hours, return_query, team_rows,
)
from utils.datetime_utils import CAIRO, cairo_day_start, utc_now
from utils.localization import localized_date
from utils.permissions import has_role, require_roles


calendar = Blueprint("calendar", __name__)
calendar.after_request(prevent_caching)


@calendar.get("/workspace/calendar")
@require_roles(*ALL_ROLES)
def index():
    actor = current_user
    now = utc_now().astimezone(CAIRO)
    today = now.date()
    try:
        settings = calendar_settings(request.args, actor, today)
    except PermissionError:
        abort(404)
    except ValueError:
        abort(400, "Choose a valid calendar date and filters.")
    day = date.fromisoformat(settings["date"])
    view = settings["view"]
    first, end = calendar_period(day, view)
    try:
        records, teams, employees, roster = calendar_records(actor, settings, first, end)
    except LookupError:
        abort(404)
    items = [appointment(record, now) for record in records]
    pending = pending_approvals(actor)
    day_start, day_end = cairo_day_start(first), cairo_day_start(end)
    proposed = ActionApproval.proposal["start_at"].as_string()
    original = ActionApproval.original["start_at"].as_string()
    pending = pending.where(db.or_(db.and_(proposed >= day_start.isoformat(), proposed < day_end.isoformat()),
                                   db.and_(original >= day_start.isoformat(), original < day_end.isoformat()),
                                   ActionApproval.pending_booking_id.in_([
                                       record.id for record in records if isinstance(record, Booking)
                                   ])))
    if settings["team"]:
        pending = pending.where(Lead.team_id == int(settings["team"]))
    if settings["employee"]:
        pending = pending.where(Lead.assigned_user_id == int(settings["employee"]))
    if actor.role == "manager" and view != "team":
        pending = pending.where(Lead.assigned_user_id == actor.id)
    if settings["type"]:
        pending = pending.where(ActionApproval.proposal["kind"].as_string() == settings["type"])
    if settings["source"]:
        matches = ActionApproval.booking.has(Booking.source == settings["source"])
        pending = pending.where(db.or_(matches, ActionApproval.booking_id.is_(None))
                                if settings["source"] == "manual" else matches)
    pending_rows = db.session.scalars(pending.options(
        selectinload(ActionApproval.lead).selectinload(Lead.assigned_user), selectinload(ActionApproval.booking),
    )).all()
    pending_by_booking = {row.booking_id: row for row in pending_rows if row.booking_id is not None}
    projected_ids = {row.booking_id for row in pending_rows if row.operation == "reschedule"
                     and row.booking is not None and row.booking.status == "scheduled"}
    effective_items = []
    for item in items:
        booking = item["booking"]
        if isinstance(booking, Booking):
            if booking.id in projected_ids:
                continue
            item["approval"] = pending_by_booking.get(booking.id)
        effective_items.append(item)
    proposed_items = []
    for row in pending_rows:
        if row.operation not in ("schedule", "reschedule") or not row.proposal.get("start_at"):
            continue
        if row.operation == "reschedule" and row.booking_id not in projected_ids:
            continue
        start = datetime.fromisoformat(row.proposal["start_at"])
        if not day_start <= start < day_end or settings["status"] not in ("current", "all", "scheduled"):
            continue
        proposal = SimpleNamespace(
            id=row.id, lead=row.lead, type=row.proposal["kind"], start_at=start,
            status="scheduled", source=row.booking.source if row.booking else "manual",
            assigned_user=row.lead.assigned_user, calendar_team_id=row.lead.team_id, legacy=False,
        )
        proposed_items.append(appointment(proposal, now) | {"approval": row, "proposal": True})
    displayed = effective_items + proposed_items
    team_view = view == "team"
    admin = has_role(actor, "admin")
    title = "Calendar" if admin else "Team Calendar" if team_view else "My Calendar"

    def link(**changes):
        return url_for(".index", **(settings | changes))

    days = [first + timedelta(days=i) for i in range((end - first).days)]
    last = days[-1]
    step = timedelta(days=len(days))
    def shift(delta):
        try:
            target = day + delta
            return link(date=target.isoformat()) if date(1001, 1, 8) <= target <= date(9998, 12, 24) else None
        except OverflowError:
            return None

    return render_workspace(
        "calendar/index.html", "calendar", title, settings=settings, today=today, now=now, days=days,
        date_label=localized_date(first, "%d %b %Y") if view != "week" else
        f"{localized_date(first, '%d %b %Y')} – {localized_date(last, '%d %b %Y')}",
        admin=admin, team_view=team_view, teams=teams, employees=employees, count=len(displayed),
        rows=team_rows(displayed, roster, actor, teams, settings) if team_view else [],
        appointments=personal_hours(displayed), hours=HOURS, track_width=TRACK_WIDTH,
        pending_actions=[row for row in pending_rows if row.operation not in ("schedule", "reschedule")],
        authorization_records=[("leads", row.lead_id) for row in pending_rows] + [("activities" if getattr(item["booking"], "legacy", False) else "bookings",
                                item["booking"].id) for item in items],
        hour_width=HOUR_WIDTH, card_width=CARD_WIDTH, sources=SOURCES, statuses=STATUSES,
        previous=shift(-step), following=shift(step), link=link,
        calendar_query=return_query(settings), can_team=has_role(actor, "admin", "manager"),
    )
