from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, utc_storage_now


class TeamMembershipHistory(db.Model):
    __tablename__ = "team_membership_history"
    __table_args__ = (
        db.UniqueConstraint("user_id", "open_membership", name="uq_membership_open"),
        db.CheckConstraint("ended_at IS NULL OR started_at <= ended_at", name="ck_membership_bounds"),
        db.Index("ix_membership_team_role_time", "team_id", "role", "started_at", "ended_at"),
        db.Index("ix_membership_user_time", "user_id", "started_at", "ended_at"),
        MYSQL_TABLE,
    )

    id = db.Column(db.BigInteger, primary_key=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey("users.id"), nullable=False)
    team_id = db.Column(db.BigInteger, db.ForeignKey("teams.id"), nullable=False)
    role = db.Column(db.Enum("manager", "salesperson"), nullable=False)
    started_at = db.Column(UTC_DATETIME, nullable=False)
    ended_at = db.Column(UTC_DATETIME)
    changed_by = db.Column(db.BigInteger, db.ForeignKey("users.id"))
    created_at = db.Column(UTC_DATETIME, nullable=False, default=utc_storage_now)
    open_membership = db.Column(db.Integer, db.Computed("IF(ended_at IS NULL, 1, NULL)", persisted=True))
