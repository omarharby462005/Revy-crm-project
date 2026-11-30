from sqlalchemy.dialects.mysql import DATETIME

from extensions import db
from utils.datetime_utils import to_utc_storage, utc_now


UTC_DATETIME = db.DateTime().with_variant(DATETIME(fsp=6), "mysql")
MYSQL_TABLE = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}


def utc_storage_now():
    return to_utc_storage(utc_now())


class Timestamped:
    created_at = db.Column(UTC_DATETIME, nullable=False, default=utc_storage_now)
    updated_at = db.Column(UTC_DATETIME, nullable=False, default=utc_storage_now, onupdate=utc_storage_now)
