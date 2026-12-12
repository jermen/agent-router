"""Reports from the usage log: runs, models, kinds of work, and one ticket.

A report is folded from events, so it says nothing an event does not hold:
identifiers, enumerations, numbers and times. Whoever asks is given the events
of one tenant by the store, and a report is only ever made of those.

A report is about whole runs. It is made from every event of the runs it
covers (``UsageStore.histories``), never from a slice of events by time: an
outcome without what led to it, or a charge without the hold it replaces, is
not a smaller report but a wrong one.

Two facts about a run's end are kept apart. Its status is how it ended for the
person. The gate's decision is about the patch. A patch the gate accepted is
handed over only when the run completed; when opening the merge request failed
or its outcome is not known, the run is blocked with an accepted patch. An
**accepted task** is an execute run that completed: the gate accepted its patch
and it was handed over. Accepted-task cost is the money of those runs and of no
others. A plan run that completed is completed, and no gate decided about it.

Money is never added across its bases. What a provider measured, what was
estimated and what is held for a charge nobody reported are three columns; a
subscription is a count of dispatches, not an amount; and where nothing was
reported the column says so and does not say zero.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from pydantic import TypeAdapter, ValidationError

from ..contracts.base import WRITING_ROLES, JiraKey
from ..contracts.telemetry import DispatchReserved, DispatchSettled, RunFinished, UsageEvent

ZERO = Decimal(0)
#: The task class of work nobody classified. A label for a column, never a guess.
UNCLASSIFIED = "unclassified"


def _usd(amount: Decimal) -> str:
    """An amount as a report writes it: the number, without the zeros arithmetic left on it."""
    return format(amount.normalize(), "f")


@dataclass
class Money:
    """Amounts by what is known about them. Never summed into one."""

    measured_usd: Decimal = ZERO
    estimated_usd: Decimal = ZERO
    #: Held for dispatches that ended without reporting a cost. Not a cost.
    unresolved_usd: Decimal = ZERO
    #: Held amounts the operator closed without a charge. Not a cost either.
    written_off_usd: Decimal = ZERO
    #: Dispatches under a subscription login: they have no price per use.
    subscription_dispatches: int = 0

    def settle(self, event: DispatchSettled) -> None:
        if event.resolution == "measured":
            self.measured_usd += event.counted_usd
        elif event.resolution == "estimated":
            self.estimated_usd += event.counted_usd
        elif event.resolution == "unresolved":
            self.unresolved_usd += event.counted_usd
        elif event.resolution == "subscription":
            self.subscription_dispatches += 1

    def reconcile(self, previous: str, previously: Decimal, charged: Decimal) -> None:
        """A charge that became known replaces what stood for it."""
        if previous == "estimated":
            self.estimated_usd -= previously
        else:
            self.unresolved_usd -= previously
        self.measured_usd += charged

    def write_off(self, previous: str, usd: Decimal) -> None:
        """The operator closed an open amount. An estimate stands; a hold is no longer open."""
        if previous == "unresolved":
            self.unresolved_usd -= usd
            self.written_off_usd += usd

    def add(self, other: Money) -> None:
        self.measured_usd += other.measured_usd
        self.estimated_usd += other.estimated_usd
        self.unresolved_usd += other.unresolved_usd
        self.written_off_usd += other.written_off_usd
        self.subscription_dispatches += other.subscription_dispatches

    def as_dict(self) -> dict[str, object]:
        return {
            "measured_usd": _usd(self.measured_usd),
            "estimated_usd": _usd(self.estimated_usd),
            "unresolved_usd": _usd(self.unresolved_usd),
            "written_off_usd": _usd(self.written_off_usd),
            "subscription_dispatches": self.subscription_dispatches,
        }


@dataclass
class RunRow:
    """One run as its events tell it."""

    run_id: str
    project: str
    mode: str | None = None
    ticket: str | None = None
    #: The versions the run was pinned to, and the client bundle that submitted it.
    versions: Mapping[str, str | None] = field(default_factory=dict)
    #: Runtime adapters with the versions they reported, for the dispatches that did.
    runtimes: set[tuple[str, str]] = field(default_factory=set)
    #: ``None`` while the run has not ended.
    status: str | None = None
    #: The gate's decision about the patch; ``None`` when the gate was not asked.
    gate: str | None = None
    blockers: tuple[str, ...] = ()
    risk: str | None = None
    task_class: str | None = None
    dispatches: int = 0
    retries: int = 0
    revisions: int = 0
    fallbacks: int = 0
    #: Dispatches the budget had no place for, by reason.
    refusals: dict[str, int] = field(default_factory=dict)
    #: Answers the router did not take, by reason (ADR 0029).
    rejections: dict[str, int] = field(default_factory=dict)
    reviews: int = 0
    independent_approvals: int = 0
    findings_blocker: int = 0
    checks_failed: int = 0
    human_approval_required: bool | None = None
    money: Money = field(default_factory=Money)
    ceiling_usd: Decimal | None = None
    ceiling_raises: int = 0
    budget_restrictions: int = 0
    duration_ms: int | None = None
    #: Models whose dispatches wrote, and every model the run dispatched.
    writers: set[str] = field(default_factory=set)
    models: set[str] = field(default_factory=set)

    @property
    def rework(self) -> int:
        return self.retries + self.revisions + self.fallbacks

    @property
    def accepted(self) -> bool:
        """An accepted task: the gate accepted the patch and the run handed it over."""
        return self.status == "completed" and self.gate == "accepted"

    @property
    def undelivered(self) -> bool:
        """A patch the gate accepted that was not handed over: the run did not complete."""
        return self.status not in (None, "completed") and self.gate == "accepted"

    def as_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "project": self.project,
            "mode": self.mode,
            "ticket": self.ticket,
            "versions": dict(self.versions),
            "runtimes": sorted(f"{adapter} {version}" for adapter, version in self.runtimes),
            "status": self.status,
            "gate": self.gate,
            "accepted": self.accepted,
            "blockers": list(self.blockers),
            "risk": self.risk,
            "task_class": self.task_class,
            "dispatches": self.dispatches,
            "retries": self.retries,
            "revisions": self.revisions,
            "fallbacks": self.fallbacks,
            "budget_refusals": dict(sorted(self.refusals.items())),
            "answers_rejected": dict(sorted(self.rejections.items())),
            "reviews": self.reviews,
            "independent_approvals": self.independent_approvals,
            "findings_blocker": self.findings_blocker,
            "checks_failed": self.checks_failed,
            "human_approval_required": self.human_approval_required,
            **self.money.as_dict(),
            "ceiling_usd": None if self.ceiling_usd is None else _usd(self.ceiling_usd),
            "ceiling_raises": self.ceiling_raises,
            "budget_restrictions": self.budget_restrictions,
            "duration_ms": self.duration_ms,
            "models": sorted(self.models),
        }


def runs(events: Iterable[UsageEvent]) -> list[RunRow]:
    """Every run the events tell of, in the order they were accepted or first seen."""
    rows: dict[str, RunRow] = {}
    for usage in events:
        if usage.run_id is None:
            continue
        row = rows.setdefault(usage.run_id, RunRow(run_id=usage.run_id, project=usage.project))
        event = usage.event
        if event.kind == "run_accepted":
            row.mode, row.ticket = event.mode.value, event.ticket
            row.versions = event.versions.model_dump(mode="json")
            row.ceiling_usd = event.ceiling_usd
        elif event.kind == "dispatch_reserved":
            row.dispatches += 1
            row.models.add(event.dispatch.model)
            if event.dispatch.role in WRITING_ROLES:
                row.writers.add(event.dispatch.model)
            if event.decision == "retry":
                row.retries += 1
            elif event.decision == "revision":
                row.revisions += 1
            elif event.decision == "fallback":
                row.fallbacks += 1
            if row.task_class is None:
                row.task_class = event.task_class
        elif event.kind == "dispatch_refused":
            row.refusals[event.reason] = row.refusals.get(event.reason, 0) + 1
        elif event.kind == "answer_rejected":
            row.rejections[event.reason] = row.rejections.get(event.reason, 0) + 1
        elif event.kind == "dispatch_settled":
            row.money.settle(event)
            if event.runtime_version is not None:
                row.runtimes.add((event.dispatch.runtime_adapter, event.runtime_version))
        elif event.kind == "charge_reconciled":
            assert event.charged.usd is not None
            row.money.reconcile(event.previous, event.previously_usd, event.charged.usd)
        elif event.kind == "charge_written_off":
            row.money.write_off(event.previous, event.usd)
        elif event.kind == "ceiling_raised":
            row.ceiling_raises += 1
            row.ceiling_usd = event.to_usd
        elif event.kind == "budget_restricted":
            row.budget_restrictions += 1
            row.ceiling_usd = event.to_usd
        elif event.kind == "run_finished":
            _finish(row, event)
    return list(rows.values())


def _finish(row: RunRow, event: RunFinished) -> None:
    row.status, row.gate, row.blockers = event.status, event.gate, event.blockers
    row.risk = None if event.risk is None else event.risk.value
    row.task_class = event.task_class or row.task_class
    row.reviews, row.independent_approvals = event.reviews, event.independent_approvals
    row.findings_blocker, row.checks_failed = event.findings_blocker, event.checks_failed
    row.human_approval_required = event.human_approval_required
    row.duration_ms = event.duration_ms


@dataclass
class Outcomes:
    """How a group of runs ended, with what it took and what it cost."""

    runs: int = 0
    #: Runs that have not ended. They are counted and compared with nothing.
    open: int = 0
    #: By status: every run that ended is in exactly one of these four.
    completed: int = 0
    blocked: int = 0
    failed: int = 0
    cancelled: int = 0
    #: Accepted tasks: completed execute runs, whose patch the gate accepted.
    accepted: int = 0
    #: Patches the gate accepted that were not handed over. Among the blocked or failed.
    accepted_undelivered: int = 0
    #: Runs with at least one retry, revision or fallback, and how many of those there were.
    reworked: int = 0
    rework: int = 0
    #: Fallbacks: the times a node went on to another model.
    escalations: int = 0
    findings_blocker: int = 0
    checks_failed: int = 0
    human_approval_required: int = 0
    #: Dispatches the budget had no place for.
    budget_refusals: int = 0
    #: Answers the router did not take, by reason.
    rejections: dict[str, int] = field(default_factory=dict)
    blockers: dict[str, int] = field(default_factory=dict)
    money: Money = field(default_factory=Money)
    #: The money of the accepted tasks alone: what accepted work cost.
    accepted_money: Money = field(default_factory=Money)

    def take(self, row: RunRow) -> None:
        self.runs += 1
        if row.status is None:
            self.open += 1
        else:
            setattr(self, row.status, getattr(self, row.status) + 1)
        self.accepted += 1 if row.accepted else 0
        self.accepted_undelivered += 1 if row.undelivered else 0
        self.reworked += 1 if row.rework else 0
        self.rework += row.rework
        self.escalations += row.fallbacks
        self.findings_blocker += row.findings_blocker
        self.checks_failed += row.checks_failed
        self.human_approval_required += 1 if row.human_approval_required else 0
        self.budget_refusals += sum(row.refusals.values())
        for reason, count in row.rejections.items():
            self.rejections[reason] = self.rejections.get(reason, 0) + count
        for code in row.blockers:
            self.blockers[code] = self.blockers.get(code, 0) + 1
        self.money.add(row.money)
        if row.accepted:
            self.accepted_money.add(row.money)

    def as_dict(self) -> dict[str, object]:
        return {
            "runs": self.runs,
            "open": self.open,
            "completed": self.completed,
            "blocked": self.blocked,
            "failed": self.failed,
            "cancelled": self.cancelled,
            "accepted": self.accepted,
            "accepted_undelivered": self.accepted_undelivered,
            "reworked_runs": self.reworked,
            "rework": self.rework,
            "escalations": self.escalations,
            "findings_blocker": self.findings_blocker,
            "checks_failed": self.checks_failed,
            "human_approval_required": self.human_approval_required,
            "budget_refusals": self.budget_refusals,
            "answers_rejected": dict(sorted(self.rejections.items())),
            "blockers": dict(sorted(self.blockers.items())),
            **self.money.as_dict(),
            "of_accepted_tasks": self.accepted_money.as_dict(),
        }


@dataclass
class TaskClassRow:
    """The runs of one kind of work at one risk level."""

    task_class: str
    risk: str
    outcomes: Outcomes = field(default_factory=Outcomes)

    def as_dict(self) -> dict[str, object]:
        return {"task_class": self.task_class, "risk": self.risk, **self.outcomes.as_dict()}


def by_task_class(events: Iterable[UsageEvent]) -> list[TaskClassRow]:
    """Outcomes by kind of work and risk: what was asked for, and how it went."""
    rows: dict[tuple[str, str], TaskClassRow] = {}
    for run in runs(events):
        key = (run.task_class or UNCLASSIFIED, run.risk or "unknown")
        rows.setdefault(key, TaskClassRow(*key)).outcomes.take(run)
    return [rows[key] for key in sorted(rows)]


@dataclass
class ModelRow:
    """One model in one kind of work: its own dispatches, and the runs it wrote in.

    The first half is the model's own: how often it was dispatched, how its
    dispatches ended, what they used and cost. The second half is about the
    runs in which it wrote. A run has several writers and reviewers, so those
    numbers compare kinds of work across models and are not the model's score.
    """

    model: str
    task_class: str
    dispatches: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    uncertain: int = 0
    retries: int = 0
    revisions: int = 0
    #: Times this model took over from another, and times another took over from it.
    fallbacks_to: int = 0
    fallbacks_from: int = 0
    rate_limited: int = 0
    answered_by_another: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    #: Dispatches that reported no usage. Their tokens are not in the sums above.
    without_usage: int = 0
    latency_ms: int = 0
    with_latency: int = 0
    money: Money = field(default_factory=Money)
    written: Outcomes = field(default_factory=Outcomes)

    def reserve(self, event: DispatchReserved) -> None:
        self.dispatches += 1
        if event.decision == "retry":
            self.retries += 1
        elif event.decision == "revision":
            self.revisions += 1
        elif event.decision == "fallback":
            self.fallbacks_to += 1

    def settle(self, event: DispatchSettled) -> None:
        setattr(self, event.state, getattr(self, event.state) + 1)
        self.rate_limited += 1 if event.error == "rate_limited" else 0
        self.answered_by_another += 1 if event.model_answered == "another" else 0
        if event.input_tokens is None and event.output_tokens is None:
            self.without_usage += 1
        self.input_tokens += event.input_tokens or 0
        self.output_tokens += event.output_tokens or 0
        if event.latency_ms is not None:
            self.latency_ms += event.latency_ms
            self.with_latency += 1
        self.money.settle(event)

    def as_dict(self) -> dict[str, object]:
        mean = None if not self.with_latency else self.latency_ms // self.with_latency
        return {
            "model": self.model,
            "task_class": self.task_class,
            "dispatches": self.dispatches,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "cancelled": self.cancelled,
            "uncertain": self.uncertain,
            "retries": self.retries,
            "revisions": self.revisions,
            "fallbacks_to": self.fallbacks_to,
            "fallbacks_from": self.fallbacks_from,
            "rate_limited": self.rate_limited,
            "answered_by_another": self.answered_by_another,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "dispatches_without_usage": self.without_usage,
            "mean_latency_ms": mean,
            **self.money.as_dict(),
            "runs_written": self.written.as_dict(),
        }


def by_model(events: Iterable[UsageEvent]) -> list[ModelRow]:
    """Models compared within a kind of work: dispatches, rework, cost and outcomes."""
    events = list(events)
    told = {run.run_id: run for run in runs(events)}
    rows: dict[tuple[str, str], ModelRow] = {}

    def row(model: str, run_id: str | None) -> ModelRow:
        run = told.get(run_id or "")
        key = (model, (run.task_class if run else None) or UNCLASSIFIED)
        return rows.setdefault(key, ModelRow(*key))

    models: dict[str, str] = {}
    for usage in events:
        event = usage.event
        if event.kind == "dispatch_reserved":
            models[event.dispatch.agent_run_id] = event.dispatch.model
            row(event.dispatch.model, usage.run_id).reserve(event)
            if event.replaces is not None:
                row(event.replaces, usage.run_id).fallbacks_from += 1
        elif event.kind == "dispatch_settled":
            row(event.dispatch.model, usage.run_id).settle(event)
        elif event.kind == "charge_reconciled":
            assert event.charged.usd is not None
            row(event.model, usage.run_id).money.reconcile(
                event.previous, event.previously_usd, event.charged.usd
            )
        elif event.kind == "charge_written_off":
            row(event.model, usage.run_id).money.write_off(event.previous, event.usd)
    for run in told.values():
        for model in sorted(run.writers):
            row(model, run.run_id).written.take(run)
    return [rows[key] for key in sorted(rows)]


@dataclass
class TicketSummary:
    """What the router did for one ticket, in a form that can be posted to it.

    Run identifiers, statuses, counts, models and amounts. Nothing of what the
    ticket says or of what any model wrote: the log has no such thing to give.
    """

    ticket: str
    runs: list[RunRow]

    @property
    def outcomes(self) -> Outcomes:
        outcomes = Outcomes()
        for run in self.runs:
            outcomes.take(run)
        return outcomes

    def as_dict(self) -> dict[str, object]:
        return {
            "ticket": self.ticket,
            "runs": [run.as_dict() for run in self.runs],
            "total": self.outcomes.as_dict(),
        }

    def text(self) -> str:
        """The summary as a few lines of plain text."""
        lines = [f"Router runs for {self.ticket}: {len(self.runs)}"]
        for run in self.runs:
            state = run.status or "running"
            if run.accepted:
                state += ", patch accepted by the gate and handed over"
            elif run.undelivered:
                state += (
                    f", patch accepted by the gate, not handed over ({', '.join(run.blockers)})"
                )
            elif run.blockers:
                state += f" ({', '.join(run.blockers)})"
            lines.append(
                f"* {run.run_id} ({run.mode or 'unknown mode'}): {state}; "
                f"risk {run.risk or 'not assessed'}; {run.dispatches} dispatches, "
                f"{run.rework} reworked, {run.reviews} reviews; {_money(run.money)}; "
                f"models: {', '.join(sorted(run.models)) or 'none'}"
            )
        total = self.outcomes
        lines.append(f"Total: {_money(total.money)}")
        return "\n".join(lines)


def _money(money: Money) -> str:
    parts = [
        f"measured {_usd(money.measured_usd)} USD",
        f"estimated {_usd(money.estimated_usd)} USD",
    ]
    if money.unresolved_usd:
        parts.append(f"held for unreported charges {_usd(money.unresolved_usd)} USD")
    if money.written_off_usd:
        parts.append(f"written off without a charge {_usd(money.written_off_usd)} USD")
    if money.subscription_dispatches:
        parts.append(f"{money.subscription_dispatches} subscription dispatches (no price per use)")
    return ", ".join(parts)


_JIRA_KEY: TypeAdapter[str] = TypeAdapter(JiraKey)


def ticket_summary(events: Iterable[UsageEvent], ticket: str) -> TicketSummary:
    """The runs of one ticket among the events the caller may read.

    ``ticket`` is a Jira key and nothing else: the summary repeats it, so a
    string that is not one is refused (``ValueError``) and never echoed.
    """
    try:
        key = _JIRA_KEY.validate_python(ticket)
    except ValidationError:
        raise ValueError("a ticket is named by its Jira key") from None
    return TicketSummary(key, [run for run in runs(events) if run.ticket == key])
