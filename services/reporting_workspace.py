from datetime import date, timedelta

from sqlalchemy.orm import aliased

from extensions import db
from models import Booking, Lead, Task, Team, TeamMembershipHistory, User
from services.analytics_metrics import METRICS
from services.analytics_service import ACTIVE_TASKS, analytics_report, reporting_period
from services.kpi_service import batch_progress, list_periods
from services.lead_service import interest_expression
from utils.datetime_utils import cairo_day_start, to_utc_storage, utc_now
from utils.permissions import eligible_team_member, scoped_query


PRESETS = {
    "today": "Today", "yesterday": "Yesterday", "last_7_days": "Last 7 days",
    "last_30_days": "Last 30 days", "this_week": "This week", "this_month": "This month",
    "last_month": "Last month", "custom": "Custom range",
}
SECTIONS = (
    ("Customers and conversion", ("acquisitions", "returning_customers", "return_events", "claimed_customers",
                                  "assigned_customers", "new_opportunities", "conversion_rate")),
    ("Sales performance", ("closed_won_events", "closed_lost_events", "win_rate")),
    ("Bookings and appointments", ("bookings_created", "ai_bookings_created", "manual_bookings_created",
                                   "call_bookings_created", "meeting_bookings_created", "appointments",
                                   "appointments_completed", "appointments_no_show", "appointments_cancelled",
                                   "attendance_rate", "cancellation_rate", "reschedules")),
    ("Actions and task productivity", tuple(key for key in METRICS if key.startswith("procedures")) +
     ("completed_tasks", "on_time_tasks", "on_time_rate")),
    ("First human contact attempt", ("contact_average", "contact_median", "contact_measured", "contact_uncontacted")),
)
CARDS = {
    "admin": (("acquisitions", "new_opportunities", "closed_won_events", "conversion_rate"),
              ("upcoming_bookings", "overdue_tasks", "incoming_leads", "incoming_bookings", "ownership_attention")),
    "manager": (("closed_won_events", "win_rate"),
                ("current_leads", "active_opportunities", "bookings_today", "overdue_tasks")),
    "salesperson": (("closed_won_events", "win_rate", "contact_average"),
                    ("current_leads", "active_opportunities", "bookings_today",
                     "tasks_due_today", "overdue_tasks")),
}


def positive_id(raw):
    if not raw or not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or not 0 < int(raw) < 2**63:
        raise ValueError("Select a valid record.")
    return int(raw)


def selections(actor, args, *, overview=False):
    allowed = {"preset", "first", "last", "source"}
    if overview and actor.role == "salesperson":
        allowed.add("follow_up_page")
    if not overview and actor.role != "salesperson":
        allowed.update(("scope", "team", "employee"))
    if args.keys() - allowed or any(len(args.getlist(key)) != 1 for key in args):
        raise ValueError("Unsupported reporting filters.")
    preset = args.get("preset", "this_month")
    if overview and actor.role == "salesperson" and preset != "this_month":
        raise ValueError("My Day shows monthly sales performance.")
    if preset != "custom" and (args.get("first") or args.get("last")):
        # Inactive date fields in legacy/no-script browsers do not affect preset boundaries.
        for key in ("first", "last"):
            raw = args.get(key)
            if raw and date.fromisoformat(raw).isoformat() != raw:
                raise ValueError("Enter a valid report date.")
        first = last = None
    else:
        first, last = args.get("first") or None, args.get("last") or None
    period = reporting_period(preset, first=first, last=last)
    source = args.get("source") or None
    scope = args.get("scope") or None
    team = positive_id(args["team"]) if args.get("team") else None
    employee = positive_id(args["employee"]) if args.get("employee") else None
    if scope == "personal":
        if actor.role == "admin" or team or employee:
            raise PermissionError("Unsupported personal analytics selection.")
        scope, employee = "employee", actor.id
    if actor.role == "manager" and not scope and not team and not employee and not eligible_team_member(actor, actor.team):
        scope, employee = "employee", actor.id
    report = analytics_report(actor, period=period, scope=scope, team_id=team, employee_id=employee, source=source)
    if actor.role == "salesperson" and overview:
        cards = CARDS[actor.role]
        return period, report, {"preset": preset, "source": source, "scope": "", "team": None, "employee": None}, cards
    return period, report, {"preset": preset, "source": source, "scope": args.get("scope", ""),
                            "team": team, "employee": employee}, CARDS[actor.role]


def filter_options(actor, period, team):
    if actor.role == "salesperson":
        return [], []
    teams, employees = db.select(Team.id, Team.name), db.select(User.id, User.name)
    history = TeamMembershipHistory
    if actor.role == "manager":
        cutoff = min(period.end, to_utc_storage(period.now))
        tenure = db.select(history.team_id).where(
            history.user_id == actor.id, history.role == "manager", history.started_at <= period.start,
            db.or_(history.ended_at.is_(None), history.ended_at >= cutoff), period.start < cutoff,
        )
        current_team = actor.team_id if eligible_team_member(actor, actor.team) else None
        teams = teams.where(db.or_(Team.id == current_team, Team.id.in_(tenure)))
        selected_team = team or current_team
        teammate = aliased(history)
        past = db.select(teammate.user_id).where(
            teammate.team_id == selected_team, teammate.team_id.in_(tenure),
            teammate.started_at <= period.start,
            db.or_(teammate.ended_at.is_(None), teammate.ended_at >= cutoff),
        )
        employees = employees.where(db.or_(
            User.id == actor.id,
            db.and_(User.is_active, User.team_id == selected_team, selected_team is not None and selected_team == current_team),
            User.id.in_(past),
        ))
    elif team is not None:
        employees = employees.where(db.or_(User.team_id == team, User.id.in_(db.select(history.user_id).where(
            history.team_id == team, history.started_at < period.end,
            db.or_(history.ended_at.is_(None), history.ended_at > period.start),
        ))))
    return db.session.execute(teams.order_by(Team.name)).all(), db.session.execute(employees.order_by(User.name)).all()


def live_kpis(actor, *, limit=12):
    saved = list_periods(actor, current_only=True, limit=limit, team_only=actor.role == "admin", actionable=True)
    return batch_progress(actor, [row["id"] for row in saved]) if saved else []


def operational_details(actor, period, source=None):
    now = to_utc_storage(period.now)
    today = cairo_day_start(period.today)
    tomorrow = cairo_day_start(period.today + timedelta(days=1))
    schedule = scoped_query(actor, Booking).join(Lead, Lead.id == Booking.lead_id).where(
        Booking.status == "scheduled",
    )
    if source:
        schedule = schedule.where(Lead.source == source)
    if actor.role == "admin":
        schedule = schedule.where(Booking.start_at > now)
    else:
        schedule = schedule.where(Booking.start_at >= today, Booking.start_at < tomorrow)
        if actor.role == "manager":
            schedule = schedule.where(Lead.team_id == actor.team_id, actor.team_id is not None)
    upcoming = db.session.execute(schedule.with_only_columns(
        Booking.id, Booking.type, Booking.start_at, Lead.phone_number,
    ).order_by(Booking.start_at, Booking.id).limit(6)).all()
    tasks = scoped_query(actor, Task).where(Task.status.in_(ACTIVE_TASKS))
    if source:
        tasks = tasks.where(Task.lead.has(Lead.source == source))
    tasks = tasks.where(Task.due_at < (tomorrow if actor.role == "salesperson" else now))
    priorities = db.session.execute(tasks.with_only_columns(
        Task.id, Task.title, Task.due_at, Task.priority,
    ).order_by(Task.due_at >= now, Task.priority != "high", Task.due_at, Task.id).limit(6)).all()
    pool = None
    hot_leads = None
    if actor.role == "salesperson":
        lead = scoped_query(actor, Lead).where(Lead.converted_at.is_(None), interest_expression() >= 80)
        if source:
            lead = lead.where(Lead.source == source)
        hot_leads = db.session.scalar(lead.with_only_columns(db.func.count()))
    if actor.role == "manager" and eligible_team_member(actor, actor.team):
        lead = scoped_query(actor, Lead).where(Lead.team_id == actor.team_id, Lead.assigned_user_id.is_(None))
        if source:
            lead = lead.where(Lead.source == source)
        pool = db.session.execute(lead.with_only_columns(
            db.func.count(db.case((Lead.converted_at.is_(None), 1))).label("leads"),
            db.func.count(db.case((Lead.converted_at.is_not(None), 1))).label("opportunities"),
        )).one()
    return upcoming, priorities, pool, hot_leads


def follow_up_customers(actor, page):
    next_action = (db.select(db.func.min(Booking.start_at))
                   .where(Booking.lead_id == Lead.id, Booking.assigned_user_id == actor.id,
                          Booking.status == "scheduled", Booking.start_at >= to_utc_storage(utc_now()))
                   .correlate(Lead).scalar_subquery())
    query = scoped_query(actor, Lead).where(Lead.sales_status == "follow_up")
    count = db.session.scalar(query.with_only_columns(db.func.count()))
    rows = db.session.execute(query.with_only_columns(Lead, next_action.label("next_start"))
                              .order_by(Lead.last_message_at.desc(), Lead.id)
                              .limit(25).offset((page - 1) * 25)).all()
    return rows, count


def chart_series(report):
    history = report["historical"]
    if not history:
        return []
    groups = (
        ("Customer activity", (("New customers", "acquisitions", None),
                               ("First conversions", "customer_events", "converted"),
                               ("Returns", "customer_events", "return"))),
        ("Closing events", (("Closed won", "customer_events", "closed_won"),
                            ("Closed lost", "customer_events", "closed_lost"))),
    )
    charts = []
    for title, specs in groups:
        lines = []
        for label, name, key in specs:
            rows = history["trends"].get(name, [])
            if rows:
                lines.append((label, {row["date"]: row.get(key, 0) if key else
                                      sum(n for field, n in row.items() if field != "date") for row in rows}))
        if not lines:
            continue
        all_days = {day for _, values in lines for day in values}
        first, last = date.fromisoformat(min(all_days)), date.fromisoformat(max(all_days))
        dates = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
        lines = [(label, [values.get(day, 0) for day in dates]) for label, values in lines]
        maximum = max(1, max(max(values) for _, values in lines))
        steps = max(1, len(dates) - 1)
        paths = [(label, " ".join(f"{22 + 556*i/steps:.1f},{156 - 132*value/maximum:.1f}"
                                  for i, value in enumerate(values)), sum(values)) for label, values in lines]
        ticks = [(156 - 132 * value / maximum, value) for value in sorted({0, maximum, maximum // 3, 2 * maximum // 3})]
        charts.append({"title": title, "paths": paths, "first": dates[0], "last": dates[-1], "ticks": ticks,
                       "middle": dates[len(dates)//2] if len(dates) > 2 else None,
                       "labels": [label for label, _ in lines], "rows": zip(dates, zip(*(values for _, values in lines)))})
    return charts
