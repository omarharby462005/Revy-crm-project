from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import String, and_, case, cast, func, literal, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.sql import literal_column

from extensions import db
from models import Activity, Booking, Lead, Task, Team, TeamMembershipHistory, User
from services.activity_service import PROCEDURES
from services.analytics_metrics import METRICS
from services.lead_service import OPEN_STATUSES, interest_expression
from services.membership_service import covers_membership
from utils.datetime_utils import CAIRO, cairo_day_start, from_utc_storage, to_utc_storage, utc_now
from utils.permissions import (
    eligible_team_member, has_role, incoming_bookings, lead_needs_owner_attention, scoped_query, shared_leads,
)


MAX_DAYS = 366
CONTACT = tuple(kind for kind in PROCEDURES if kind != "other")
CLOSED = ("closed_won", "closed_lost")
ACTIVE_TASKS = ("pending", "in_progress")
SOURCES = tuple(Lead.source.type.enums)


def _source_filter(source, lead_id=None):
    if source is None:
        return literal(True)
    if lead_id is None:
        return Lead.source == source
    return select(Lead.id).where(Lead.id == lead_id, Lead.source == source).correlate_except(Lead).exists()


@dataclass(frozen=True)
class Period:
    first: date
    last: date
    now: datetime
    exact_start: datetime | None = None
    exact_end: datetime | None = None

    @property
    def start(self):
        return self.exact_start if self.exact_start is not None else cairo_day_start(self.first)

    @property
    def end(self):
        return self.exact_end if self.exact_end is not None else cairo_day_start(self.last + timedelta(days=1))

    @property
    def today(self):
        return self.now.astimezone(CAIRO).date()

    def contains(self, timestamp):
        return and_(timestamp >= self.start, timestamp < self.end)

    def days(self):
        return [self.first + timedelta(days=index) for index in range((self.last - self.first).days + 1)]


def reporting_period(preset="last_30_days", *, first=None, last=None, now=None):
    now = utc_now() if now is None else now
    if now.utcoffset() is None:
        raise ValueError("The reporting clock must include a UTC offset.")
    today = now.astimezone(CAIRO).date()
    month = today.replace(day=1)
    prior_month_end = month - timedelta(days=1)
    ranges = {
        "today": (today, today), "yesterday": (today - timedelta(days=1),) * 2,
        "this_week": (today - timedelta(days=today.weekday()), today),
        "last_7_days": (today - timedelta(days=6), today), "this_month": (month, today),
        "last_month": (prior_month_end.replace(day=1), prior_month_end),
        "last_30_days": (today - timedelta(days=29), today),
    }
    if preset == "custom":
        try:
            bounds = tuple(date.fromisoformat(value) if isinstance(value, str) else value for value in (first, last))
            if any(type(value) is not date or isinstance(raw, str) and raw != value.isoformat()
                   for value, raw in zip(bounds, (first, last))):
                raise ValueError
            first, last = bounds
        except (ValueError, TypeError):
            raise ValueError("Use YYYY-MM-DD for the custom reporting dates.") from None
    elif preset in ranges and first is None and last is None:
        first, last = ranges[preset]
    else:
        raise ValueError("Unknown reporting preset or unexpected dates.")
    if not date(1001, 1, 1) <= first <= last < date.max or (last - first).days >= MAX_DAYS:
        raise ValueError(f"Select an ordered reporting range of at most {MAX_DAYS} Cairo days.")
    return Period(first, last, now)


@dataclass(frozen=True)
class Scope:
    actor: User
    kind: str
    team_id: int | None = None
    employee_id: int | None = None
    operational: bool = True

    @property
    def unrestricted_history(self):
        return has_role(self.actor, "admin") or self.kind == "employee" and self.employee_id == self.actor.id

    def allows_history(self, period):
        if self.unrestricted_history:
            return True
        end = min(period.end, to_utc_storage(period.now))
        team = self.team_id or self.actor.team_id
        return covers_membership(self.actor.id, team, period.start, end, role="manager") and (
            self.employee_id is None or covers_membership(self.employee_id, team, period.start, end)
        )


def _scope(actor, kind, team_id, employee_id, period):
    if not has_role(actor, "admin", "manager", "salesperson"):
        raise PermissionError("Analytics requires an active employee.")
    actor = db.session.get(User, actor.id, populate_existing=True)
    admin, manager = has_role(actor, "admin"), has_role(actor, "manager")
    if not has_role(actor, "admin", "manager", "salesperson"):
        raise PermissionError("Analytics requires an active employee.")
    if any(key is not None and (type(key) is not int or key <= 0 or key >= 2**63) for key in (team_id, employee_id)):
        raise PermissionError("Invalid analytics selection.")
    kind = kind or ("employee" if employee_id is not None else "team" if team_id is not None or manager
                    else "company" if admin else "employee")
    if kind == "company" and admin and team_id is None and employee_id is None:
        return Scope(actor, kind)
    if kind == "team" and employee_id is None:
        team_id = actor.team_id if manager and team_id is None else team_id
        team = db.session.get(Team, team_id, populate_existing=True) if team_id else None
        if team and (admin or manager and eligible_team_member(actor, team)):
            return Scope(actor, kind, team_id)
        historical_team = Scope(actor, kind, team_id, operational=False)
        if team and manager and historical_team.allows_history(period):
            return historical_team
    if kind == "employee":
        employee_id = actor.id if employee_id is None else employee_id
        employee = db.session.get(User, employee_id, populate_existing=True)
        if employee is None or employee.role not in ("admin", "manager", "salesperson"):
            raise PermissionError("Employee unavailable.")
        if manager and employee_id != actor.id:
            team_id = actor.team_id if team_id is None else team_id
            team = db.session.get(Team, team_id, populate_existing=True) if team_id else None
            current = eligible_team_member(actor, team) and eligible_team_member(employee, team)
            result = Scope(actor, kind, team_id, employee_id, operational=current)
            if current or team is not None and result.allows_history(period):
                return result
            raise PermissionError("Analytics scope unavailable.")
        current = True
        if team_id is not None:
            team = db.session.get(Team, team_id, populate_existing=True)
            current = team and employee.team_id == team_id and (
                employee.role != "manager" or team.manager_id == employee.id
            )
            historical = (admin or employee_id == actor.id) and team and db.session.scalar(select(
                TeamMembershipHistory.id,
            ).where(TeamMembershipHistory.user_id == employee_id, TeamMembershipHistory.team_id == team_id,
                    TeamMembershipHistory.started_at < period.end,
                    or_(TeamMembershipHistory.ended_at.is_(None),
                        TeamMembershipHistory.ended_at > period.start)).limit(1))
            if not (current or historical):
                raise PermissionError("Incompatible team and employee.")
        if admin or employee_id == actor.id:
            return Scope(actor, kind, team_id, employee_id, operational=bool(current))
    raise PermissionError("Analytics scope unavailable.")


def _count(condition):
    return func.count(case((condition, 1)))


def _percent(numerator, denominator):
    return {"value": Decimal(numerator) * 100 / denominator if denominator else None,
            "numerator": numerator, "denominator": denominator}


def _group(statement, column, keys):
    grouped = dict(db.session.execute(statement.with_only_columns(column, func.count()).group_by(column)).all())
    return {key: grouped.get(key, 0) for key in keys}


def _operational(scope, period, source):
    now = to_utc_storage(period.now)
    today, tomorrow = cairo_day_start(period.today), cairo_day_start(period.today + timedelta(days=1))
    leads, bookings, tasks = (scoped_query(scope.actor, model) for model in (Lead, Booking, Task))
    leads = leads.where(_source_filter(source))
    bookings = bookings.where(_source_filter(source, Booking.lead_id))
    tasks = tasks.where(_source_filter(source, Task.lead_id))
    if scope.team_id is not None:
        leads = leads.where(Lead.team_id == scope.team_id)
        bookings = bookings.where(Booking.lead.has(Lead.team_id == scope.team_id))
        tasks = tasks.where(or_(Task.lead.has(Lead.team_id == scope.team_id),
                                Task.lead_id.is_(None) & Task.assigned_user.has(User.team_id == scope.team_id)))
    if scope.employee_id is not None:
        leads = leads.where(Lead.assigned_user_id == scope.employee_id)
        bookings = bookings.where(Booking.assigned_user_id == scope.employee_id)
        tasks = tasks.where(Task.assigned_user_id == scope.employee_id)
    contact_anchor = case((Lead.creation_origin == "manual", Lead.created_at), else_=Lead.first_message_at)
    legacy_attempt = select(Activity.id).where(Activity.lead_id == Lead.id, Activity.type.in_(CONTACT),
                                       Activity.user_id.is_not(None), Activity.deleted_at.is_(None),
                                       Activity.occurred_at >= contact_anchor, Activity.occurred_at <= now).exists()
    occurred = _completed_action_attempt_at()
    action_attempt = select(Booking.id).where(Booking.lead_id == Lead.id, _action_contact(),
                                             occurred >= contact_anchor, occurred <= now).exists()
    attempt = or_(legacy_attempt, action_attempt)
    counts = db.session.execute(leads.with_only_columns(
        _count(Lead.converted_at.is_(None)).label("current_leads"),
        _count(Lead.converted_at.is_not(None) & Lead.sales_status.in_(OPEN_STATUSES)).label("active_opportunities"),
        _count(Lead.converted_at.is_not(None) & (Lead.sales_status == "closed_won")).label("won_opportunities"),
        _count(Lead.converted_at.is_not(None) & (Lead.sales_status == "closed_lost")).label("lost_opportunities"),
        _count((contact_anchor <= now) & ~attempt).label("uncontacted_current"),
        _count(lead_needs_owner_attention()).label("ownership_attention"),
    )).mappings().one()
    results = dict(counts)
    if scope.kind != "company":
        results.pop("ownership_attention")
    results["sales_status_distribution"] = _group(leads, Lead.sales_status, Lead.sales_status.type.enums)
    score = interest_expression()
    band = case((score >= 80, "hot"), (score >= 50, "warm"), else_="cold")
    results["interest_distribution"] = _group(leads, band, ("cold", "warm", "hot"))
    results.update({f"{key}_customers": value for key, value in results["interest_distribution"].items()})
    scheduled = bookings.where(Booking.status == "scheduled")
    results.update(db.session.execute(scheduled.with_only_columns(
        _count(and_(Booking.start_at >= today, Booking.start_at < tomorrow)).label("bookings_today"),
        _count(Booking.start_at > now).label("upcoming_bookings"),
        _count(Booking.start_at < now).label("past_scheduled"),
    )).mappings().one())
    results.update(db.session.execute(tasks.where(Task.status.in_(ACTIVE_TASKS)).with_only_columns(
        _count(Task.status == "pending").label("pending_tasks"),
        _count(Task.status == "in_progress").label("in_progress_tasks"),
        _count(and_(Task.due_at >= today, Task.due_at < tomorrow)).label("tasks_due_today"),
        _count(Task.due_at < now).label("overdue_tasks"),
    )).mappings().one())
    if _supports_scope(METRICS["incoming_leads"], scope):
        results["incoming_leads"] = db.session.scalar(scoped_query(scope.actor, Lead).where(
            shared_leads(), Lead.converted_at.is_(None), _source_filter(source),
        ).with_only_columns(func.count()))
        results["incoming_bookings"] = db.session.scalar(scoped_query(scope.actor, Booking).where(
            incoming_bookings(), _source_filter(source, Booking.lead_id),
        ).with_only_columns(func.count()))
    return results


def _valid_owner(data):
    # Presence and type checks distinguish explicit JSON null from missing or corrupt metadata.
    team, owner = (data[key].as_integer() for key in ("team_id", "assigned_user_id"))
    return and_(
        *(func.json_type(data[key]).in_(("INTEGER", "NULL")) for key in ("team_id", "assigned_user_id")),
        or_(team.is_(None), team > 0), or_(owner.is_(None), and_(owner > 0, team.is_not(None))),
    )


def _transitions():
    data = Activity.event_metadata
    previous, new = data["previous"], data["new"]
    return select(
        Activity.id.label("id"), Activity.lead_id, Activity.occurred_at.label("start"),
        previous["team_id"].as_integer().label("old_team"),
        previous["assigned_user_id"].as_integer().label("old_owner"),
        new["team_id"].as_integer().label("team"),
        new["assigned_user_id"].as_integer().label("owner"),
        (Activity.type == "lead_claimed").label("claim"),
        data["action"].as_string().label("action"),
    ).where(
        _valid_owner(previous), _valid_owner(new),
        or_(Activity.type.in_(("lead_claimed", "lead_released")),
            and_(Activity.type == "lead_assigned", data["action"].as_string().in_(("assign", "transfer")))),
    ).cte("ownership_transitions")


def _intervals(transitions, dimension=None):
    order = {"partition_by": transitions.c.lead_id, "order_by": (transitions.c.start, transitions.c.id)}
    query = select(transitions, func.lead(transitions.c.start).over(**order).label("end"),
                   func.lead(transitions.c.id).over(**order).label("end_id"),
                   func.row_number().over(**order).label("position"))
    if dimension is not None:
        query = query.where(transitions.c[dimension].is_distinct_from(transitions.c[f"old_{dimension}"]))
    return query.cte(f"{dimension or 'customer'}_intervals")


def _after(when, event_id, start, start_id):
    return or_(when > start, and_(when == start, event_id > start_id))


def _during(interval, lead_id, when, event_id=None):
    event_id = literal(None) if event_id is None else event_id
    return and_(interval.c.lead_id == lead_id, _after(when, event_id, interval.c.start, interval.c.id),
                or_(interval.c.end.is_(None), _after(interval.c.end, interval.c.end_id, when, event_id)))


def _event_owner(event, interval):
    data = event.event_metadata["ownership"]
    known = _valid_owner(data)
    return (case((known, data["team_id"].as_integer()), else_=interval.c.team),
            case((known, data["assigned_user_id"].as_integer()), else_=interval.c.owner),
            or_(known, interval.c.id.is_not(None)))


def _scope_facts(scope, select_facts, source):
    fact = select_facts.subquery()
    query = select(fact).where(_source_filter(source, fact.c.lead_id))
    if scope.employee_id is not None:
        query = query.where(fact.c.employee == scope.employee_id)
    if scope.team_id is not None:
        query = query.where(fact.c.team_known.is_(True), fact.c.team == scope.team_id)
    return query


def _facts(statement, when, lead, team, employee, team_known, employee_known, kind, event_id=None):
    return statement.add_columns(when.label("time"), lead.label("lead_id"), team.label("team"),
                                 employee.label("employee"), team_known.label("team_known"),
                                 employee_known.label("employee_known"), kind.label("kind"),
                                 (literal(None) if event_id is None else event_id).label("event_id"))


def _attachment(event_type, key):
    reference = Activity.event_metadata[key].as_integer()
    return select(reference.label("reference"), func.min(Activity.id).label("event_id")).where(
        Activity.type.in_(event_type), func.json_type(Activity.event_metadata[key]) == "INTEGER",
    ).group_by(reference).subquery()


def _customer_events(period, ownership):
    event = Activity
    historical = select().select_from(event).outerjoin(
        ownership, _during(ownership, event.lead_id, event.occurred_at, event.id),
    )
    team, employee, known = _event_owner(event, ownership)
    # An ingestion ID orders delivery, so it cannot disambiguate the inbound time.
    before_first = and_(ownership.c.lead_id == event.lead_id, ownership.c.position == 1,
                        ownership.c.claim.is_(True), ownership.c.old_team.is_(None),
                        ownership.c.old_owner.is_(None), event.occurred_at < ownership.c.start)
    returns = select().select_from(event).outerjoin(
        ownership, or_(before_first, _during(ownership, event.lead_id, event.occurred_at)),
    ).where(event.type == "lead_returned", period.contains(event.occurred_at))
    returned = _facts(returns, event.occurred_at, event.lead_id,
                      case((before_first, ownership.c.old_team), else_=ownership.c.team),
                      case((before_first, ownership.c.old_owner), else_=ownership.c.owner),
                      ownership.c.id.is_not(None), ownership.c.id.is_not(None), literal("return"))
    closing = _facts(historical.where(
        event.type == "sales_status_changed", period.contains(event.occurred_at),
        event.event_metadata["new"].as_string().in_(CLOSED),
        event.event_metadata["previous"].as_string().is_distinct_from(event.event_metadata["new"].as_string()),
    ), event.occurred_at, event.lead_id, team, employee, known, known, event.event_metadata["new"].as_string())
    by_lead = select(Activity.lead_id, func.min(Activity.id).label("event_id")).where(
        Activity.type == "lead_converted",
    ).group_by(Activity.lead_id).subquery()
    converted = _facts(select().select_from(Lead).outerjoin(by_lead, Lead.id == by_lead.c.lead_id)
                       .outerjoin(event, event.id == by_lead.c.event_id)
                       .outerjoin(ownership, _during(ownership, Lead.id, Lead.converted_at, event.id))
                       .where(period.contains(Lead.converted_at)),
                       Lead.converted_at, Lead.id, team, employee, known, known, literal("converted"), event.id)
    return returned.union_all(closing, converted)


def _appointment_population():
    return and_(Booking.mode == "scheduled", Booking.type.in_(("call", "meeting")))


def _booking_events(period, ownership):
    event = Activity
    created_audit = _attachment(("booking_created",), "booking_id")
    team, employee, known = _event_owner(event, ownership)
    created = select().select_from(Booking).outerjoin(created_audit, created_audit.c.reference == Booking.id)
    created = created.where(_appointment_population()).outerjoin(event, event.id == created_audit.c.event_id).outerjoin(
        ownership, _during(ownership, Booking.lead_id, Booking.created_at, event.id),
    ).where(period.contains(Booking.created_at))
    human_creator = case((Booking.source == "manual", Booking.created_by))
    approval_team = event.event_metadata["approval"]["team_id"].as_integer()
    approval_author = event.event_metadata["approval"]["employee_id"].as_integer()
    creation = _facts(created, Booking.created_at, Booking.lead_id, func.coalesce(approval_team, team),
                      human_creator, or_(approval_team.is_not(None), known),
                      or_(Booking.source == "ai_agent", Booking.created_by.is_not(None)), Booking.source
                      ).add_columns(Booking.type.label("booking_type"))
    terminal = _attachment(("booking_completed", "booking_cancelled", "booking_no_show"), "booking_id")
    outcome = select().select_from(Booking).join(Lead, Lead.id == Booking.lead_id).outerjoin(
        terminal, terminal.c.reference == Booking.id,
    ).outerjoin(event, event.id == terminal.c.event_id).outerjoin(
        ownership, _during(ownership, Booking.lead_id, func.coalesce(event.occurred_at, Booking.completed_at), event.id),
    ).where(_appointment_population(), period.contains(Booking.start_at))
    open_booking = Booking.status == "scheduled"
    terminal_team_known = or_(_valid_owner(event.event_metadata["ownership"]), and_(
        ownership.c.lead_id.is_not(None), ownership.c.owner.is_not_distinct_from(Booking.assigned_user_id),
    ))
    outcomes = _facts(outcome, Booking.start_at, Booking.lead_id,
                      case((open_booking, Lead.team_id), else_=func.coalesce(approval_team, team)),
                      func.coalesce(approval_author, Booking.assigned_user_id),
                      or_(open_booking, approval_team.is_not(None), terminal_team_known), literal(True), Booking.status)
    reschedules = _facts(select().select_from(event).outerjoin(
        ownership, _during(ownership, event.lead_id, event.occurred_at, event.id),
    ).where(event.type == "booking_rescheduled", period.contains(event.occurred_at),
            select(Booking.id).where(Booking.id == event.event_metadata["booking_id"].as_integer(),
                                     _appointment_population()).exists()),
        event.occurred_at, event.lead_id, func.coalesce(approval_team, team), func.coalesce(approval_author, employee),
        or_(approval_team.is_not(None), known), or_(approval_author.is_not(None), known), literal("reschedules"))
    return creation, outcomes, reschedules


def _author_in_team(ownership, author, team, when):
    evidence = ownership.alias()
    recorded = _membership_team(author, when)
    legacy = select(evidence.c.id).where(
        evidence.c.owner == author, evidence.c.team == team,
        evidence.c.start <= when, or_(evidence.c.end.is_(None), when < evidence.c.end),
    ).exists()
    known_history = select(TeamMembershipHistory.id).where(
        TeamMembershipHistory.user_id == author, TeamMembershipHistory.started_at <= when,
    ).exists()
    return or_(recorded == team, and_(~known_history, legacy))


def _membership_team(employee, when):
    history = TeamMembershipHistory
    return select(history.team_id).where(
        history.user_id == employee, history.started_at <= when,
        or_(history.ended_at.is_(None), when < history.ended_at),
    ).order_by(history.started_at.desc(), history.id.desc()).limit(1).scalar_subquery()


def _procedures():
    return and_(Activity.type.in_(PROCEDURES), Activity.user_id.is_not(None), Activity.deleted_at.is_(None))


def _completed_action_attempt_at():
    return case((Booking.mode == "recorded", Booking.start_at), else_=Booking.completed_at)


def _action_contact():
    return and_(Booking.status == "completed", or_(Booking.type.in_(("call", "meeting", "message")),
                                                   Booking.reporting_classification == "demo"))


def _completed_action_facts(period, ownership):
    when = _completed_action_attempt_at()
    event = aliased(Activity)
    completed = _attachment(("booking_completed",), "booking_id")
    created = _attachment(("booking_created",), "booking_id")
    recorded = Booking.mode == "recorded"
    approval_author = event.event_metadata["approval"]["employee_id"].as_integer()
    approval_team = event.event_metadata["approval"]["team_id"].as_integer()
    employee = case((recorded, Booking.created_by), else_=func.coalesce(approval_author, Booking.assigned_user_id))
    evidence = case((recorded, created.c.event_id), else_=completed.c.event_id)
    statement = select().select_from(Booking).outerjoin(
        completed, completed.c.reference == Booking.id,
    ).outerjoin(created, created.c.reference == Booking.id).outerjoin(
        event, event.id == evidence,
    ).outerjoin(ownership, _during(ownership, Booking.lead_id, when, event.id)).where(
        Booking.status == "completed", period.contains(when),
    )
    team, _, known = _event_owner(event, ownership)
    author_team = _membership_team(Booking.created_by, when)
    known_author = _author_in_team(ownership, Booking.created_by, ownership.c.team, when)
    kind = case(
        (Booking.type == "call", "phone_call"), (Booking.type == "meeting", "meeting"),
        (Booking.reporting_classification == "whatsapp", "whatsapp_message"),
        (Booking.reporting_classification == "messenger", "messenger_message"),
        (Booking.reporting_classification == "demo", "demo"),
        (Booking.type == "other", "other"), else_="message",
    )
    return _facts(statement, when, Booking.lead_id,
                  case((recorded, func.coalesce(author_team, ownership.c.team)),
                       else_=func.coalesce(approval_team, team)), employee,
                  case((recorded, or_(author_team.is_not(None), known_author)),
                       else_=or_(approval_team.is_not(None), known)),
                  employee.is_not(None), kind)


def _productivity(period, ownership):
    knows_author_team = _author_in_team(ownership, Activity.user_id, ownership.c.team, Activity.occurred_at)
    author_team = _membership_team(Activity.user_id, Activity.occurred_at)
    from_customer = select().select_from(Activity).outerjoin(
        ownership, _during(ownership, Activity.lead_id, Activity.occurred_at),
    ).where(_procedures(), period.contains(Activity.occurred_at))
    procedures = _facts(from_customer, Activity.occurred_at, Activity.lead_id,
                        func.coalesce(author_team, ownership.c.team), Activity.user_id,
                        or_(author_team.is_not(None), knows_author_team), literal(True), cast(Activity.type, String(32)))
    event = aliased(Activity)
    completed = _attachment(("task_completed",), "task_id")
    statement = select().select_from(Task).outerjoin(completed, completed.c.reference == Task.id)
    statement = statement.outerjoin(event, event.id == completed.c.event_id).outerjoin(
        ownership, and_(_during(ownership, Task.lead_id, Task.completed_at, event.id),
                        Task.assigned_user_id.is_not_distinct_from(ownership.c.owner)),
    ).where(Task.status == "completed", period.contains(Task.completed_at))
    team, _, known = _event_owner(event, ownership)
    general_team = _membership_team(Task.assigned_user_id, Task.completed_at)
    tasks = _facts(statement, Task.completed_at, Task.lead_id,
                   case((Task.lead_id.is_(None), general_team), else_=team), Task.assigned_user_id,
                   case((Task.lead_id.is_(None), general_team.is_not(None)), else_=known),
                   literal(True), case((Task.completed_at <= Task.due_at, "on_time"), else_="late"))
    return procedures.union_all(_completed_action_facts(period, ownership)), tasks


def _group_key(identifier, known):
    return case((~func.coalesce(known, False), "unattributed"), (identifier.is_(None), "unassigned"),
                else_=cast(identifier, db.String(25)))


def _breakdown(statement, dimensions=("team", "employee"), *, system_creator=False):
    fact = statement.subquery()
    groups = {}
    for dimension in dimensions:
        group = _group_key(fact.c[dimension], fact.c[f"{dimension}_known"])
        if system_creator and dimension == "employee":
            group = case((fact.c.kind == "ai_agent", "system"), else_=group)
        rows = db.session.execute(select(group, fact.c.kind, func.count()).group_by(group, fact.c.kind))
        groups[dimension] = {}
        for key, kind, count in rows:
            key = int(key) if key.isdecimal() else key
            groups[dimension].setdefault(key, {})[kind] = count
    return groups


def _distribution(statement):
    fact = statement.subquery()
    return dict(db.session.execute(select(fact.c.kind, func.count()).group_by(fact.c.kind)).all())


def _trend(statement, period, keys):
    fact = statement.subquery()
    dates = period.days()
    bucket = case(*((fact.c.time < cairo_day_start(day + timedelta(days=1)), day.isoformat()) for day in dates))
    values = {day.isoformat(): {key: 0 for key in keys} for day in dates}
    for day, kind, count in db.session.execute(select(bucket, fact.c.kind, func.count()).group_by(bucket, fact.c.kind)):
        values[day][kind] = count
    return [{"date": day, **counts} for day, counts in values.items()]


def _ownership_metrics(scope, period, transitions, source):
    eligible = transitions.c.start
    eligible_events = select(transitions).where(period.contains(eligible), _source_filter(source, transitions.c.lead_id))
    if scope.team_id is not None:
        eligible_events = eligible_events.where(transitions.c.team == scope.team_id)
    if scope.employee_id is not None:
        eligible_events = eligible_events.where(transitions.c.owner == scope.employee_id)
    events = eligible_events.subquery()
    claimed = select(func.count(func.distinct(events.c.lead_id))).where(events.c.claim.is_(True))
    assigned = select(func.count(func.distinct(events.c.lead_id))).where(
        events.c.owner.is_not(None), events.c.owner.is_distinct_from(events.c.old_owner),
    )
    results = {"assigned_customers": db.session.scalar(assigned)}
    if scope.kind != "employee":
        results["claimed_customers"] = db.session.scalar(claimed)
    return results


def _conversion_rates(scope, dimension, period, transitions, conversion, source):
    if dimension is None:
        denominator, numerator = db.session.execute(select(
            func.count(), _count(period.contains(Lead.converted_at) & (Lead.converted_at >= Lead.first_message_at)),
        ).where(period.contains(Lead.first_message_at), _source_filter(source))).one()
        return {0: _percent(numerator, denominator)}
    interval = _intervals(transitions, dimension)
    at_conversion = conversion.subquery()
    group = interval.c[dimension]
    attributed = at_conversion.c.team if dimension == "team" else at_conversion.c.employee
    known = at_conversion.c.team_known if dimension == "team" else at_conversion.c.employee_known
    qualified = and_(_during(interval, Lead.id, at_conversion.c.time, at_conversion.c.event_id),
                     attributed == group, known.is_(True))
    query = select(
        group, func.count(func.distinct(Lead.id)),
        func.count(func.distinct(case((qualified, Lead.id)))),
    ).select_from(interval).join(Lead, Lead.id == interval.c.lead_id).outerjoin(
        at_conversion, at_conversion.c.lead_id == Lead.id,
    ).where(
        group.is_not(None), period.contains(interval.c.start), _source_filter(source),
        or_(Lead.converted_at.is_(None),
            _after(Lead.converted_at, at_conversion.c.event_id, interval.c.start, interval.c.id)),
    ).group_by(group)
    if dimension == "team":
        query = query.where(or_(interval.c.claim.is_(True), interval.c.action == "transfer"))
    if scope.team_id is not None:
        query = query.where(interval.c.team == scope.team_id)
    if scope.employee_id is not None:
        query = query.where(interval.c.owner == scope.employee_id)
    return {key: _percent(numerator, denominator) for key, denominator, numerator in db.session.execute(query)}


EMPTY_CONTACT = {"contact_measured": 0, "contact_uncontacted": 0, "contact_average": None, "contact_median": None}


def _contact_stats(scope, dimension, period, transitions, ownership, source):
    stop = min(period.end, to_utc_storage(period.now))
    if dimension is None:
        starts = select(Lead.id.label("entry"), Lead.id.label("lead_id"), Lead.first_message_at.label("start"),
                        literal(None).label("end"), literal(0).label("group_id")).where(
            period.contains(Lead.first_message_at), Lead.first_message_at < stop, _source_filter(source),
        ).cte("contact_cohort")
        eligible = literal(True)
    else:
        interval = _intervals(transitions, dimension)
        group = interval.c[dimension]
        selection = group.is_not(None)
        if scope.team_id is not None:
            selection &= interval.c.team == scope.team_id
        if scope.employee_id is not None:
            selection &= interval.c.owner == scope.employee_id
        starts = select(interval.c.id.label("entry"), interval.c.lead_id, interval.c.start, interval.c.end,
                        interval.c.team, group.label("group_id")).where(
            selection, period.contains(interval.c.start), interval.c.start < stop,
            _source_filter(source, interval.c.lead_id),
        ).cte("contact_cohort")
    activity_attempts = select(Activity.lead_id.label("lead_id"), Activity.user_id.label("author"),
                               Activity.occurred_at.label("time")).where(
        Activity.type.in_(CONTACT), _procedures(), Activity.occurred_at < stop,
    )
    occurrence = _completed_action_attempt_at()
    action_attempts = select(Booking.lead_id, case((Booking.mode == "recorded", Booking.created_by),
                                                  else_=Booking.assigned_user_id), occurrence).where(
        _action_contact(), occurrence < stop,
    )
    attempts = activity_attempts.union_all(action_attempts).subquery()
    if dimension is not None:
        eligible = attempts.c.author == starts.c.group_id if dimension == "owner" else _author_in_team(
            ownership, attempts.c.author, starts.c.team, attempts.c.time,
        )
        if dimension == "owner" and scope.team_id is not None:
            eligible &= _author_in_team(ownership, attempts.c.author, starts.c.team, attempts.c.time)
    condition = and_(attempts.c.lead_id == starts.c.lead_id, attempts.c.time >= starts.c.start,
                     or_(starts.c.end.is_(None), attempts.c.time < starts.c.end), eligible)
    samples = select(starts.c.group_id, func.timestampdiff(literal_column("MICROSECOND"), starts.c.start,
                                         func.min(attempts.c.time)).label("micros")).select_from(starts).outerjoin(
        attempts, condition,
    ).group_by(starts.c.group_id, starts.c.entry, starts.c.start).cte("contact_samples")
    ranked = select(samples, func.row_number().over(
        partition_by=samples.c.group_id, order_by=(samples.c.micros.is_(None), samples.c.micros),
    ).label("rank"), func.count(samples.c.micros).over(partition_by=samples.c.group_id).label("n")).cte("ranked_attempts")
    middle = ranked.c.rank * 2 >= ranked.c.n
    middle &= (ranked.c.rank * 2 <= ranked.c.n + 2) & ranked.c.micros.is_not(None)
    rows = db.session.execute(select(
        ranked.c.group_id, func.count(), func.count(ranked.c.micros), func.sum(ranked.c.micros),
        _count(middle), func.sum(case((middle, ranked.c.micros))),
    ).group_by(ranked.c.group_id))
    return {key: {"contact_measured": count, "contact_uncontacted": entries - count,
                  "contact_average": Decimal(total) / count / 1_000_000 if count else None,
                  "contact_median": Decimal(median_sum) / median_count / 1_000_000 if median_count else None}
            for key, entries, count, total, median_count, median_sum in rows}


def _historical(scope, period, source, *, keys=None):
    def wants(*family):
        return keys is None or not keys.isdisjoint(family)

    transitions = _transitions()
    owners = _intervals(transitions)
    customer = _scope_facts(scope, _customer_events(period, owners), source)
    events = _distribution(customer) if wants("return_events", "new_opportunities", "closed_won_events",
                                             "closed_lost_events", "win_rate") else {}
    returned = customer.subquery()
    distinct_returns = db.session.scalar(select(func.count(func.distinct(returned.c.lead_id))).where(
        returned.c.kind == "return",
    )) if wants("returning_customers") else 0
    metrics = {"returning_customers": distinct_returns, "return_events": events.get("return", 0),
               "new_opportunities": events.get("converted", 0), "closed_won_events": events.get("closed_won", 0),
               "closed_lost_events": events.get("closed_lost", 0)}
    metrics["win_rate"] = _percent(metrics["closed_won_events"], metrics["closed_won_events"] + metrics["closed_lost_events"])
    customer_facts = customer.subquery()
    conversion = select(customer_facts).where(customer_facts.c.kind == "converted")
    if wants("claimed_customers", "assigned_customers"):
        metrics.update(_ownership_metrics(scope, period, transitions, source))
    dimension = {"company": None, "team": "team", "employee": "owner"}[scope.kind]
    group_id = scope.employee_id or scope.team_id or 0
    if wants("conversion_rate"):
        rates = _conversion_rates(scope, dimension, period, transitions, conversion, source)
        metrics["conversion_rate"] = rates.get(group_id, _percent(0, 0))
    if wants(*EMPTY_CONTACT):
        contact = _contact_stats(scope, dimension, period, transitions, owners, source)
        metrics.update(contact.get(group_id, EMPTY_CONTACT))
    distributions = {}
    trends = {} if keys is not None else {"customer_events": _trend(customer, period, ("return", "converted", *CLOSED))}
    if scope.kind == "company":
        acquisitions = select(Lead.first_message_at.label("time"), Lead.source.label("kind")).where(
            period.contains(Lead.first_message_at), _source_filter(source),
        )
        distributions["acquisition_source"] = _distribution(acquisitions)
        distributions["acquisition_source"] = {key: distributions["acquisition_source"].get(key, 0)
                                                for key in Lead.source.type.enums}
        metrics["acquisitions"] = sum(distributions["acquisition_source"].values())
        trends["acquisitions"] = _trend(acquisitions, period, tuple(Lead.source.type.enums))
    creation, outcome, reschedule = (_scope_facts(scope, fact, source) for fact in _booking_events(period, owners))
    procedures, completed = (_scope_facts(scope, fact, source) for fact in _productivity(period, owners))
    domains = {"customer_events": customer, "booking_creation": creation, "appointments": outcome,
               "reschedules": reschedule, "procedures": procedures, "completed_tasks": completed}
    families = {
        "booking_creation": ("bookings_created", "ai_bookings_created", "manual_bookings_created"),
        "appointments": ("appointments", "appointments_completed", "appointments_no_show",
                         "appointments_cancelled", "attendance_rate", "cancellation_rate"),
        "reschedules": ("reschedules",),
        "procedures": ("procedures", *(f"procedures_{kind}" for kind in PROCEDURES)),
        "completed_tasks": ("completed_tasks", "on_time_tasks", "on_time_rate"),
    }
    for domain, family in families.items():
        distributions[domain] = _distribution(domains[domain]) if wants(*family) else {}
    booking_types = creation.subquery()
    kinds = dict(db.session.execute(select(booking_types.c.booking_type, func.count()).group_by(
        booking_types.c.booking_type,
    )).all()) if wants("call_bookings_created", "meeting_bookings_created") else {}
    distributions["booking_type"] = {key: kinds.get(key, 0) for key in Booking.type.type.enums}
    sources = distributions["booking_creation"]
    appointments = distributions["appointments"]
    work = distributions["completed_tasks"]
    procedure_types = distributions["procedures"]
    metrics.update(
        bookings_created=sum(sources.values()), manual_bookings_created=sources.get("manual", 0),
        call_bookings_created=kinds.get("call", 0), meeting_bookings_created=kinds.get("meeting", 0),
        appointments=sum(appointments.values()), appointments_completed=appointments.get("completed", 0),
        appointments_no_show=appointments.get("no_show", 0), appointments_cancelled=appointments.get("cancelled", 0),
        reschedules=distributions["reschedules"].get("reschedules", 0), procedures=sum(procedure_types.values()),
        completed_tasks=sum(work.values()), on_time_tasks=work.get("on_time", 0),
    )
    if scope.kind != "employee":
        metrics["ai_bookings_created"] = sources.get("ai_agent", 0)
    metrics.update({f"procedures_{key}": procedure_types.get(key, 0) for key in PROCEDURES})
    metrics["attendance_rate"] = _percent(metrics["appointments_completed"],
                                          metrics["appointments_completed"] + metrics["appointments_no_show"])
    metrics["cancellation_rate"] = _percent(metrics["appointments_cancelled"], metrics["appointments"])
    metrics["on_time_rate"] = _percent(metrics["on_time_tasks"], metrics["completed_tasks"])
    if keys is not None:
        return {"metrics": metrics}
    for domain, keys in (
        ("booking_creation", Booking.source.type.enums), ("appointments", Booking.status.type.enums),
        ("procedures", (*PROCEDURES, "message")), ("completed_tasks", ("on_time", "late")),
    ):
        distributions[domain] = {key: distributions[domain].get(key, 0) for key in keys}
    # Team-level historical panels must not expose personal cross-team history through a drill-down.
    dimensions = ("team", "employee") if scope.kind in ("company", "team") else ()
    performance = {dimension: {} for dimension in dimensions}
    for name, query in domains.items():
        for dimension, rows in _breakdown(query, dimensions, system_creator=name == "booking_creation").items():
            for key, row in rows.items():
                performance[dimension].setdefault(key, {})[name] = row
    for groups in performance.values():
        for row in groups.values():
            sales = row.get("customer_events", {})
            won, lost = (sales.get(status, 0) for status in CLOSED)
            booking_outcomes = row.get("appointments", {})
            completed_count, no_show, cancelled = (booking_outcomes.get(status, 0)
                                                   for status in ("completed", "no_show", "cancelled"))
            task_counts = row.get("completed_tasks", {})
            row["rates"] = {
                "win_rate": _percent(won, won + lost),
                "attendance_rate": _percent(completed_count, completed_count + no_show),
                "cancellation_rate": _percent(cancelled, sum(booking_outcomes.values())),
                "on_time_rate": _percent(task_counts.get("on_time", 0), sum(task_counts.values())),
            }
    if scope.kind in ("company", "team"):
        comparison_dimensions = (("team", "team"), ("employee", "owner")) if scope.kind == "company" else (("employee", "owner"),)
        for group, dimension in comparison_dimensions:
            rates = _conversion_rates(scope, dimension, period, transitions, conversion, source)
            contact = _contact_stats(scope, dimension, period, transitions, owners, source)
            rows = performance[group]
            for key in rows.keys() | rates.keys() | contact.keys():
                row = rows.setdefault(key, {})
                if not isinstance(key, int):
                    row["conversion_rate"] = None
                    row["first_attempt"] = None
                    continue
                row["conversion_rate"] = rates.get(key, _percent(0, 0))
                row["first_attempt"] = dict(contact.get(key, EMPTY_CONTACT))
    for domain, keys in (("booking_creation", Booking.source.type.enums), ("appointments", Booking.status.type.enums),
                         ("procedures", (*PROCEDURES, "message")), ("completed_tasks", ("on_time", "late"))):
        trends[domain] = _trend(domains[domain], period, tuple(keys))
    return {"metrics": metrics, "distributions": distributions, "trends": trends, "performance": performance}


def analytics_report(actor, *, period=None, scope=None, team_id=None, employee_id=None, source=None):
    """Authorize one report and return structured snapshots, historical facts and KPI inputs."""
    if period is not None and not isinstance(period, Period):
        raise ValueError("Use reporting_period() to select a reporting period.")
    if source is not None and source not in SOURCES:
        raise ValueError("Select a supported acquisition source.")
    period = reporting_period() if period is None else reporting_period(
        "custom", first=period.first, last=period.last, now=period.now,
    )
    with db.session.no_autoflush:
        selection = _scope(actor, scope, team_id, employee_id, period)
        snapshot = _operational(selection, period, source) if selection.operational else {}
        history = selection.allows_history(period)
        historical_period = period
        cutoff = to_utc_storage(period.now)
        if history and not selection.unrestricted_history and cutoff < period.end:
            historical_period = replace(period, last=from_utc_storage(cutoff - timedelta(microseconds=1)).date(),
                                        exact_end=cutoff)
        historical = _historical(selection, historical_period, source) if history else None
    available = snapshot.keys() | (historical["metrics"].keys() if historical else set())
    unavailable = {
        key: ("unsupported_scope" if not _supports_scope(definition, selection)
              else "operational_scope_unavailable" if definition.basis == "snapshot"
              else "historical_tenure_unverified")
        for key, definition in METRICS.items() if key not in available
    }
    return {"scope": selection.kind, "team_id": selection.team_id, "employee_id": selection.employee_id, "source": source,
            "period": {"first": period.first, "last": period.last, "utc_start": period.start, "utc_end": period.end},
            "historical_coverage": {"utc_start": historical_period.start, "utc_end": historical_period.end,
                                    "partial": historical_period.end != period.end} if history else None,
            "as_of": period.now, "snapshot": snapshot, "historical": historical, "unavailable": unavailable}


def _supports_scope(metric, scope):
    return scope.kind in metric.scopes and (scope.kind != "team" or scope.actor.role in metric.team_roles)


def measure_kpis(actor, *, team_id, user_id, start, end, now, keys):
    """Internal exact-window calculation after KPI service authorizes the period."""
    if end <= start:
        return {key: (None, {"unavailable": "period_not_started"}) for key in keys}
    period = Period(from_utc_storage(start).date(), from_utc_storage(end - timedelta(microseconds=1)).date(),
                    now.replace(tzinfo=UTC), start, end)
    scope = Scope(actor, "team" if team_id else "employee", team_id, user_id)
    with db.session.no_autoflush:
        metrics = _historical(scope, period, None, keys=keys)["metrics"]
    return {key: _kpi_value(key, metrics) for key in keys}


def _kpi_value(key, metrics):
    result = metrics[key]
    if isinstance(result, dict):
        return result["value"], {"numerator": result["numerator"], "denominator": result["denominator"],
                                 "unavailable": "empty_denominator" if result["value"] is None else None}
    if key in ("contact_average", "contact_median"):
        return result, {"measured": metrics["contact_measured"], "unmeasured": metrics["contact_uncontacted"],
                        "unavailable": "empty_sample" if result is None else None}
    return result, {}
