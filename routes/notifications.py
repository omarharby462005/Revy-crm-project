from flask import Blueprint, abort, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from flask_wtf.csrf import generate_csrf
from markupsafe import Markup
from sqlalchemy.exc import OperationalError

from extensions import db
from routes.dashboard import render_workspace
from services.notification_service import TYPES, destination, display, feed, generate_due, mark_read, unread_count
from utils.datetime_utils import from_utc_storage
from utils.permissions import has_role


notifications = Blueprint("notifications", __name__)


@notifications.before_request
def active_recipient():
    if not has_role(current_user, "admin", "manager", "salesperson"):
        abort(401)


@notifications.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@notifications.app_context_processor
def notification_shell():
    return {"notification_bell": lambda: Markup(_bell())}


def _bell():
    return render_template("notifications/bell.html", entries=display(
        current_user, db.session.scalars(feed(current_user).limit(10)).all(),
    ), count=unread_count(current_user), cairo=from_utc_storage)


@notifications.get("/workspace/notifications")
def index():
    view, kind = request.args.get("view", "all"), request.args.get("type", "")
    if view not in ("all", "unread") or kind and kind not in TYPES:
        abort(400)
    page = db.paginate(feed(current_user, unread=view == "unread", kind=kind), per_page=20, max_per_page=20)
    return render_workspace("notifications/index.html", "notifications", "Notifications", page=page, view=view,
                            kind=kind, types=TYPES, entries=display(current_user, page.items),
                            cairo=from_utc_storage)


@notifications.post("/workspace/notifications/read")
@notifications.post("/workspace/notifications/<int:notification_id>/read")
def read(notification_id=None):
    try:
        row = mark_read(current_user, notification_id)
        target = destination(current_user, row) if row is not None and request.form.get("open") == "1" else None
        db.session.commit()
    except OperationalError as exc:
        db.session.rollback()
        if exc.orig.args[0] not in (1205, 1213):
            raise
        return render_workspace("leads/conflict.html", "notifications", "Change unavailable",
                                message="Another change is in progress. Reload and try again.",
                                back=url_for(".index")), 409
    view, kind = request.form.get("view"), request.form.get("type")
    return redirect(target or url_for(".index", view=view if view in ("all", "unread") else None,
                                      type=kind if kind in TYPES else None), code=303)


@notifications.get("/workspace/updates")
def updates():
    return jsonify(bell=_bell(), csrf=generate_csrf())


@notifications.post("/workspace/updates/due")
def due():
    try:
        generate_due(current_user.id)
        db.session.commit()
    except OperationalError as exc:
        db.session.rollback()
        if exc.orig.args[0] not in (1205, 1213):
            raise
        return "", 409
    return "", 204
