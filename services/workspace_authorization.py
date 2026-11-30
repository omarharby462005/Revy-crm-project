"""Revalidate the grants that were used to render the current browser workspace."""

from flask import current_app, request
from itsdangerous import BadSignature, URLSafeSerializer

from extensions import db
from models import Activity, Booking, Lead, Notification, Task, Team, TeamMembershipHistory, User
from services.action_queries import legacy_actions, manager_action_scope
from services.kpi_service import list_definitions, period_grants
from utils.permissions import incoming_bookings, scoped_query, workspace_lead_query


RECORDS = {model.__tablename__: model for model in (Activity, Booking, Lead, Notification, Task)}
MAX_RECORDS = 512


def _serializer():
    return URLSafeSerializer(current_app.secret_key, salt="workspace-grants")


def _organization(actor):
    if actor.role != "manager":
        return ()
    history = TeamMembershipHistory
    teams = db.select(history.team_id).where(history.user_id == actor.id, history.role == "manager")
    relevant = db.or_(Team.id == actor.team_id, Team.id.in_(teams))
    managers = db.session.execute(db.select(Team.id, Team.manager_id, Team.is_active).where(relevant)
                                  .order_by(Team.id)).all()
    roster = db.session.execute(db.select(User.id, User.team_id, User.role, User.is_active)
                                .where(User.team_id.in_(db.select(Team.id).where(relevant)))
                                .order_by(User.id)).all()
    intervals = db.session.execute(db.select(history.id, history.user_id, history.team_id, history.role,
                                             history.started_at, history.ended_at)
                                   .where(history.team_id.in_(db.select(Team.id).where(relevant)))
                                   .order_by(history.id)).all()
    return managers, roster, intervals


def _scope(actor, context):
    # Only a signed digest of organization and report coverage leaves the server.
    from hashlib import sha256
    from hmac import new

    data = repr((actor.id, actor.role, actor.team_id, actor.session_version, context, _organization(actor)))
    return new(current_app.secret_key.encode(), data.encode(), sha256).hexdigest()


def _record_groups(records):
    groups = {}
    for table, key in records:
        groups.setdefault(table, set()).add(key)
    return groups


def _assignment_grants(assignments):
    return {row["id"]: "restricted" if row.get("restricted") else "full" for row in assignments}


def refresh_grant(actor, context, records, periods, assignments, *, fragment):
    scope = _scope(actor, context)
    signer = _serializer()
    previous = request.headers.get("X-CRM-Grant") if fragment else None
    if previous:
        if len(previous) > 7500:
            return None
        try:
            path, old_scope, old_records, old_periods, old_assignments, overflow = signer.loads(previous)
        except (BadSignature, TypeError, ValueError):
            return None
        if path != request.full_path or old_scope != scope or overflow:
            return None
        for table, ids in _record_groups(old_records).items():
            model = RECORDS[table]
            query = workspace_lead_query(actor) if model is Lead else scoped_query(actor, model)
            if model is Activity:
                if request.endpoint in ("bookings.index", "calendar.index"):
                    query = legacy_actions(actor)
                query = query.where(Activity.deleted_at.is_(None), Activity.lead_id.in_(
                    workspace_lead_query(actor).with_only_columns(Lead.id),
                ))
            if model is Booking and request.endpoint in ("bookings.incoming", "bookings.claim"):
                query = query.where(incoming_bookings())
            if model is Booking and actor.role == "manager" and request.endpoint in ("bookings.index", "calendar.index"):
                query = query.where(manager_action_scope(actor))
            visible = db.session.scalars(query.with_only_columns(model.id).where(model.id.in_(ids)))
            if set(visible) != ids:
                return None
        if old_periods:
            grants = period_grants(actor, [row[0] for row in old_periods])
            if any(grants.get(key) != level for key, level in old_periods):
                return None
        if old_assignments:
            grants = _assignment_grants(list_definitions(actor, kpi_ids=[key for key, _ in old_assignments]))
            if any(key not in grants or level == "full" and grants[key] != "full"
                   for key, level in old_assignments):
                return None
    unique_records = sorted(set(records))
    visible_periods = [(row["id"], row["state"] if row["state"] in ("partial", "restricted") else "full")
                       for row in periods]
    return signer.dumps((request.full_path, scope, unique_records[:MAX_RECORDS], visible_periods,
                         list(_assignment_grants(assignments).items()),
                         len(unique_records) > MAX_RECORDS))
