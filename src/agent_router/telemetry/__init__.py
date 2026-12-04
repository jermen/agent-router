"""What the usage log says: metrics for a monitoring system, reports for people.

Both read events (``agent_router.contracts.telemetry``) that hold identifiers,
enumerations, numbers and times, and nothing else. Whoever reads is given a
tenant: the store answers for that tenant's events only.
"""

from .metrics import HELP, Sample, render, samples
from .report import (
    ModelRow,
    RunRow,
    TaskClassRow,
    TicketSummary,
    by_model,
    by_task_class,
    runs,
    ticket_summary,
)

__all__ = [
    "HELP",
    "ModelRow",
    "RunRow",
    "Sample",
    "TaskClassRow",
    "TicketSummary",
    "by_model",
    "by_task_class",
    "render",
    "runs",
    "samples",
    "ticket_summary",
]
