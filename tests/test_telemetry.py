"""What the usage log tells: metrics and reports, and nothing of the task itself."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conftest import ROOT
from pydantic import ValidationError
from test_budget import (
    ACCEPTED,
    ACME,
    FALLBACK,
    HELD,
    LIMITS,
    NOW,
    RUN,
    Bench,
    _measured,
    _metered,
    _usd,
    blocked,
    replay,
    total,
    undelivered,
)
from test_config import Installation, _install

from agent_router.budget import (
    BudgetError,
    Budgets,
    MemoryUsageStore,
    Scope,
    SqliteUsageStore,
    UsageStore,
)
from agent_router.budget.store import FORMAT, USAGE_FILE
from agent_router.cli import main
from agent_router.config import BINDINGS_FILE, TRUSTED_POLICY_FILE
from agent_router.contracts import harness
from agent_router.contracts.base import Cost
from agent_router.contracts.dispatch import DispatchTerms
from agent_router.contracts.registry import ModelRegistry
from agent_router.contracts.task import ClientInfo
from agent_router.contracts.telemetry import QuotaObservation, UsageEvent, release
from agent_router.telemetry import (
    HELP,
    by_model,
    by_task_class,
    render,
    runs,
    samples,
    ticket_summary,
)

JOURNEYS = dict(harness.journeys(ROOT))
REFUSED = harness.load_journey(ROOT, JOURNEYS["execute-blocked-paid-fallback"])
PLAN = harness.load_journey(ROOT, JOURNEYS["plan-only"])
#: A string that fits the form of a version and of a name, and is neither.
KEY = "sk-live-0123456789abcdef0123456789abcdef"
#: The labels a metric may have. Each is an enumeration of the contracts or a
#: name the operator gave. None is a version somebody reported about itself.
LABELS = {
    "tenant",
    "project",
    "mode",
    "status",
    "gate",
    "risk",
    "task_class",
    "code",
    "severity",
    "outcome",
    "result",
    "kind",
    "model",
    "manufacturer",
    "provider",
    "role",
    "pricing",
    "decision",
    "reason",
    "state",
    "error",
    "basis",
    "previous",
    "account",
    "answered",
    "client",
    "part",
}
MONEY = ("measured_usd", "estimated_usd", "unresolved_usd", "written_off_usd")


def _naming(registry: ModelRegistry, task_class: str) -> ModelRegistry:
    """The registry with one more kind of work among those its qualifications name."""
    document = registry.model_dump(mode="json", exclude_none=True)
    for entry in document["models"]:
        for qualification in entry["qualifications"]:
            if qualification.get("task_classes"):
                qualification["task_classes"] = [*qualification["task_classes"], task_class]
    return ModelRegistry.parse(document)


#: The fixtures' registry names one kind of work, ``docs``. This one names ``terraform`` too.
TERRAFORM = _naming(ACCEPTED.registry, "terraform")


@pytest.fixture
def told() -> UsageStore:
    """Four runs of one tenant: two accepted, one blocked, one plan."""
    store = MemoryUsageStore()
    replay(store, ACCEPTED, "terraform", registry=TERRAFORM)
    replay(store, FALLBACK, "docs")
    replay(store, REFUSED, "docs")
    replay(store, PLAN)
    return store


def _row(rows: list[dict[str, Any]], **where: str) -> dict[str, Any]:
    found = [row for row in rows if all(row[key] == value for key, value in where.items())]
    assert len(found) == 1, (where, rows)
    return found[0]


# --- metrics --------------------------------------------------------------------------------------


def test_metrics_are_the_prometheus_text_format(told: UsageStore) -> None:
    text = render(told.series(ACME))
    assert text.endswith("\n") and render(told.series(ACME)) == text
    sample = re.compile(
        r'^(agent_router_[a-z_]+)\{([a-z_]+="[^"]*"(,[a-z_]+="[^"]*")*)\} -?\d+(\.\d+)?$'
    )
    names: list[str] = []
    typed: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("# HELP "):
            name = line.split()[2]
            names.append(name)
            assert line == f"# HELP {name} {HELP[name]}"
        elif line.startswith("# TYPE "):
            _, _, name, kind = line.split()
            assert name == names[-1]
            typed[name] = kind
        else:
            match = sample.match(line)
            assert match is not None, line
            assert match.group(1) == names[-1], line
            keys = set(re.findall(r'([a-z_]+)="', match.group(2)))
            assert keys <= LABELS and {"tenant", "project"} <= keys, line
    assert names == sorted(names) and set(names) == set(typed)
    for name, kind in typed.items():
        counter = name.endswith(("_total", "_sum", "_count"))
        assert kind == ("counter" if counter else "gauge"), name

    scope = 'tenant="acme",project="infra"'
    finished = "agent_router_runs_finished_total"
    for line in (
        f'{finished}{{{scope},mode="execute",status="completed",gate="accepted",risk="low",'
        'task_class="docs"} 1',
        f'{finished}{{{scope},mode="execute",status="blocked",gate="none",risk="low",'
        'task_class="docs"} 1',
        f'{finished}{{{scope},mode="plan",status="completed",gate="none",risk="medium",'
        'task_class="none"} 1',
        f'agent_router_cost_usd_total{{{scope},model="kimi-coder",basis="measured"}} 0.0072',
        f'agent_router_run_blockers_total{{{scope},code="paid_fallback_consent"}} 1',
        f'agent_router_rework_total{{{scope},kind="fallback"}} 1',
        f'agent_router_dispatches_launched_total{{{scope},model="kimi-coder",'
        'role="implementer"} 1',
        f'agent_router_quota_known{{{scope},model="kimi-coder",account="acme-moonshot"}} 0',
    ):
        assert line in text, line


def test_every_sample_is_a_series_the_router_documents_and_labels_identify_nothing_else(
    told: UsageStore,
) -> None:
    """No series for a run, a ticket, a person or a path: those are a report's business."""
    events = told.events(ACME)
    ids = {event.run_id for event in events} | {"OPS-1240", "alice"}
    for event in events:
        for sample in samples(event):
            assert sample.name in HELP, sample.name
            assert {key for key, _ in sample.labels} <= LABELS, sample
            assert not {value for _, value in sample.labels} & ids, sample
    # A series the router does not know is not written, whoever put it into the store.
    assert render([("agent_router_made_up_total", (("tenant", "acme"),), Decimal(1))]) == ""
    assert render([]) == ""


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_a_quota_gauge_says_what_the_last_observation_said(kind: str, tmp_path: Path) -> None:
    """A number a runtime reported once is not the present after it stopped reporting."""
    path = tmp_path / USAGE_FILE
    store: UsageStore = MemoryUsageStore() if kind == "memory" else SqliteUsageStore(path)
    bench = Bench(store)
    where = {"model": "kimi-coder", "account": "acme-moonshot"}

    def observe(number: int, remaining: int | None) -> datetime:
        quota = (
            None if remaining is None else QuotaObservation(state="reported", remaining=remaining)
        )
        run = _metered(number, node=f"n{number}", cost=_measured("0.001"))
        moment = NOW + timedelta(minutes=number)
        bench.reserve(run)
        bench.budgets.settle(RUN, run, moment, quota=quota)
        return moment

    def said() -> tuple[Decimal | None, Decimal | None, Decimal | None]:
        return (
            total(store, "agent_router_quota_remaining", **where),
            total(store, "agent_router_quota_known", **where),
            total(store, "agent_router_quota_observed_timestamp_seconds", **where),
        )

    # Nobody said anything: no sample. Unknown is not zero and not unlimited.
    first = observe(1, None)
    assert said() == (None, 0, int(first.timestamp()))
    observe(2, 12)
    assert said()[:2] == (12, 1)
    # Silence after a number takes the number away, in the step that records the silence.
    silent = observe(3, None)
    assert said() == (None, 0, int(silent.timestamp()))
    assert "agent_router_quota_remaining" not in render(store.series(ACME))
    if kind == "sqlite":
        # Another process finds what the last one left: still unknown.
        store = SqliteUsageStore(path)
        assert said() == (None, 0, int(silent.timestamp()))
    # A reported zero is a sample of zero: exhausted is something a runtime said.
    observe(4, 0)
    assert said()[:2] == (0, 1)
    seen = "agent_router_quota_observations_total"
    assert (total(store, seen, state="unknown"), total(store, seen, state="reported")) == (2, 2)


def test_what_a_client_did_not_measure_has_no_sample() -> None:
    """Three numbers of a client bundle, each only when it was measured."""
    store = MemoryUsageStore()
    budgets = Budgets(store)
    claude = ClientInfo.parse(
        {"name": "claude-code", "version": "2.1.334", "bundle_version": "0.1.0"}
    )
    budgets.observe_client(
        "acme",
        "infra",
        claude,
        NOW,
        basis="measured",
        installed_context_tokens=1850,
        ordinary_prompt_tokens=0,
    )
    text = render(store.series(ACME))
    scope = 'tenant="acme",project="infra"'
    tokens = [line for line in text.splitlines() if line.startswith("agent_router_client_context")]
    # What the installed descriptions cost every prompt, and what the bundle adds
    # to a prompt that asks for nothing: a measured zero is a sample of zero.
    assert tokens == [
        f'agent_router_client_context_tokens{{{scope},part="installed",client="claude-code",'
        'basis="measured"} 1850',
        f'agent_router_client_context_tokens{{{scope},part="ordinary",client="claude-code",'
        'basis="measured"} 0',
    ]
    # What an activation adds was not measured here. It has no sample.
    assert 'part="routed"' not in text
    budgets.observe_client(
        "acme", "infra", claude, NOW, basis="estimated", routed_prompt_tokens=1380
    )
    assert 'part="routed",client="claude-code",basis="estimated"} 1380' in render(
        store.series(ACME)
    )
    with pytest.raises(ValidationError, match="at least one number"):
        budgets.observe_client("acme", "infra", claude, NOW, basis="measured")

    # The versions are in the log and not in the labels: a label is forever.
    events = store.events(ACME)
    assert [event.event.kind for event in events] == ["client_overhead", "client_overhead"]
    overhead = events[0].event
    assert overhead.kind == "client_overhead"
    assert (overhead.client_version, overhead.bundle_version) == ("2.1.334", "0.1.0")
    assert "2.1.334" not in render(store.series(ACME))
    # It belongs to no run, and no run's report counts it.
    assert {event.run_id for event in events} == {None}
    assert runs(events) == [] and by_model(events) == [] and by_task_class(events) == []


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_what_a_bundle_measured_is_not_carried_over_to_another_release(
    kind: str, tmp_path: Path
) -> None:
    """Three numbers of one release of the bundle. After an upgrade the old ones are gone."""
    path = tmp_path / USAGE_FILE
    store: UsageStore = MemoryUsageStore() if kind == "memory" else SqliteUsageStore(path)

    def bundle(release: str | None, client: str = "claude-code") -> ClientInfo:
        said = {"name": client, "version": "2.1.334"}
        return ClientInfo.parse(said if release is None else {**said, "bundle_version": release})

    def observe(client: ClientInfo, basis: str = "measured", **parts: int) -> None:
        nonlocal store
        Budgets(store).observe_client("acme", "infra", client, NOW, basis=basis, **parts)  # type: ignore[arg-type]
        if kind == "sqlite":
            store = SqliteUsageStore(path)  # what the next process finds

    def shown(client: str = "claude-code") -> dict[tuple[str, str], int]:
        return {
            (labels["part"], labels["basis"]): int(value)
            for name, said, value in store.series(ACME)
            if name == "agent_router_client_context_tokens"
            and (labels := dict(said))["client"] == client
        }

    observe(bundle("1.0"), installed_context_tokens=1850, ordinary_prompt_tokens=0)
    observe(bundle("1.0", "codex"), installed_context_tokens=900)
    # Observations of one release add up: a later one replaces only what it states.
    observe(bundle("1.0"), "estimated", routed_prompt_tokens=1380)
    observe(bundle("1.0"), routed_prompt_tokens=220)
    one = {("installed", "measured"): 1850, ("ordinary", "measured"): 0}
    assert shown() == {**one, ("routed", "estimated"): 1380, ("routed", "measured"): 220}

    # The bundle is upgraded and reports one number. Nothing of the old release
    # is shown beside it as if it were measured on the new one, on either basis.
    observe(bundle("2.0"), routed_prompt_tokens=200)
    assert shown() == {("routed", "measured"): 200}
    observe(bundle("2.0"), installed_context_tokens=1700)
    assert shown() == {("routed", "measured"): 200, ("installed", "measured"): 1700}
    # Another client's bundle is another bundle.
    assert shown("codex") == {("installed", "measured"): 900}

    # A bundle that does not say which release it is vouches for what it states
    # now and for nothing from before: two unknowns need not be the same one.
    observe(bundle(None), ordinary_prompt_tokens=0)
    assert shown() == {("ordinary", "measured"): 0}
    observe(bundle(None), installed_context_tokens=10)
    assert shown() == {("installed", "measured"): 10}
    # No release is ever a label, and the log keeps every observation as it came.
    text = render(store.series(ACME))
    assert "1.0" not in text and "2.0" not in text and "2.1.334" not in text
    said = [event.event.bundle_version for event in store.events(ACME)]  # type: ignore[union-attr]
    assert said == ["1.0", "1.0", "1.0", "1.0", "2.0", "2.0", None, None]


# --- reports --------------------------------------------------------------------------------------


def test_models_are_compared_within_a_kind_of_work(told: UsageStore) -> None:
    rows = [row.as_dict() for row in by_model(told.histories(ACME))]
    assert [(row["model"], row["task_class"]) for row in rows] == sorted(
        (row["model"], row["task_class"]) for row in rows
    )
    dispatched = sum(
        len(journey.result.agent_runs) for journey in (ACCEPTED, FALLBACK, REFUSED, PLAN)
    )
    assert sum(row["dispatches"] for row in rows) == dispatched

    kimi = _row(rows, model="kimi-coder", task_class="docs")
    assert (kimi["dispatches"], kimi["succeeded"], kimi["fallbacks_to"]) == (1, 1, 1)
    assert [kimi[column] for column in MONEY] == ["0.0072", "0", "0", "0"]
    # It wrote in one run, an accepted task, and that task cost what it cost.
    written = kimi["runs_written"]
    assert (written["runs"], written["accepted"], written["blocked"]) == (1, 1, 0)
    assert written["of_accepted_tasks"]["measured_usd"] == "0.0072"

    codex = _row(rows, model="gpt-codex", task_class="docs")
    # Two runs tried it for the text and it ran out of quota in both. One fell
    # back, the other was not allowed to. A subscription has no price per use.
    assert (codex["dispatches"], codex["failed"], codex["fallbacks_from"]) == (2, 2, 1)
    assert (codex["subscription_dispatches"], codex["measured_usd"]) == (2, "0")
    assert codex["dispatches_without_usage"] == 2
    # The runs it wrote in: one accepted task and one blocked run, with why,
    # what the runs took and what the accepted one cost. Those are the runs'
    # numbers, beside the model's own above.
    written = codex["runs_written"]
    assert (written["runs"], written["accepted"], written["blocked"]) == (2, 1, 1)
    assert (written["escalations"], written["blockers"]) == (1, {"paid_fallback_consent": 1})
    assert (written["measured_usd"], written["of_accepted_tasks"]["measured_usd"]) == (
        "0.0072",
        "0.0072",
    )
    assert {"findings_blocker", "checks_failed", "human_approval_required"} <= written.keys()

    terraform = _row(rows, model="gpt-codex", task_class="terraform")
    assert (terraform["dispatches"], terraform["succeeded"], terraform["retries"]) == (3, 3, 0)
    assert (terraform["runs_written"]["runs"], terraform["runs_written"]["accepted"]) == (1, 1)
    # The plan run was never classified. Its work is not counted under a class it did not have.
    assert {row["task_class"] for row in rows} == {"docs", "terraform", "unclassified"}


def test_kinds_of_work_are_compared_by_how_they_went(told: UsageStore) -> None:
    rows = [row.as_dict() for row in by_task_class(told.histories(ACME))]
    docs = _row(rows, task_class="docs", risk="low")
    assert (docs["runs"], docs["completed"], docs["blocked"], docs["open"]) == (2, 1, 1, 0)
    assert (docs["accepted"], docs["accepted_undelivered"]) == (1, 0)
    assert (docs["rework"], docs["escalations"]) == (1, 1)
    assert docs["blockers"] == {"paid_fallback_consent": 1}
    # Cost of everything that was tried, and of the accepted tasks.
    assert (docs["measured_usd"], docs["of_accepted_tasks"]["measured_usd"]) == ("0.0072", "0.0072")

    terraform = _row(rows, task_class="terraform")
    assert (terraform["runs"], terraform["accepted"], terraform["rework"]) == (1, 1, 0)
    assert terraform["risk"] == ACCEPTED.result.risk.effective.risk.value  # type: ignore[union-attr]
    assert terraform["checks_failed"] == 0 and terraform["findings_blocker"] == 0
    # A plan that completed is completed. No gate decided about it and it is no accepted task.
    plan = _row(rows, task_class="unclassified")
    assert (plan["runs"], plan["completed"], plan["accepted"], plan["blocked"]) == (1, 1, 0, 0)


def test_a_kind_of_work_is_a_name_the_registry_knows() -> None:
    """A classifier's word for the work is a model's. It is a label only as the operator's name."""
    store = MemoryUsageStore()
    replay(store, ACCEPTED, "terraform")
    replay(store, FALLBACK, "rotate-the-acme-root-key")
    replay(store, REFUSED, "docs")
    events = store.events(ACME)
    classes: dict[str, int] = {}
    for row in by_task_class(events):
        classes[row.task_class] = classes.get(row.task_class, 0) + row.outcomes.runs
    assert classes == {"docs": 1, "unclassified": 2}
    shown = "".join(event.canonical_json() for event in events) + render(store.series(ACME))
    assert "terraform" not in shown and "rotate-the-acme-root-key" not in shown


def test_an_accepted_task_is_a_patch_that_was_accepted_and_handed_over() -> None:
    """The gate's decision is about the patch. Whether the person got it is the run's status."""
    store = MemoryUsageStore()
    delivered = replay(store, FALLBACK, "docs")
    stuck = replay(store, ACCEPTED, "docs", result=undelivered())
    told = {run.run_id: run for run in runs(store.histories(ACME))}
    assert (told[stuck].status, told[stuck].gate) == ("blocked", "accepted")
    assert (told[stuck].accepted, told[stuck].undelivered) == (False, True)
    assert (told[delivered].accepted, told[delivered].undelivered) == (True, False)

    summary = ticket_summary(store.events(ACME), "OPS-1240")
    assert [run.run_id for run in summary.runs] == [stuck]
    outcomes = summary.outcomes.as_dict()
    assert (outcomes["accepted"], outcomes["accepted_undelivered"], outcomes["blocked"]) == (
        0,
        1,
        1,
    )
    assert outcomes["blockers"] == {"uncertain_external_action": 1}
    # Nothing was handed over, so nothing here is the cost of an accepted task.
    assert outcomes["of_accepted_tasks"]["subscription_dispatches"] == 0
    assert outcomes["subscription_dispatches"] == len(ACCEPTED.result.agent_runs)
    assert (
        "blocked, patch accepted by the gate, not handed over (uncertain_external_action)"
        in summary.text()
    )
    # The writer of both runs: one accepted task, one patch that was not handed over.
    codex = _row(
        [row.as_dict() for row in by_model(store.histories(ACME))],
        model="gpt-codex",
        task_class="docs",
    )["runs_written"]
    assert (codex["runs"], codex["accepted"], codex["accepted_undelivered"]) == (2, 1, 1)
    assert codex["of_accepted_tasks"]["measured_usd"] == "0.0072"


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_a_report_is_of_whole_runs_chosen_by_when_they_were_accepted(
    kind: str, tmp_path: Path
) -> None:
    """A slice of events by time is not a smaller report. It is a wrong one."""
    store: UsageStore = (
        MemoryUsageStore() if kind == "memory" else SqliteUsageStore(tmp_path / USAGE_FILE)
    )
    minute, hour = timedelta(minutes=1), timedelta(hours=1)
    # Accepted at ten, a dispatch that was rate limited, ended five minutes
    # later. Its bill came two hours after that.
    bench = Bench(store)
    limited = _metered(1, state="failed", error="rate_limited")
    bench.reserve(limited)
    bench.settle(limited)
    bench.finish()
    charged = Cost(basis="measured", usd=_usd("0.0031"))
    bench.budgets.reconcile(RUN, limited.agent_run_id, charged, NOW + 2 * hour)
    Budgets(store).observe_client(
        "acme",
        "infra",
        ClientInfo.parse({"name": "codex", "version": "0.172.0"}),
        NOW + 3 * hour,
        basis="measured",
        installed_context_tokens=412,
    )
    everything = store.events(ACME)
    assert len(everything) == 7

    def report(**window: datetime) -> list[dict[str, Any]]:
        return [row.as_dict() for row in by_task_class(store.histories(ACME, **window))]

    # The run is in the period it was accepted in, whole, with what came later.
    for window in ({}, {"since": NOW}, {"since": NOW, "until": NOW + minute}):
        assert [e for e in store.histories(ACME, **window) if e.run_id] == everything[:6]
        (row,) = report(**window)
        assert (row["runs"], row["blocked"], row["open"]) == (1, 1, 0)
        assert [row[column] for column in MONEY] == ["0.0031", "0", "0", "0"]
    # A period that holds only its end, or only its bill, holds no run: not an
    # accepted task that cost nothing, and not a bill without the hold it replaces.
    for window in (
        {"since": NOW + minute},
        {"since": NOW + hour},
        {"until": NOW},
        {"since": NOW + 3 * minute, "until": NOW + 10 * minute},
    ):
        assert [e for e in store.histories(ACME, **window) if e.run_id] == []
        assert report(**window) == []
    # What was known at a moment: before the bill the hold is open, before the end the run is.
    (row,) = report(as_of=NOW + hour)
    assert (row["blocked"], row["unresolved_usd"], row["measured_usd"]) == (1, str(HELD), "0")
    (row,) = report(as_of=NOW + minute)
    assert (row["open"], row["blocked"], row["unresolved_usd"]) == (1, 0, str(HELD))
    # No way of cutting gives a negative balance.
    moments = [None, NOW, NOW + minute, NOW + hour, NOW + 3 * hour]
    for since in moments:
        for until in moments:
            for as_of in moments:
                events = store.histories(ACME, since=since, until=until, as_of=as_of)
                rows = [row.as_dict() for row in by_task_class(events)]
                rows += [row.as_dict() for row in by_model(events)]
                assert all(Decimal(row[column]) >= 0 for row in rows for column in MONEY)
    # An event of no run is chosen by its own time. The raw log is by event time throughout.
    assert store.histories(ACME, since=NOW + hour) == everything[6:]
    assert [e.event.kind for e in store.events(ACME, since=NOW + hour)] == [
        "charge_reconciled",
        "client_overhead",
    ]


def test_a_ticket_summary_says_what_was_done_and_nothing_the_ticket_says(told: UsageStore) -> None:
    summary = ticket_summary(told.events(ACME), "OPS-1240")
    assert [run.run_id for run in summary.runs] == [ACCEPTED.identity.run_id]
    text = summary.text()
    assert text.splitlines()[0] == "Router runs for OPS-1240: 1"
    assert "completed, patch accepted by the gate and handed over" in text
    assert "11 dispatches" in text and "subscription dispatches (no price per use)" in text
    document = summary.as_dict()
    assert document["total"]["accepted"] == 1  # type: ignore[index]
    json.dumps(document)
    # A ticket nobody ran anything for has an empty summary, not somebody else's runs.
    assert ticket_summary(told.events(ACME), "OPS-9999").runs == []
    assert ACCEPTED.request.task.text is not None
    assert ACCEPTED.request.task.text not in text + json.dumps(document)
    # The summary repeats the key it was asked for. What is not a key is refused and not repeated.
    for wrong in ("ops-1240", "OPS-1240 and what the customer said", KEY, ""):
        with pytest.raises(ValueError, match="^a ticket is named by its Jira key$"):
            ticket_summary(told.events(ACME), wrong)


# --- nothing of the task --------------------------------------------------------------------------


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _prose(journey: harness.Journey) -> set[str]:
    """Everything a person or a model wrote in a run's documents, and where the run worked."""
    documents = (journey.request, journey.context, journey.result)
    written = {
        text
        for document in documents
        for text in _strings(document.model_dump(mode="json"))
        if " " in text.strip() and len(text) > 12
    }
    return written | {journey.identity.workspace.root, journey.request.workspace.cwd}


def test_the_log_the_metrics_and_the_reports_hold_nothing_a_person_or_a_model_wrote(
    told: UsageStore,
) -> None:
    events = told.events(ACME)
    shown = "\n".join(
        [
            *(event.canonical_json() for event in events),
            render(told.series(ACME)),
            json.dumps([row.as_dict() for row in by_model(events)]),
            json.dumps([row.as_dict() for row in by_task_class(events)]),
            json.dumps([row.as_dict() for row in runs(events)]),
            ticket_summary(events, "OPS-1240").text(),
        ]
    )
    prose = set().union(*(_prose(journey) for journey in (ACCEPTED, FALLBACK, REFUSED, PLAN)))
    # The request texts, the context that was read, findings, blocker and error messages.
    assert len(prose) > 30
    assert ACCEPTED.request.task.text in prose
    assert REFUSED.result.blockers[0].message in prose
    for text in prose:
        assert text not in shown, text
    # The names of a plan's steps are the planner's words, and are not there either.
    nodes = {run.node for journey in (ACCEPTED, FALLBACK) for run in journey.result.agent_runs}
    assert {"inspect-network", "fix-typo"} <= nodes
    for node in nodes - {"plan", "review", "classify"}:
        assert node not in shown, node
    # What identifies the work is there: the ticket and the run, for those who may read them.
    assert '"ticket":"OPS-1240"' in shown and ACCEPTED.identity.run_id in shown


def _free_text(schema: Any, path: str = "") -> Iterator[str]:
    """Where a JSON Schema allows a string that is neither enumerated nor of a fixed form.

    An amount is a number, or a string that is read as one: the string beside
    a number in an ``anyOf`` is that form and not a place for text.
    """
    if isinstance(schema, dict):
        fixed = {"enum", "const", "pattern", "format"} & schema.keys()
        if schema.get("type") == "string" and not fixed:
            yield path
        for key, item in schema.items():
            if key == "anyOf" and {"type": "string"} in item and _number(item):
                item = [option for option in item if option != {"type": "string"}]
            yield from _free_text(item, f"{path}/{key}")
    elif isinstance(schema, list):
        for position, item in enumerate(schema):
            yield from _free_text(item, f"{path}/{position}")


def _number(options: list[dict[str, Any]]) -> bool:
    return any(option.get("type") == "number" for option in options)


def _leaves(value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    """Where a document holds a string."""
    if isinstance(value, str):
        yield path
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, (*path, key))
    elif isinstance(value, list):
        for position, item in enumerate(value):
            yield from _leaves(item, (*path, position))


def _with(document: Any, path: tuple[Any, ...], text: str) -> Any:
    document = json.loads(json.dumps(document))
    holder = document
    for key in path[:-1]:
        holder = holder[key]
    holder[path[-1]] = text
    return document


def _schema() -> dict[str, Any]:
    document: dict[str, Any] = json.loads((ROOT / "schemas/v1/UsageEvent.schema.json").read_text())
    return document


def _examples() -> list[Path]:
    return sorted((ROOT / "fixtures/v1/valid/UsageEvent").glob("*.json"))


def test_an_event_has_no_field_that_could_hold_text() -> None:
    """Redaction that depends on nobody ever passing a secret is no redaction.

    Every string of an event is an identifier of a fixed form, an enumeration,
    a timestamp or an amount, and no object takes a field the contract does not
    name. So a prompt, a finding or a key has no place in the log to end up in.
    """
    schema = _schema()
    assert list(_free_text(schema)) == []
    objects = [schema, *schema["$defs"].values()]
    assert all(
        definition.get("additionalProperties") is False
        for definition in objects
        if definition.get("type") == "object"
    )
    # The same from the other side: in every example, at every place that
    # holds a string, a sentence with a key in it is refused.
    text = f"Rotate the key {KEY} before the deploy."
    examples = _examples()
    kinds = {json.loads(example.read_text())["event"]["kind"] for example in examples}
    assert len(examples) >= 21 and len(kinds) == 13
    places = 0
    for example in examples:
        document = json.loads(example.read_text())
        for path in _leaves(document):
            places += 1
            with pytest.raises(ValueError):
                UsageEvent.parse(_with(document, path, text))
    assert places > 250
    # And at the places no example fills.
    document = json.loads((examples[0].parent / "dispatch-settled-measured.json").read_text())
    for place in ("error", "model_answered", "runtime_version", "note", "node"):
        with pytest.raises(ValueError):
            UsageEvent.parse({**document, "event": {**document["event"], place: text}})


#: Every place of an event where a name somebody chose fits, with who chose it.
#: Each is written in a document only the operator or the project's maintainers
#: write, and the router copies it from there. A new place of this kind fails
#: the test below until its origin is written down here and in ADR 0010.
NAMED_BY = {
    "UsageEvent.tenant": "trusted policy",
    "UsageEvent.project": "trusted policy (a grant)",
    "RunAccepted.principal": "bindings and trusted policy: the verified caller",
    "CeilingRaised.principal": "the run's owner, as above",
    "ChargeWrittenOff.principal": "bindings: the operator who closed the amount",
    "DispatchRef.model": "registry",
    "DispatchRef.manufacturer": "registry",
    "DispatchRef.provider": "registry",
    "DispatchRef.runtime_adapter": "registry",
    "DispatchRef.account": "registry (an alias, never a credential)",
    "DispatchRefused.model": "registry",
    "DispatchLaunched.model": "registry",
    "AnswerRejected.model": "registry",
    "ChargeReconciled.model": "registry",
    "ChargeWrittenOff.model": "registry",
    "ModelCost.model": "registry",
    "DispatchReserved.replaces": "registry",
    "DispatchReserved.task_class": "registry (a qualification's task class)",
    "RunFinished.task_class": "registry (a qualification's task class)",
    "Pins.router": "the router's own release",
    "Pins.registry": "registry",
    "Pins.trusted_policy": "trusted policy",
    "Pins.project_config": "the project's configuration at the pinned revision",
    "Pins.project_policy": "the project's policy at the pinned revision",
    "Governing.policy_version": "trusted policy and project policy",
    "Governing.registry_version": "registry",
    "Governing.registry_in_force": "registry",
    "BudgetRestricted.policy_version": "trusted policy and project policy",
}
#: Strings that are no identifier of the router's and fit the form of a name or a version.
PROBES = (KEY, "AKIAIOSFODNN7EXAMPLE", "acme-payroll-layoffs-q4", f"v1/{KEY}")


def _patterns(node: Any) -> Iterator[str]:
    """The patterns of the strings inside one property, without following references."""
    if isinstance(node, dict):
        if node.get("type") == "string" and "pattern" in node:
            yield node["pattern"]
        for item in node.values():
            yield from _patterns(item)
    elif isinstance(node, list):
        for item in node:
            yield from _patterns(item)


def test_every_name_in_an_event_has_a_known_origin() -> None:
    """An identifier is text too. Each place that takes a chosen name says who chose it."""
    schema = _schema()
    definitions = {"UsageEvent": schema, **schema["$defs"]}
    named = {
        f"{owner}.{name}"
        for owner, definition in definitions.items()
        for name, described in definition.get("properties", {}).items()
        if any(re.fullmatch(pattern, probe) for pattern in _patterns(described) for probe in PROBES)
    }
    assert named == set(NAMED_BY)
    # Everything else with a form is made by the router or is a number in
    # disguise: an id, a Jira key, a release number. None of them fits a probe.
    for probe in PROBES:
        assert release(probe) is None
    # In the examples, a probe is refused everywhere but at the places above.
    taken: set[str] = set()
    for example in _examples():
        document = json.loads(example.read_text())
        for path in _leaves(document):
            try:
                UsageEvent.parse(_with(document, path, KEY))
            except ValueError:
                continue
            taken.add(str(path[-1] if isinstance(path[-1], str) else path[-2]))
    assert taken <= {name.split(".")[1] for name in NAMED_BY}, taken


def test_what_somebody_says_about_itself_is_not_written_down_as_it_came() -> None:
    """A client, a runtime and a model each get to say things. None of it is a name here."""
    store = MemoryUsageStore()
    budgets = Budgets(store)
    client = ClientInfo.parse({"name": "codex", "version": KEY, "bundle_version": KEY})
    pins = FALLBACK.identity.config_versions.model_copy(update={"client_bundle": KEY})
    identity = FALLBACK.identity.model_copy(update={"config_versions": pins})
    policy = FALLBACK.policy()
    terms = DispatchTerms(policy, FALLBACK.registry)
    said = FALLBACK.request.model_copy(update={"client": client})
    budgets.open(identity, said, policy, FALLBACK.registry, NOW)
    run = _metered(1, cost=_measured("0.004"))
    budgets.reserve(RUN, run, terms, NOW, **LIMITS, task_class=KEY)
    # A model that is replaced is a model of the registry. A reason is one of the router's codes.
    with pytest.raises(BudgetError, match="replaces a model of the run's registry"):
        budgets.reserve(
            RUN, _metered(2, node="b"), terms, NOW, **LIMITS, decision="fallback", replaces=KEY
        )
    with pytest.raises(ValidationError):
        budgets.reserve(RUN, _metered(3, node="c"), terms, NOW, **LIMITS, reasons=(KEY,))  # type: ignore[arg-type]
    budgets.launch(RUN, run.agent_run_id, NOW)
    budgets.settle(RUN, run, NOW, runtime_version=KEY)
    budgets.finish(identity, blocked([run]), FALLBACK.registry, NOW, task_class=KEY)
    budgets.observe_client("acme", "infra", client, NOW, basis="estimated", routed_prompt_tokens=9)

    events = store.events(ACME)
    assert [event.event.kind for event in events] == [
        "run_accepted",
        "dispatch_reserved",
        "dispatch_launched",
        "dispatch_settled",
        "run_finished",
        "client_overhead",
    ]
    accepted = events[0].event
    assert accepted.kind == "run_accepted"
    assert (accepted.client, accepted.client_version, accepted.bundle_version) == (
        "codex",
        None,
        None,
    )
    assert accepted.versions.client_bundle is None
    shown = "\n".join(
        [
            *(event.canonical_json() for event in events),
            render(store.series(ACME)),
            json.dumps([row.as_dict() for row in by_model(events)]),
            json.dumps([row.as_dict() for row in by_task_class(events)]),
            json.dumps([row.as_dict() for row in runs(events)]),
        ]
    )
    assert "sk-" not in shown


# --- who may read what ----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_a_reader_sees_its_own_tenant_and_the_projects_it_was_given(
    kind: str, tmp_path: Path
) -> None:
    store: UsageStore = (
        MemoryUsageStore() if kind == "memory" else SqliteUsageStore(tmp_path / USAGE_FILE)
    )
    ours = replay(store, FALLBACK, "docs")
    theirs = replay(store, ACCEPTED, "docs", tenant="globex")
    globex = Scope("globex")
    assert {event.run_id for event in store.events(ACME)} == {ours}
    assert {event.run_id for event in store.events(globex)} == {theirs}
    for scope, tenant in ((ACME, "acme"), (globex, "globex")):
        text = render(store.series(scope))
        assert f'tenant="{tenant}"' in text
        assert not re.search(rf'tenant="(?!{tenant}")', text)
        assert {event.tenant for event in store.histories(scope)} == {tenant}
    # Reports are made from what a reader was given, so they are scoped as the log is.
    assert [run.run_id for run in runs(store.histories(ACME))] == [ours]
    assert ticket_summary(store.events(ACME), "OPS-1240").runs == []
    assert [run.run_id for run in ticket_summary(store.events(globex), "OPS-1240").runs] == [theirs]
    # Asking for another tenant's run by its id gives nothing, not a refusal that confirms it.
    assert store.events(ACME, run_id=theirs) == []
    # A project the reader was not given is not shown, in the log or in the totals.
    elsewhere = Scope("acme", frozenset({"website"}))
    assert store.events(elsewhere) == [] and store.series(elsewhere) == []
    assert store.histories(elsewhere) == []
    assert store.events(Scope("acme", frozenset({"infra"}))) == store.events(ACME)


# --- the command line -----------------------------------------------------------------------------


@pytest.fixture
def gateway(tmp_path: Path) -> Installation:
    installation = _install(tmp_path / "gateway", "gateway.yaml", "alice")
    installation.state.mkdir(mode=0o700)
    return installation


def _usage(
    capsys: pytest.CaptureFixture[str], installation: Installation, *arguments: str
) -> tuple[int, str, str]:
    code = main(["usage", *arguments, "--dir", str(installation.directory)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_the_command_line_reads_what_this_installation_recorded(
    gateway: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    # Nothing was recorded yet: that is an empty answer, and reading makes no store.
    assert _usage(capsys, gateway, "metrics") == (0, "", "")
    assert _usage(capsys, gateway, "report") == (0, "no usage recorded\n", "")
    assert not (gateway.state / USAGE_FILE).exists()

    store = SqliteUsageStore(gateway.state / USAGE_FILE)
    now = datetime.now(UTC)
    old = now - timedelta(days=40)
    forgotten = replay(store, ACCEPTED, "terraform", at=old, registry=TERRAFORM)
    kept = replay(store, FALLBACK, "docs", at=now - timedelta(hours=2))
    blocked = replay(store, REFUSED, "docs", at=now - timedelta(hours=1))
    foreign = replay(store, PLAN, tenant="globex", at=old)
    infra = Scope("acme", frozenset({"infra"}))

    code, metrics, _ = _usage(capsys, gateway, "metrics")
    assert code == 0 and metrics == render(store.series(infra))
    assert 'tenant="globex"' not in metrics

    # By model, as JSON: every row whole, with the runs the model wrote in.
    code, out, _ = _usage(capsys, gateway, "report", "--json")
    rows = json.loads(out)
    assert code == 0 and rows == [row.as_dict() for row in by_model(store.histories(infra))]
    written = _row(rows, model="gpt-codex", task_class="docs")["runs_written"]
    assert (written["runs"], written["accepted"], written["blocked"]) == (2, 1, 1)
    assert (written["escalations"], written["blockers"]) == (1, {"paid_fallback_consent": 1})
    assert written["of_accepted_tasks"]["measured_usd"] == "0.0072"
    assert {"findings_blocker", "checks_failed", "human_approval_required"} <= written.keys()
    # The table picks numbers out of the same rows.
    code, out, _ = _usage(capsys, gateway, "report")
    header, *lines = out.splitlines()
    assert code == 0 and len(lines) == len(rows)
    for heading in ("runs written", "blocked", "failed checks", "accepted tasks: measured USD"):
        assert heading in header
    codex = next(line.split() for line in lines if line.split()[:2] == ["gpt-codex", "docs"])
    assert codex[-10:-7] == ["2", "1", "1"] and codex[-2:] == ["0.0072", "0"]

    code, out, _ = _usage(capsys, gateway, "report", "--by", "task-class")
    lines = out.splitlines()
    assert code == 0 and lines[0].startswith("task class") and len(lines) == 3
    assert lines[1].split()[:4] == ["docs", "low", "2", "1"]

    def by_class(*window: str) -> list[dict[str, Any]]:
        code, out, _ = _usage(capsys, gateway, "report", "--by", "task-class", "--json", *window)
        assert code == 0
        listed: list[dict[str, Any]] = json.loads(out)
        return listed

    # A period is of the runs accepted in it. One that holds only the end of
    # the accepted run does not show it as an accepted task that cost nothing.
    recent = by_class("--since", (now - timedelta(days=1)).isoformat())
    assert [(row["task_class"], row["runs"], row["accepted"]) for row in recent] == [("docs", 2, 1)]
    (late,) = by_class("--since", (now - timedelta(minutes=100)).isoformat())
    assert (late["runs"], late["accepted"], late["blocked"]) == (1, 0, 1)
    assert late["of_accepted_tasks"]["measured_usd"] == late["measured_usd"] == "0"
    # What was known earlier: the accepted run was still open then, with what it had spent.
    early = _row(by_class("--as-of", (now - timedelta(minutes=110)).isoformat()), task_class="docs")
    assert (early["runs"], early["open"], early["accepted"]) == (1, 1, 0)
    assert early["measured_usd"] == "0.0072"

    code, out, _ = _usage(capsys, gateway, "ticket", "OPS-1240")
    assert code == 0 and out.splitlines()[0] == "Router runs for OPS-1240: 1"
    code, out, _ = _usage(capsys, gateway, "ticket", "OPS-1240", "--json")
    assert code == 0 and json.loads(out)["runs"][0]["run_id"] == forgotten
    # What is not a Jira key is not repeated: it could be anything.
    code, out, err = _usage(capsys, gateway, "ticket", f"OPS-1240 {KEY}")
    assert (code, out, err) == (1, "", "FAIL a ticket is named by its Jira key\n")

    code, out, _ = _usage(capsys, gateway, "log", "--run", kept)
    logged = [UsageEvent.parse(line) for line in out.splitlines()]
    assert code == 0 and logged == store.events(infra, run_id=kept)
    # Another tenant's run in the same file is not this installation's to show.
    assert _usage(capsys, gateway, "log", "--run", foreign) == (0, "", "")
    code, out, _ = _usage(capsys, gateway, "log")
    assert code == 0 and foreign not in out and "globex" not in out

    # A project can narrow what is read and cannot widen it.
    code, out, err = _usage(capsys, gateway, "metrics", "--project", "website")
    assert (code, out) == (1, "") and "not granted" in err
    code, out, _ = _usage(capsys, gateway, "metrics", "--project", "infra")
    assert code == 0 and out == metrics

    # Forgetting old runs removes their records and leaves the totals. It is
    # bound to the caller's scope like reading is: the other tenant's run of
    # the same age stays.
    theirs = store.events(Scope("globex"))
    code, out, _ = _usage(capsys, gateway, "prune", "--older-than-days", "30")
    assert code == 0 and out.startswith("removed ") and " event(s) of 1 run(s) " in out
    assert {event.run_id for event in store.events(infra)} == {kept, blocked}
    assert store.events(Scope("globex")) == theirs and store.account(foreign) is not None
    assert _usage(capsys, gateway, "metrics") == (0, metrics, "")
    assert _usage(capsys, gateway, "ticket", "OPS-1240")[1].splitlines()[0].endswith(": 0")


def test_the_log_is_read_by_when_what_it_records_happened_on_the_command_line(
    gateway: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    """``usage log --time occurred``: an answer turned down at NOW + 1 minute and logged two
    days on is in a window of the day it was decided, not of the day it was logged. Without
    the option the window is of when each event was written."""
    from test_budget import _recorded_late

    _recorded_late(SqliteUsageStore(gateway.state / USAGE_FILE))
    day = ["--since", NOW.isoformat(), "--until", (NOW + timedelta(days=1)).isoformat()]

    def kinds(*arguments: str) -> list[str]:
        code, out, err = _usage(capsys, gateway, "log", *day, *arguments)
        assert (code, err) == (0, "")
        return [json.loads(line)["event"]["kind"] for line in out.splitlines()]

    occurred = kinds("--time", "occurred")
    assert "answer_rejected" in occurred and "run_finished" in occurred
    assert "answer_rejected" not in kinds() and kinds() == kinds("--time", "written")
    # A bound before the year 1000 is before every event.
    every = _usage(capsys, gateway, "log")[1]
    early = ("log", "--since", "0999-01-01", "--time", "occurred")
    assert _usage(capsys, gateway, *early) == (0, every, "")


def test_the_operators_write_off_that_waited_for_the_store_is_dated_when_it_was_made(
    gateway: Installation, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write-off that waits for another writer (a locked database) is dated once the store is
    its own, not when the command began: a snapshot of a moment that passed while it waited
    stays as it was (ADR 0029)."""
    import threading

    from agent_router import cli

    path = gateway.state / USAGE_FILE
    store = SqliteUsageStore(path)
    old = datetime.now(UTC) - timedelta(days=40)
    budgets = Budgets(store)
    policy = FALLBACK.policy()
    budgets.open(FALLBACK.identity, FALLBACK.request, policy, FALLBACK.registry, old)
    lost = _metered(1, state="failed", error="timeout")
    budgets.reserve(RUN, lost, DispatchTerms(policy, FALLBACK.registry), old, **LIMITS)
    budgets.launch(RUN, lost.agent_run_id, old)
    budgets.settle(RUN, lost, old)
    budgets.finish(FALLBACK.identity, blocked([lost]), FALLBACK.registry, old)
    held, release = threading.Event(), threading.Event()
    released: list[datetime] = []

    def holding() -> None:
        with SqliteUsageStore(path)._writing():
            held.set()
            release.wait(30)
            released.append(datetime.now(UTC))

    holder = threading.Thread(target=holding)
    opened = cli._usage

    def and_then_held(args: Any) -> Any:
        """The store is opened; then another writer takes it, and lets it go a second on."""
        found = opened(args)
        holder.start()
        assert held.wait(30)
        threading.Timer(1.0, release.set).start()
        return found

    monkeypatch.setattr(cli, "_usage", and_then_held)
    code, out, _ = _usage(capsys, gateway, "write-off", "--older-than-days", "30")
    holder.join(30)
    assert code == 0 and out.startswith("wrote off 1 open amount(s) of 1 run(s) ")
    written = store.events(Scope("acme", frozenset({"infra"})), run_id=RUN)[-1]
    assert written.event.kind == "charge_written_off" and written.at >= released[0]


def test_the_command_line_keeps_open_money_until_the_operator_closes_it(
    gateway: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    store = SqliteUsageStore(gateway.state / USAGE_FILE)
    old = datetime.now(UTC) - timedelta(days=40)
    budgets = Budgets(store)
    policy = FALLBACK.policy()
    budgets.open(FALLBACK.identity, FALLBACK.request, policy, FALLBACK.registry, old)
    lost = _metered(1, state="failed", error="timeout")
    budgets.reserve(RUN, lost, DispatchTerms(policy, FALLBACK.registry), old, **LIMITS)
    budgets.launch(RUN, lost.agent_run_id, old)
    budgets.settle(RUN, lost, old)
    budgets.finish(FALLBACK.identity, blocked([lost]), FALLBACK.registry, old)
    infra = Scope("acme", frozenset({"infra"}))

    # Old enough to forget, and a bill for it may still come.
    code, out, _ = _usage(capsys, gateway, "prune", "--older-than-days", "30")
    assert code == 0 and out.startswith("removed 0 event(s) of 0 run(s) ")
    assert "kept 1 ended run(s) with an amount still open" in out and "write-off" in out
    assert store.account(RUN) is not None

    # Closing it is a decision somebody makes, by name.
    code, out, _ = _usage(capsys, gateway, "write-off", "--older-than-days", "30")
    assert code == 0 and out.startswith("wrote off 1 open amount(s) of 1 run(s) ")
    written = store.events(infra, run_id=RUN)[-1].event
    assert written.kind == "charge_written_off"
    assert (written.principal, written.previous, written.usd) == ("alice", "unresolved", HELD)
    code, out, _ = _usage(capsys, gateway, "write-off", "--older-than-days", "30")
    assert code == 0 and out.startswith("wrote off 0 open amount(s) of 0 run(s) ")

    code, out, _ = _usage(capsys, gateway, "prune", "--older-than-days", "30")
    assert code == 0 and out.startswith("removed 6 event(s) of 1 run(s) ") and "kept" not in out
    assert store.account(RUN) is None
    # The totals say what happened to the money: held, then closed without a charge.
    metrics = _usage(capsys, gateway, "metrics")[1]
    scope = 'tenant="acme",project="infra"'
    for name in ("unresolved_usd_total", "written_off_usd_total"):
        assert f'agent_router_{name}{{{scope},model="kimi-coder"' in metrics
    assert total(store, "agent_router_written_off_usd_total", infra, previous="unresolved") == HELD


def test_the_command_line_serves_one_person_and_what_that_person_is_granted(
    gateway: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    store = SqliteUsageStore(gateway.state / USAGE_FILE)
    old = datetime.now(UTC) - timedelta(days=40)
    ours = replay(store, FALLBACK, "docs", at=old)
    theirs = replay(store, PLAN, project="website", at=old)

    # The operator grants another project of the tenant to somebody else.
    def granted(policy: dict[str, Any]) -> None:
        grant = json.loads(json.dumps(policy["grants"][0]))
        policy["grants"].append({**grant, "project": "website", "principals": ["bob"]})

    gateway.rewrite(TRUSTED_POLICY_FILE, granted)
    code, metrics, _ = _usage(capsys, gateway, "metrics")
    assert code == 0 and 'project="infra"' in metrics and 'project="website"' not in metrics
    code, out, err = _usage(capsys, gateway, "log", "--project", "website")
    assert (code, out) == (1, "") and "not granted to the caller" in err
    assert _usage(capsys, gateway, "log", "--run", theirs) == (0, "", "")
    # Nor is it this caller's to forget.
    code, out, _ = _usage(capsys, gateway, "prune", "--older-than-days", "30")
    assert code == 0 and " event(s) of 1 run(s) " in out
    assert store.account(ours) is None and store.account(theirs) is not None

    # Bindings that serve two people: nothing here can tell which of them asks.
    def shared(bindings: dict[str, Any]) -> None:
        bindings["identities"].append(
            {
                "principal": "bob",
                "tenant": "acme",
                "credential": "file:/etc/agent-router/bob-submit.token",
            }
        )
        bindings["accounts"] = [
            account
            for account in bindings["accounts"]
            if not account["credential"].startswith("native:")
        ]

    gateway.rewrite(BINDINGS_FILE, shared)
    before = store.events(Scope("acme"))
    for command in (
        ("metrics",),
        ("report",),
        ("log",),
        ("ticket", "OPS-1240"),
        ("prune", "--older-than-days", "1"),
        ("write-off", "--older-than-days", "1"),
    ):
        code, out, err = _usage(capsys, gateway, *command)
        assert (code, out) == (1, ""), command
        assert err.startswith("FAIL these bindings serve 2 principals"), err
    assert store.events(Scope("acme")) == before


def test_the_command_line_refuses_a_store_that_is_not_the_routers(
    gateway: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    SqliteUsageStore(gateway.state / USAGE_FILE)
    for mode in (0o666, 0o644):
        (gateway.state / USAGE_FILE).chmod(mode)
        code, out, err = _usage(capsys, gateway, "metrics")
        assert (code, out) == (1, "") and err.startswith("FAIL the usage store is ")
    (gateway.state / USAGE_FILE).chmod(0o600)
    # A file another release wrote is not read as this one's, and the person is told what to do.
    db = sqlite3.connect(gateway.state / USAGE_FILE)
    db.execute(f"PRAGMA user_version = {FORMAT + 1}")
    db.close()
    for command in (["metrics"], ["report"], ["prune", "--older-than-days", "30"]):
        code, out, err = _usage(capsys, gateway, *command)
        assert (code, out) == (1, ""), command
        assert err.startswith(f"FAIL the usage store is of format {FORMAT + 1} ") and (
            "open it with the release that wrote it" in err
        )
    db = sqlite3.connect(gateway.state / USAGE_FILE)
    db.execute(f"PRAGMA user_version = {FORMAT}")
    db.close()
    # A configuration that does not load says so, and nothing is read.
    gateway.rewrite("registry.yaml", lambda registry: registry.update(version=""))
    code, out, _ = _usage(capsys, gateway, "report")
    assert code == 1 and "configuration refused" in out
