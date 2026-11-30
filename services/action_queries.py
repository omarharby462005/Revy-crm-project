from sqlalchemy import and_, case, false, func, or_, select, union_all
from sqlalchemy.orm import joinedload

from extensions import db
from models import Activity, Booking, Lead, TeamMembershipHistory
from utils.permissions import eligible_team_member, has_role, scoped_query
from utils.phone_utils import normalize_egyptian_phone


LEGACY_TYPES = {"phone_call": "call", "meeting": "meeting", "whatsapp_message": "message",
                "messenger_message": "message", "demo": "other", "other": "other"}


def customer_search(value, *, include_description=False):
    try:
        phone = normalize_egyptian_phone(value)
    except ValueError:
        phone = value.translate(str.maketrans("", "", " ()-"))
    fields = (Lead.customer_name, Lead.company_name, Lead.description) if include_description else (
        Lead.customer_name, Lead.company_name,
    )
    return or_(Lead.phone_number.contains(phone, autoescape=True) if phone else false(),
               *(field.contains(value, autoescape=True) for field in fields))


def legacy_team():
    return select(TeamMembershipHistory.team_id).where(
        TeamMembershipHistory.user_id == Activity.user_id,
        TeamMembershipHistory.started_at <= Activity.occurred_at,
        or_(TeamMembershipHistory.ended_at.is_(None), TeamMembershipHistory.ended_at > Activity.occurred_at),
    ).order_by(TeamMembershipHistory.started_at.desc(), TeamMembershipHistory.id.desc()).limit(1).scalar_subquery()


def legacy_actions(actor, *, profile=False):
    query = scoped_query(actor, Activity).where(Activity.type.in_(LEGACY_TYPES), Activity.deleted_at.is_(None))
    if has_role(actor, "manager") and not profile:
        if not eligible_team_member(actor, actor.managed_team):
            return query.where(false())
        team = legacy_team()
        query = query.where(Activity.lead.has(Lead.team_id == actor.team_id),
                            or_(team == actor.team_id, team.is_(None)))
    if has_role(actor, "salesperson") and not profile:
        query = query.where(Activity.user_id == actor.id)
    return query


def action_page(bookings, legacy, *, per_page=12, sort="latest"):
    rows = union_all(
        bookings.with_only_columns(Booking.id.label("key"), Booking.start_at.label("start"), Booking.created_at.label("created")),
        legacy.with_only_columns((-Activity.id).label("key"), Activity.occurred_at.label("start"),
                                 Activity.created_at.label("created")),
    ).subquery()
    order = rows.c.created.desc() if sort == "created" else rows.c.start.desc() if sort == "latest" else rows.c.start
    page = db.paginate(select(rows.c.key).order_by(order, rows.c.key), per_page=per_page, max_per_page=per_page)
    keys = page.items
    scheduled = db.session.scalars(select(Booking).where(Booking.id.in_([key for key in keys if key > 0]))
                                   .options(joinedload(Booking.lead).joinedload(Lead.team),
                                            joinedload(Booking.assigned_user))).all()
    history = db.session.scalars(select(Activity).where(Activity.id.in_([-key for key in keys if key < 0]))
                                 .options(joinedload(Activity.lead), joinedload(Activity.user))).all()
    records = {item.id: item for item in scheduled} | {-item.id: item for item in history}
    page.items = [records[key] for key in keys]
    return page


def booking_team():
    terminal = select(Activity.event_metadata["ownership"]["team_id"].as_integer()).where(
        Activity.lead_id == Booking.lead_id,
        Activity.type.in_(("booking_completed", "booking_cancelled", "booking_no_show")),
        Activity.event_metadata["booking_id"].as_integer() == Booking.id,
        Activity.event_metadata["ownership"]["team_id"].as_integer().is_not(None),
    ).order_by(Activity.id).limit(1).scalar_subquery()
    current = select(Lead.team_id).where(Lead.id == Booking.lead_id).scalar_subquery()
    employee = case((Booking.mode == "recorded", Booking.created_by), else_=Booking.assigned_user_id)
    when = case((Booking.mode == "recorded", Booking.start_at), else_=Booking.completed_at)
    membership = select(TeamMembershipHistory.team_id).where(
        TeamMembershipHistory.user_id == employee, TeamMembershipHistory.started_at <= when,
        or_(TeamMembershipHistory.ended_at.is_(None), TeamMembershipHistory.ended_at > when),
    ).order_by(TeamMembershipHistory.started_at.desc(), TeamMembershipHistory.id.desc()).limit(1).scalar_subquery()
    return case((Booking.status == "scheduled", current),
                (Booking.mode == "recorded", membership), else_=func.coalesce(terminal, membership))


def manager_action_scope(actor):
    # Current authorization gates visibility when historical team evidence is absent.
    # The missing evidence remains unknown in the card and in reporting.
    if not eligible_team_member(actor, actor.managed_team):
        return false()
    team = booking_team()
    return and_(Booking.lead.has(Lead.team_id == actor.team_id), or_(team == actor.team_id, team.is_(None)))


def legacy_type():
    return case(LEGACY_TYPES, value=Activity.type)
