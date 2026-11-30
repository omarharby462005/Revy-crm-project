from urllib.parse import unquote, urlsplit

from flask import Blueprint, abort, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from extensions import db, login_manager
from models import User
from services.auth_service import authenticate
from utils.return_context import return_url


auth = Blueprint("auth", __name__)


@login_manager.user_loader
def load_user(user_id):
    user = None
    if user_id.isascii() and user_id.isdecimal() and len(user_id) <= 19:
        user = db.session.get(User, int(user_id))
    version = session.get("session_version")
    if (
        user is None or not user.is_active
        or type(version) is not int or version < 1 or version != user.session_version
    ):
        session.clear()
        return None
    return user


def _safe_next(target):
    if not target:
        return None
    decoded = target
    while (unescaped := unquote(decoded)) != decoded:
        decoded = unescaped
    if (
        not decoded.startswith("/")
        or decoded.startswith("//")
        or not target.startswith("/")
        or "\\" in decoded
        or any(ord(character) < 32 or ord(character) == 127 for character in decoded)
    ):
        return None
    parts = urlsplit(target)
    return target if not parts.scheme and not parts.netloc else None


@auth.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@auth.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    target = _safe_next(request.args.get("next"))
    if request.method == "POST":
        user = authenticate(request.form.get("email", ""), request.form.get("password", ""))
        if user is None:
            return render_template("auth/login.html", error="Invalid username or password."), 401

        session.clear()
        login_user(user)
        session["session_version"] = user.session_version
        return redirect(target or url_for("dashboard.index"), code=303)

    return render_template("auth/login.html")


@auth.post("/logout")
@login_required
def logout():
    logout_user()
    session.clear()
    return redirect(url_for("auth.login"), code=303)


@auth.post("/preferences/language")
def change_language():
    language = request.form.get("language")
    if language not in ("en", "ar"):
        abort(400)
    if current_user.is_authenticated:
        current_user.language = language
        db.session.commit()
        fallback = url_for("dashboard.index")
    else:
        session["language"] = language
        fallback = url_for("auth.login")
    destination = return_url("language", request.form.get("return_page"))
    return redirect(_safe_next(destination or request.form.get("return_to")) or fallback, code=303)
