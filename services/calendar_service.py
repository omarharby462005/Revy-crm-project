import re
from collections import defaultdict
from datetime import date, timedelta
from types import SimpleNamespace
from heapq import heappop, heappush
from urllib.parse import parse_qsl, urlencode

from sqlalchemy.orm import joinedload

from extensions import db
from models import Activity, Booking, Lead, Team, User
from services.action_queries import LEGACY_TYPES, booking_team, legacy_actions, legacy_team, legacy_type, manager_action_scope
from services.booking_service import SOURCES, STATUSES, TYPES, is_overdue
from utils.datetime_utils import CAIRO, cairo_day_start, from_utc_storage, to_utc_storage
from utils.permissions import eligible_team_member, has_role, scoped_query


VIEWS = ("team", "day", "week")
FIELDS = ("date", "view", "type", "source", "status", "team", "employee")
HOURS = tuple(range(24))
HOUR_WIDTH = 56
TRACK_WIDTH = 24 * HOUR_WIDTH
CARD_WIDTH = 156


def calendar_date(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Choose a valid calendar date.")
    day = date.fromisoformat(value)
    if not date(1001, 1, 8) <= day <= date(9998, 12, 24):
        raise ValueError("Choose a date within the calendar range.")
    return day


def calendar_settings(values, actor, today):
    default = "team" if has_role(actor, "admin", "manager") else "day"
    settings = {
        "date": calendar_date(values["date"]).isoformat() if "date" in values else today.isoformat(),
        "view": values.get("view", default),
        "type": values.get("type", ""),
        "source": values.get("source", ""),
        "status": values.get("status", "current"),
        "team": values.get("team", ""),
        "employee": values.get("employee", ""),
    }
    if settings["view"] not in VIEWS or any(
        settings[key] and settings[key] not in choices
        for key, choices in (("type", TYPES), ("source", SOURCES), ("status", (*STATUSES, "all", "current")))
    ) or not settings["status"]:
        raise ValueError("Choose valid calendar filters.")
    for key in ("team", "employee"):
        value = settings[key]
        if value and not re.fullmatch(r"[1-9][0-9]{0,18}", value):
            raise ValueError("Choose a valid team or employee.")
    if ((settings["team"] and not has_role(actor, "admin"))
            or (settings["employee"] and not has_role(actor, "admin", "manager"))
            or (settings["view"] == "team" and default != "team")
            or (settings["view"] != "team" and has_role(actor, "manager")
                and (settings["team"] or settings["employee"]))):
        raise PermissionError("This calendar view is unavailable.")
    return settings


def calendar_return(raw, actor, today):
    """Use only known settings to construct an internal calendar URL."""
    if not raw or len(raw) > 300:
        return {}
    try:
        pairs = parse_qsl(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=len(FIELDS))
        values = dict(pairs)
        if len(values) == len(pairs) and values.keys() <= set(FIELDS) and {"date", "view"} <= values.keys():
            return calendar_settings(values, actor, today)
    except (ValueError, PermissionError):
        pass
    return {}


def calendar_period(day, view):
    span = 7 if view == "week" else 1
    first = day - timedelta(days=day.weekday()) if span == 7 else day
    return first, first + timedelta(days=span)


def calendar_records(actor, settings, first, end):
    admin = has_role(actor, "admin")
    manager = has_role(actor, "manager")
    teams = db.session.scalars(scoped_query(actor, Team).order_by(Team.name, Team.id)).all() if admin else []
    team_id = settings["team"]
    if team_id and team_id not in {str(team.id) for team in teams}:
        raise LookupError("Team unavailable.")
    roster = []
    if admin or (manager and settings["view"] == "team" and eligible_team_member(actor, actor.managed_team)):
        employees_query = scoped_query(actor, User).where(User.role.in_(("manager", "salesperson")))
        if team_id:
            employees_query = employees_query.where(User.team_id == int(team_id))
        roster = db.session.scalars(employees_query.order_by(User.name, User.id)).all()
        roster.sort(key=lambda employee: employee.role != "manager")
    query = scoped_query(actor, Booking).where(
        Booking.start_at >= cairo_day_start(first), Booking.start_at < cairo_day_start(end),
    )
    history = legacy_actions(actor).where(
        Activity.occurred_at >= cairo_day_start(first), Activity.occurred_at < cairo_day_start(end),
    )
    if manager:
        query = query.where(manager_action_scope(actor))
        if settings["view"] != "team":
            query = query.where(Booking.assigned_user_id == actor.id)
            history = history.where(Activity.user_id == actor.id)
    if team_id:
        query = query.where(booking_team() == int(team_id))
        history = history.where(legacy_team() == int(team_id))
    for field in ("type", "source", "status"):
        value = settings[field]
        if value and value not in ("all", "current"):
            query = query.where(getattr(Booking, field) == value)
    if settings["status"] == "current":
        query = query.where(Booking.status.in_(("scheduled", "completed")))
    if settings["type"]:
        history = history.where(legacy_type() == settings["type"])
    if settings["source"] not in ("", "manual") or settings["status"] not in ("current", "all", "completed"):
        history = history.where(False)
    employee_id = settings["employee"]
    employees = roster.copy()
    if employee_id:
        if employee_id not in {str(employee.id) for employee in employees}:
            raise LookupError("Employee unavailable.")
        query = query.where(Booking.assigned_user_id == int(employee_id))
        history = history.where(Activity.user_id == int(employee_id))
        roster = [employee for employee in roster if str(employee.id) == employee_id]
    rows = db.session.execute(query.add_columns(booking_team()).options(
        joinedload(Booking.lead).joinedload(Lead.team), joinedload(Booking.assigned_user),
    ).order_by(Booking.start_at, Booking.id)).all()
    records = []
    for booking, historical_team_id in rows:
        booking.calendar_team_id = historical_team_id
        records.append(booking)
    procedures = db.session.execute(history.add_columns(legacy_team()).options(
        joinedload(Activity.lead), joinedload(Activity.user),
    )).all()
    records.extend(SimpleNamespace(
        id=row.id, lead=row.lead, lead_id=row.lead_id, type=LEGACY_TYPES[row.type], start_at=row.occurred_at,
        status="completed", source="manual", assigned_user=row.user, legacy=True,
        calendar_team_id=team,
    ) for row, team in procedures)
    records.sort(key=lambda row: (row.start_at, getattr(row, "legacy", False), row.id))
    return records, teams, employees, roster


def appointment(booking, now):
    local = from_utc_storage(booking.start_at)
    repeated = local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()
    offset = local.strftime("%z")
    label = local.strftime("%H:%M") if not local.second and not local.microsecond else local.time().isoformat()
    if repeated:
        label += f" UTC{offset[:3]}:{offset[3:]}"
    return {"booking": booking, "local": local, "label": label,
            "past_due": is_overdue(booking, to_utc_storage(now)),
            "x": (local.hour + (local.minute + local.second / 60) / 60) * HOUR_WIDTH}


def team_rows(items, roster, actor, teams, settings):
    rows = {}
    for employee in roster:
        if employee.is_active and employee.team_id is not None:
            rows[("employee", employee.id)] = (employee.name, employee.role.title(), employee.id % 6, [])
    if not settings["employee"]:
        if has_role(actor, "manager") and roster:
            rows[("pool", actor.team_id)] = ("Unassigned team pool", "", None, [])
        if has_role(actor, "admin"):
            for team in teams:
                if (team.is_active or settings["team"]) and settings["team"] in ("", str(team.id)):
                    rows[("pool", team.id)] = ("Unassigned team pool", team.name, None, [])
            if not settings["team"]:
                rows[("shared", None)] = ("Globally unclaimed", "", None, [])
    for item in items:
        booking = item["booking"]
        if booking.assigned_user:
            employee = booking.assigned_user
            detail = employee.role.title() if employee.is_active else "Inactive employee"
            row = rows.setdefault(("employee", employee.id), (employee.name, detail, employee.id % 6, []))
        elif booking.calendar_team_id is not None:
            team = next((team for team in teams if team.id == booking.calendar_team_id), None)
            row = rows.setdefault(("pool", booking.calendar_team_id),
                                  ("Unassigned team pool", team.name if team else "", None, []))
        elif booking.status != "scheduled":
            row = rows.setdefault(("history", None), ("No verified historical owner", "", None, []))
        else:
            row = rows.setdefault(("shared", None), ("Globally unclaimed", "", None, []))
        row[3].append(item)
    return [(name, detail, color, _track(cards)) for name, detail, color, cards in rows.values()]


def _track(cards):
    """Stack visual cards that would collide; x remains the appointment's start marker."""
    occupied = []
    lane_count = 0
    for card in sorted(cards, key=lambda item: item["x"]):
        left = min(card["x"], TRACK_WIDTH - CARD_WIDTH)
        if occupied and occupied[0][0] <= left:
            _, index = heappop(occupied)
        else:
            index = lane_count
            lane_count += 1
        heappush(occupied, (left + CARD_WIDTH + 4, index))
        card.update(left=left, lane=index, marker=card["x"] - left)
    return cards, max(1, lane_count)


def personal_hours(items):
    hours = defaultdict(list)
    for item in items:
        local = item["local"]
        hours[local.date(), local.hour].append(item)
    return hours


def return_query(settings):
    return urlencode(settings)
