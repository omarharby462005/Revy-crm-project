from flask import Blueprint
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from extensions import db


health = Blueprint("health", __name__)


@health.get("/health")
def check_health():
    try:
        with db.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError:
        return {"status": "unavailable"}, 503

    return {"status": "ok"}
