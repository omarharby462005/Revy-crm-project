from extensions import db
from models import Team, TeamMembershipHistory, User
from models.base import utc_storage_now


def sync_membership(user, *, at=None, changed_by=None):
    """Caller holds the employee row lock, or has just inserted the employee."""
    at = utc_storage_now() if at is None else at
    team = db.session.get(Team, user.team_id, with_for_update=True, populate_existing=True) if user.team_id else None
    effective = None
    if user.is_active and team and team.is_active:
        if user.role == "salesperson" or user.role == "manager" and team.manager_id == user.id:
            effective = (team.id, user.role)
    previous = db.session.scalar(db.select(TeamMembershipHistory).where(
        TeamMembershipHistory.user_id == user.id,
    ).order_by(TeamMembershipHistory.started_at.desc(), TeamMembershipHistory.id.desc()).limit(1).with_for_update())
    if previous and previous.ended_at is None:
        if effective == (previous.team_id, previous.role):
            return
        previous.ended_at = max(at, previous.started_at)
        at = previous.ended_at
        db.session.flush()
    elif previous:
        at = max(at, previous.ended_at)
    if effective:
        db.session.add(TeamMembershipHistory(user_id=user.id, team_id=effective[0], role=effective[1],
                                             started_at=at, created_at=at, changed_by=changed_by))
        db.session.flush()


def sync_team_memberships(team, *, at, changed_by=None):
    employees = db.session.scalars(db.select(User).where(User.team_id == team.id).order_by(
        User.id,
    ).with_for_update().execution_options(populate_existing=True)).all()
    for user in employees:
        sync_membership(user, at=at, changed_by=changed_by)


def covers_membership(user_id, team_id, start, end, *, role=None):
    if end <= start:
        return False
    query = db.select(TeamMembershipHistory.id).where(
        TeamMembershipHistory.user_id == user_id, TeamMembershipHistory.team_id == team_id,
        TeamMembershipHistory.started_at <= start,
        db.or_(TeamMembershipHistory.ended_at.is_(None), TeamMembershipHistory.ended_at >= end),
    )
    if role:
        query = query.where(TeamMembershipHistory.role == role)
    return bool(db.session.scalar(query.limit(1)))
