"""Metrics from the usage log, in the Prometheus text format.

Every event adds to counters when it is recorded, in the transaction that
records it (``UsageStore``). Counters therefore never go down: forgetting old
runs removes their events and leaves the totals, and a restart changes
nothing. That is what a ``_total`` promises to whoever takes a rate of it.

A label is an enumeration of the contracts or a name the operator gave in the
registry or the trusted policy, and nothing else. No metric has a label for a
run, a ticket, a person, a path or a version somebody reported about itself:
those are too many for a time series, none of a monitoring system's business,
and a series stays when the records it came from are forgotten. A ticket's
usage is a report (``agent_router.telemetry.report``).

Money keeps its provenance here as everywhere. Measured and estimated amounts
are separate series, an unresolved charge is its own series and is never zero
and never a cost, and a later charge is added as measured while the amount it
replaces is counted in ``agent_router_reconciled_usd_total``, so that what is
still estimated or unresolved is a difference of counters. An amount the
operator closed without a charge is ``agent_router_written_off_usd_total``.

What is not known has no sample. A quota a runtime reported and then stopped
reporting loses its gauge in the same transaction that records the silence;
``agent_router_quota_known`` says which of the two it is now, and
``agent_router_quota_observed_timestamp_seconds`` when that was said. A
reported zero is a sample of zero beside ``quota_known`` 1.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from ..contracts.telemetry import UsageEvent

Labels = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Sample:
    """What one event does to one series: add to a counter, or set a gauge."""

    name: str
    labels: Labels
    #: ``None`` takes a gauge away: what it said is no longer known.
    value: Decimal | None
    kind: Literal["counter", "gauge"] = "counter"
    #: What a gauge is a measurement of, when its series are current only
    #: together: the release of a client bundle. A sample without a value then
    #: says "nothing new about this part": a value of the same release stays,
    #: one of any other release is taken away. The store keeps it beside the
    #: value. It is never a label.
    of: str | None = None


def after(
    known: tuple[Decimal, str | None] | None, sample: Sample
) -> tuple[Decimal, str | None] | None:
    """A series after one sample: a counter grows, a gauge is what was last said.

    A series is its value and, for a gauge whose parts belong together, what
    it is a measurement of. ``None``: the series is gone. A gauge nobody can
    vouch for any more has no sample, which is what unknown looks like to a
    scraper.
    """
    if sample.value is None:
        same = sample.of is not None and known is not None and known[1] == sample.of
        return known if same else None
    if sample.kind == "gauge" or known is None:
        return sample.value, sample.of
    return known[0] + sample.value, None


#: Every series the router exposes, with what it says. A series that is not
#: listed here is not written.
HELP: Mapping[str, str] = {
    "agent_router_runs_accepted_total": "Runs accepted, by mode.",
    "agent_router_runs_finished_total": (
        "Runs that ended, by status, by the gate's decision about the patch (none: the gate "
        "was not asked), by effective risk and task class. A patch the gate accepted is "
        "handed over only in a completed run."
    ),
    "agent_router_run_duration_ms_sum": "Time from acceptance to the end of a run, summed.",
    "agent_router_run_duration_ms_count": "Runs counted in agent_router_run_duration_ms_sum.",
    "agent_router_run_blockers_total": "Reasons a run was not handed over, by code.",
    "agent_router_review_findings_total": "Findings of reviews, by severity.",
    "agent_router_reviews_total": "Reviews, and those among them that approved independently.",
    "agent_router_checks_total": "Deterministic checks recorded as evidence, by result.",
    "agent_router_rework_total": "Repeated attempts of plan nodes: retry, revision or fallback.",
    "agent_router_dispatches_total": "Dispatches given a place in the budget, by kind.",
    "agent_router_dispatch_refusals_total": "Dispatches the budget had no place for, by reason.",
    "agent_router_answers_rejected_total": (
        "Answers of dispatches the router did not take, by reason (ADR 0029)."
    ),
    "agent_router_dispatches_launched_total": (
        "Dispatches recorded as launched. A hold is given back only without this."
    ),
    "agent_router_dispatch_results_total": "Dispatches that ended, by state and error code.",
    "agent_router_dispatch_latency_ms_sum": "Latency of dispatches that started, summed.",
    "agent_router_dispatch_latency_ms_count": "Dispatches in agent_router_dispatch_latency_ms_sum.",
    "agent_router_tokens_total": "Tokens as runtimes reported them, by kind.",
    "agent_router_dispatches_without_usage_total": (
        "Dispatches that reported no token usage. Their usage is unknown, not zero."
    ),
    "agent_router_cost_usd_total": (
        "Cost of dispatches by basis: measured by the provider, or estimated. A charge that "
        "became known later is added as measured."
    ),
    "agent_router_unresolved_usd_total": (
        "Held for metered dispatches that ended without reporting a cost. Not a cost."
    ),
    "agent_router_reconciled_usd_total": (
        "Estimated or unresolved amounts that a measured charge has replaced. Subtract from "
        "the series of that basis to get what is still open."
    ),
    "agent_router_written_off_usd_total": (
        "Unresolved or estimated amounts the operator closed on ended runs. No charge is "
        "waited for; an unresolved amount written off was never a cost."
    ),
    "agent_router_subscription_dispatches_total": (
        "Dispatches under a subscription login. They have no price per use."
    ),
    "agent_router_model_answered_total": (
        "Whether the model that answered was the one requested, another, or not reported."
    ),
    "agent_router_quota_observations_total": (
        "What runtimes said about remaining quota: reported, or unknown."
    ),
    "agent_router_quota_remaining": (
        "Remaining quota as the last observation reported it. No sample: the last observation "
        "reported none, and the quota is unknown, never zero or unlimited."
    ),
    "agent_router_quota_known": (
        "Whether the last observation of a model's quota reported a number (1) or nothing (0)."
    ),
    "agent_router_quota_observed_timestamp_seconds": (
        "When a model's quota was last observed, reported or not."
    ),
    "agent_router_ceiling_raises_total": "Times a run's owner raised its spending ceiling.",
    "agent_router_budget_restrictions_total": (
        "Times a lowered policy budget was applied to a running run."
    ),
    "agent_router_client_context_tokens": (
        "Context tokens of a client bundle as it last reported them, by part: installed (the "
        "command and tool descriptions, in every prompt), ordinary (added to a prompt that "
        "asks for no routing) and routed (added to a prompt that asks for it). The parts "
        "shown are of one release of the bundle; a part that release did not report has no "
        "sample."
    ),
}


def samples(usage: UsageEvent) -> Iterator[Sample]:
    """What one event adds to the metrics. Identifiers and numbers only."""
    scope: Labels = (("tenant", usage.tenant), ("project", usage.project))
    event = usage.event

    def add(name: str, value: Decimal | int = 1, /, **labels: str) -> Sample:
        return Sample(name, (*scope, *labels.items()), Decimal(value))

    def gauge(
        name: str, value: Decimal | int | None, /, of: str | None = None, **labels: str
    ) -> Sample:
        said = None if value is None else Decimal(value)
        return Sample(name, (*scope, *labels.items()), said, "gauge", of)

    if event.kind == "run_accepted":
        yield add("agent_router_runs_accepted_total", mode=event.mode.value)
    elif event.kind == "dispatch_reserved":
        dispatch = event.dispatch
        yield add(
            "agent_router_dispatches_total",
            model=dispatch.model,
            manufacturer=dispatch.manufacturer,
            provider=dispatch.provider,
            role=dispatch.role.value,
            pricing=dispatch.pricing,
            decision=event.decision,
        )
    elif event.kind == "dispatch_refused":
        yield add(
            "agent_router_dispatch_refusals_total",
            model=event.model,
            role=event.role.value,
            reason=event.reason,
        )
    elif event.kind == "dispatch_launched":
        yield add(
            "agent_router_dispatches_launched_total", model=event.model, role=event.role.value
        )
    elif event.kind == "answer_rejected":
        yield add(
            "agent_router_answers_rejected_total",
            model=event.model,
            role=event.role.value,
            reason=event.reason,
        )
    elif event.kind == "dispatch_settled":
        dispatch = event.dispatch
        model = dispatch.model
        yield add(
            "agent_router_dispatch_results_total",
            model=model,
            role=dispatch.role.value,
            state=event.state,
            error=event.error or "none",
        )
        if event.latency_ms is not None:
            where = {"model": model, "role": dispatch.role.value}
            yield add("agent_router_dispatch_latency_ms_sum", event.latency_ms, **where)
            yield add("agent_router_dispatch_latency_ms_count", 1, **where)
        tokens = {
            "input": event.input_tokens,
            "cached_input": event.cached_input_tokens,
            "output": event.output_tokens,
        }
        for kind, count in tokens.items():
            if count is not None:
                yield add("agent_router_tokens_total", count, model=model, kind=kind)
        if event.input_tokens is None and event.output_tokens is None:
            yield add("agent_router_dispatches_without_usage_total", model=model)
        if event.resolution in ("measured", "estimated"):
            yield add(
                "agent_router_cost_usd_total",
                event.counted_usd,
                model=model,
                basis=event.resolution,
            )
        elif event.resolution == "unresolved":
            yield add("agent_router_unresolved_usd_total", event.counted_usd, model=model)
        elif event.resolution == "subscription":
            yield add(
                "agent_router_subscription_dispatches_total", model=model, account=dispatch.account
            )
        yield add("agent_router_model_answered_total", model=model, answered=event.model_answered)
        quota = {"model": model, "account": dispatch.account}
        yield add("agent_router_quota_observations_total", 1, state=event.quota.state, **quota)
        # The gauge is what the last observation said. One that said nothing
        # takes it away: a number from before would read as the present.
        yield gauge("agent_router_quota_remaining", event.quota.remaining, **quota)
        yield gauge("agent_router_quota_known", int(event.quota.remaining is not None), **quota)
        yield gauge(
            "agent_router_quota_observed_timestamp_seconds", int(usage.at.timestamp()), **quota
        )
    elif event.kind == "charge_reconciled":
        assert event.charged.usd is not None
        yield add(
            "agent_router_cost_usd_total", event.charged.usd, model=event.model, basis="measured"
        )
        yield add(
            "agent_router_reconciled_usd_total",
            event.previously_usd,
            model=event.model,
            previous=event.previous,
        )
    elif event.kind == "charge_written_off":
        yield add(
            "agent_router_written_off_usd_total",
            event.usd,
            model=event.model,
            previous=event.previous,
        )
    elif event.kind == "ceiling_raised":
        yield add("agent_router_ceiling_raises_total")
    elif event.kind == "budget_restricted":
        yield add("agent_router_budget_restrictions_total")
    elif event.kind == "run_finished":
        yield add(
            "agent_router_runs_finished_total",
            mode=event.mode.value,
            status=event.status,
            gate=event.gate or "none",
            risk="none" if event.risk is None else event.risk.value,
            task_class=event.task_class or "none",
        )
        yield add("agent_router_run_duration_ms_sum", event.duration_ms, mode=event.mode.value)
        yield add("agent_router_run_duration_ms_count", mode=event.mode.value)
        for code in event.blockers:
            yield add("agent_router_run_blockers_total", code=code)
        findings = {
            "blocker": event.findings_blocker,
            "warning": event.findings_warning,
            "suggestion": event.findings_suggestion,
        }
        for severity, count in findings.items():
            yield add("agent_router_review_findings_total", count, severity=severity)
        yield add("agent_router_reviews_total", event.reviews, outcome="any")
        yield add(
            "agent_router_reviews_total",
            event.independent_approvals,
            outcome="independent_approval",
        )
        yield add("agent_router_checks_total", event.checks_passed, result="passed")
        yield add("agent_router_checks_total", event.checks_failed, result="failed")
        rework = {
            "retry": event.retries,
            "revision": event.revisions,
            "fallback": event.fallbacks,
        }
        for kind, count in rework.items():
            yield add("agent_router_rework_total", count, kind=kind)
    elif event.kind == "client_overhead":
        # What a client bundle says of itself. A part it did not report has no
        # sample of its own: unknown is not zero, and a measured zero is a
        # sample of zero. The three parts are a measurement of one release of
        # the bundle. A part this observation is silent about stays when it was
        # measured on the same release, so that partial observations add up,
        # and goes when it was measured on another one: after an upgrade the
        # old numbers are not the bundle's. A bundle that does not say which
        # release it is vouches for nothing but what it states now. The
        # release is in the log and beside the value, never in a label: a label
        # is forever.
        parts = {
            "installed": event.installed_context_tokens,
            "ordinary": event.ordinary_prompt_tokens,
            "routed": event.routed_prompt_tokens,
        }
        for basis in ("measured", "estimated"):
            for part, count in parts.items():
                yield gauge(
                    "agent_router_client_context_tokens",
                    # Of the other basis this observation says nothing at all.
                    count if basis == event.basis else None,
                    of=event.bundle_version,
                    part=part,
                    client=event.client,
                    basis=basis,
                )


def _escaped(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render(series: Iterable[tuple[str, Labels, Decimal]]) -> str:
    """Series in the Prometheus text format, for a scrape or the textfile collector.

    Sorted, so the same totals always read the same. A series whose name the
    router does not know is not written.
    """
    by_name: dict[str, list[tuple[Labels, Decimal]]] = {}
    for name, labels, value in series:
        if name in HELP:
            by_name.setdefault(name, []).append((labels, value))
    lines: list[str] = []
    for name in sorted(by_name):
        kind = "counter" if name.endswith(("_total", "_sum", "_count")) else "gauge"
        lines.append(f"# HELP {name} {HELP[name]}")
        lines.append(f"# TYPE {name} {kind}")
        for labels, value in sorted(by_name[name]):
            text = ",".join(f'{key}="{_escaped(item)}"' for key, item in labels)
            lines.append(f"{name}{{{text}}} {format(value.normalize(), 'f')}")
    return "\n".join(lines) + "\n" if lines else ""
