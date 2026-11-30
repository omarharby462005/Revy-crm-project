from flask import current_app, request
from flask_login import current_user
from itsdangerous import BadSignature, URLSafeSerializer


ACTION_ORIGINS = {"leads.detail", "bookings.index", "bookings.incoming", "dashboard.index", "approvals.index"}


def _serializer(purpose):
    return URLSafeSerializer(current_app.secret_key, salt=f"crm-return-{purpose}")


def return_token(purpose):
    if purpose == "action" and request.endpoint not in ACTION_ORIGINS:
        return ""
    path = request.full_path if request.query_string else request.path
    if len(path) > 1800:
        path = request.path
    lead_id = (request.view_args or {}).get("lead_id") if request.endpoint == "leads.detail" else None
    return _serializer(purpose).dumps([current_user.get_id(), path, lead_id])


def return_url(purpose, token, *, lead_id=None):
    if not token or len(token) > 3000:
        return None
    try:
        user_id, path, origin_lead = _serializer(purpose).loads(token)
    except (BadSignature, ValueError, TypeError):
        return None
    if user_id != current_user.get_id() or (purpose == "action" and origin_lead is not None and origin_lead != lead_id):
        return None
    return path
