from os import getenv
from threading import Thread
from time import sleep

from app import create_app
from services.action_approval import process_due_approvals


def run(app):
    while True:
        try:
            with app.app_context():
                process_due_approvals(app.logger)
        except Exception as exc:
            app.logger.error("Automatic approval scan failed (%s)", type(exc).__name__)
        sleep(5)


if __name__ == "__main__":
    app = create_app()
    Thread(target=run, args=(app,), daemon=True, name="approval-worker").start()
    app.run(host="0.0.0.0", port=int(getenv("FLASK_RUN_PORT", "5000")), use_reloader=False)
