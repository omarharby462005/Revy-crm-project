from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class Metric:
    label: str
    definition: str
    basis: str
    scopes: tuple = ("company", "team", "employee")
    unit: str = "count"
    preferable: str = "context"
    sample: str | None = None
    recurring: bool = True
    team_roles: tuple = ("admin", "manager")

    @property
    def kind(self):
        return {"count": "count", "percent": "percentage", "seconds": "duration"}[self.unit]


def snapshot(label, definition, *, scopes=("company", "team", "employee"), preferable="context",
             team_roles=("admin", "manager")):
    return Metric(label, definition, "snapshot", scopes, preferable=preferable, recurring=False, team_roles=team_roles)


def events(label, definition, **options):
    return Metric(label, definition, "event", **options)


def cohort(label, definition, **options):
    return Metric(label, definition, "cohort", **options)


METRICS = MappingProxyType({
    "current_leads": snapshot("Current leads", "Visible customers without a first conversion."),
    "active_opportunities": snapshot("Active opportunities", "Converted customers outside either closed status."),
    "won_opportunities": snapshot("Closed won opportunities", "Converted customers currently closed won."),
    "lost_opportunities": snapshot("Closed lost opportunities", "Converted customers currently closed lost."),
    "sales_status_distribution": snapshot("Sales status distribution", "Current customers grouped by human sales status."),
    "interest_distribution": snapshot("Interest distribution", "Current customers grouped into cold, warm and hot."),
    "cold_customers": snapshot("Cold customers", "Current customers with interest from 0 to 49."),
    "warm_customers": snapshot("Warm customers", "Current customers with interest from 50 to 79."),
    "hot_customers": snapshot("Hot customers", "Current customers with interest from 80 to 100."),
    "incoming_leads": snapshot("Shared incoming leads", "Globally unclaimed unconverted customers.", scopes=("company", "team"), team_roles=("manager",)),
    "incoming_bookings": snapshot("Shared incoming AI bookings", "Scheduled, unassigned AI bookings for globally unclaimed customers.", scopes=("company", "team"), team_roles=("manager",)),
    "ownership_attention": snapshot("Customers needing ownership attention", "Customers matching the existing owner attention predicate.", scopes=("company",), preferable="lower"),
    "uncontacted_current": snapshot("Customers without a human contact attempt", "Current customers without a qualifying attempt between acquisition and the snapshot.", preferable="lower"),
    "bookings_today": snapshot("Scheduled bookings today", "Open appointments with a start in today's Cairo date."),
    "upcoming_bookings": snapshot("Upcoming bookings", "Scheduled appointments starting strictly after the snapshot."),
    "past_scheduled": snapshot("Past scheduled appointments", "Scheduled appointments starting strictly before the snapshot.", preferable="lower"),
    "pending_tasks": snapshot("Pending tasks", "Currently pending tasks."),
    "in_progress_tasks": snapshot("In-progress tasks", "Currently in-progress tasks."),
    "tasks_due_today": snapshot("Tasks due today", "Pending or in-progress tasks due in today's Cairo date."),
    "overdue_tasks": snapshot("Overdue tasks", "Pending or in-progress tasks due strictly before the snapshot.", preferable="lower"),
    "acquisitions": events("New customers", "Customers first acquired in the period, grouped by original source.", scopes=("company",)),
    "returning_customers": events("Distinct returning customers", "Distinct customers with a return event in the period."),
    "return_events": events("Return events", "Recorded return events in the period."),
    "claimed_customers": events("Distinct claimed customers", "Distinct customers claimed into a team in the period.", scopes=("company", "team")),
    "assigned_customers": events("Distinct assigned customers", "Distinct customers assigned to an employee in the period.", scopes=("company", "team", "employee")),
    "new_opportunities": events("First conversions", "Customers whose permanent first conversion falls in the period."),
    "conversion_rate": cohort("Same-period conversion rate", "Distinct eligible acquisitions, team entries by claim or transfer, or employee assignments that first convert in-period divided by the corresponding distinct cohort.", unit="percent", preferable="higher", sample="eligible cohort customers"),
    "closed_won_events": events("Closed won events", "Actual transitions into Closed Won."),
    "closed_lost_events": events("Closed lost events", "Actual transitions into Closed Lost."),
    "win_rate": events("Win rate", "Won closing events divided by won plus lost closing events.", unit="percent", preferable="higher", sample="all won and lost closing events"),
    "bookings_created": events("Bookings created", "Bookings by creation date; employee scope credits the creator."),
    "ai_bookings_created": events("AI bookings created", "AI bookings by creation date.", scopes=("company", "team")),
    "manual_bookings_created": events("Manual bookings created", "Manual bookings by creation date."),
    "call_bookings_created": events("Calls booked", "Call bookings by creation date."),
    "meeting_bookings_created": events("Meetings booked", "Meeting bookings by creation date."),
    "appointments": cohort("Appointments", "Booking records with their final start in the period; open and terminal records included.", recurring=False),
    "appointments_completed": cohort("Completed appointments", "Completed bookings by final appointment start."),
    "appointments_no_show": cohort("No-show appointments", "No-show bookings by final appointment start."),
    "appointments_cancelled": cohort("Cancelled appointments", "Cancelled bookings by final appointment start."),
    "attendance_rate": cohort("Attendance rate", "Completed appointments divided by completed plus no-show appointments.", unit="percent", preferable="higher", sample="completed and no-show appointments", recurring=False),
    "cancellation_rate": cohort("Cancellation rate", "Cancelled appointments divided by all appointments in the final-start cohort.", unit="percent", preferable="lower", sample="all appointments", recurring=False),
    "reschedules": events("Rescheduling events", "Actual booking reschedule events by event date and recorded responsibility."),
    "procedures": events("Completed human actions", "Completed actions and historical human procedures, once per action."),
    **{f"procedures_{kind}": events(label, "Completed actions with this reporting type, including matching historical procedures.")
       for kind, label in (("phone_call", "Phone calls"), ("whatsapp_message", "WhatsApp messages"),
                           ("messenger_message", "Messenger messages"), ("meeting", "Meetings"),
                           ("demo", "Demos"), ("other", "Other procedures"))},
    "completed_tasks": events("Completed tasks", "Tasks completed in the period by terminal assignee."),
    "on_time_tasks": events("On-time completed tasks", "Tasks completed at or before their deadline."),
    "on_time_rate": events("On-time completion rate", "On-time completions divided by all task completions.", unit="percent", preferable="higher", sample="completed tasks"),
    "contact_average": cohort("Average time to first human contact attempt", "Mean elapsed UTC seconds to the first qualifying attempt.", unit="seconds", preferable="lower", sample="measured cohort entries", recurring=False),
    "contact_median": cohort("Median time to first human contact attempt", "Median elapsed UTC seconds to the first qualifying attempt.", unit="seconds", preferable="lower", sample="measured cohort entries", recurring=False),
    "contact_measured": cohort("Measured first-attempt entries", "Cohort entries with a qualifying attempt.", recurring=False),
    "contact_uncontacted": cohort("First-attempt entries without a sample", "Cohort entries without a qualifying attempt before the reporting cutoff.", preferable="lower", recurring=False),
})


# Assignment scopes and units still come from METRICS. These are scalar exact-period
# facts or recalculable cohorts with a frozen result at finalization.
KPI_METRICS = frozenset({
    "returning_customers", "return_events", "claimed_customers", "assigned_customers",
    "new_opportunities", "conversion_rate", "closed_won_events", "closed_lost_events", "win_rate",
    "bookings_created", "ai_bookings_created", "manual_bookings_created", "call_bookings_created",
    "meeting_bookings_created", "appointments_completed", "appointments_no_show",
    "appointments_cancelled", "attendance_rate", "reschedules", "procedures",
    "procedures_phone_call", "procedures_whatsapp_message", "procedures_messenger_message",
    "procedures_meeting", "procedures_demo", "procedures_other", "completed_tasks", "on_time_tasks",
    "on_time_rate", "contact_average", "contact_median", "contact_measured", "contact_uncontacted",
})


def automatic_kpi_options():
    """Configuration metadata. Eligible cohorts can recur and freeze on finalization."""
    directions = {"higher": ("gte",), "lower": ("lte",)}
    return {
        key: {"label": metric.label, "definition": metric.definition,
              "scopes": tuple(scope for scope in metric.scopes if scope in ("team", "employee")),
              "unit": metric.unit, "comparisons": directions.get(metric.preferable, ("gte", "lte")),
              "recurring": True, "basis": metric.basis, "sample": metric.sample}
        for key, metric in METRICS.items() if key in KPI_METRICS
    }
