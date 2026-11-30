from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, Timestamped


KPI_NUMBER = db.Numeric(24, 9)


class Kpi(Timestamped, db.Model):
    __tablename__ = "kpis"
    __table_args__ = (
        db.CheckConstraint("(team_id IS NULL) <> (user_id IS NULL)", name="ck_kpis_recipient"),
        db.CheckConstraint("period_length > 0 AND target_value >= 0", name="ck_kpis_values"),
        MYSQL_TABLE,
    )

    id = db.Column(db.BigInteger, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    description = db.Column(db.Text)
    measurement_type = db.Column(db.Enum("automatic", "manual"), nullable=False)
    metric_key = db.Column(db.String(64))
    target_value = db.Column(KPI_NUMBER, nullable=False)
    comparison_operator = db.Column(db.Enum("gte", "lte"), nullable=False)
    unit = db.Column(db.String(24), nullable=False)
    team_id = db.Column(db.BigInteger, db.ForeignKey("teams.id"), index=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey("users.id"), index=True)
    start_at = db.Column(UTC_DATETIME, nullable=False)
    period_type = db.Column(db.Enum("weekly", "monthly", "custom"), nullable=False)
    period_length = db.Column(db.Integer, nullable=False)
    is_recurring = db.Column(db.Boolean, nullable=False)
    is_active = db.Column(db.Boolean, nullable=False)
    ended_at = db.Column(UTC_DATETIME)
    created_by = db.Column(db.BigInteger, db.ForeignKey("users.id"), nullable=False)
