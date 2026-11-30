from flask import render_template, request
from werkzeug.exceptions import MethodNotAllowed
from flask_wtf.csrf import CSRFError

from cli import create_admin, seed_booking, seed_dev, seed_exchange
from config import load_config
from extensions import csrf, db, login_manager, migrate
from routes.agent import agent, api_error
from routes.approvals import approvals
from routes.auth import auth
from routes.bookings import bookings
from routes.calendar import calendar
from routes.dashboard import dashboard
from routes.reporting import reporting
from routes.kpis import kpis
from routes.health import health
from routes.leads import leads
from routes.notifications import notifications
from routes.organization import organization
from routes.tasks import tasks
from utils.localization import localized_date, localized_notification, platform_label, template_locale, translate
from utils.return_context import return_token
from utils.trace_logger import IntegrationFlask, configure_logging


def create_app(test_config=None):
    app = IntegrationFlask(__name__)
    app.config.from_mapping(
        ENABLE_DEV_SEED=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    if test_config is None:
        app.config.from_mapping(load_config())
    else:
        app.config.from_mapping(test_config)

    configure_logging(app)
    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    csrf.init_app(app)
    app.context_processor(template_locale)
    app.add_template_global(translate, "tr")
    app.add_template_global(platform_label)
    app.add_template_global(localized_date, "local_date")
    app.add_template_global(return_token, "return_token")
    app.add_template_global(localized_notification, "notification_text")
    app.register_blueprint(auth)
    app.register_blueprint(agent)
    app.register_blueprint(approvals)
    app.register_blueprint(dashboard)
    app.register_blueprint(reporting)
    app.register_blueprint(kpis)
    app.register_blueprint(organization)
    app.register_blueprint(leads)
    app.register_blueprint(bookings)
    app.register_blueprint(calendar)
    app.register_blueprint(tasks)
    app.register_blueprint(notifications)
    app.register_blueprint(health)
    app.cli.add_command(create_admin)
    app.cli.add_command(seed_dev)
    app.cli.add_command(seed_exchange)
    app.cli.add_command(seed_booking)
    app.register_error_handler(MethodNotAllowed, method_not_allowed)
    app.register_error_handler(403, forbidden)
    app.register_error_handler(404, not_found)
    app.register_error_handler(CSRFError, invalid_form)
    return app


def method_not_allowed(error):
    if request.path == "/api/v1/agent":
        return api_error("method_not_allowed", "Use POST for agent requests.", 405)
    return error


def forbidden(error):
    return render_template("errors/status.html", code=403, title="Access denied",
                           message="Your account does not have access to this page."), 403


def not_found(error):
    return render_template("errors/status.html", code=404, title="Page not found",
                           message="The page you requested could not be found."), 404


def invalid_form(error):
    return render_template("errors/status.html", code=400, title="Form could not be verified",
                           message="Return to the page and reload it before submitting the form again."), 400
