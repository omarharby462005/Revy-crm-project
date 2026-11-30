import re

from sqlalchemy import select

from extensions import db
from models import Team, User
from models.base import utc_storage_now
from services.membership_service import sync_membership, sync_team_memberships
from services.organization_rules import OrganizationError, require_clear_work


def lock_team(team_id):
    team = db.session.get(Team, team_id, with_for_update=True, populate_existing=True)
    if team is None:
        raise OrganizationError("Select an existing team.")
    return team


def _manager(manager_id):
    manager = db.session.get(User, manager_id, with_for_update=True, populate_existing=True)
    if manager is None or manager.role != "manager":
        raise OrganizationError("Select an employee with the Manager role.")
    return manager


def save_team(*, name, color, manager_id, team_id=None, changed_by=None):
    name = name.strip()
    if not name or len(name) > 100:
        raise OrganizationError("Enter a team name of 1 to 100 characters.")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise OrganizationError("Enter a color in #RRGGBB format.")
    color = color.upper()
    team = lock_team(team_id) if team_id is not None else None
    manager = _manager(manager_id)
    previous = None
    membership_changed = team is None or team.manager_id != manager.id

    if (team is None or team.is_active) and not manager.is_active:
        raise OrganizationError("An active team requires an active manager.")
    if team is not None and team.manager_id == manager.id:
        if manager.team_id != team.id:
            raise OrganizationError("The existing manager membership is inconsistent.")
    else:
        manages_team = db.session.scalar(
            select(Team.id).where(Team.manager_id == manager.id).with_for_update()
        )
        if manager.team_id is not None or manages_team is not None:
            raise OrganizationError("That manager already belongs to a team. Replace them there first.")
        if team is None:
            team = Team(name=name, color=color, manager_id=manager.id)
            db.session.add(team)
        else:
            previous = _manager(team.manager_id)
            if previous.team_id != team.id:
                raise OrganizationError("The existing manager membership is inconsistent.")
            require_clear_work(employee_id=previous.id)
            previous.team_id = None
            team.manager_id = manager.id
        db.session.flush()
        manager.team_id = team.id

    team.name, team.color = name, color
    db.session.flush()
    if membership_changed:
        at = utc_storage_now()
        if previous is not None:
            from services.kpi_service import end_personal_assignments

            sync_membership(previous, at=at, changed_by=changed_by)
            end_personal_assignments(previous.id, at)
        sync_membership(manager, at=at, changed_by=changed_by)
    return team


def set_team_active(team_id, is_active, *, changed_by=None):
    team = lock_team(team_id)
    if team.is_active == is_active:
        return
    if is_active:
        manager = _manager(team.manager_id)
        if not manager.is_active or manager.team_id != team.id:
            raise OrganizationError("Assign an active manager with matching team membership before activation.")
    else:
        require_clear_work(team_id=team.id)
    team.is_active = is_active
    db.session.flush()
    at = utc_storage_now()
    sync_team_memberships(team, at=at, changed_by=changed_by)
    if not is_active:
        from services.kpi_service import end_team_assignments

        end_team_assignments(team.id, at)
