from flask_login import UserMixin

from extensions import db
from .base import MYSQL_TABLE, Timestamped


class User(UserMixin, Timestamped, db.Model):
    __tablename__ = "users"
    __table_args__ = MYSQL_TABLE

    id = db.Column(db.BigInteger, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    email = db.Column(db.String(255), nullable=False, unique=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.Enum("admin", "manager", "salesperson", validate_strings=True), nullable=False)
    team_id = db.Column(
        db.BigInteger,
        db.ForeignKey("teams.id", name="fk_users_team_id", use_alter=True),
        index=True,
    )
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    session_version = db.Column(db.Integer, nullable=False, server_default=db.text("1"))
    theme = db.Column(db.Enum("light", "dark", "system", validate_strings=True), nullable=False, default="system")

    language = db.Column(db.String(2), nullable=False, default="en", server_default="en")

    team = db.relationship("Team", foreign_keys=[team_id], back_populates="members")
    managed_team = db.relationship(
        "Team", foreign_keys="Team.manager_id", back_populates="manager",
        uselist=False, passive_deletes="all",
    )
