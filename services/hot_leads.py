from datetime import datetime

from sqlalchemy import case, cast, func, literal, null, select, union_all

from extensions import db
from models import ActionApproval, Activity, Booking, Lead
from models.base import UTC_DATETIME, utc_storage_now
from services.action_approval import approval_query, deadline_start
from utils.datetime_utils import ACTION_OVERDUE_AFTER
from utils.permissions import scoped_query


def _pending_meetings(actor):
    return approval_query(actor).where(
        ActionApproval.state == "pending",
        ActionApproval.operation.in_(("schedule", "record", "reschedule")),
        ActionApproval.proposal["kind"].as_string() == "meeting",
    )


def has_meeting():
    return (
        select(Booking.id).where(Booking.lead_id == Lead.id, Booking.type == "meeting").exists()
        | select(Activity.id).where(Activity.lead_id == Lead.id, Activity.type == "meeting",
                                    Activity.deleted_at.is_(None)).exists()
        | select(ActionApproval.id).where(
            ActionApproval.lead_id == Lead.id, ActionApproval.state == "pending",
            ActionApproval.operation.in_(("schedule", "record")),
            ActionApproval.proposal["kind"].as_string() == "meeting",
        ).exists()
    )


def meeting_summaries(actor, lead_ids):
    if not lead_ids:
        return {}
    now = utc_storage_now()
    proposed = cast(deadline_start(), UTC_DATETIME)
    proposals = _pending_meetings(actor).where(ActionApproval.lead_id.in_(lead_ids))
    pending = proposals.where(
        (ActionApproval.operation != "reschedule") | ActionApproval.booking.has(Booking.status == "scheduled"),
    ).with_only_columns(
        ActionApproval.lead_id.label("lead_id"), ActionApproval.id.label("id"), literal("approval").label("kind"),
        proposed.label("start"), case(
            ((ActionApproval.operation != "record") & (proposed <= now), "Expired"),
            (ActionApproval.operation == "reschedule", "Pending Reschedule"), else_="Pending Approval",
        ).label("status"), case((ActionApproval.operation == "record", 3), (proposed > now, 0), else_=1).label("priority"),
        null().label("pending_id"), null().label("pending_operation"),
    )
    projected = proposals.where(ActionApproval.operation == "reschedule",
                                ActionApproval.pending_booking_id.is_not(None)).with_only_columns(ActionApproval.pending_booking_id)
    outcomes = approval_query(actor).where(
        ActionApproval.lead_id.in_(lead_ids), ActionApproval.state == "pending",
        ActionApproval.operation.in_(("completed", "cancelled", "no_show")),
    ).with_only_columns(ActionApproval.pending_booking_id, ActionApproval.id, ActionApproval.operation).subquery()
    overdue = (Booking.status == "scheduled") & (Booking.start_at <= now - ACTION_OVERDUE_AFTER)
    bookings = scoped_query(actor, Booking).outerjoin(outcomes, outcomes.c.pending_booking_id == Booking.id).where(
        Booking.type == "meeting", Booking.lead_id.in_(lead_ids),
        (Booking.status != "scheduled") | Booking.id.not_in(projected),
    ).with_only_columns(
        Booking.lead_id, Booking.id, literal("booking"), Booking.start_at,
        case(
            (overdue, "Overdue"),
            (Booking.status == "scheduled", "Scheduled"), (Booking.status == "completed", "Completed"),
            (Booking.status == "cancelled", "Cancelled"), else_="No Show",
        ),
        case(((Booking.status == "scheduled") & (Booking.start_at >= now), 0), (overdue, 1),
             (Booking.status != "scheduled", 2), else_=3),
        outcomes.c.id, outcomes.c.operation,
    )
    history = scoped_query(actor, Activity).where(Activity.type == "meeting", Activity.deleted_at.is_(None),
                                                  Activity.lead_id.in_(lead_ids)).with_only_columns(
        Activity.lead_id, Activity.id, literal("history"), Activity.occurred_at, literal("Completed"), literal(2),
        null(), null(),
    )
    meetings = union_all(pending, bookings, history).subquery()
    ranked = select(meetings, func.row_number().over(
        partition_by=meetings.c.lead_id, order_by=(
            meetings.c.priority, case((meetings.c.priority == 0, meetings.c.start)).asc(),
            meetings.c.start.desc(), meetings.c.kind, meetings.c.id.desc(),
        ),
    ).label("position")).subquery()
    return {row.lead_id: {"id": row.id, "kind": row.kind, "status": row.status,
                          "pending_id": row.pending_id, "pending_operation": row.pending_operation,
                          "start": row.start.isoformat() if isinstance(row.start, datetime) else row.start}
            for row in db.session.execute(select(ranked).where(ranked.c.position == 1))}
