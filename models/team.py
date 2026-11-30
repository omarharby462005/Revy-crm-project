from extensions import db
from .base import MYSQL_TABLE, Timestamped


class Team(Timestamped, db.Model):
    __tablename__ = "teams"
    __table_args__ = MYSQL_TABLE

    id = db.Column(db.BigInteger, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    color = db.Column(db.String(7), nullable=False)
    manager_id = db.Column(db.BigInteger, db.ForeignKey("users.id"), nullable=False, unique=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    manager = db.relationship("User", foreign_keys=[manager_id], back_populates="managed_team")
    members = db.relationship("User", foreign_keys="User.team_id", back_populates="team", passive_deletes="all")
