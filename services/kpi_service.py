from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from types import SimpleNamespace

from sqlalchemy.orm import aliased
from sqlalchemy import literal_column

from extensions import db
from models import Kpi, KpiPeriod, Team, TeamMembershipHistory, User
from models.base import utc_storage_now
from services.analytics_metrics import automatic_kpi_options
from services.analytics_service import measure_kpis
from services.membership_service import covers_membership
from utils.datetime_utils import cairo_day_start, from_utc_storage


class KpiError(ValueError):
    pass


CONFIG_FIELDS = ("name", "description", "measurement_type", "metric_key", "unit", "comparison_operator")
UNITS = ("count", "percent", "seconds")
PRECISION = Decimal("0.000000001")
KPI_OPTIONS = automatic_kpi_options()
MEMBERSHIP_METRICS = {key for key in KPI_OPTIONS if key.startswith(("procedures", "contact_"))} | {
    "completed_tasks", "on_time_tasks", "on_time_rate",
}
MAX_INITIAL_PERIODS = 366
MAX_BULK_PERIODS = 2000
MAX_LIVE_PERIODS = 100
MAX_CUSTOM_DAYS = 366


def _actor(actor, *, admin=False):
    user_id = getattr(actor, "id", None)
    persisted = db.session.get(User, user_id, populate_existing=True) if user_id else None
    if not persisted or not persisted.is_active or (admin and persisted.role != "admin"):
        raise PermissionError("KPI access denied.")
    if persisted.role not in ("admin", "manager", "salesperson"):
        raise PermissionError("KPI access denied.")
    return persisted


def _id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise KpiError("Invalid KPI identifier.")
    return value


def _number(value, unit, *, target=False):
    try:
        number = Decimal(str(value))
        if not number.is_finite() or not 0 <= number < 10**15:
            raise ValueError
        if unit == "percent" and number > 100 or unit == "count" and number != number.to_integral_value():
            raise ValueError
        if target and number == 0:
            # A zero upper limit is meaningful, and is handled by the preview.
            return number
        if number != number.quantize(PRECISION):
            raise ValueError
        return number
    except (ValueError, InvalidOperation):
        raise KpiError("Enter a finite measurement in the permitted range and precision.") from None


def _configuration(scope, *, name, measurement_type, unit, target_value, comparison_operator,
                   description=None, metric_key=None):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 150:
        raise KpiError("Enter a KPI name of 1 to 150 characters.")
    if description is not None and (not isinstance(description, str) or len(description) > 4000):
        raise KpiError("The KPI description can contain up to 4000 characters.")
    if comparison_operator not in ("gte", "lte") or unit not in UNITS:
        raise KpiError("Select a supported unit and comparison.")
    if measurement_type == "automatic":
        metric = KPI_OPTIONS.get(metric_key) if isinstance(metric_key, str) else None
        if not metric or scope not in metric["scopes"] or unit != metric["unit"]:
            raise KpiError("Select an available automatic metric and its registered unit.")
        if comparison_operator not in metric["comparisons"]:
            raise KpiError("The comparison direction does not match the metric.")
    elif measurement_type != "manual" or metric_key is not None:
        raise KpiError("Manual KPIs cannot select an automatic metric.")
    number = _number(target_value, unit, target=True)
    if comparison_operator == "gte" and not number:
        raise KpiError("An at-least target must be positive.")
    return dict(name=name.strip(), description=description, measurement_type=measurement_type, metric_key=metric_key,
                unit=unit, comparison_operator=comparison_operator, target_value=number)


def _start(value):
    try:
        day = date.fromisoformat(value) if isinstance(value, str) else value
        if type(day) is not date or isinstance(value, str) and day.isoformat() != value:
            raise ValueError
        if not date(1001, 1, 1) <= day <= date(9998, 1, 1):
            raise ValueError
        return cairo_day_start(day)
    except (ValueError, OverflowError):
        raise KpiError("Select a valid Cairo start date.") from None


def _cadence(period_type, period_length, is_recurring):
    if type(is_recurring) is not bool or type(period_length) is not int:
        raise KpiError("Invalid period configuration.")
    if period_type in ("weekly", "monthly") and period_length == 1:
        return
    if period_type == "custom" and 1 <= period_length <= MAX_CUSTOM_DAYS:
        return
    raise KpiError("Select one week, one month or a custom duration of 1 to 366 days.")


def period_boundary(kpi, index):
    anchor = from_utc_storage(kpi.start_at).date()
    if kpi.period_type == "monthly":
        year, month = divmod(anchor.year * 12 + anchor.month - 1 + index, 12)
        month += 1
        day = date(year, month, min(anchor.day, monthrange(year, month)[1]))
    else:
        step = 7 if kpi.period_type == "weekly" else kpi.period_length
        day = anchor + timedelta(days=index * step)
    return cairo_day_start(day)


def _period_index(kpi, start):
    anchor, day = (from_utc_storage(value).date() for value in (kpi.start_at, start))
    if kpi.period_type == "monthly":
        return (day.year - anchor.year) * 12 + day.month - anchor.month
    return (day - anchor).days // (7 if kpi.period_type == "weekly" else kpi.period_length)


def _snapshot(kpi):
    return {**{field: getattr(kpi, field) for field in CONFIG_FIELDS},
            "team_id": kpi.team_id, "user_id": kpi.user_id}


def assignment_state(kpi, now):
    if not kpi.is_active or kpi.ended_at is not None:
        return "ended"
    if now < kpi.start_at:
        return "future"
    if not kpi.is_recurring and now >= period_boundary(kpi, 1):
        return "completed"
    return "running"


def _validate_initial_backfill(start_at, period_type, period_length, recurring, now, recipients):
    if start_at > now:
        return
    if (from_utc_storage(now).date() - from_utc_storage(start_at).date()).days > 3660:
        raise KpiError("The initial start date can be at most 3660 Cairo days in the past.")
    cadence = SimpleNamespace(start_at=start_at, period_type=period_type, period_length=period_length)
    index = _period_index(cadence, now) if recurring else 0
    due = index + int(period_boundary(cadence, index) <= now)
    if due > MAX_INITIAL_PERIODS or due * recipients > MAX_BULK_PERIODS:
        raise KpiError("The initial backfill exceeds 366 periods per assignment or 2000 periods in total.")


def _materialize(kpi, now):
    last = db.session.scalar(db.select(KpiPeriod).where(KpiPeriod.kpi_id == kpi.id)
                             .order_by(KpiPeriod.period_start.desc()).limit(1).with_for_update())
    index = _period_index(kpi, last.period_start) + 1 if last else 0
    created = []
    while kpi.is_recurring or index == 0:
        start = period_boundary(kpi, index)
        if start > now or kpi.ended_at is not None and start >= kpi.ended_at:
            break
        end = period_boundary(kpi, index + 1)
        if kpi.ended_at is not None:
            end = min(end, kpi.ended_at)
        row = KpiPeriod(kpi_id=kpi.id, period_start=start, period_end=end,
                        target_value=kpi.target_value, metric_configuration=_snapshot(kpi))
        db.session.add(row)
        created.append(row)
        index += 1
    db.session.flush()
    return created


def _locked(kpi_id):
    kpi = db.session.get(Kpi, _id(kpi_id), with_for_update=True, populate_existing=True)
    if kpi is None:
        raise PermissionError("KPI access denied.")
    return kpi


def bulk_assign(actor, *, team_ids=(), user_ids=(), start_date, period_type, period_length=1,
                is_recurring=False, **configuration):
    admin = _actor(actor, admin=True)
    identifiers = [("team", _id(value)) for value in team_ids] + [("employee", _id(value)) for value in user_ids]
    if not identifiers or len(identifiers) > 100 or len(set(identifiers)) != len(identifiers):
        raise KpiError("Select 1 to 100 distinct KPI recipients.")
    start_at = _start(start_date)
    _cadence(period_type, period_length, is_recurring)
    now = utc_storage_now()
    _validate_initial_backfill(start_at, period_type, period_length, is_recurring, now, len(identifiers))
    recipients = []
    for scope, model in (("employee", User), ("team", Team)):
        keys = [key for kind, key in identifiers if kind == scope]
        if not keys:
            continue
        data = _configuration(scope, **configuration)
        rows = db.session.scalars(db.select(model).where(model.id.in_(keys)).order_by(model.id)
                                 .with_for_update().execution_options(populate_existing=True)).all()
        if len(rows) != len(keys) or any(not row.is_active or scope == "employee" and
                                       row.role not in ("manager", "salesperson") for row in rows):
            raise KpiError("Select active teams, managers or salespeople.")
        recipients.extend((scope, row.id, data) for row in rows)
    definitions = [Kpi(**data, team_id=key if scope == "team" else None,
                       user_id=key if scope == "employee" else None, start_at=start_at, period_type=period_type,
                       period_length=period_length, is_recurring=is_recurring, is_active=True, created_by=admin.id)
                   for scope, key, data in recipients]
    db.session.add_all(definitions)
    db.session.flush()
    for kpi in definitions:
        _materialize(kpi, now)
    return definitions


def create_kpi(actor, *, team_id=None, user_id=None, **configuration):
    if (team_id is None) == (user_id is None):
        raise KpiError("Select exactly one KPI recipient.")
    return bulk_assign(actor, team_ids=() if team_id is None else (team_id,),
                       user_ids=() if user_id is None else (user_id,), **configuration)[0]


def _cover(user_id, team_id, start, end, role=None):
    membership = TeamMembershipHistory
    conditions = [membership.user_id == user_id, membership.team_id == team_id,
                  membership.started_at <= start,
                  db.or_(membership.ended_at.is_(None), membership.ended_at >= end)]
    if role:
        conditions.append(membership.role == role)
    return db.select(membership.id).where(*conditions).correlate_except(membership).exists()


def _period_access(actor, now):
    if actor.role == "admin":
        return db.true()
    personal = Kpi.user_id == actor.id
    if actor.role != "manager":
        return personal
    end = db.func.least(KpiPeriod.period_end, now)
    tenure = _cover(actor.id, Kpi.team_id, KpiPeriod.period_start, end, "manager")
    recipient = aliased(TeamMembershipHistory)
    teammate = db.select(recipient.id).where(
        recipient.user_id == Kpi.user_id, recipient.started_at <= KpiPeriod.period_start,
        db.or_(recipient.ended_at.is_(None), recipient.ended_at >= end),
        _cover(actor.id, recipient.team_id, KpiPeriod.period_start, end, "manager"),
    ).correlate(Kpi, KpiPeriod).exists()
    return db.or_(personal, db.and_(KpiPeriod.period_start < end, db.or_(tenure, teammate)))


def _can_materialize(actor, kpi, now):
    if actor.role == "admin" or kpi.user_id == actor.id:
        return True
    if actor.role != "manager" or actor.team_id is None:
        return False
    end = now + timedelta(microseconds=1)
    return covers_membership(actor.id, actor.team_id, now, end, role="manager") and (
        kpi.team_id == actor.team_id or kpi.user_id is not None
        and covers_membership(kpi.user_id, actor.team_id, now, end)
    )


def materialize_periods(actor, kpi_id):
    """On-demand maintenance for an admin, responsible manager or personal assignee."""
    actor = _actor(actor)
    kpi = _locked(kpi_id)
    now = utc_storage_now()
    if not _can_materialize(actor, kpi, now):
        raise PermissionError("KPI access denied.")
    _materialize(kpi, now)


def current_progress(actor, kpi_id):
    """Materialize due periods and measure the current period for a visible assignment."""
    actor = _actor(actor)
    kpi = _locked(kpi_id)
    now = utc_storage_now()
    if not _can_materialize(actor, kpi, now):
        raise PermissionError("KPI access denied.")
    _materialize(kpi, now)
    period_id = db.session.scalar(db.select(KpiPeriod.id).where(
        KpiPeriod.kpi_id == kpi.id, KpiPeriod.period_start <= now, KpiPeriod.period_end > now,
    ))
    return _batch_progress(actor, (period_id,), now)[0] if period_id is not None else None


def list_periods(actor, *, kpi_id=None, kpi_ids=None, team_only=False, actionable=False,
                 current_only=False, limit=None, offset=0):
    """Read saved summaries and safe partial descriptors without live calculations."""
    actor = _actor(actor)
    now = utc_storage_now()
    query = _visible_periods(actor, now)
    if kpi_id is not None:
        query = query.where(Kpi.id == _id(kpi_id))
    if kpi_ids is not None:
        query = query.where(Kpi.id.in_(tuple(_id(key) for key in kpi_ids)))
    if team_only:
        query = query.where(Kpi.team_id.is_not(None))
    if actionable and actor.role == "manager":
        query = query.where(db.or_(Kpi.team_id.is_not(None), Kpi.user_id == actor.id))
    if current_only:
        query = query.where(KpiPeriod.period_start <= now, KpiPeriod.period_end > now)
    query = query.order_by(KpiPeriod.period_start.desc(), KpiPeriod.id.desc()).offset(offset).limit(limit)
    return [_visible_summary(actor, row, now) for row in db.session.execute(
        query,
    )]


def list_definitions(actor, *, recipient_kind=False, kpi_id=None, kpi_ids=None, filters=None, limit=None, offset=0):
    """Discover visible assignments, including those whose first period is still due."""
    actor = _actor(actor)
    now = utc_storage_now()
    unrestricted = db.true() if actor.role == "admin" else Kpi.user_id == actor.id
    visible = unrestricted
    # Stored starts are Cairo midnight (or the DST midnight gap) on the next UTC date.
    local_start = db.func.date_add(db.func.date(Kpi.start_at), literal_column("INTERVAL 1 DAY"))
    local_end = db.case(
        (Kpi.period_type == "monthly", db.func.date_add(local_start, literal_column("INTERVAL 1 MONTH"))),
        (Kpi.period_type == "weekly", db.func.date_add(local_start, literal_column("INTERVAL 7 DAY"))),
        else_=db.func.date_add(local_start, literal_column("INTERVAL kpis.period_length DAY")),
    )
    state_sql = db.case(
        (db.or_(~Kpi.is_active, Kpi.ended_at.is_not(None)), "ended"),
        (Kpi.start_at > now, "future"),
        (db.and_(~Kpi.is_recurring, local_end <= from_utc_storage(now).date()), "completed"),
        else_="running",
    )
    materialize_access = unrestricted
    if actor.role == "manager":
        end = now + timedelta(microseconds=1)
        manages = _cover(actor.id, actor.team_id, now, end, "manager")
        start = db.func.least(Kpi.start_at, now)
        manages_from_start = _cover(actor.id, actor.team_id, start, end, "manager")
        running = db.and_(Kpi.is_active, db.or_(Kpi.is_recurring, db.select(KpiPeriod.id).where(
            KpiPeriod.kpi_id == Kpi.id, KpiPeriod.period_start <= now, KpiPeriod.period_end > now,
        ).correlate(Kpi).exists()))
        current_team = db.and_(manages, Kpi.team_id == actor.team_id, db.or_(running, manages_from_start))
        current_teammate = db.and_(
            manages, _cover(Kpi.user_id, actor.team_id, now, end),
            db.or_(running, db.and_(manages_from_start, _cover(Kpi.user_id, actor.team_id, start, end))),
        )
        full_team = db.and_(current_team, _cover(actor.id, actor.team_id, db.func.least(Kpi.start_at, now), end,
                                               "manager"))
        historical_teammate = db.select(KpiPeriod.id).where(
            KpiPeriod.kpi_id == Kpi.id, Kpi.user_id.is_not(None), _period_access(actor, now),
        ).correlate(Kpi).exists()
        current = db.or_(unrestricted, current_team, current_teammate)
        scheduled_team = db.and_(
            manages, Kpi.team_id == actor.team_id, state_sql == "running",
        )
        current = db.or_(current, scheduled_team)
        visible = db.or_(current, historical_teammate, scheduled_team)
        unrestricted = db.or_(unrestricted, full_team)
        materialize_access = db.or_(materialize_access, db.and_(manages, db.or_(
            Kpi.team_id == actor.team_id, _cover(Kpi.user_id, actor.team_id, now, end),
        )))
    else:
        current = unrestricted
    has_current = db.select(KpiPeriod.id).where(
        KpiPeriod.kpi_id == Kpi.id, KpiPeriod.period_end > now,
    ).correlate(Kpi).exists()
    has_period = db.select(KpiPeriod.id).where(KpiPeriod.kpi_id == Kpi.id).correlate(Kpi).exists()
    due = db.and_(materialize_access, Kpi.is_active, Kpi.ended_at.is_(None), Kpi.start_at <= now,
                  db.or_(~has_period, db.and_(Kpi.is_recurring, ~has_current)))
    query = db.select(Kpi, unrestricted.label("unrestricted"), current.label("current"), due.label("due")).where(visible)
    if kpi_id is not None:
        query = query.where(Kpi.id == _id(kpi_id))
    if kpi_ids is not None:
        query = query.where(Kpi.id.in_(tuple(_id(key) for key in kpi_ids)))
    if filters:
        if actor.role != "admin":
            raise PermissionError("KPI filtering unavailable.")
        if filters.get("state"):
            query = query.where(state_sql == filters["state"])
        if filters.get("measurement"):
            query = query.where(Kpi.measurement_type == filters["measurement"])
        kind = filters.get("kind")
        if kind:
            query = query.where(Kpi.team_id.is_not(None) if kind == "team" else Kpi.user_id.in_(
                db.select(User.id).where(User.role == kind),
            ))
        if filters.get("recipient"):
            query = query.where((Kpi.team_id if kind == "team" else Kpi.user_id) == filters["recipient"])
    query = query.order_by(Kpi.id).offset(offset).limit(limit)
    results = []
    for kpi, full, currently_visible, can_materialize in db.session.execute(query):
        state = assignment_state(kpi, now)
        result = {"id": kpi.id, "state": state if currently_visible else "restricted"}
        if full:
            result.update(configuration=_snapshot(kpi), target=kpi.target_value, start=kpi.start_at,
                          ended_at=kpi.ended_at, is_recurring=kpi.is_recurring)
        else:
            result["restricted"] = True
        if recipient_kind:
            result["recipient_kind"] = "team" if kpi.team_id else "personal" if kpi.user_id == actor.id else "employee"
            result["can_materialize"] = bool(can_materialize)
        results.append(result)
    return results


def _visible_periods(actor, now):
    full = _period_access(actor, now)
    tenure = aliased(TeamMembershipHistory)
    if actor.role != "manager":
        return db.select(KpiPeriod, db.literal(True), db.null(), db.null()).join(Kpi).where(full)
    history = TeamMembershipHistory
    latest = db.select(history.id).where(
        history.team_id == Kpi.team_id, history.user_id == actor.id, history.role == "manager",
        history.started_at < db.func.least(KpiPeriod.period_end, now),
        db.or_(history.ended_at.is_(None), history.ended_at > KpiPeriod.period_start),
        db.or_(history.ended_at.is_(None), history.ended_at > history.started_at),
    ).order_by(history.started_at.desc(), history.id.desc()).limit(1).correlate(Kpi, KpiPeriod).scalar_subquery()
    return db.select(KpiPeriod, full.label("full_access"), tenure.started_at, tenure.ended_at).join(Kpi).outerjoin(
        tenure, db.and_(tenure.team_id == Kpi.team_id, tenure.id == latest),
    ).where(db.or_(full, db.and_(
        tenure.id.is_not(None), KpiPeriod.finalized_at.is_(None),
        KpiPeriod.metric_configuration["measurement_type"].as_string() == "automatic",
    )))


def _visible_summary(actor, row, now):
    period, full, tenure_start, tenure_end = row
    config = period.metric_configuration
    if actor.role == "manager" and config["user_id"] not in (None, actor.id):
        return {"id": period.id, "kpi_id": period.kpi_id, "state": "restricted",
                "start": period.period_start, "end": min(period.period_end, now),
                "actual": None, "target": None, "achieved": None, "progress_percent": None,
                "evidence": {"unavailable": "teammate_measurement_scope_unverified"}}
    if not full:
        return {"id": period.id, "kpi_id": period.kpi_id, "state": "partial",
                "start": max(period.period_start, tenure_start), "end": min(period.period_end, now, tenure_end or now),
                "actual": None, "target": None, "achieved": None, "progress_percent": None, "evidence": None}
    return _summary(period, now, period.actual_value, period.measurement_evidence)


def period_grants(actor, ids):
    now = utc_storage_now()
    rows = db.session.execute(_visible_periods(actor, now).where(KpiPeriod.id.in_(ids)))
    return {period.id: ("restricted" if actor.role == "manager" and
                        period.metric_configuration["user_id"] not in (None, actor.id)
                        else "full" if full else "partial") for period, full, _, _ in rows}


def _find_period(actor, period_id, now, *, lock=False):
    period_id = _id(period_id)
    query = db.select(KpiPeriod).join(Kpi).where(KpiPeriod.id == period_id, _period_access(actor, now))
    period = db.session.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if period is None:
        raise PermissionError("KPI period access denied.")
    return period


def _summary(period, now, actual, evidence):
    config = period.metric_configuration
    target = period.target_value
    higher = config["comparison_operator"] == "gte"
    achieved = None if actual is None else actual >= target if higher else actual <= target
    progress = None
    if actual is not None:
        if higher and target:
            progress = actual * 100 / target
        elif not higher:
            progress = Decimal(100) if achieved else (target * 100 / actual if actual else None)
    return {"id": period.id, "kpi_id": period.kpi_id, "start": period.period_start, "end": period.period_end,
            "configuration": dict(config), "target": target, "actual": actual, "achieved": achieved,
            "progress_percent": progress, "evidence": evidence, "finalized_at": period.finalized_at,
            "state": "finalized" if period.finalized_at else "ended" if now >= period.period_end
            else "future" if now < period.period_start else "running"}


def _measurement(actor, period, now):
    config = period.metric_configuration
    if period.finalized_at or config["measurement_type"] == "manual":
        return period.actual_value, period.measurement_evidence
    end = min(now, period.period_end)
    if end > period.period_start and config["team_id"] and config["metric_key"] in MEMBERSHIP_METRICS and not (
        _team_history_covers(config["team_id"], period.period_start, end)
    ):
        return None, {"unavailable": "organizational_history_unverified"}
    key = config["metric_key"]
    return measure_kpis(actor, team_id=config["team_id"], user_id=config["user_id"],
                        start=period.period_start, end=end, now=now, keys={key})[key]


def _team_history_covers(team_id, start, end):
    history = TeamMembershipHistory
    intervals = db.session.execute(db.select(history.started_at, history.ended_at).where(
        history.team_id == team_id, history.role == "manager", history.started_at < end,
        db.or_(history.ended_at.is_(None), history.ended_at > start),
    ).order_by(history.started_at))
    boundary = start
    for begins, ends in intervals:
        if begins > boundary:
            return False
        if ends is None or ends >= end:
            return True
        boundary = max(boundary, ends)
    return False


def get_progress(actor, period_id):
    return batch_progress(actor, (period_id,))[0]


def batch_progress(actor, period_ids):
    """Read live progress for up to 100 explicit periods. Never materializes history."""
    ids = tuple(_id(value) for value in period_ids)
    if len(ids) > MAX_LIVE_PERIODS or len(set(ids)) != len(ids):
        raise KpiError("Select at most 100 distinct KPI periods.")
    return _batch_progress(_actor(actor), ids, utc_storage_now())


def _batch_progress(actor, ids, now):
    rows = db.session.execute(_visible_periods(actor, now).where(KpiPeriod.id.in_(ids))).all()
    if len(rows) != len(ids):
        raise PermissionError("KPI period access denied.")
    summaries, groups = {}, {}
    for row in rows:
        period = row[0]
        result = _visible_summary(actor, row, now)
        summaries[period.id] = result
        config = period.metric_configuration
        if result["state"] == "restricted" or period.finalized_at or config["measurement_type"] == "manual":
            continue
        partial = result["state"] == "partial"
        start, end = result["start"], min(now, result["end"])
        scope_window = (config["team_id"], config["user_id"], start, end, partial)
        groups.setdefault(scope_window, []).append((period, config["metric_key"]))
    for (team, user, start, end, partial), requests in groups.items():
        keys = {key for _, key in requests}
        unavailable = set()
        if team and start < end and keys & MEMBERSHIP_METRICS and not _team_history_covers(team, start, end):
            unavailable = keys & MEMBERSHIP_METRICS
        selected = keys - unavailable
        metrics = measure_kpis(actor, team_id=team, user_id=user, start=start, end=end, now=now,
                               keys=selected) if selected else {}
        for period, key in requests:
            actual, evidence = metrics[key] if key in metrics else (
                None, {"unavailable": "organizational_history_unverified"},
            )
            if partial:
                summaries[period.id].update(actual=actual, evidence=dict(evidence), unit=KPI_OPTIONS[key]["unit"])
            else:
                summaries[period.id] = _summary(period, now, actual, dict(evidence))
    return [summaries[key] for key in ids]


def _lock_period(actor, period_id, now):
    # Definition first, matching edit, materialization and transfer lock order.
    kpi_id = db.session.scalar(db.select(KpiPeriod.kpi_id).where(KpiPeriod.id == _id(period_id)))
    if kpi_id is None:
        raise PermissionError("KPI period access denied.")
    _locked(kpi_id)
    return _find_period(actor, period_id, now, lock=True)


def record_manual_progress(actor, period_id, actual_value):
    admin = _actor(actor, admin=True)
    now = utc_storage_now()
    period = _lock_period(admin, period_id, now)
    if period.finalized_at or period.period_start > now or period.metric_configuration["measurement_type"] != "manual":
        raise KpiError("Only started, unfinalized manual periods accept progress.")
    period.actual_value = _number(actual_value, period.metric_configuration["unit"])
    period.measurement_evidence = {"source": "manual"}
    db.session.flush()
    return _summary(period, now, period.actual_value, period.measurement_evidence)


def finalize_period(actor, period_id):
    admin = _actor(actor, admin=True)
    now = utc_storage_now()
    period = _lock_period(admin, period_id, now)
    if period.finalized_at or now < period.period_end:
        raise KpiError("Only ended, unfinalized periods can be finalized.")
    actual, evidence = _measurement(admin, period, now)
    period.actual_value = Decimal(actual).quantize(PRECISION, rounding=ROUND_HALF_UP) if actual is not None else None
    period.measurement_evidence = evidence or ({"unavailable": "no_manual_measurement"} if actual is None else {})
    period.finalized_at = now
    db.session.flush()
    return _summary(period, now, period.actual_value, period.measurement_evidence)


def edit_kpi(actor, kpi_id, *, apply_to, **changes):
    _actor(actor, admin=True)
    if apply_to not in ("current", "future", "both") or not set(changes) <= {*CONFIG_FIELDS, "target_value"}:
        raise KpiError("Select current, future or both and editable configuration fields.")
    kpi = _locked(kpi_id)
    if not kpi.is_active:
        raise KpiError("This KPI has ended.")
    now = utc_storage_now()
    _materialize(kpi, now)
    scope = "team" if kpi.team_id else "employee"
    if apply_to in ("current", "both"):
        row = db.session.scalar(db.select(KpiPeriod).where(KpiPeriod.kpi_id == kpi.id,
                                KpiPeriod.period_start <= now, KpiPeriod.period_end > now).with_for_update())
        if row is None or row.finalized_at:
            raise KpiError("There is no editable current period.")
        previous = row.metric_configuration
        updated = _configuration(scope, **{**{key: previous[key] for key in CONFIG_FIELDS},
                                           "target_value": row.target_value, **changes})
        if row.actual_value is not None and any(updated[key] != previous[key]
                                               for key in ("measurement_type", "metric_key", "unit")):
            raise KpiError("Recorded progress cannot be reinterpreted.")
        row.target_value = updated.pop("target_value")
        row.metric_configuration = {**previous, **updated}
    if apply_to in ("future", "both"):
        if not kpi.is_recurring and kpi.start_at <= now:
            raise KpiError("This KPI has no future periods.")
        updated = _configuration(scope, **{**{key: getattr(kpi, key) for key in CONFIG_FIELDS},
                                           "target_value": kpi.target_value, **changes})
        for key, value in updated.items():
            setattr(kpi, key, value)
    db.session.flush()


def _end(kpi, at):
    if assignment_state(kpi, at) in ("ended", "completed"):
        return
    kpi.ended_at = at
    kpi.is_active = False
    _materialize(kpi, at)
    active = db.session.scalar(db.select(KpiPeriod).where(KpiPeriod.kpi_id == kpi.id,
                              KpiPeriod.period_start < at, KpiPeriod.period_end > at,
                              KpiPeriod.finalized_at.is_(None)).with_for_update())
    if active is not None:
        active.period_end = at
    zero = db.session.scalar(db.select(KpiPeriod).where(KpiPeriod.kpi_id == kpi.id,
                            KpiPeriod.period_start == at, KpiPeriod.finalized_at.is_(None)).with_for_update())
    if zero is not None:
        db.session.delete(zero)
    db.session.flush()


def _end_assignments(recipient, at):
    assignments = db.session.scalars(db.select(Kpi).where(recipient, Kpi.is_active.is_(True))
                                    .order_by(Kpi.id).with_for_update()).all()
    for kpi in assignments:
        _end(kpi, at)


def end_personal_assignments(user_id, at):
    _end_assignments(Kpi.user_id == user_id, at)


def end_team_assignments(team_id, at):
    _end_assignments(Kpi.team_id == team_id, at)


def deactivate_kpi(actor, kpi_id):
    _actor(actor, admin=True)
    _end(_locked(kpi_id), utc_storage_now())


def delete_kpi(actor, kpi_id):
    _actor(actor, admin=True)
    db.session.delete(_locked(kpi_id))
    db.session.flush()
