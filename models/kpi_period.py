from extensions import db
from .base import MYSQL_TABLE, UTC_DATETIME, Timestamped
from .kpi import KPI_NUMBER


class KpiPeriod(Timestamped, db.Model):
    __tablename__ = "kpi_periods"
    __table_args__ = (
        db.UniqueConstraint("kpi_id", "period_start", name="uq_kpi_period_start"),
        db.CheckConstraint("period_start < period_end", name="ck_kpi_period_bounds"),
        MYSQL_TABLE,
    )

    id = db.Column(db.BigInteger, primary_key=True)
    kpi_id = db.Column(db.BigInteger, db.ForeignKey("kpis.id", ondelete="CASCADE"), nullable=False)
    period_start = db.Column(UTC_DATETIME, nullable=False)
    period_end = db.Column(UTC_DATETIME, nullable=False)
    target_value = db.Column(KPI_NUMBER, nullable=False)
    metric_configuration = db.Column(db.JSON, nullable=False)
    measurement_evidence = db.Column(db.JSON)
    actual_value = db.Column(KPI_NUMBER)
    finalized_at = db.Column(UTC_DATETIME)
