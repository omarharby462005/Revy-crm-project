from sqlalchemy import or_, select

from extensions import db
from models import Booking, Lead, Task, User


class OrganizationError(ValueError):
    pass


def require_clear_work(*, employee_id=None, team_id=None):
    """Check current ownership under locks before a membership or status change."""
    if team_id is None:
        leads = Lead.assigned_user_id == employee_id
        bookings = or_(Booking.assigned_user_id == employee_id, Booking.lead.has(leads))
        tasks = or_(Task.assigned_user_id == employee_id, Task.lead.has(leads))
    else:
        members = select(User.id).where(User.team_id == team_id)
        leads = or_(Lead.team_id == team_id, Lead.assigned_user_id.in_(members))
        bookings = or_(Booking.lead.has(leads), Booking.assigned_user_id.in_(members))
        tasks = or_(Task.lead.has(leads), Task.assigned_user_id.in_(members))

    checks = (
        (Lead, leads, Lead.sales_status.notin_(("closed_won", "closed_lost"))),
        (Booking, bookings, Booking.status == "scheduled"),
        (Task, tasks, Task.status.in_(("pending", "in_progress"))),
    )
    for model, ownership, active in checks:
        query = select(model.id).where(ownership, active).limit(1).with_for_update()
        if db.session.scalar(query) is not None:
            raise OrganizationError(
                "This change is blocked while active leads, scheduled bookings or open tasks are assigned."
            )
