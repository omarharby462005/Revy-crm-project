from sqlalchemy import select
from werkzeug.security import generate_password_hash

from extensions import db
from models import Team, User
from models.base import utc_storage_now
from services.membership_service import sync_membership
from services.organization_rules import OrganizationError, require_clear_work
from services.team_service import lock_team
from utils.email_utils import normalize_username


EMPLOYEE_ROLES = ("manager", "salesperson")


def _identity(name, email, role):
    name, email = name.strip(), normalize_username(email)
    if not name or len(name) > 150:
        raise OrganizationError("Enter an employee name of 1 to 150 characters.")
    if not email or len(email) > 255:
        raise OrganizationError("Enter a username of 1 to 255 characters.")
    if role not in EMPLOYEE_ROLES:
        raise OrganizationError("Select Manager or Salesperson.")
    return name, email


def _password(password, confirmation):
    if not password:
        raise OrganizationError("Enter a password.")
    if password != confirmation:
        raise OrganizationError("The passwords do not match.")
    return password


def _lock_employee(employee_id):
    user = db.session.get(User, employee_id, with_for_update=True, populate_existing=True)
    if user is None or user.role not in EMPLOYEE_ROLES:
        raise OrganizationError("Select an existing employee.")
    return user


def _managed_team(user):
    return db.session.scalar(
        select(Team).where(Team.manager_id == user.id).with_for_update().execution_options(populate_existing=True)
    )


def _validate_destination(user, team_id):
    if team_id is not None:
        team = lock_team(team_id)
        if team.is_active and not user.is_active:
            raise OrganizationError("An inactive employee cannot be assigned to an active team.")


def create_employee(*, name, email, role, password, confirmation, team_id=None, changed_by=None):
    name, email = _identity(name, email, role)
    password = _password(password, confirmation)
    if role == "manager" and team_id is not None:
        raise OrganizationError("Assign managers through Teams.")
    user = User(name=name, email=email, role=role, is_active=True, password_hash=generate_password_hash(password))
    _validate_destination(user, team_id)
    user.team_id = team_id
    db.session.add(user)
    db.session.flush()
    if team_id is not None:
        sync_membership(user, changed_by=changed_by)
    return user


def edit_employee(employee_id, *, name, email, role, team_id=None, changed_by=None):
    name, email = _identity(name, email, role)
    user = _lock_employee(employee_id)
    managed = _managed_team(user)
    if managed is not None:
        if user.role != "manager" or user.team_id != managed.id:
            raise OrganizationError("The existing manager membership is inconsistent.")
        if role != "manager" or team_id not in (None, managed.id):
            raise OrganizationError("Replace this team's manager before changing the employee's role or membership.")
        team_id = managed.id
    elif role == "manager" and team_id is not None:
        raise OrganizationError("Assign managers through Teams.")

    changed = (role, team_id) != (user.role, user.team_id)
    end_assignment = role != user.role or user.team_id is not None and team_id != user.team_id
    if changed:
        require_clear_work(employee_id=user.id)
        _validate_destination(user, team_id)
    user.name, user.email, user.role, user.team_id = name, email, role, team_id
    db.session.flush()
    if changed:
        at = utc_storage_now()
        sync_membership(user, at=at, changed_by=changed_by)
        if end_assignment:
            _end_personal(user, at)


def assign_salesperson(employee_id, team_id, *, changed_by=None):
    user = _lock_employee(employee_id)
    if user.role != "salesperson" or _managed_team(user) is not None:
        raise OrganizationError("Select a salesperson. Assign managers through the team manager field.")
    if user.team_id != team_id:
        transferred = user.team_id is not None
        _validate_destination(user, team_id)
        require_clear_work(employee_id=user.id)
        user.team_id = team_id
        db.session.flush()
        at = utc_storage_now()
        sync_membership(user, at=at, changed_by=changed_by)
        if transferred:
            _end_personal(user, at)


def reset_employee_password(employee_id, password, confirmation):
    _lock_employee(employee_id)
    update_account_security(employee_id, password=_password(password, confirmation))


def set_employee_active(employee_id, is_active, *, changed_by=None):
    user = _lock_employee(employee_id)
    if user.is_active == is_active:
        return
    if not is_active:
        managed = _managed_team(user)
        if managed is not None and managed.is_active:
            raise OrganizationError("Replace the manager or deactivate their team before deactivating this account.")
        require_clear_work(employee_id=user.id)
    update_account_security(employee_id, is_active=is_active, changed_by=changed_by)


def update_account_security(user_id, *, password=None, is_active=None, changed_by=None):
    """Apply security changes under a row lock in the caller's transaction."""
    if password == "":
        raise ValueError("Password is required.")
    if is_active is not None and type(is_active) is not bool:
        raise ValueError("Account active state must be a boolean.")
    password_hash = generate_password_hash(password) if password is not None else None
    user = db.session.execute(
        select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one()

    activity_changed = is_active is not None and is_active != user.is_active
    if password_hash is not None:
        user.password_hash = password_hash
    if activity_changed:
        user.is_active = is_active
    if password_hash is not None or activity_changed:
        user.session_version += 1
        db.session.flush()
    if activity_changed and user.role in EMPLOYEE_ROLES:
        at = utc_storage_now()
        sync_membership(user, at=at, changed_by=changed_by)
        if not is_active:
            _end_personal(user, at)
    return user


def _end_personal(user, at):
    from services.kpi_service import end_personal_assignments

    end_personal_assignments(user.id, at)
