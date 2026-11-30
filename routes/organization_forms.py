from flask import flash, redirect, request
from sqlalchemy.exc import IntegrityError, OperationalError

from extensions import db
from routes.dashboard import render_workspace
from services.organization_rules import OrganizationError


def positive_id(name, *, optional=False):
    raw = request.form.get(name, "")
    if not raw and optional:
        return None
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or not 0 < int(raw) < 2**63:
        raise OrganizationError("Select a valid employee or team.")
    return int(raw)


def action_form(section, title, back, operation, *, values=None, fields=(), duplicate_message=None,
                confirmation=None, details=None):
    error = None
    if request.method == "POST":
        try:
            operation()
            db.session.commit()
        except OrganizationError as exc:
            db.session.rollback()
            error = str(exc)
        except IntegrityError as exc:
            db.session.rollback()
            error = duplicate_message if exc.orig.args[0] == 1062 and duplicate_message else (
                "The change conflicts with existing records. Reload and try again."
            )
        except OperationalError as exc:
            db.session.rollback()
            if exc.orig.args[0] not in (1205, 1213):
                raise
            error = "Another change is in progress. Try again."
        else:
            flash("Changes saved.", "success")
            return redirect(back, code=303)

    return render_workspace(
        "organization/form.html", section, title, back=back, values=values or {}, fields=fields,
        error=error, confirmation=confirmation, details=details,
    ), 422 if error else 200
