"""Per-run budgets: a place before every paid dispatch, and an exact account after it."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from conftest import ROOT
from pydantic import ValidationError

from agent_router.budget import (
    Account,
    BudgetError,
    BudgetRefused,
    Budgets,
    MemoryUsageStore,
    NoAccount,
    Pruned,
    Reservation,
    Scope,
    SqliteUsageStore,
    UsageStore,
    UsageStoreError,
    estimate,
    priced,
)
from agent_router.budget.account import attempts
from agent_router.budget.account import finished as finished_record
from agent_router.budget.sqlite_file import State, states
from agent_router.budget.store import APPLICATION, FORMAT, USAGE_FILE
from agent_router.contracts import (
    Candidate,
    Principal,
    TaskResult,
    TrustedPolicy,
    decide,
    harness,
    restricted,
)
from agent_router.contracts.api import RunState
from agent_router.contracts.base import Cost, Mode, text_digest
from agent_router.contracts.dispatch import DispatchTerms
from agent_router.contracts.identity import RunIdentity
from agent_router.contracts.lifecycle import Caller, Grant, GrantedWorkspace, ReferenceStore
from agent_router.contracts.registry import CostModel, ModelRegistry
from agent_router.contracts.result import Answer, CostSummary, RejectedAnswer
from agent_router.contracts.run import AgentRun
from agent_router.contracts.task import BudgetHint, ClientInfo
from agent_router.contracts.telemetry import (
    MAX_DISPATCH_TOKENS,
    AnswerRejected,
    Governing,
    QuotaObservation,
    UsageEvent,
)
from agent_router.telemetry import report
from agent_router.telemetry.metrics import Sample

JOURNEYS = dict(harness.journeys(ROOT))
ACCEPTED = harness.load_journey(ROOT, JOURNEYS["execute-accepted"])
FALLBACK = harness.load_journey(ROOT, JOURNEYS["execute-accepted-paid-fallback"])
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
ACME = Scope("acme")
RUN = FALLBACK.identity.run_id
OWNER = FALLBACK.identity.principal
#: The limits every synthetic dispatch runs under, and what a metered one can cost then.
LIMITS = {"input_tokens": 20000, "output_tokens": 4000}
HELD = Decimal("0.022")
#: The digests an account keeps of the bench's run with one paid dispatch, since ``FORMAT`` 3
#: (format 4 added the ledger's tables and changed no digest):
#: of the identity, of what was authorized, of the settled record and of the result.
GOLDEN = (
    "sha256:8eb65d51c690befb02e8f8c8f40a32e1868d44ac0c7205569a834974f808f479",
    "sha256:c4b849d497d818c91d11d28f8075a60e2042b051f5a147dfedf4eff51342577f",
    "sha256:13074ec66ed0bbda1acf46589810c9e0983ce6a62ea25c9897f00e2f54b54c34",
    "sha256:3622cfc57f3d188dc34cb2a1418eac7ba8feb017335bd2d9e64d5291f4d858b1",
)


def _usd(amount: str) -> Decimal:
    return Decimal(amount)


def _metered(
    number: int,
    node: str = "fix-typo",
    *,
    attempt: int = 1,
    state: str = "succeeded",
    cost: dict[str, Any] | None = None,
    error: str | None = None,
    started: bool = True,
    ran: bool = True,
    tokens: int | None = None,
    role: str = "implementer",
    products: bool | None = None,
) -> AgentRun:
    """A dispatch of the metered model of the fixtures, as a runtime would report it.

    ``ran=False`` is the record of a dispatch nothing is known to have happened
    to: no start, no usage, no model that answered, no work product.
    ``products`` keeps or drops the diff the template recorded, whatever else
    the record says.
    """
    template = next(r for r in FALLBACK.result.agent_runs if r.model.registry_id == "kimi-coder")
    document = template.model_dump(mode="json", exclude_none=True)
    document.pop("fallback_of", None)
    document.update(
        agent_run_id=f"arun_{number:032x}",
        node=node,
        attempt=attempt,
        state=state,
        role=role,
        mcp_profile="reviewer" if role == "reviewer" else "worker",
        usage={"cost": cost or {"basis": "unknown"}},
    )
    if role == "reviewer":
        document["workspace"] = {**document["workspace"], "kind": "snapshot", "writable": False}
    if state == "succeeded" and cost is not None:
        document["usage"].update(input_tokens=9000, output_tokens=700)
    if tokens is not None:
        document["usage"]["output_tokens"] = tokens
    if error is not None:
        document["error"] = {"code": error, "message": "synthetic", "retryable": False}
    if not (started and ran):
        document.pop("started_at", None)
    if not ran:
        del document["usage"]
        document["model"].pop("actual_model", None)
    assert document["artifacts"], "the template dispatch recorded a diff"
    if not (ran if products is None else products):
        del document["artifacts"]
    return AgentRun.parse(document)


def _engine(run: AgentRun, name: str) -> AgentRun:
    """The same dispatch record, asking for another engine and answered by it."""
    binding = run.model.model_copy(update={"requested_model": name, "actual_model": name})
    return run.model_copy(update={"model": binding})


def _of(model: str, number: int, node: str) -> AgentRun:
    """A dispatch of another model of the registry, on a node of its own."""
    entry = FALLBACK.registry.get(model)
    assert entry is not None
    document = _metered(number, node).model_dump(mode="json", exclude_none=True)
    document["model"] = {
        "registry_id": model,
        "manufacturer": entry.manufacturer,
        "runtime_adapter": entry.runtime_adapter,
        "requested_model": entry.model,
    }
    return AgentRun.parse(document)


def _measured(amount: str) -> dict[str, Any]:
    return {"basis": "measured", "usd": amount}


def _registry(version: str, cost: dict[str, Any]) -> ModelRegistry:
    """The registry of the fixtures as the operator could reload it: another price for one model."""
    document = FALLBACK.registry.model_dump(mode="json", exclude_none=True)
    document["version"] = version
    for entry in document["models"]:
        if entry["id"] == "kimi-coder":
            entry["cost"] = cost
    return ModelRegistry.parse(document)


def undelivered() -> TaskResult:
    """The accepted run again, with a merge request nobody knows the outcome of.

    The gate accepted the patch and the branch was pushed. The run is blocked.
    """
    document = ACCEPTED.result.model_dump(mode="json", exclude_none=True)
    document["status"] = "blocked"
    document["blockers"] = [
        {"code": "uncertain_external_action", "message": "The merge request may or may not exist."}
    ]
    del document["patch"]["merge_request_url"]
    for action in document["external_actions"]:
        if action["key"] == "open-merge-request":
            action["state"] = "uncertain"
    return TaskResult.parse(document)


def blocked(
    runs: Sequence[AgentRun],
    *,
    run_id: str = RUN,
    project: str | None = None,
    mode: str = "execute",
) -> TaskResult:
    """The result of a run that ended blocked, with these dispatches and nothing else to show."""
    return TaskResult.parse(
        {
            "contract_version": "1",
            "run_id": run_id,
            "project": project or FALLBACK.identity.project,
            "mode": mode,
            "status": "blocked",
            "blockers": [{"code": "budget_exhausted", "message": "synthetic"}],
            "agent_runs": [run.model_dump(mode="json", exclude_none=True) for run in runs],
            "cost": CostSummary.of(runs).model_dump(mode="json", exclude_none=True),
            "deployed": False,
            "finished_at": (NOW + timedelta(minutes=5)).isoformat(),
        }
    )


def replay(
    store: UsageStore,
    journey: harness.Journey,
    task_class: str | None = None,
    *,
    at: datetime = NOW,
    tenant: str | None = None,
    project: str | None = None,
    quota: QuotaObservation | None = None,
    registry: ModelRegistry | None = None,
    result: TaskResult | None = None,
) -> str:
    """Record a journey's run as the router would have: a place for every dispatch, then its end."""
    budgets = Budgets(store)
    identity, policy = journey.identity, journey.policy()
    result = result or journey.result
    registry = registry or journey.registry
    if tenant is not None:
        principal = identity.principal.model_copy(update={"tenant": tenant})
        identity = identity.model_copy(update={"principal": principal})
        policy = policy.model_copy(update={"tenant": tenant})
    if project is not None:
        identity = identity.model_copy(update={"project": project})
        policy = policy.model_copy(update={"project": project})
        result = result.model_copy(update={"project": project})
    terms = DispatchTerms(policy=policy, registry=registry)
    budgets.open(identity, journey.request, policy, registry, at)
    seen: dict[str, AgentRun] = {}
    for run in result.agent_runs:
        before = seen.get(run.node)
        replaced = before is not None and before.model.registry_id != run.model.registry_id
        reservation = budgets.reserve(
            identity.run_id,
            run,
            terms,
            at,
            **LIMITS,
            required=run.role.value == "reviewer",
            decision="fallback" if replaced else "initial" if before is None else "retry",
            replaces=before.model.registry_id if before is not None and replaced else None,
            task_class=task_class,
        )
        assert (reservation.outcome, reservation.hold.state) == ("new", "open")
        budgets.launch(identity.run_id, run.agent_run_id, at)
        budgets.settle(identity.run_id, run, at + timedelta(minutes=1), quota=quota)
        seen[run.node] = run
    budgets.finish(identity, result, registry, at + timedelta(minutes=30), task_class=task_class)
    return identity.run_id


def total(store: UsageStore, name: str, scope: Scope = ACME, **labels: str) -> Decimal | None:
    """The sum of a metric's series with these labels, or ``None`` when there is no sample."""
    found = [
        value
        for series, said, value in store.series(scope)
        if series == name and labels.items() <= dict(said).items()
    ]
    return sum(found, Decimal(0)) if found else None


class Bench:
    """One run of the fallback journey with its account, on a store."""

    def __init__(self, store: UsageStore, ceiling: str | None = None) -> None:
        self.store = store
        self.budgets = Budgets(store)
        self.journey = FALLBACK
        self.policy = FALLBACK.policy()
        self.terms = DispatchTerms(policy=self.policy, registry=FALLBACK.registry)
        request = FALLBACK.request
        if ceiling is not None:
            hint = BudgetHint(max_cost_usd=_usd(ceiling))
            request = request.model_copy(update={"budget": hint})
        self.request = request
        # The run was accepted for this request: its identity says so.
        self.identity = FALLBACK.identity.model_copy(
            update={"request_fingerprint": request.fingerprint()}
        )
        #: Every dispatch as it was first settled: what the run's result names.
        self.records: dict[str, AgentRun] = {}
        self.account = self.budgets.open(
            self.identity, request, self.policy, FALLBACK.registry, NOW
        )

    def reserve(
        self,
        run: AgentRun,
        *,
        terms: DispatchTerms | None = None,
        launch: bool = True,
        **options: Any,
    ) -> Reservation:
        """Give a dispatch its place and, as the router does next, record its launch."""
        reservation = self.budgets.reserve(
            RUN, run, terms or self.terms, NOW, **{**LIMITS, **options}
        )
        if launch and reservation.outcome == "new":
            self.budgets.launch(RUN, run.agent_run_id, NOW)
        return reservation

    def settle(self, run: AgentRun, **options: Any) -> Account:
        account = self.budgets.settle(RUN, run, NOW, **options)
        self.records.setdefault(run.agent_run_id, run)
        return account

    def result(self) -> TaskResult:
        """The run's result: blocked, with the dispatches that were settled."""
        return blocked(list(self.records.values()))

    def finish(self, after: timedelta = timedelta(minutes=5)) -> UsageEvent:
        return self.budgets.finish(self.identity, self.result(), FALLBACK.registry, NOW + after)

    def events(self) -> list[UsageEvent]:
        return self.store.events(ACME, run_id=RUN)

    def kinds(self) -> list[str]:
        return [event.event.kind for event in self.events()]


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> UsageStore:
    if request.param == "memory":
        return MemoryUsageStore()
    return SqliteUsageStore(tmp_path / USAGE_FILE)


# --- the price of a dispatch ---------------------------------------------------------------------


def test_an_estimate_is_an_upper_bound_from_the_limits_a_dispatch_runs_under() -> None:
    registry = FALLBACK.registry
    kimi, codex, gemini = (registry.get(name) for name in ("kimi-coder", "gpt-codex", "gemini-cli"))
    assert kimi is not None and codex is not None and gemini is not None
    assert estimate(kimi.cost, **LIMITS) == HELD
    # Rounded up, never down: a fraction of a micro-dollar is a micro-dollar.
    assert estimate(kimi.cost, 1, 0) == _usd("0.000001")
    # A subscription has no price per use. An unknown price is not a price of zero.
    assert estimate(codex.cost, **LIMITS) == 0
    assert estimate(gemini.cost, **LIMITS) is None
    with pytest.raises(BudgetError, match="not negative"):
        estimate(kimi.cost, -1, 0)

    # A registry may price cached input above plain input. Whatever the runtime
    # caches, the dispatch cannot cost more than the estimate.
    odd = CostModel.parse(
        {
            "kind": "metered",
            "input_usd_per_mtok": "1",
            "cached_input_usd_per_mtok": "2",
            "output_usd_per_mtok": "2",
        }
    )
    assert estimate(odd, 1000, 0) == _usd("0.002")

    # Two registries are asked after a reload, and the worse word of the two counts.
    both = priced([kimi.cost, odd])
    assert (both.input_usd_per_mtok, both.cached_input_usd_per_mtok, both.output_usd_per_mtok) == (
        1,
        2,
        _usd("2.50"),
    )
    assert priced([codex.cost, kimi.cost]) == kimi.cost
    assert priced([codex.cost]).kind == "subscription"
    assert priced([kimi.cost, gemini.cost]).kind == "unknown"
    with pytest.raises(BudgetError, match="priced by a registry"):
        priced([])


def test_a_quote_no_ceiling_could_hold_is_refused_and_says_how_much(store: UsageStore) -> None:
    """Every quote the router can make is an amount a refusal can state."""
    bench = Bench(store, ceiling="1")

    def at(rate: str) -> DispatchTerms:
        cost = {"kind": "metered", "input_usd_per_mtok": rate, "output_usd_per_mtok": rate}
        return DispatchTerms(bench.policy, FALLBACK.registry, in_force=_registry("2026.12.2", cost))

    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_metered(1), terms=at("500000"), input_tokens=2_000_000, output_tokens=0)
    assert (refused.value.reason, refused.value.needed) == ("ceiling", Decimal(1_000_000))
    event = bench.events()[-1].event
    assert event.kind == "dispatch_refused" and event.needed_usd == Decimal(1_000_000)
    # The most a dispatch can be allowed, at the highest rate a registry can state.
    most = {"input_tokens": MAX_DISPATCH_TOKENS, "output_tokens": MAX_DISPATCH_TOKENS}
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_metered(2, node="b"), terms=at("999999.999999"), **most)
    assert refused.value.needed == _usd("1999999999.998")
    assert bench.events()[-1].event.needed_usd == _usd("1999999999.998")
    # No dispatch runs under more than that. It is a mistake, not a price.
    for limits in ({"input_tokens": MAX_DISPATCH_TOKENS + 1}, {"output_tokens": 10**12}):
        with pytest.raises(BudgetError, match="token limits are at most"):
            bench.reserve(_metered(3, node="c"), **{**LIMITS, **limits})
    assert bench.kinds() == ["run_accepted", "dispatch_refused", "dispatch_refused"]
    assert bench.budgets.account(RUN).holds == ()


# --- one run, reconciled --------------------------------------------------------------------------


@pytest.mark.parametrize("journey", [ACCEPTED, FALLBACK], ids=["workers-and-review", "fallback"])
def test_a_run_is_reconciled_across_workers_retries_and_review(
    store: UsageStore, journey: harness.Journey
) -> None:
    """Every dispatch of a recorded run gets its place and its settlement, and the sums agree."""
    identity, result, policy = journey.identity, journey.result, journey.policy()
    replay(store, journey)
    account = Budgets(store).account(identity.run_id)
    stated = journey.request.budget
    assert account.ceiling_usd == min(
        policy.budget.max_cost_usd,
        stated.max_cost_usd if stated else policy.budget.max_cost_usd,
    )
    events = store.events(ACME, run_id=identity.run_id)
    finished = events[-1].event
    assert finished.kind == "run_finished"

    measured = result.cost.measured.usd or Decimal(0)
    assert (account.committed, account.unresolved, account.running) == (measured, 0, 0)
    assert not account.outstanding
    assert finished.cost == result.cost
    assert (finished.counted_usd, finished.status, finished.gate) == (
        measured,
        "completed",
        "accepted",
    )
    assert (finished.retries, finished.revisions, finished.fallbacks) == attempts(result)
    dispatches = len(result.agent_runs)
    assert Counter(event.event.kind for event in events) == {
        "run_accepted": 1,
        "dispatch_reserved": dispatches,
        "dispatch_launched": dispatches,
        "dispatch_settled": dispatches,
        "run_finished": 1,
    }
    subscriptions = sum(hold.state == "subscription" for hold in account.holds)
    assert subscriptions == sum(
        hold.terms.dispatch.pricing == "subscription" for hold in account.holds
    )
    # A split run's review is required whatever the policy asks at its risk (ADR 0022).
    assert result.risk is not None
    split = result.is_split()
    assert finished.review_required is (result.risk.effective.requires_independent_review or split)
    effective = result.risk.effective.model_copy(update={"requires_independent_review": False})
    unasked = result.model_copy(
        update={"risk": result.risk.model_copy(update={"effective": effective})}
    )
    assert finished_record(identity, unasked, account, None).review_required is split


def test_a_step_that_is_repeated_changes_nothing(store: UsageStore) -> None:
    """After a crash the router asks again. The account answers as it did, and says so."""
    bench = Bench(store)
    later = NOW + timedelta(hours=1)
    again = Budgets(store).open(
        FALLBACK.identity, FALLBACK.request, bench.policy, FALLBACK.registry, later
    )
    assert again == bench.account and again.admitted.at == NOW
    run = _metered(1, state="failed", error="timeout")
    first, second = bench.reserve(run), bench.reserve(run)
    assert (first.outcome, second.outcome) == ("new", "replay")
    assert first.hold.held_usd == HELD and bench.budgets.account(RUN).committed == HELD
    launched = bench.budgets.launch(RUN, run.agent_run_id, NOW)
    assert launched == bench.budgets.account(RUN)
    assert bench.settle(run) == bench.settle(run)
    # The receipt of a dispatch is not taken back: it ended once, with one record.
    with pytest.raises(BudgetError, match="settled with another record"):
        bench.settle(_metered(1, state="failed", error="rate_limited"))
    # A dispatch that was settled is not dispatched again on the strength of its old place.
    assert bench.reserve(run).outcome == "ended"
    recorded = ["run_accepted", "dispatch_reserved", "dispatch_launched", "dispatch_settled"]
    assert bench.kinds() == recorded

    # A bill that is reported twice is one bill. Another amount for it is a mistake.
    charged = Cost(basis="measured", usd=_usd("0.0031"))
    once = bench.budgets.reconcile(RUN, run.agent_run_id, charged, NOW)
    assert bench.budgets.reconcile(RUN, run.agent_run_id, charged, NOW) == once
    with pytest.raises(BudgetError, match="another charge was recorded"):
        bench.budgets.reconcile(
            RUN, run.agent_run_id, Cost(basis="measured", usd=_usd("0.0032")), NOW
        )
    assert bench.kinds() == [*recorded, "charge_reconciled"]
    assert total(store, "agent_router_cost_usd_total", basis="measured") == _usd("0.0031")
    with pytest.raises(BudgetError, match="no place in this run's budget"):
        bench.settle(_metered(2))


def test_a_place_is_given_to_one_dispatch_under_terms_that_do_not_change(
    store: UsageStore,
) -> None:
    """What was held was held for one dispatch, at one price, under its limits."""
    bench = Bench(store)
    run = _metered(1, cost=_measured("0.004"))
    first = bench.reserve(run)
    terms = first.hold.terms
    assert (terms.input_tokens, terms.output_tokens, first.hold.held_usd) == (20000, 4000, HELD)
    assert (terms.input_usd_per_mtok, terms.output_usd_per_mtok) == (_usd("0.60"), _usd("2.50"))
    recorded = bench.kinds()

    # Twice the limits under the same id would be twice the spending on one hold.
    for change in (
        {"input_tokens": 40000, "output_tokens": 8000},
        {"required": True},
        {"decision": "retry"},
    ):
        with pytest.raises(BudgetError, match="under other terms"):
            bench.reserve(run, **change)
    # The same id for another dispatch, or for this one at another price.
    for other in (
        _metered(1, node="other-node"),
        _metered(1, attempt=2),
        _metered(1, role="reviewer"),
    ):
        with pytest.raises(BudgetError, match="under other terms"):
            bench.reserve(other)
    dearer = _registry(
        "2026.12.2",
        {"kind": "metered", "input_usd_per_mtok": "1.20", "output_usd_per_mtok": "2.50"},
    )
    with pytest.raises(BudgetError, match="under other terms"):
        bench.reserve(run, terms=DispatchTerms(bench.policy, FALLBACK.registry, in_force=dearer))
    assert bench.kinds() == recorded and bench.budgets.account(RUN).committed == HELD

    # A registry id stands for the engine the registry names. Asking for another
    # one under it is refused: for this place, and for a place of its own.
    for other in (_engine(run, "another-engine"), _engine(_metered(5, node="next"), "another")):
        with pytest.raises(BudgetError, match="another model than the registry names"):
            bench.reserve(other)
    assert bench.kinds() == recorded and bench.budgets.account(RUN).committed == HELD

    # A dispatch belongs to the run it names.
    foreign = run.model_copy(update={"run_id": "run_000000000000000000000000000000ff"})
    for step in (bench.reserve, bench.settle):
        with pytest.raises(BudgetError, match="of another run"):
            step(foreign)
    # The record that settles a place is of the dispatch the place was given to.
    # Everything that was authorized counts, the requested engine with it: a
    # charge is not put on a model's name for work another engine did.
    lineage = run.lineage.model_copy(update={"depth": run.lineage.depth + 1})
    for other in (
        _metered(1, node="other-node"),
        _metered(1, attempt=2),
        _metered(1, role="reviewer"),
        _of("gemini-cli", 1, "fix-typo"),
        _engine(run, "another-engine"),
        run.model_copy(update={"lineage": lineage}),
        run.model_copy(update={"fallback_of": "arun_000000000000000000000000000000aa"}),
    ):
        with pytest.raises(BudgetError, match="not of the dispatch the place was given to"):
            bench.settle(other)
    assert bench.kinds() == recorded

    bench.settle(run)
    reserved, settled = (bench.events()[at].event for at in (1, -1))
    assert reserved.kind == "dispatch_reserved" and settled.kind == "dispatch_settled"
    # What the log says about the dispatch is what was fixed when it got its place.
    assert settled.dispatch == reserved.dispatch == terms.dispatch


# --- what is not known is not zero ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "error"),
    [
        ("failed", "rate_limited"),
        ("failed", "timeout"),
        ("cancelled", "cancelled"),
        ("uncertain", "interrupted"),
    ],
)
def test_missing_usage_keeps_its_hold_until_the_charge_is_known(
    store: UsageStore, state: str, error: str
) -> None:
    """Whether the provider charged for a dispatch that ended badly is exactly what is not known."""
    bench = Bench(store)
    run = _metered(1, state=state, error=error)
    bench.reserve(run)
    account = bench.settle(run)
    assert (account.committed, account.unresolved) == (HELD, HELD)
    settled = bench.events()[-1].event
    assert settled.kind == "dispatch_settled"
    assert (settled.resolution, settled.reported.basis, settled.counted_usd) == (
        "unresolved",
        "unknown",
        HELD,
    )
    assert (settled.input_tokens, settled.output_tokens) == (None, None)

    # A guess does not take the hold's place. The bill does, whatever it says.
    guess = Cost(basis="estimated", usd=_usd("0.001"))
    with pytest.raises(BudgetError, match="a measured amount"):
        bench.budgets.reconcile(RUN, run.agent_run_id, guess, NOW)
    charged = Cost(basis="measured", usd=_usd("0.0031"))
    account = bench.budgets.reconcile(RUN, run.agent_run_id, charged, NOW)
    assert (account.committed, account.unresolved) == (_usd("0.0031"), 0)


def test_a_hold_is_given_back_only_when_the_dispatch_was_never_launched(
    store: UsageStore,
) -> None:
    """Giving money back needs proof that nothing ran. A record that shows nothing is no proof."""
    bench = Bench(store)
    never = _metered(1, node="a", state="cancelled", error="cancelled", ran=False)
    assert bench.reserve(never, launch=False).outcome == "new"
    account = bench.settle(never)
    hold = account.hold(never.agent_run_id)
    assert hold is not None and account.committed == 0
    assert (hold.state, hold.counted_usd, hold.launched) == ("released", 0, False)
    released = bench.events()[-1].event
    assert released.kind == "dispatch_settled"
    assert (released.resolution, released.launched) == ("released", False)

    # No start time, and a hundred tokens somebody reported: it ran.
    traced = _metered(2, node="b", state="cancelled", error="cancelled", started=False, tokens=100)
    bench.reserve(traced, launch=False)
    # Recorded as launched and then cancelled. The runtime's record shows nothing at all.
    silent = _metered(3, node="c", state="cancelled", error="cancelled", ran=False)
    bench.reserve(silent)
    # Never launched as far as the account knows, and it did not end as cancelled.
    failed = _metered(4, node="d", state="failed", error="timeout", ran=False)
    bench.reserve(failed, launch=False)
    # No launch, no start, no usage, no model that answered, and a diff: nothing
    # produces a work product without running.
    produced = _metered(5, node="e", state="cancelled", error="cancelled", ran=False, products=True)
    assert produced.artifacts and produced.usage is None and produced.started_at is None
    bench.reserve(produced, launch=False)
    for run in (traced, silent, failed, produced):
        hold = bench.settle(run).hold(run.agent_run_id)
        assert hold is not None and (hold.state, hold.counted_usd) == ("unresolved", HELD), run
    assert bench.events()[-1].event.artifacts == 1
    assert never.artifacts == () and released.artifacts == 0
    account = bench.budgets.account(RUN)
    assert (account.committed, account.unresolved) == (4 * HELD, 4 * HELD)
    assert total(store, "agent_router_dispatches_launched_total") == 1

    # The mark is made before the runtime is started, never added to a dispatch that ended.
    with pytest.raises(BudgetError, match="has ended is not launched"):
        bench.budgets.launch(RUN, never.agent_run_id, NOW)
    with pytest.raises(BudgetError, match="no place in this run's budget"):
        bench.budgets.launch(RUN, _metered(9).agent_run_id, NOW)


def test_a_charge_above_its_hold_is_recorded_as_it_is(store: UsageStore) -> None:
    """The ceiling is hard for what the account decides. A provider's bill is not its to decide."""
    bench = Bench(store, ceiling="0.03")
    run = _metered(1, cost=_measured("0.05"))
    bench.reserve(run)
    account = bench.settle(run)
    assert (account.committed, account.free) == (_usd("0.05"), _usd("-0.02"))
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_metered(2, node="next"))
    assert (refused.value.reason, refused.value.needed) == ("ceiling", HELD)
    # Work that holds no money asks for none: a review under a subscription still runs.
    review = bench.reserve(_of("claude-sonnet", 3, "review"), required=True)
    assert (review.outcome, review.hold.held_usd) == ("new", 0)
    assert bench.kinds()[-3:] == ["dispatch_refused", "dispatch_reserved", "dispatch_launched"]


# --- rate limits and partial failures ------------------------------------------------------------


def test_a_rate_limit_and_a_partial_failure_leave_the_account_exact(store: UsageStore) -> None:
    """Three workers at once: one succeeds, one is rate limited, one never starts; one retry."""
    bench = Bench(store)
    done = _metered(1, node="a", cost=_measured("0.0072"))
    limited = _metered(2, node="b", state="failed", error="rate_limited")
    never = _metered(3, node="c", state="cancelled", error="cancelled", ran=False)
    bench.reserve(done)
    bench.reserve(limited)
    bench.reserve(never, launch=False)
    account = bench.budgets.account(RUN)
    assert (account.running, account.committed) == (3, 3 * HELD)
    for run in (never, limited, done):
        bench.settle(run)
    retry = _metered(4, node="b", attempt=2, cost={"basis": "estimated", "usd": "0.0065"})
    bench.reserve(retry, decision="retry")
    account = bench.settle(retry)
    assert account.running == 0
    # Measured, estimated and held for the unknown, each as what it is.
    assert account.committed == _usd("0.0072") + _usd("0.0065") + HELD
    assert account.unresolved == HELD
    assert sorted(hold.state for hold in account.holds) == [
        "estimated",
        "measured",
        "released",
        "unresolved",
    ]


# --- when the money runs out ---------------------------------------------------------------------


def test_an_exhausted_budget_blocks_further_paid_work_until_its_owner_raises_it(
    store: UsageStore,
) -> None:
    bench = Bench(store, ceiling="0.05")
    assert (bench.account.ceiling_usd, bench.account.policy_ceiling_usd) == (_usd("0.05"), 20)
    bench.reserve(_metered(1, node="a"))
    bench.reserve(_metered(2, node="b"))
    third = _metered(3, node="c")
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(third)
    refusal = refused.value
    assert (refusal.reason, refusal.needed, refusal.waits) == ("ceiling", HELD, False)
    blocker = refusal.blocker()
    assert blocker.code == "budget_exhausted"
    assert blocker.message == (
        "budget (ceiling): ceiling 0.05 USD, counted 0.044 USD, kept for required steps 0 USD"
    )
    recorded = bench.events()[-1].event
    assert recorded.kind == "dispatch_refused"
    assert (recorded.reason, recorded.needed_usd, recorded.committed_usd) == (
        "ceiling",
        HELD,
        _usd("0.044"),
    )
    # A subscription has no price per use: it is not refused for money.
    haiku = next(r for r in FALLBACK.result.agent_runs if r.model.registry_id == "claude-haiku")
    assert bench.reserve(haiku).hold.held_usd == 0

    # More money is the owner's word, inside what the operator allows. The owner
    # is a person of a tenant: the same name elsewhere is somebody else.
    for who, amount, why in (
        (Principal(id="bob", tenant="acme", auth="local_process"), "0.10", "only the person"),
        (OWNER.model_copy(update={"tenant": "globex"}), "0.10", "only the person"),
        (OWNER, "0.05", "a higher amount"),
        (OWNER, "20.01", "the operator's to raise"),
    ):
        with pytest.raises(BudgetError, match=why):
            bench.budgets.raise_ceiling(RUN, who, _usd(amount), NOW)
    raised = bench.budgets.raise_ceiling(RUN, OWNER, _usd("0.10"), NOW)
    assert (raised.ceiling_usd, raised.stated_usd) == (_usd("0.10"), _usd("0.10"))
    assert bench.reserve(third).hold.held_usd == HELD
    assert bench.kinds()[-3:] == ["ceiling_raised", "dispatch_reserved", "dispatch_launched"]


def test_a_model_without_a_price_is_not_dispatched_on_a_budget(store: UsageStore) -> None:
    """Nothing to hold means nothing to bound the spending by."""
    bench = Bench(store)
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_of("gemini-cli", 1, "a"))
    assert (refused.value.reason, refused.value.needed) == ("unpriced", None)

    # A price the operator's registry of the moment no longer knows is unknown too.
    unknown = DispatchTerms(
        bench.policy, FALLBACK.registry, in_force=_registry("2026.12.2", {"kind": "unknown"})
    )
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_metered(2, node="b"), terms=unknown)
    assert refused.value.reason == "unpriced"

    # It is the same answer whatever else is in the way, and it is recorded.
    for number in range(3, 7):
        bench.reserve(_metered(number, node=f"n{number}"))
    assert bench.budgets.account(RUN).running == bench.policy.budget.max_parallel
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_of("gemini-cli", 7, "g"))
    assert (refused.value.reason, refused.value.waits) == ("unpriced", False)
    recorded = bench.events()[-1].event
    assert recorded.kind == "dispatch_refused"
    assert (recorded.reason, recorded.pricing, recorded.needed_usd) == ("unpriced", "unknown", None)
    assert total(store, "agent_router_dispatch_refusals_total", reason="unpriced") == 3


def test_money_kept_for_a_required_step_is_not_spent_on_other_work(store: UsageStore) -> None:
    """When the budget runs out, further work stops. The review does not."""
    bench = Bench(store, ceiling="0.07")
    kept = bench.budgets.keep(RUN, "second-look", _usd("0.03"), NOW, policy=bench.policy)
    assert (kept.reserved, kept.free) == (_usd("0.03"), _usd("0.04"))
    bench.reserve(_metered(1, node="a"))
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_metered(2, node="b"))
    # It would have fitted with the review's money. It does not get it.
    assert refused.value.reason == "required_reserve"
    review = _metered(3, node="second-look", role="reviewer")
    hold = bench.reserve(review, required=True).hold
    assert (hold.terms.required, hold.held_usd) == (True, HELD)
    account = bench.budgets.account(RUN)
    # What the review did not need of its reserve is free again.
    assert (account.reserved, account.free) == (0, _usd("0.07") - 2 * HELD)

    # A reserve that does not fit is a refusal too: the run cannot afford its own steps.
    with pytest.raises(BudgetRefused, match="ceiling"):
        bench.budgets.keep(RUN, "second-review", _usd("0.05"), NOW, policy=bench.policy)
    assert bench.kinds() == [
        "run_accepted",
        "reserve_set",
        "dispatch_reserved",
        "dispatch_launched",
        "dispatch_refused",
        "dispatch_reserved",
        "dispatch_launched",
    ]
    # The step's name is the planner's word. It is kept in the account and not in the log.
    assert "second-look" not in "".join(event.canonical_json() for event in bench.events())


def test_reserves_are_set_together_against_what_they_all_come_to(store: UsageStore) -> None:
    """One lowered makes room for one raised, in whatever order they are named."""
    bench = Bench(store, ceiling="0.03")
    run = _metered(1, cost={"basis": "measured", "usd": "0.001"})
    bench.reserve(run)
    bench.budgets.launch(RUN, run.agent_run_id, NOW)
    bench.settle(run)
    assert bench.budgets.account(RUN).committed == _usd("0.001")
    policy = bench.policy
    bench.budgets.keep_all(RUN, {"first": _usd("0"), "second": _usd("0.012")}, NOW, policy=policy)
    # One at a time, the first raised while the second still holds its old amount is refused.
    with pytest.raises(BudgetRefused, match="ceiling"):
        bench.budgets.keep(RUN, "first", _usd("0.024"), NOW, policy=policy)
    both = {"first": _usd("0.024"), "second": _usd("0")}
    kept = bench.budgets.keep_all(RUN, both, NOW, policy=policy)
    assert {r.node: r.usd for r in kept.reserves} == both and kept.reserved == _usd("0.024")
    # Refused, none is changed.
    with pytest.raises(BudgetRefused, match="ceiling"):
        bench.budgets.keep_all(
            RUN, {"first": _usd("0.03"), "second": _usd("0.001")}, NOW, policy=policy
        )
    assert {r.node: r.usd for r in bench.budgets.account(RUN).reserves} == both

    # Charges past a ceiling lowered since: a reserve of nothing asks for no money; one of
    # anything is refused, as a dispatch that holds something is.
    lowered = policy.model_copy(
        update={"budget": policy.budget.model_copy(update={"max_cost_usd": _usd("0")})}
    )
    nothing = {"first": _usd("0"), "second": _usd("0")}
    after = bench.budgets.keep_all(RUN, nothing, NOW, policy=lowered)
    assert (after.ceiling_usd, after.committed, after.reserved) == (0, _usd("0.001"), 0)
    with pytest.raises(BudgetRefused, match="ceiling"):
        bench.budgets.keep(RUN, "first", _usd("0.0001"), NOW, policy=lowered)


def test_a_required_step_that_cannot_be_paid_does_not_run_and_is_not_waived(
    store: UsageStore,
) -> None:
    """The budget never answers that a review may be skipped: the gate does not ask it."""
    bench = Bench(store, ceiling="0.03")
    bench.reserve(_metered(1, node="a"))
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_metered(2, node="review", role="reviewer"), required=True)
    assert refused.value.blocker().code == "budget_exhausted"
    # The gate's decision has no input from the account. Work without its
    # review is refused whatever the reason the review did not happen.
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    unreviewed = Candidate.parse(
        {
            **candidate.model_dump(mode="json"),
            "reviews": [],
            "agent_runs": [
                run.model_dump(mode="json")
                for run in candidate.agent_runs
                if run.role.value != "reviewer"
            ],
        }
    )
    decision = decide(unreviewed, ACCEPTED.gate_inputs())
    # Each review of the split plan is missing: of all the work, and of each part (ADR 0022).
    assert [blocker.code for blocker in decision.blockers] == ["missing_independent_review"] * 3


def test_the_number_of_dispatches_and_of_those_at_once_is_bounded(store: UsageStore) -> None:
    bench = Bench(store)
    budget = bench.policy.budget
    assert (budget.max_agent_runs, budget.max_parallel) == (16, 4)
    running = [_metered(n, node=f"n{n}") for n in range(1, 5)]
    for run in running:
        bench.reserve(run)
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_metered(5, node="n5"))
    # Too many at once passes: the same dispatch can be asked again later.
    assert (refused.value.reason, refused.value.waits) == ("parallel", True)
    # A subscription costs nothing per use and takes a slot like any other dispatch.
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_of("claude-sonnet", 6, "n6"))
    assert (refused.value.reason, refused.value.needed) == ("parallel", 0)
    for run in running:
        bench.settle(
            _metered(int(run.agent_run_id[5:], 16), node=run.node, cost=_measured("0.001"))
        )
    for n in range(5, 17):
        run = _metered(n, node=f"n{n}", cost=_measured("0.001"))
        bench.reserve(run)
        bench.settle(run)
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_metered(17, node="n17"))
    assert (refused.value.reason, refused.value.waits) == ("agent_runs", False)


def test_a_budget_the_operator_lowered_binds_from_the_next_dispatch(store: UsageStore) -> None:
    """A run goes on under what is left of its policy (ADR 0009), and so does its account."""
    bench = Bench(store)
    document = FALLBACK.trusted_policy.model_dump(mode="json")
    lower = {"max_cost_usd": "0.03", "max_agent_runs": 3, "max_parallel": 1}
    later = TrustedPolicy.parse({**document, "version": "4", "budget": lower})
    policy = restricted(bench.policy, later)
    assert policy is not None and policy.version == f"{bench.policy.version}/4"
    lowered_terms = DispatchTerms(policy, FALLBACK.registry)

    first = _metered(1, node="a", cost=_measured("0.004"))
    bench.reserve(first, terms=lowered_terms)
    account = bench.budgets.account(RUN)
    assert (account.ceiling_usd, account.policy_ceiling_usd) == (_usd("0.03"), _usd("0.03"))
    assert (account.max_agent_runs, account.max_parallel) == (3, 1)
    lowered = bench.events()[1].event
    assert lowered.kind == "budget_restricted"
    assert (lowered.policy_version, lowered.from_usd, lowered.to_usd) == (
        policy.version,
        1,
        _usd("0.03"),
    )
    with pytest.raises(BudgetRefused) as refused:
        bench.reserve(_metered(2, node="b"), terms=lowered_terms)
    assert refused.value.reason == "parallel"
    bench.settle(first)
    bench.reserve(_metered(2, node="b"), terms=lowered_terms)
    # What the operator took is not the owner's to give back.
    with pytest.raises(BudgetError, match="the operator's to raise"):
        bench.budgets.raise_ceiling(RUN, OWNER, _usd("0.05"), NOW)
    # A policy that allows more again gives nothing back to a run that lost it.
    bench.budgets.keep(RUN, "review", _usd("0.001"), NOW, policy=bench.policy)
    assert bench.budgets.account(RUN).ceiling_usd == _usd("0.03")
    assert bench.kinds().count("budget_restricted") == 1


def test_a_run_is_governed_by_its_own_policy_and_no_other(store: UsageStore) -> None:
    """A policy of another tenant or project never moves this run's bounds."""
    bench = Bench(store)
    before = (bench.budgets.account(RUN), bench.kinds())
    lower = {"max_cost_usd": "0.01", "max_agent_runs": 1, "max_parallel": 1}
    for where in ({"tenant": "globex"}, {"project": "website"}):
        foreign = bench.policy.model_copy(
            update={**where, "budget": bench.policy.budget.model_copy(update=lower)}
        )
        with pytest.raises(BudgetError, match="another tenant or project"):
            bench.budgets.keep(RUN, "review", _usd("0.001"), NOW, policy=foreign)
        with pytest.raises(BudgetError, match="another tenant or project"):
            bench.reserve(_metered(1), terms=DispatchTerms(foreign, FALLBACK.registry))
        with pytest.raises(BudgetError, match="another tenant or project"):
            Budgets(store).open(
                FALLBACK.identity.model_copy(
                    update={"run_id": "run_000000000000000000000000000000ee"}
                ),
                FALLBACK.request,
                foreign,
                FALLBACK.registry,
                NOW,
            )
    assert (bench.budgets.account(RUN), bench.kinds()) == before


def test_a_run_keeps_the_pins_it_was_accepted_with(store: UsageStore) -> None:
    """A registry or a policy that is handed in as the run's pin is the pin, or it is refused."""
    bench = Bench(store)
    admitted = bench.account.admitted
    pins = FALLBACK.identity.config_versions
    assert (admitted.registry, admitted.policy, admitted.project_config, admitted.mode) == (
        pins.registry,
        f"{pins.trusted_policy}/{pins.project_policy}",
        pins.project_config,
        FALLBACK.identity.mode,
    )
    assert admitted.registry_digest == FALLBACK.registry.content_digest()
    before = (bench.budgets.account(RUN), bench.kinds())

    # A cheaper registry in the pinned slot: under another name, and under the
    # pinned one. Neither prices a dispatch, and neither ends the run.
    cheap = {"kind": "metered", "input_usd_per_mtok": "0.06", "output_usd_per_mtok": "0.30"}
    renamed, same_name = _registry("2026.12.9", cheap), _registry(pins.registry, cheap)
    for claimed in (renamed, same_name):
        with pytest.raises(BudgetError, match="not the one the run pinned"):
            bench.reserve(_metered(1), terms=DispatchTerms(bench.policy, claimed))
        with pytest.raises(BudgetError, match="not the one the run pinned"):
            bench.budgets.finish(bench.identity, bench.result(), claimed, NOW)
    # A policy that is not the accepted one, nor what a later trusted policy left of it.
    for change in ({"trusted_version": "9"}, {"project_version": "9"}):
        other = bench.policy.model_copy(update=change)
        with pytest.raises(BudgetError, match="not the one the run was accepted under"):
            bench.reserve(_metered(1), terms=DispatchTerms(other, FALLBACK.registry))
        with pytest.raises(BudgetError, match="not the one the run was accepted under"):
            bench.budgets.keep(RUN, "review", _usd("0.001"), NOW, policy=other)
    reconfigured = bench.policy.model_copy(update={"config_version": "9"})
    with pytest.raises(BudgetError, match="another project configuration"):
        bench.reserve(_metered(1), terms=DispatchTerms(reconfigured, FALLBACK.registry))
    assert (bench.budgets.account(RUN), bench.kinds()) == before

    # The operator's registry of the moment is told apart from the pin and is welcome:
    # it can only make the hold dearer.
    now = DispatchTerms(bench.policy, FALLBACK.registry, in_force=renamed)
    assert bench.reserve(_metered(1), terms=now).hold.held_usd == HELD
    # Under the pinned version's own name it is the pinned registry or it is refused,
    # cheaper or dearer: one version does not stand for two price lists in one record.
    dear = {"kind": "metered", "input_usd_per_mtok": "2", "output_usd_per_mtok": "4"}
    before = (bench.budgets.account(RUN), bench.kinds())
    for reused in (same_name, _registry(pins.registry, dear)):
        with pytest.raises(BudgetError, match="has the version the run pinned and says something"):
            bench.reserve(
                _metered(2, node="b"),
                terms=DispatchTerms(bench.policy, FALLBACK.registry, in_force=reused),
            )
    assert (bench.budgets.account(RUN), bench.kinds()) == before
    unchanged = DispatchTerms(bench.policy, FALLBACK.registry, in_force=FALLBACK.registry)
    second = bench.reserve(_metered(2, node="b"), terms=unchanged).hold
    assert (second.held_usd, second.governing.registry_in_force) == (HELD, pins.registry)

    # An account is opened under the documents the identity names, for the request it names.
    fresh = FALLBACK.identity.model_copy(update={"run_id": "run_000000000000000000000000000000ee"})
    left = bench.policy.model_copy(update={"restricted_by": "4"})
    for policy, registry, why in (
        (bench.policy.model_copy(update={"trusted_version": "9"}), FALLBACK.registry, "the policy"),
        (left, FALLBACK.registry, "the policy its identity names"),
        (reconfigured, FALLBACK.registry, "the project configuration its identity names"),
        (bench.policy, renamed, "the registry its identity names"),
    ):
        with pytest.raises(BudgetError, match=why):
            bench.budgets.open(fresh, FALLBACK.request, policy, registry, NOW)
    richer = FALLBACK.request.model_copy(update={"budget": BudgetHint(max_cost_usd=_usd("9"))})
    with pytest.raises(BudgetError, match="not the one the run was accepted for"):
        bench.budgets.open(fresh, richer, bench.policy, FALLBACK.registry, NOW)
    # Another submission of the same payload is another submission. What it says
    # about its client is not written into this run's admission.
    louder = ClientInfo.parse({"name": "codex", "version": "7.8.9"})
    other = FALLBACK.request.model_copy(
        update={"idempotency_key": "cc-00000000-other", "client": louder}
    )
    assert other.fingerprint() == FALLBACK.request.fingerprint()
    with pytest.raises(BudgetError, match="not the one the run was accepted for"):
        bench.budgets.open(fresh, other, bench.policy, FALLBACK.registry, NOW)
    assert store.account(fresh.run_id) is None
    # The same submission again may describe its client differently. Nothing changes.
    again = FALLBACK.request.model_copy(update={"client": louder})
    kept = bench.budgets.open(bench.identity, again, bench.policy, FALLBACK.registry, NOW)
    assert kept == bench.budgets.account(RUN) and bench.kinds().count("run_accepted") == 1
    accepted = bench.events()[0].event
    assert accepted.kind == "run_accepted"
    assert accepted.client_version == FALLBACK.request.client.version != louder.version
    # The run that has an account keeps it as it was accepted: not as a plan run,
    # and not under a registry that says something else by the same name.
    as_plan = FALLBACK.identity.model_copy(update={"mode": Mode.PLAN})
    for identity, registry in ((as_plan, FALLBACK.registry), (FALLBACK.identity, same_name)):
        with pytest.raises(BudgetError, match="accepted as something else"):
            bench.budgets.open(identity, FALLBACK.request, bench.policy, registry, NOW)


def test_a_decision_names_the_documents_it_was_made_under(store: UsageStore) -> None:
    """Two decisions that look the same under different documents are told apart."""
    bench = Bench(store)
    pinned = FALLBACK.registry.version
    first = bench.reserve(_metered(1, node="a"))
    assert first.hold.governing == Governing(
        policy_version=bench.policy.version, registry_version=pinned
    )
    # The operator reloads a registry with another price. No budget changes.
    dearer = _registry(
        "2026.12.2",
        {"kind": "metered", "input_usd_per_mtok": "1.20", "output_usd_per_mtok": "2.50"},
    )
    second = bench.reserve(
        _metered(2, node="b"), terms=DispatchTerms(bench.policy, FALLBACK.registry, in_force=dearer)
    )
    assert second.hold.governing.registry_in_force == "2026.12.2"
    # The hold is made at the higher of the two prices, and says which rates it is made of.
    assert second.hold.held_usd == _usd("0.034")
    assert second.hold.terms.input_usd_per_mtok == _usd("1.20")
    # A price that went down does not lower what the pinned registry says.
    cheaper = _registry(
        "2026.12.3",
        {"kind": "metered", "input_usd_per_mtok": "0.10", "output_usd_per_mtok": "0.10"},
    )
    third = bench.reserve(
        _metered(3, node="c"),
        terms=DispatchTerms(bench.policy, FALLBACK.registry, in_force=cheaper),
    )
    assert third.hold.held_usd == HELD
    reserved = [e.event for e in bench.events() if e.event.kind == "dispatch_reserved"]
    assert [event.governing.registry_in_force for event in reserved] == [
        None,
        "2026.12.2",
        "2026.12.3",
    ]
    assert {event.governing.registry_version for event in reserved} == {pinned}
    assert "budget_restricted" not in bench.kinds()
    # A refusal names them as well.
    gone = _registry("2026.12.4", {"kind": "unknown"})
    with pytest.raises(BudgetRefused):
        bench.reserve(
            _metered(4, node="d"),
            terms=DispatchTerms(bench.policy, FALLBACK.registry, in_force=gone),
        )
    refused = bench.events()[-1].event
    assert refused.kind == "dispatch_refused"
    assert refused.governing == Governing(
        policy_version=bench.policy.version, registry_version=pinned, registry_in_force="2026.12.4"
    )


# --- how a run ends ------------------------------------------------------------------------------


def test_a_run_ends_once_with_one_result(
    store: UsageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = Bench(store)
    run = _metered(1, cost=_measured("0.004"))
    bench.reserve(run)
    # Not while a dispatch has not been settled: its money would be counted from a guess.
    with pytest.raises(BudgetError, match="when its dispatches have been settled"):
        bench.budgets.finish(bench.identity, blocked([run]), FALLBACK.registry, NOW)
    bench.settle(run)
    result = bench.result()
    for other in (ACCEPTED.result, result.model_copy(update={"project": "website"})):
        with pytest.raises(BudgetError, match="another run, project or mode"):
            bench.budgets.finish(bench.identity, other, FALLBACK.registry, NOW)
    assert "run_finished" not in bench.kinds()

    first = bench.finish()
    # The receipt comes out of the transaction that ended the run, the first time
    # and every time after: nothing is looked up in the log to give it.
    monkeypatch.setattr(store, "events", lambda *_, **__: pytest.fail("the log was read"))
    assert bench.finish(timedelta(hours=1)) == first
    assert bench.budgets.finish(bench.identity, result, FALLBACK.registry, NOW) == first
    monkeypatch.undo()
    assert first.at == NOW + timedelta(minutes=5) and first == bench.events()[-1]
    assert bench.kinds().count("run_finished") == 1
    assert total(store, "agent_router_runs_finished_total") == 1
    assert total(store, "agent_router_run_duration_ms_count") == 1
    later = result.model_copy(update={"finished_at": result.finished_at + timedelta(seconds=1)})
    with pytest.raises(BudgetError, match="ended with another result"):
        bench.budgets.finish(bench.identity, later, FALLBACK.registry, NOW)

    # An ended run gives no further place and takes no more money.
    for step in (
        lambda: bench.reserve(_metered(2, node="b")),
        lambda: bench.budgets.keep(RUN, "review", _usd("0.001"), NOW, policy=bench.policy),
        lambda: bench.budgets.raise_ceiling(RUN, OWNER, _usd("5"), NOW),
    ):
        with pytest.raises(BudgetError, match="the run has ended"):
            step()
    assert bench.reserve(run).outcome == "ended"
    assert bench.kinds().count("run_finished") == 1


def test_a_run_ends_as_the_run_that_was_accepted(store: UsageStore) -> None:
    """The mode a run ends in is the one it was accepted in, whatever is handed in at the end."""
    bench = Bench(store)
    as_plan = bench.identity.model_copy(update={"mode": Mode.PLAN})
    plan = blocked([], mode="plan")
    # An identity and a result that agree with each other, and not with the admission.
    with pytest.raises(BudgetError, match="not the one the run was accepted with"):
        bench.budgets.finish(as_plan, plan, FALLBACK.registry, NOW)
    with pytest.raises(BudgetError, match="another run, project or mode"):
        bench.budgets.finish(bench.identity, plan, FALLBACK.registry, NOW)
    # Any other change to the identity is another identity: when it was created, by whom.
    later = bench.identity.model_copy(
        update={"created_at": bench.identity.created_at + timedelta(seconds=1)}
    )
    with pytest.raises(BudgetError, match="not the one the run was accepted with"):
        bench.budgets.finish(later, bench.result(), FALLBACK.registry, NOW)
    assert bench.kinds() == ["run_accepted"]
    finished = bench.finish().event
    assert finished.kind == "run_finished" and finished.mode is Mode.EXECUTE
    assert [event.event.kind for event in bench.events()] == ["run_accepted", "run_finished"]


def test_a_run_ends_with_the_dispatches_it_recorded(store: UsageStore) -> None:
    """The end of a run names its dispatches as they were settled, and their cost. No others."""
    bench = Bench(store)
    paid = _metered(1, node="a", cost=_measured("0.004"))
    lost = _metered(2, node="b", state="failed", error="timeout")
    for run in (paid, lost):
        bench.reserve(run)
        bench.settle(run)
    account = bench.budgets.account(RUN)
    assert [hold.record for hold in account.holds] == [paid.content_digest(), lost.content_digest()]
    result = bench.result()

    # A dispatch the account never gave a place to: the journey's own, on models
    # this run did not use, with money this account never counted.
    foreign = FALLBACK.result
    assert foreign.cost.measured.usd and foreign.run_id == RUN
    # One left out, one added, and one told differently than it was settled.
    dearer = _metered(1, node="a", cost=_measured("0.4"))
    renamed = _engine(paid, "another-engine")
    for other in (
        foreign,
        blocked([paid]),
        blocked([paid, lost, _metered(3, node="c", cost=_measured("0.001"))]),
        blocked([dearer, lost]),
        blocked([renamed, lost]),
    ):
        with pytest.raises(BudgetError, match="not the ones the run recorded"):
            bench.budgets.finish(bench.identity, other, FALLBACK.registry, NOW)
    # The right dispatches under a sum that is not theirs.
    cooked = result.model_copy(update={"cost": blocked([dearer, lost]).cost})
    with pytest.raises(BudgetError, match="not what its recorded dispatches reported"):
        bench.budgets.finish(bench.identity, cooked, FALLBACK.registry, NOW)
    assert "run_finished" not in bench.kinds()
    assert total(store, "agent_router_runs_finished_total") is None

    finished = bench.finish().event
    assert finished.kind == "run_finished"
    assert finished.cost == CostSummary.of([paid, lost]) == result.cost
    assert {entry.model for entry in finished.cost.by_model} == {"kimi-coder"}
    assert (finished.dispatches, finished.counted_usd, finished.unresolved_usd) == (
        2,
        _usd("0.004") + HELD,
        HELD,
    )
    row = report.runs(bench.events())[0]
    assert (row.money.measured_usd, row.money.unresolved_usd) == (_usd("0.004"), HELD)
    # A bill that comes later changes the account and the reports. The end stays as recorded.
    bench.budgets.reconcile(
        RUN, lost.agent_run_id, Cost(basis="measured", usd=_usd("0.0031")), NOW + timedelta(days=1)
    )
    assert bench.finish(timedelta(days=2)).event == finished
    row = report.runs(bench.events())[0]
    assert (row.money.measured_usd, row.money.unresolved_usd) == (_usd("0.0071"), 0)


def test_a_patch_the_gate_accepted_can_still_be_a_blocked_run(store: UsageStore) -> None:
    """The gate's decision and how the run ended for the person are two facts."""
    result = undelivered()
    assert (result.status, result.gate and result.gate.decision) == ("blocked", "accepted")
    run_id = replay(store, ACCEPTED, result=result)
    finished = store.events(ACME, run_id=run_id)[-1].event
    assert finished.kind == "run_finished"
    assert (finished.status, finished.gate, finished.blockers) == (
        "blocked",
        "accepted",
        ("uncertain_external_action",),
    )
    assert total(store, "agent_router_runs_finished_total", status="blocked", gate="accepted") == 1


# --- at the same time, and after a restart --------------------------------------------------------


def _together(count: int, work: Callable[[int], None]) -> None:
    start = threading.Barrier(count)

    def one(number: int) -> None:
        start.wait()
        work(number)

    threads = [threading.Thread(target=one, args=(number,)) for number in range(1, count + 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


@pytest.mark.parametrize(
    ("ceiling", "reason", "fit"), [("0.05", "ceiling", 2), ("1.00", "parallel", 4)]
)
def test_dispatches_that_ask_at_once_cannot_overspend(
    tmp_path: Path, ceiling: str, reason: str, fit: int
) -> None:
    """Twenty workers ask in the same moment, each through a store of its own on one file."""
    path = tmp_path / USAGE_FILE
    bench = Bench(SqliteUsageStore(path), ceiling=ceiling)
    outcomes: list[str] = []

    def ask(number: int) -> None:
        worker = Budgets(SqliteUsageStore(path))
        run = _metered(number, node=f"n{number}")
        try:
            worker.reserve(RUN, run, bench.terms, NOW, **LIMITS)
            outcomes.append("held")
        except BudgetRefused as refused:
            outcomes.append(refused.reason)

    _together(20, ask)
    assert Counter(outcomes) == {"held": fit, reason: 20 - fit}
    account = bench.budgets.account(RUN)
    assert len(account.holds) == fit
    assert account.committed == fit * HELD <= account.ceiling_usd
    # Every answer is in the log, each given on what the one before it left.
    reserved = [e.event for e in bench.events() if e.event.kind == "dispatch_reserved"]
    assert [event.committed_usd for event in reserved] == [n * HELD for n in range(1, fit + 1)]
    assert bench.kinds().count("dispatch_refused") == 20 - fit


def test_a_restart_or_a_cancellation_does_not_reset_spending(tmp_path: Path) -> None:
    path = tmp_path / USAGE_FILE
    bench = Bench(SqliteUsageStore(path), ceiling="0.05")
    spent = _metered(1, node="a", cost=_measured("0.02"))
    bench.reserve(spent)
    bench.settle(spent)
    # Launched, and then the router is gone. Whatever happened to it happened unseen.
    cancelled = _metered(2, node="b", state="cancelled", error="cancelled", ran=False)
    bench.reserve(cancelled)

    # Another process, later. Opening the run's account again is not a new account,
    # and it is not opened as a run with more to spend.
    with pytest.raises(BudgetError, match="accepted as something else"):
        Bench(SqliteUsageStore(path), ceiling="20")
    again = Bench(SqliteUsageStore(path), ceiling="0.05")
    again.records.update(bench.records)
    assert again.account == bench.budgets.account(RUN)
    assert again.kinds().count("run_accepted") == 1
    assert again.reserve(cancelled).outcome == "replay"
    # The record shows no start and no usage. The mark made before the launch says it may have run.
    before = again.settle(cancelled)
    assert (before.committed, before.unresolved) == (_usd("0.02") + HELD, HELD)
    with pytest.raises(BudgetRefused):
        again.reserve(_metered(3, node="c"))
    # The run ends. Its account stays, and a late bill finds its hold.
    finished = again.finish().event
    assert finished.kind == "run_finished"
    assert (finished.counted_usd, finished.unresolved_usd) == (before.committed, HELD)
    late = Budgets(SqliteUsageStore(path))
    account = late.reconcile(
        RUN, cancelled.agent_run_id, Cost(basis="measured", usd=_usd("0.001")), NOW
    )
    assert account.committed == _usd("0.021")


def test_a_result_the_ledger_accepted_ends_the_run_in_the_budget(store: UsageStore) -> None:
    """One instant is one record, whatever offset it was written with.

    The ledger takes a dispatch record that is delivered again as the same
    record when it says the same, and keeps the result it was offered. The
    budget ends the run with that result, and still tells a changed record
    from a repeated one.
    """
    pinned = FALLBACK.identity
    place = pinned.workspace
    grant = Grant(
        project=pinned.project,
        modes=frozenset({Mode.EXECUTE}),
        workspaces=(GrantedWorkspace(place.repository, place.root, place.base_revision),),
    )
    ledgers = ReferenceStore(
        {(OWNER.tenant, OWNER.id): (grant,)},
        pinned.config_versions,
        lambda _: place.root,
        timedelta(days=7),
    )
    ledger = ledgers.open()
    run_id = ledger.submit(Caller(OWNER), FALLBACK.request, NOW).run_id
    identity = ledgers._state.runs[run_id].identity
    budgets, policy = Budgets(store), FALLBACK.policy()
    terms = DispatchTerms(policy=policy, registry=FALLBACK.registry)
    budgets.open(identity, FALLBACK.request, policy, FALLBACK.registry, NOW)
    ledger.start(run_id, NOW)

    # The synthetic dispatch as one of the ledger's run: its record and its diff name that run.
    template = _metered(1, cost=_measured("0.004")).model_dump(mode="json", exclude_none=True)
    document = json.loads(json.dumps(template).replace(RUN, run_id))
    paid = AgentRun.parse(document)
    queued = AgentRun.parse({**paid.as_authorized(), "state": "queued"})
    ledger.authorize_dispatch(run_id, queued)
    assert budgets.reserve(run_id, queued, terms, NOW, **LIMITS).outcome == "new"
    budgets.launch(run_id, paid.agent_run_id, NOW)
    ledger.record_agent_run(run_id, paid)
    budgets.settle(run_id, paid, NOW)

    # The worker's record comes again, from something that writes its moments in local time.
    assert paid.finished_at is not None
    local = paid.finished_at.astimezone(timezone(timedelta(hours=1))).isoformat()
    assert local.endswith("+01:00") and local != document["finished_at"]
    again = AgentRun.parse({**document, "finished_at": local})
    assert again == paid and again.content_digest() == paid.content_digest()
    assert again.finished_at is not None and again.finished_at.utcoffset() == timedelta(0)
    ledger.record_agent_run(run_id, again)
    before = (store.account(run_id), store.events(ACME, run_id=run_id))
    budgets.settle(run_id, again, NOW)
    assert (store.account(run_id), store.events(ACME, run_id=run_id)) == before

    # The result is offered with that spelling, accepted by the ledger and returned by it.
    offered = blocked([paid], run_id=run_id).model_dump(mode="json", exclude_none=True)
    offered["agent_runs"] = [{**document, "finished_at": local}]
    end = NOW + timedelta(minutes=5)
    assert ledger.finish(run_id, TaskResult.parse(offered), end) is RunState.BLOCKED
    returned = ledger.result(Caller(OWNER), run_id, end)
    receipt = budgets.finish(identity, returned, FALLBACK.registry, end)
    assert receipt.event.kind == "run_finished"
    assert (receipt.event.dispatches, receipt.event.cost.measured.usd) == (1, _usd("0.004"))
    account = budgets.account(run_id)
    assert account.ended is not None and not account.running
    # The identity read back with another offset is the identity, too.
    moved = identity.model_dump(mode="json")
    moved["created_at"] = identity.created_at.astimezone(timezone(timedelta(hours=-8))).isoformat()
    assert budgets.finish(RunIdentity.parse(moved), returned, FALLBACK.registry, end) == receipt

    # A record that says something else is another record, by a second or by a cent.
    later = (paid.finished_at + timedelta(seconds=1)).isoformat()
    dearer = {**document, "usage": {**document["usage"], "cost": _measured("0.4")}}
    for changed in ({**document, "finished_at": later}, dearer):
        with pytest.raises(BudgetError, match="settled with another record"):
            budgets.settle(run_id, AgentRun.parse(changed), NOW)
        told = {**offered, "agent_runs": [changed]}
        told["cost"] = CostSummary.of([AgentRun.parse(changed)]).model_dump(
            mode="json", exclude_none=True
        )
        with pytest.raises(BudgetError, match="ended with another result"):
            budgets.finish(identity, TaskResult.parse(told), FALLBACK.registry, end)
    assert budgets.account(run_id) == account


def test_a_clock_without_an_offset_is_refused_whatever_there_is_to_do(store: UsageStore) -> None:
    """Every step says when by an instant. It is checked before the step looks at anything."""
    naive = datetime(2026, 12, 2, 10, 0)
    budgets = Budgets(store)
    louder = ClientInfo.parse({"name": "codex", "version": "7.8.9"})
    steps: list[Callable[[], object]] = [
        lambda: budgets.open(
            FALLBACK.identity, FALLBACK.request, FALLBACK.policy(), FALLBACK.registry, naive
        ),
        lambda: budgets.launch(RUN, "arun_" + "0" * 32, naive),
        # Nothing has ended yet, and nothing is in the scope at all.
        lambda: budgets.close_out(ACME, NOW, OWNER, naive),
        lambda: budgets.close_out(ACME, naive, OWNER, NOW),
        lambda: budgets.close_out(Scope("nobody"), NOW, OWNER, naive),
        lambda: budgets.observe_client("acme", "infra", louder, naive, basis="estimated"),
        lambda: store.events(ACME, since=naive),
        lambda: store.histories(ACME, as_of=naive),
        lambda: store.ended(ACME, naive),
        lambda: store.prune(ACME, naive),
    ]
    for step in steps:
        with pytest.raises(ValueError, match="states its offset from UTC"):
            step()
    assert store.account(RUN) is None and store.events(ACME) == []


def test_a_wall_clock_that_repeats_an_hour_does_not_reorder_records(store: UsageStore) -> None:
    """Records are kept and compared as instants. A local clock says 02:10 after it said 02:40."""
    prague = ZoneInfo("Europe/Prague")
    first = datetime(2026, 10, 25, 2, 40, tzinfo=prague)  # summer time: 00:40 UTC
    second = datetime(2026, 10, 25, 2, 10, tzinfo=prague, fold=1)  # an hour on: 01:10 UTC

    def instant(hour: int, minute: int) -> datetime:
        return datetime(2026, 10, 25, hour, minute, tzinfo=UTC)

    # Compared as they are, the later moment is the earlier one: the trap.
    assert not first < second and first.astimezone(UTC) < second.astimezone(UTC)
    budgets, policy = Budgets(store), FALLBACK.policy()
    terms = DispatchTerms(policy=policy, registry=FALLBACK.registry)
    account = budgets.open(FALLBACK.identity, FALLBACK.request, policy, FALLBACK.registry, first)
    assert (account.admitted.at, account.recorded_at) == (instant(0, 40), instant(0, 40))
    assert account.recorded_at.utcoffset() == timedelta(0)
    run = _metered(1, state="failed", error="timeout")
    budgets.reserve(RUN, run, terms, second, **LIMITS)
    assert [event.at for event in store.events(ACME, run_id=RUN)] == [
        instant(0, 40),
        instant(1, 10),
    ]
    assert budgets.account(RUN).recorded_at == instant(1, 10)

    def known(as_of: datetime) -> list[str]:
        return [event.event.kind for event in store.histories(ACME, as_of=as_of)]

    assert known(instant(1, 0)) == ["run_accepted"]
    assert known(instant(1, 20)) == ["run_accepted", "dispatch_reserved"]
    # A reader may ask by the local clock as well, in either pass of the hour.
    assert known(datetime(2026, 10, 25, 2, 50, tzinfo=prague)) == ["run_accepted"]
    assert known(datetime(2026, 10, 25, 2, 5, tzinfo=prague, fold=1)) == ["run_accepted"]
    assert known(datetime(2026, 10, 25, 2, 20, tzinfo=prague, fold=1)) == [
        "run_accepted",
        "dispatch_reserved",
    ]
    repeated = datetime(2026, 10, 25, 2, 0, tzinfo=prague, fold=1)  # 01:00 UTC
    assert [e.event.kind for e in store.events(ACME, since=repeated)] == ["dispatch_reserved"]
    assert [e.event.kind for e in store.events(ACME, until=repeated)] == ["run_accepted"]
    assert known(first) == [] and store.histories(ACME, since=repeated) == []
    assert len(store.histories(ACME, until=repeated)) == 2

    # A clock that really goes back is still held at the run's last record.
    budgets.launch(RUN, run.agent_run_id, datetime(2026, 10, 25, 2, 5, tzinfo=prague))  # 00:05 UTC
    # Arithmetic on a local time is of its wall clock and forgets which pass of
    # the hour it was in, so the next moment is stated, not added up.
    assert (second + timedelta(minutes=1)).astimezone(UTC) == instant(0, 11)
    budgets.settle(RUN, run, datetime(2026, 10, 25, 2, 11, tzinfo=prague, fold=1))
    moments = [event.at for event in store.events(ACME, run_id=RUN)]
    assert moments == [instant(0, 40), instant(1, 10), instant(1, 10), instant(1, 11)]
    # The end and the retention ask by instants as well.
    ended = datetime(2026, 10, 25, 2, 30, tzinfo=prague, fold=1)  # 01:30 UTC
    budgets.finish(FALLBACK.identity, blocked([run]), FALLBACK.registry, ended)
    assert store.ended(ACME, datetime(2026, 10, 25, 2, 40, tzinfo=prague)) == []  # 00:40 UTC
    assert store.ended(ACME, datetime(2026, 10, 25, 2, 40, tzinfo=prague, fold=1)) == [RUN]
    assert budgets.close_out(ACME, datetime(2026, 10, 25, 2, 45, tzinfo=prague), OWNER, ended) == []
    assert store.prune(ACME, datetime(2026, 10, 25, 2, 45, tzinfo=prague)) == Pruned(0, 0)
    closing = datetime(2026, 10, 25, 2, 45, tzinfo=prague, fold=1)
    assert budgets.close_out(ACME, closing, OWNER, closing) == [(RUN, run.agent_run_id)]
    assert store.prune(ACME, closing) == Pruned(6, 1)


def test_the_records_of_a_run_have_one_order(store: UsageStore) -> None:
    """The clock may go back. What is recorded about a run does not."""
    bench = Bench(store)
    run = _metered(1, state="failed", error="timeout")
    bench.reserve(run)
    seconds = lambda count: NOW + timedelta(seconds=count)  # noqa: E731
    bench.budgets.settle(RUN, run, seconds(10))
    charged = Cost(basis="measured", usd=_usd("0.0031"))
    # The bill is recorded by a clock that is a second behind the settlement's.
    account = bench.budgets.reconcile(RUN, run.agent_run_id, charged, seconds(9))
    moments = [event.at for event in bench.events()]
    assert moments == sorted(moments) and moments[-2:] == [seconds(10), seconds(10)]
    assert account.recorded_at == seconds(10)

    def money(as_of: datetime) -> tuple[list[str], Decimal, Decimal]:
        history = store.histories(ACME, as_of=as_of)
        row = report.runs(history)[0]
        kinds = [event.event.kind for event in history]
        return kinds, row.money.measured_usd, row.money.unresolved_usd

    opened = ["run_accepted", "dispatch_reserved", "dispatch_launched"]
    # Between the two clocks: neither the settlement nor the bill, and nothing below zero.
    assert money(seconds(9.5)) == (opened, 0, 0)
    assert money(seconds(11)) == (
        [*opened, "dispatch_settled", "charge_reconciled"],
        charged.usd,
        0,
    )

    # A log that was written out of order all the same is cut by the order it
    # was written in: a record is in a snapshot only with everything before it.
    other = replay(MemoryUsageStore(), ACCEPTED)
    events = bench.events()
    accepted, settled, billed = events[0], events[-2], events[-1]
    disordered = [
        event.model_copy(update={"run_id": other, "at": at})
        for event, at in ((accepted, NOW), (settled, seconds(10)), (billed, seconds(9)))
    ]
    store.append(disordered)
    for as_of, kinds in (
        (seconds(9.5), ["run_accepted"]),
        (seconds(10), ["run_accepted"]),
        (seconds(10.5), ["run_accepted", "dispatch_settled", "charge_reconciled"]),
    ):
        cut = [e for e in store.histories(ACME, as_of=as_of) if e.run_id == other]
        assert [event.event.kind for event in cut] == kinds, as_of
        row = next(row for row in report.runs(cut) if row.run_id == other)
        assert row.money.unresolved_usd >= 0 and row.money.estimated_usd >= 0


# --- quota ---------------------------------------------------------------------------------------


def test_a_quota_nobody_reported_stays_unknown(store: UsageStore) -> None:
    bench = Bench(store)
    silent = _metered(1, node="a", cost=_measured("0.001"))
    bench.reserve(silent)
    bench.settle(silent, runtime_version="nightly build of the payroll team")
    said = _metered(2, node="b", cost=_measured("0.001"))
    bench.reserve(said)
    quota = QuotaObservation(
        state="reported", remaining=0, limit=200, resets_at=NOW + timedelta(hours=1)
    )
    bench.settle(said, quota=quota, runtime_version="0.172.0")
    first, second = (e.event for e in bench.events() if e.event.kind == "dispatch_settled")
    assert first.kind == second.kind == "dispatch_settled"
    # What a runtime says its version is, is kept when it is a release number.
    assert (first.quota.state, first.quota.remaining, first.runtime_version) == (
        "unknown",
        None,
        None,
    )
    # Exhausted is something a runtime said. It is another thing than not knowing.
    assert (second.quota.state, second.quota.remaining, second.runtime_version) == (
        "reported",
        0,
        "0.172.0",
    )
    for wrong in ({"state": "unknown", "remaining": 0}, {"state": "reported"}):
        with pytest.raises(ValidationError):
            QuotaObservation.parse(wrong)


# --- whose records --------------------------------------------------------------------------------


def test_a_reader_is_given_one_tenant(store: UsageStore) -> None:
    bench = Bench(store)
    run = _metered(1, cost=_measured("0.004"))
    bench.reserve(run)
    bench.settle(run)
    other = FALLBACK.identity.model_copy(
        update={
            "run_id": "run_000000000000000000000000000000ff",
            "principal": Principal(id="carol", tenant="globex", auth="local_process"),
        }
    )
    Budgets(store).open(
        other,
        FALLBACK.request,
        bench.policy.model_copy(update={"tenant": "globex"}),
        FALLBACK.registry,
        NOW,
    )

    assert {event.tenant for event in store.events(ACME)} == {"acme"}
    assert [event.event.kind for event in store.events(Scope("globex"))] == ["run_accepted"]
    assert store.events(Scope("nobody")) == []
    # Inside a tenant, a reader may be given some projects only.
    assert len(store.events(Scope("acme", frozenset({"infra"})))) == 4
    assert store.events(Scope("acme", frozenset({"payroll"}))) == []
    # A run id of another tenant finds nothing: it is not a way around the scope.
    assert store.events(Scope("globex"), run_id=RUN) == []
    assert store.histories(Scope("globex")) == store.events(Scope("globex"))
    for scope in (ACME, Scope("globex")):
        labels = [dict(series[1]) for series in store.series(scope)]
        assert labels and {label["tenant"] for label in labels} == {scope.tenant}
    assert store.series(Scope("acme", frozenset({"payroll"}))) == []


def test_runs_that_ended_long_ago_are_forgotten_whole(store: UsageStore) -> None:
    bench = Bench(store)
    run = _metered(1, cost=_measured("0.004"))
    bench.reserve(run)
    bench.settle(run)
    open_run = FALLBACK.identity.model_copy(
        update={"run_id": "run_000000000000000000000000000000ee"}
    )
    bench.budgets.open(open_run, FALLBACK.request, bench.policy, FALLBACK.registry, NOW)
    theirs = replay(store, ACCEPTED, tenant="globex")
    bench.finish()
    totals = sorted(store.series(ACME))
    globex = store.events(Scope("globex"))

    later = NOW + timedelta(days=1)
    assert store.prune(ACME, NOW) == Pruned(0, 0)
    # Whoever removes is given a scope, like whoever reads. Nothing outside it is touched.
    assert store.prune(Scope("acme", frozenset({"website"})), later) == Pruned(0, 0)
    assert store.prune(ACME, later) == Pruned(5, 1)
    # The run that ended is gone with its account. The one that has not ended
    # stays whatever its age: its account is what bounds its spending.
    assert store.account(RUN) is None
    assert store.account(open_run.run_id) is not None
    # Asking a forgotten run for its end again has a plain answer.
    with pytest.raises(NoAccount, match="the run has no account"):
        bench.finish()
    assert [event.run_id for event in store.events(ACME)] == [open_run.run_id]
    # Another tenant's run of the same age is another tenant's to forget.
    assert store.events(Scope("globex")) == globex and store.account(theirs) is not None
    # Totals stay: a counter does not go down because old runs were forgotten.
    assert sorted(store.series(ACME)) == totals
    assert store.prune(Scope("globex"), later).runs == 1 and store.account(theirs) is None


def test_forgetting_old_runs_never_settles_a_bill(store: UsageStore) -> None:
    """A run with money still open is kept until the bill comes or the operator closes it."""
    bench = Bench(store)
    lost = _metered(1, node="a", state="failed", error="timeout")
    guessed = _metered(2, node="b", cost={"basis": "estimated", "usd": "0.0065"})
    for run in (lost, guessed):
        bench.reserve(run)
        bench.settle(run)
    with pytest.raises(BudgetError, match="while the run goes on"):
        bench.budgets.write_off(RUN, lost.agent_run_id, OWNER, NOW)
    bench.finish()
    later = NOW + timedelta(days=40)
    assert store.prune(ACME, later) == Pruned(0, 0, (RUN,))

    # The bill arrives and finds its hold.
    charged = Cost(basis="measured", usd=_usd("0.0031"))
    account = bench.budgets.reconcile(RUN, lost.agent_run_id, charged, later)
    assert (account.unresolved, account.outstanding) == (0, True)
    # The estimate is still somebody's guess, so the run is still kept.
    assert store.prune(ACME, later).kept_open == (RUN,)

    # Nobody will correct the estimate. Closing it is the operator's decision, by name.
    with pytest.raises(BudgetError, match="another tenant"):
        bench.budgets.write_off(
            RUN, guessed.agent_run_id, OWNER.model_copy(update={"tenant": "globex"}), later
        )
    with pytest.raises(BudgetError, match="only an unresolved or estimated amount"):
        bench.budgets.write_off(RUN, lost.agent_run_id, OWNER, later)
    account = bench.budgets.write_off(RUN, guessed.agent_run_id, OWNER, later)
    assert bench.budgets.write_off(RUN, guessed.agent_run_id, OWNER, later) == account
    assert not account.outstanding
    # An estimate that was written off stands as the last word.
    assert account.committed == _usd("0.0031") + _usd("0.0065")
    written = bench.events()[-1].event
    assert written.kind == "charge_written_off" and bench.kinds().count("charge_written_off") == 1
    assert (written.principal, written.previous, written.usd) == (
        OWNER.id,
        "estimated",
        _usd("0.0065"),
    )
    with pytest.raises(BudgetError, match="written off"):
        bench.budgets.reconcile(RUN, guessed.agent_run_id, charged, later)
    assert store.prune(ACME, later) == Pruned(10, 1)
    assert store.account(RUN) is None
    # What was counted stays counted in the totals.
    assert total(store, "agent_router_written_off_usd_total", previous="estimated") == _usd(
        "0.0065"
    )
    assert total(store, "agent_router_reconciled_usd_total", previous="unresolved") == HELD


def test_the_operator_closes_what_is_open_on_old_runs_of_their_scope(store: UsageStore) -> None:
    bench = Bench(store)
    lost = _metered(1, node="a", state="failed", error="timeout")
    bench.reserve(lost)
    bench.settle(lost)
    bench.finish()
    later = NOW + timedelta(days=40)
    with pytest.raises(BudgetError, match="another tenant"):
        bench.budgets.close_out(Scope("globex"), later, OWNER, later)
    # Runs that ended before the moment, in the scope: not this one yet, and not elsewhere.
    assert bench.budgets.close_out(ACME, NOW, OWNER, later) == []
    assert bench.budgets.close_out(Scope("acme", frozenset({"website"})), later, OWNER, later) == []
    assert bench.budgets.close_out(ACME, later, OWNER, later) == [(RUN, lost.agent_run_id)]
    assert bench.budgets.close_out(ACME, later, OWNER, later) == []
    account = bench.budgets.account(RUN)
    # The held amount is no longer waited for. It never became a cost.
    assert (account.unresolved, account.outstanding) == (0, False)
    assert total(store, "agent_router_written_off_usd_total", previous="unresolved") == HELD
    assert total(store, "agent_router_cost_usd_total") is None
    assert store.prune(ACME, later).runs == 1


def test_a_run_ended_when_its_result_says_however_late_its_end_is_recorded(
    store: UsageStore,
) -> None:
    """A run's end recorded days after its result (by the next start's ``reconcile``), and
    after something else was recorded of the run, is still the run's end for a cutoff by age:
    pruning and the operator's close-out count it alike (ADR 0029). The log's own times stay
    as they were written."""
    bench = Bench(store)
    billed = _metered(1, node="a", state="failed", error="timeout")
    lost = _metered(2, node="b", state="failed", error="timeout")
    for run in (billed, lost):
        bench.reserve(run)
        bench.settle(run)
    ended = NOW + timedelta(minutes=5)  # the result's ``finished_at``
    # A bill for one of its dispatches arrives two days on, before its end is recorded.
    charged = Cost(basis="measured", usd=_usd("0.0031"))
    bench.budgets.reconcile(RUN, billed.agent_run_id, charged, NOW + timedelta(days=2))
    bench.finish(after=timedelta(days=1))
    account = bench.budgets.account(RUN)
    # Recorded after the bill, which is later than it was asked for: the log's times only
    # go forward.
    assert account.ended is not None and account.ended.at == NOW + timedelta(days=2)
    assert account.ended.event.finished_at == ended
    day = NOW + timedelta(days=1)
    assert store.ended(ACME, ended) == []
    assert store.ended(ACME, day) == [RUN]
    later = NOW + timedelta(days=4)
    assert bench.budgets.close_out(ACME, day, OWNER, later) == [(RUN, lost.agent_run_id)]
    assert store.prune(ACME, day).runs == 1


def test_a_late_bill_does_not_stop_the_other_amounts_from_being_closed(
    store: UsageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is open is decided in the transaction that closes it, amount by amount."""
    bench = Bench(store)
    billed = _metered(1, node="a", state="failed", error="timeout")
    lost = _metered(2, node="b", state="failed", error="timeout")
    for run in (billed, lost):
        bench.reserve(run)
        bench.settle(run)
    bench.finish()
    later = NOW + timedelta(days=40)
    charged = Cost(basis="measured", usd=_usd("0.0031"))
    listed = store.ended

    def and_then_a_bill(scope: Scope, before: datetime) -> list[str]:
        """The runs are listed, and before the first of them is closed a bill arrives."""
        runs = listed(scope, before)
        bench.budgets.reconcile(RUN, billed.agent_run_id, charged, later)
        # A run that was forgotten in between is on the list as well.
        return ["run_0000000000000000000000000000dead", *runs]

    monkeypatch.setattr(store, "ended", and_then_a_bill)
    assert bench.budgets.close_out(ACME, later, OWNER, later) == [(RUN, lost.agent_run_id)]
    monkeypatch.undo()
    account = bench.budgets.account(RUN)
    first, second = account.holds
    assert (first.state, first.counted_usd, first.written_off) == ("measured", charged.usd, False)
    assert (second.state, second.written_off) == ("unresolved", True)
    assert not account.outstanding and bench.kinds().count("charge_written_off") == 1
    assert total(store, "agent_router_written_off_usd_total") == HELD
    assert total(store, "agent_router_cost_usd_total", basis="measured") == charged.usd
    assert bench.budgets.close_out(ACME, later, OWNER, later) == []
    # A run that ended after the moment asked for is not closed, also when it is asked by id.
    assert store.ended(ACME, NOW) == [] and store.ended(ACME, later) == [RUN]


def _ended_at_will(path: Path) -> Bench:
    """A run on a SQLite file, whose dispatch was settled and whose end is yet to come."""
    bench = Bench(SqliteUsageStore(path))
    lost = _metered(1, node="a", state="failed", error="timeout")
    bench.reserve(lost)
    bench.settle(lost)
    return bench


def test_a_step_that_waited_for_the_store_does_not_change_a_snapshot_of_a_moment_past(
    tmp_path: Path,
) -> None:
    """A step that waits for another writer's transaction (a locked database) is dated by the
    clock once the store is its own: not before what a reader saw while it waited. A snapshot
    ``as_of`` a moment that passed while it waited is the same after it (ADR 0029)."""
    path = tmp_path / USAGE_FILE
    bench = _ended_at_will(path)
    cut = NOW + timedelta(hours=1)
    seen = SqliteUsageStore(path).histories(ACME, as_of=cut)
    times = [NOW + timedelta(minutes=6)]
    late = Budgets(SqliteUsageStore(path), clock=lambda: times[0])
    held, release = threading.Event(), threading.Event()

    def holding() -> None:
        with SqliteUsageStore(path)._writing():
            held.set()
            release.wait(30)

    holder = threading.Thread(target=holding)
    holder.start()
    assert held.wait(30)
    writer = threading.Thread(
        target=late.finish,
        args=(bench.identity, bench.result(), FALLBACK.registry, NOW + timedelta(minutes=5)),
    )
    writer.start()
    writer.join(timeout=0.5)  # waiting for the store
    assert writer.is_alive()
    times[0] = cut + timedelta(minutes=1)
    release.set()
    holder.join(30)
    writer.join(30)
    account = late.account(RUN)
    assert account.ended is not None and account.ended.at == cut + timedelta(minutes=1)
    assert account.ended.event.finished_at == NOW + timedelta(minutes=5)
    assert SqliteUsageStore(path).histories(ACME, as_of=cut) == seen


def test_a_snapshot_of_a_moment_past_waits_for_the_write_under_way(tmp_path: Path) -> None:
    """A step whose transaction began before a snapshot is read is in it whole: the snapshot
    waits for it, and reads the same whenever it is read again (ADR 0029)."""
    path = tmp_path / USAGE_FILE
    bench = _ended_at_will(path)
    cut = NOW + timedelta(hours=1)
    inside, go = threading.Event(), threading.Event()

    def pausing() -> datetime:
        inside.set()
        go.wait(30)
        return NOW + timedelta(minutes=6)

    writing = Budgets(SqliteUsageStore(path), clock=pausing)
    # Opened before the write begins: opening a store waits for the writes under way itself.
    reading = SqliteUsageStore(path)
    writer = threading.Thread(
        target=writing.finish,
        args=(bench.identity, bench.result(), FALLBACK.registry, NOW + timedelta(minutes=5)),
    )
    writer.start()
    assert inside.wait(30)
    read: list[list[UsageEvent]] = []
    reader = threading.Thread(target=lambda: read.append(reading.histories(ACME, as_of=cut)))
    reader.start()
    reader.join(timeout=1.0)  # waiting for the write
    go.set()
    writer.join(30)
    reader.join(30)
    [snapshot] = read
    assert "run_finished" in [line.event.kind for line in snapshot]
    assert SqliteUsageStore(path).histories(ACME, as_of=cut) == snapshot


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
@pytest.mark.parametrize("written", ["run_accepted", "client_overhead"])
def test_a_record_of_no_step_that_waited_for_the_store_is_dated_once_it_has_it(
    tmp_path: Path, kind: str, written: str
) -> None:
    """An account opened, and a client's overhead, are dated by the clock once the store is
    the writer's, as a step is: not before what a reader saw while they waited (ADR 0029)."""
    path = tmp_path / USAGE_FILE
    store: UsageStore = MemoryUsageStore() if kind == "memory" else SqliteUsageStore(path)
    cut = NOW + timedelta(hours=1)
    times = [NOW + timedelta(minutes=6)]
    late = Budgets(store, clock=lambda: times[0])
    held, release = threading.Event(), threading.Event()

    def holding() -> None:
        if isinstance(store, MemoryUsageStore):
            with store._lock:
                held.set()
                release.wait(30)
        else:
            with SqliteUsageStore(path)._writing():
                held.set()
                release.wait(30)

    def writing() -> None:
        if written == "run_accepted":
            late.open(
                FALLBACK.identity, FALLBACK.request, FALLBACK.policy(), FALLBACK.registry, NOW
            )
        else:
            late.observe_client(
                "acme",
                "infra",
                FALLBACK.request.client,
                NOW,
                basis="measured",
                installed_context_tokens=1200,
            )

    holder = threading.Thread(target=holding)
    holder.start()
    assert held.wait(30)
    writer = threading.Thread(target=writing)
    writer.start()
    writer.join(timeout=0.5)  # waiting for the store
    assert writer.is_alive()
    times[0] = cut + timedelta(minutes=1)
    release.set()
    holder.join(30)
    writer.join(30)
    [line] = [one for one in store.events(ACME) if one.event.kind == written]
    assert line.at == cut + timedelta(minutes=1)
    assert [one for one in store.histories(ACME, as_of=cut) if one.event.kind == written] == []


def test_a_snapshot_is_not_read_inside_a_write_of_its_own_store(tmp_path: Path) -> None:
    """It would wait for the write it is read in, which waits for it: it is refused at once,
    also through another store object of the same file."""
    store = SqliteUsageStore(tmp_path / USAGE_FILE)
    other = SqliteUsageStore(tmp_path / USAGE_FILE)
    for reader in (store, other):
        began = time.monotonic()
        with store.transaction(), pytest.raises(UsageStoreError, match="inside a write"):
            reader.histories(ACME, as_of=NOW)
        assert time.monotonic() - began < 5
    assert store.histories(ACME, as_of=NOW) == other.histories(ACME, as_of=NOW) == []


# --- the store ------------------------------------------------------------------------------------


@pytest.mark.parametrize("failing", ["run_accepted", "dispatch_reserved", "run_finished"])
def test_a_step_is_recorded_whole_or_not_at_all(
    store: UsageStore, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """The account, its event and what the event adds to the totals are there together."""
    from agent_router.budget import store as module

    real = module.samples

    def broken(event: UsageEvent) -> Iterator[Sample]:
        if event.event.kind == failing:
            raise RuntimeError("no samples today")
        return real(event)

    def state() -> tuple[Account | None, list[UsageEvent], list[Any]]:
        return store.account(RUN), store.events(ACME), sorted(store.series(ACME))

    run = _metered(1, cost=_measured("0.004"))
    if failing == "run_accepted":
        monkeypatch.setattr(module, "samples", broken)
        with pytest.raises(RuntimeError):
            Bench(store)
        assert state() == (None, [], [])
        return
    bench = Bench(store)
    if failing == "run_finished":
        bench.reserve(run)
        bench.settle(run)
    before = state()
    monkeypatch.setattr(module, "samples", broken)
    with pytest.raises(RuntimeError):
        bench.finish() if failing == "run_finished" else bench.reserve(run)
    assert state() == before
    # Nothing was left half done: the step can be made when the fault is gone.
    monkeypatch.undo()
    if failing == "run_finished":
        assert bench.finish().event.kind == "run_finished"
    else:
        assert bench.reserve(run).outcome == "new"


def test_a_stored_account_is_checked_as_it_is_loaded(store: UsageStore) -> None:
    """A hold that contradicts itself is refused, wherever it was written."""
    bench = Bench(store)
    lost = _metered(1, node="a", state="failed", error="timeout")
    paid = _of("claude-sonnet", 2, "b")
    for run in (lost, paid):
        bench.reserve(run)
        bench.settle(run)
    document = json.loads(bench.budgets.account(RUN).canonical_json())
    assert Account.parse(document) == bench.budgets.account(RUN)
    unresolved, subscription = document["holds"]
    assert (unresolved["state"], subscription["state"]) == ("unresolved", "subscription")
    bench.finish()
    ended = json.loads(bench.budgets.account(RUN).canonical_json())["ended"]
    as_plan = {**ended, "event": {**ended["event"], "mode": "plan"}}
    terms = unresolved["terms"]

    def changed(at: int, **changes: Any) -> dict[str, Any]:
        holds = [dict(hold) for hold in document["holds"]]
        holds[at].update(changes)
        return {**document, "holds": holds}

    for wrong, why in (
        (changed(0, counted_usd="0"), "counts what was held"),
        (changed(0, state="released", counted_usd="0"), "never launched"),
        (changed(0, state="subscription", counted_usd="0"), "under a subscription counts as one"),
        (changed(0, reconciled=True), "a reconciled charge is a measured one"),
        (changed(1, held_usd="0.01"), "nothing is held for a subscription"),
        (changed(1, state="unresolved"), "only a metered dispatch"),
        (changed(1, written_off=True), "only an unresolved or estimated amount"),
        (changed(1, state="open", record=None) | {"ended": ended}, "run ends when"),
        ({**document, "ended": as_plan}, "ends in the mode it was accepted in"),
        ({**document, "recorded_at": "2026-12-01T00:00:00Z"}, "no record from before"),
        # A hold is what its own limits and rates make, to the micro-dollar.
        (changed(0, held_usd="0", counted_usd="0"), "what its limits can cost at its rates"),
        (changed(0, held_usd="0.021999", counted_usd="0.021999"), "what its limits can cost"),
        (changed(0, terms={**terms, "input_tokens": 40000}), "what its limits can cost"),
        (changed(0, terms={**terms, "output_usd_per_mtok": None}), "states the rates"),
        (changed(0, record=None), "its record from the moment it is settled"),
        (
            changed(0, terms={**terms, "input_tokens": MAX_DISPATCH_TOKENS + 1}),
            "less than or equal",
        ),
        ({**document, "ceiling_usd": "50"}, "never above the policy's"),
        ({**document, "stated_usd": "0.5"}, "never above what its owner stated"),
        ({**document, "holds": [*document["holds"], document["holds"][0]]}, "one place"),
    ):
        with pytest.raises(ValidationError, match=why):
            Account.parse(wrong)


def test_a_store_of_another_format_is_refused_before_anything_is_read(tmp_path: Path) -> None:
    """The file holds money that is still open. A release that cannot read it does not write it."""
    path = tmp_path / USAGE_FILE
    bench = Bench(SqliteUsageStore(path))
    run = _metered(1, state="failed", error="timeout")
    bench.reserve(run)
    bench.settle(run)

    def stamped(version: int | None = None) -> tuple[int, list[str]]:
        """The file's format number and everything kept in it; with a number, after setting it."""
        db = sqlite3.connect(path)
        try:
            if version is not None:
                db.execute(f"PRAGMA user_version = {version}")
                db.commit()
            return int(db.execute("PRAGMA user_version").fetchone()[0]), list(db.iterdump())
        finally:
            db.close()

    found, content = stamped()
    assert found == FORMAT and any("dispatch_settled" in line for line in content)
    # Format 4 is brought to 5 as it is opened (``_CONVERTIBLE``): one before it is refused.
    for other in (FORMAT + 1, FORMAT - 2):
        stamped(other)
        with pytest.raises(UsageStoreError, match=f"format {other} and this release reads") as no:
            SqliteUsageStore(path)
        # The message says what to do, and the file is left as it was found.
        assert "the release that wrote it" in str(no.value)
        assert stamped() == (other, content)
    stamped(FORMAT)
    assert Budgets(SqliteUsageStore(path)).account(RUN).unresolved == HELD

    # A file an earlier release made: tables of its own, and no number.
    old = tmp_path / "old" / USAGE_FILE
    old.parent.mkdir(mode=0o700)
    db = sqlite3.connect(old)
    db.execute("CREATE TABLE accounts (run_id TEXT PRIMARY KEY, state TEXT NOT NULL)")
    db.commit()
    db.close()
    os.chmod(old, 0o600)
    with pytest.raises(UsageStoreError, match="format 0 and this release reads"):
        SqliteUsageStore(old)
    listing = "SELECT name FROM sqlite_master WHERE type = 'table'"
    tables = sqlite3.connect(old).execute(listing).fetchall()
    assert tables == [("accounts",)]

    # A file that is somebody else's altogether, with no number and a table of
    # any name: also one a pattern for SQLite's own tables would take for one
    # of them. And one that holds nothing but what a dropped table left behind.
    def made(name: str, *statements: str) -> Path:
        path = tmp_path / name / USAGE_FILE
        path.parent.mkdir(mode=0o700)
        db = sqlite3.connect(path)
        for statement in statements:
            db.execute(statement)
        db.commit()
        db.close()
        os.chmod(path, 0o600)
        return path

    foreign = (
        made("cache", "CREATE TABLE sqlitecache (k TEXT)", "INSERT INTO sqlitecache VALUES ('v')"),
        made("upper", "CREATE TABLE SQLITEXcache (k TEXT)"),
        made("view", "CREATE VIEW seen AS SELECT 1 AS one"),
        made("left", "CREATE TABLE t (n INTEGER PRIMARY KEY AUTOINCREMENT)", "DROP TABLE t"),
    )
    for path in foreign:
        content = hashlib.sha256(path.read_bytes()).hexdigest()
        with pytest.raises(UsageStoreError, match="format 0 and this release reads"):
            SqliteUsageStore(path)
        # Byte for byte as it was found, and nothing beside it.
        assert hashlib.sha256(path.read_bytes()).hexdigest() == content, path.parent.name
        assert [entry.name for entry in path.parent.iterdir()] == [USAGE_FILE]
    # A file with nothing in it is a new one, and from then on says whose it is.
    empty = made("empty")
    SqliteUsageStore(empty)

    def stated(path: Path) -> tuple[int, int]:
        db = sqlite3.connect(path)
        try:
            (application,) = db.execute("PRAGMA application_id").fetchone()
            (version,) = db.execute("PRAGMA user_version").fetchone()
            return application, version
        finally:
            db.close()

    assert stated(empty) == (APPLICATION, FORMAT)

    # A file that says it is another application's is not the router's to
    # initialize, however empty it is. Neither is one that claims this format
    # and not to be a usage store.
    others = (
        made("named", "PRAGMA application_id = 17391"),
        made("named-with-tables", "PRAGMA application_id = 17391", "CREATE TABLE t (k TEXT)"),
        made(
            "named-as-this-format",
            "PRAGMA application_id = 17391",
            f"PRAGMA user_version = {FORMAT}",
        ),
        made(
            "unnamed-as-this-format",
            "CREATE TABLE accounts (k TEXT)",
            f"PRAGMA user_version = {FORMAT}",
        ),
        made("unnamed-as-a-later-format", f"PRAGMA user_version = {FORMAT + 1}"),
    )
    for path in others:
        content = hashlib.sha256(path.read_bytes()).hexdigest()
        with pytest.raises(UsageStoreError, match="not a usage store") as no:
            SqliteUsageStore(path)
        assert "was not changed" in str(no.value)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == content, path.parent.name
        assert [entry.name for entry in path.parent.iterdir()] == [USAGE_FILE]
    # A usage store of a later release says so and is told from those.
    later = made(
        "later", f"PRAGMA application_id = {APPLICATION}", f"PRAGMA user_version = {FORMAT + 1}"
    )
    content = hashlib.sha256(later.read_bytes()).hexdigest()
    with pytest.raises(UsageStoreError, match=f"format {FORMAT + 1} and this release reads"):
        SqliteUsageStore(later)
    assert hashlib.sha256(later.read_bytes()).hexdigest() == content


def test_a_store_of_the_release_before_is_refused_with_its_money(tmp_path: Path) -> None:
    """Format 2 kept digests of records as they were spelled. This release cannot replay them.

    The file is one the release before wrote (``tests/data/usage-format-2.sql``,
    its content as SQL): a dispatch settled at USD 0.004 whose record said its
    end at +01:00, and a failed one whose hold of USD 0.022 is unresolved. Read
    as this release's it would open, and then refuse the retry of that very
    settlement and every result of the run.
    """
    path = tmp_path / "state" / USAGE_FILE
    path.parent.mkdir(mode=0o700)
    db = sqlite3.connect(path)
    db.executescript((ROOT / "tests" / "data" / "usage-format-2.sql").read_text())
    db.execute("PRAGMA user_version = 2")
    db.commit()
    (state,) = db.execute("SELECT state FROM accounts").fetchone()
    db.close()
    os.chmod(path, 0o600)
    content = hashlib.sha256(path.read_bytes()).hexdigest()

    refused = f"format 2 and this release reads format {FORMAT}"
    with pytest.raises(UsageStoreError, match=refused) as no:
        SqliteUsageStore(path)
    assert "the release that wrote it" in str(no.value)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == content
    assert [entry.name for entry in path.parent.iterdir()] == [USAGE_FILE]

    # Why it has to be refused: the receipt of the settled dispatch is the
    # digest of a spelling. The same record as this release reads it, written
    # with either offset, has another one, so it could never be offered again.
    settled, unresolved = json.loads(state)["holds"]
    assert (settled["state"], unresolved["state"]) == ("measured", "unresolved")
    assert _usd(unresolved["held_usd"]) == HELD
    paid = _metered(1, cost=_measured("0.004"))
    document = paid.model_dump(mode="json", exclude_none=True)
    assert paid.finished_at is not None
    local = paid.finished_at.astimezone(timezone(timedelta(hours=1))).isoformat()
    again = AgentRun.parse({**document, "finished_at": local})
    assert settled["terms"]["authorized"] == paid.authorization()
    assert settled["record"] not in {paid.content_digest(), again.content_digest()}


def _files(directory: Path) -> dict[str, str]:
    """Every file of a directory, with the digest of its bytes."""
    return {
        entry.name: hashlib.sha256(entry.read_bytes()).hexdigest()
        for entry in sorted(directory.iterdir())
    }


def _restored(source: Path, target: Path) -> Path:
    """A state directory with a database and what lies beside it, as a backup brings it back."""
    target.mkdir(mode=0o700)
    for entry in source.iterdir():
        shutil.copyfile(entry, target / entry.name)
        os.chmod(target / entry.name, 0o600)
    return target / USAGE_FILE


def _format_2(path: Path) -> None:
    """The store the release before wrote, with USD 0.022 unresolved in it."""
    db = sqlite3.connect(path)
    db.executescript((ROOT / "tests" / "data" / "usage-format-2.sql").read_text())
    db.execute("PRAGMA user_version = 2")
    db.commit()
    db.close()


def _refused_as_found(path: Path, message: str) -> None:
    """The store is refused, and the file and everything beside it is as it was."""
    before = _files(path.parent)
    with pytest.raises(UsageStoreError, match=message):
        SqliteUsageStore(path)
    assert _files(path.parent) == before


def test_a_refused_database_keeps_its_write_ahead_log(tmp_path: Path) -> None:
    """A database is told by its bytes, its log included, and SQLite never opens a refused one.

    Opening is a change: SQLite replays a write-ahead log into the database
    and removes it. These are databases as a backup taken from a running
    program restores them, with what was committed still in the log.
    """

    def logged(name: str, prepare: Callable[[Path], None], *statements: str) -> Path:
        origin = tmp_path / f"{name}-running"
        origin.mkdir(mode=0o700)
        prepare(origin / USAGE_FILE)
        db = sqlite3.connect(origin / USAGE_FILE)
        try:
            assert db.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
            db.execute("PRAGMA wal_autocheckpoint = 0")
            for statement in statements:
                db.execute(statement)
            db.commit()
            # Taken while the program has the database open: nothing was checkpointed.
            copy = _restored(origin, tmp_path / name)
        finally:
            db.close()
        assert sorted(entry.name for entry in copy.parent.iterdir()) == [
            USAGE_FILE,
            f"{USAGE_FILE}-shm",
            f"{USAGE_FILE}-wal",
        ]
        assert Path(f"{copy}-wal").stat().st_size > 0
        return copy

    def nothing(path: Path) -> None:
        return None

    def ours(path: Path) -> None:
        bench = Bench(SqliteUsageStore(path))
        run = _metered(1, state="failed", error="timeout")
        bench.reserve(run)
        bench.settle(run)

    dump = (ROOT / "tests" / "data" / "usage-format-2.sql").read_text()
    create = [line for line in dump.splitlines() if line.startswith(("CREATE", "INSERT"))]

    # The store of the release before, all of it still in the log: the file
    # itself is a database with nothing in it, which read alone is a new one.
    legacy = logged("legacy", nothing, *create, "PRAGMA user_version = 2")
    assert states(legacy)[:2] == [State(0, 2, True), State(0, 0, False)]
    _refused_as_found(legacy, f"format 2 and this release reads format {FORMAT}")
    log = Path(f"{legacy}-wal").read_bytes()
    # It is the database it was: the release that wrote it finds its money.
    db = sqlite3.connect(legacy)
    assert db.execute("PRAGMA user_version").fetchone() == (2,)
    (state,) = db.execute("SELECT state FROM accounts").fetchone()
    db.close()
    assert [hold["state"] for hold in json.loads(state)["holds"]] == ["measured", "unresolved"]

    # The same store with its format in the file and later records in the log.
    later = "INSERT INTO series VALUES ('late', '{}', 'acme', 'infra', '1', NULL)"
    _refused_as_found(logged("legacy-file", _format_2, later), "format 2 and this release reads")

    # Somebody else's database.
    other = logged(
        "other",
        nothing,
        "PRAGMA application_id = 17391",
        "CREATE TABLE notes (text TEXT)",
        "INSERT INTO notes VALUES ('kept')",
    )
    assert states(other)[0] == State(17391, 0, True)
    _refused_as_found(other, "not a usage store")
    assert sqlite3.connect(other).execute("SELECT text FROM notes").fetchall() == [("kept",)]

    # This release's store, which a later release has since made its own: the
    # file still says this release's format and the log says the next one.
    upgraded = logged("upgraded", ours, f"PRAGMA user_version = {FORMAT + 1}")
    assert states(upgraded)[:2] == [
        State(APPLICATION, FORMAT + 1, True),
        State(APPLICATION, FORMAT, True),
    ]
    _refused_as_found(upgraded, f"format {FORMAT + 1} and this release reads format {FORMAT}")

    # This release's store with its last records in the log is this release's:
    # it is opened, SQLite recovers it, and what was held is held.
    row = "INSERT INTO series VALUES ('late', '{}', 'acme', 'infra', '1', NULL)"
    kept = logged("kept", ours, row)
    # A last frame that was never finished is not read as one, as SQLite does not.
    with open(f"{kept}-wal", "ab") as unfinished:
        unfinished.write(struct.pack(">I", 1) + b"\0" * 40)
    assert set(states(kept)) == {State(APPLICATION, FORMAT, True)}
    store = SqliteUsageStore(kept)
    assert Budgets(store).account(RUN).unresolved == HELD
    assert ("late", (), Decimal(1)) in [(n, tuple(lab), v) for n, lab, v in store.series(ACME)]

    # A log or a journal with no database: SQLite would delete it beside the
    # new file. Nothing is made there, and nothing is taken away.
    for beside in ("-wal", "-journal"):
        for empty in (False, True):
            orphan = tmp_path / f"orphan{beside}-{empty}" / USAGE_FILE
            orphan.parent.mkdir(mode=0o700)
            Path(f"{orphan}{beside}").write_bytes(log)
            if empty:
                orphan.touch(mode=0o600)
            _refused_as_found(orphan, "not a usage store")
    # A file that is no database at all.
    text = tmp_path / "text" / USAGE_FILE
    text.parent.mkdir(mode=0o700)
    text.write_text("held: 0.022\n")
    os.chmod(text, 0o600)
    _refused_as_found(text, "not a usage store: it is not an SQLite database")


def _journal(page: bytes, pages: int) -> bytes:
    """A rollback journal that restores one first page: what a crash in a commit leaves."""
    sector, nonce = 512, 0x1234ABCD
    header = bytes.fromhex("d9d505f920a163d7") + struct.pack(
        ">5I", 1, nonce, pages, sector, len(page)
    )
    checksum = nonce + sum(page[at] for at in range(len(page) - 200, 0, -200))
    record = struct.pack(">I", 1) + page + struct.pack(">I", checksum & 0xFFFFFFFF)
    return header.ljust(sector, b"\0") + record


def test_a_refused_database_keeps_its_rollback_journal(tmp_path: Path) -> None:
    """A journal a crash left says what the database will be once it is rolled back.

    SQLite plays such a journal back the moment it opens the database. A file
    that reads as this release's and would roll back to another's is refused
    as it lies there, and this release's own crashed store still recovers.
    """

    def crashed(name: str, prepare: Callable[[Path], None], *statements: str) -> Path:
        """A database whose last transaction changed its first page and died in its commit."""
        path = tmp_path / name / USAGE_FILE
        path.parent.mkdir(mode=0o700)
        prepare(path)
        db = sqlite3.connect(path)
        (size,) = db.execute("PRAGMA page_size").fetchone()
        (pages,) = db.execute("PRAGMA page_count").fetchone()
        first = path.read_bytes()[:size]
        for statement in statements:
            db.execute(statement)
        db.commit()
        db.close()
        assert path.read_bytes()[:size] != first
        Path(f"{path}-journal").write_bytes(_journal(first, pages))
        for entry in path.parent.iterdir():
            os.chmod(entry, 0o600)
        # SQLite takes the journal for what it is: on a copy, the first page comes back.
        copy = _restored(path.parent, tmp_path / f"{name}-opened")
        db = sqlite3.connect(copy)
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        db.close()
        assert copy.read_bytes()[:size] == first and not Path(f"{copy}-journal").exists()
        return path

    def ours(path: Path) -> None:
        bench = Bench(SqliteUsageStore(path))
        run = _metered(1, state="failed", error="timeout")
        bench.reserve(run)
        bench.settle(run)

    # The store of the release before, relabelled as this release's by a
    # transaction that did not finish: read alone, the file is this release's format.
    relabelled = crashed(
        "relabelled",
        _format_2,
        f"PRAGMA application_id = {APPLICATION}",
        f"PRAGMA user_version = {FORMAT}",
    )
    assert states(relabelled) == [State(APPLICATION, FORMAT, True), State(0, 2, True)]
    _refused_as_found(relabelled, f"format 2 and this release reads format {FORMAT}")

    # This release's store, and a later release that died while making it its own.
    upgrading = crashed("upgrading", ours, f"PRAGMA user_version = {FORMAT + 1}")
    assert states(upgrading) == [
        State(APPLICATION, FORMAT + 1, True),
        State(APPLICATION, FORMAT, True),
    ]
    _refused_as_found(upgrading, f"format {FORMAT + 1} and this release reads format {FORMAT}")

    # This release's store after a crash of its own: both states are its own,
    # SQLite rolls the transaction back, and what was held is held.
    own = crashed("own", ours, f"PRAGMA user_version = {FORMAT}")
    assert set(states(own)) == {State(APPLICATION, FORMAT, True)}
    assert Budgets(SqliteUsageStore(own)).account(RUN).unresolved == HELD
    assert not Path(f"{own}-journal").exists()

    # A store whose writer is alive, in the middle of a transaction, is a
    # store with a journal beside it as well. The next one waits its turn.
    live = tmp_path / "live" / USAGE_FILE
    live.parent.mkdir(mode=0o700)
    ours(live)
    writer = sqlite3.connect(live, isolation_level=None)
    writer.execute("PRAGMA cache_size = 1")
    writer.execute("BEGIN IMMEDIATE")
    filler = "x" * 2000
    writer.executemany(
        "INSERT INTO events (at, tenant, project, kind, body) "
        "VALUES ('t', 'acme', 'infra', 'k', ?)",
        [(filler,)] * 400,
    )
    assert Path(f"{live}-journal").stat().st_size > 0
    assert set(states(live)) == {State(APPLICATION, FORMAT, True)}
    # A copy taken now is what a crash at this moment leaves: pages of the
    # unfinished transaction in the file, and the journal to take them out.
    crash = _restored(live.parent, tmp_path / "live-crashed")
    writer.execute("ROLLBACK")
    writer.close()
    store = SqliteUsageStore(crash)
    assert Budgets(store).account(RUN).unresolved == HELD
    assert [event.event.kind for event in store.events(ACME)] == [
        "run_accepted",
        "dispatch_reserved",
        "dispatch_launched",
        "dispatch_settled",
    ]
    db = sqlite3.connect(crash)
    assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    db.close()


def _another_process_can_write(path: Path) -> bool:
    """Whether a process that is not this one gets the database's write lock right now."""
    probe = (
        "import sqlite3, sys\n"
        "db = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)\n"
        "try:\n"
        "    db.execute('BEGIN IMMEDIATE')\n"
        "except sqlite3.OperationalError:\n"
        "    print('waits')\n"
        "else:\n"
        "    db.execute('ROLLBACK')\n"
        "    print('writes')\n"
    )
    said = subprocess.run(
        [sys.executable, "-I", "-S", "-c", probe, str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return {"waits": False, "writes": True}[said.stdout.strip()]


def test_looking_at_the_store_takes_no_lock_from_a_writer(tmp_path: Path) -> None:
    """A second opening of the store beside a transaction leaves the writer its locks.

    The locks of an SQLite connection are the process's, and the system drops
    them when the process closes any descriptor of the file. So this process
    never has one: the file is made and read by another process.
    """
    path = tmp_path / "state" / USAGE_FILE
    path.parent.mkdir(mode=0o700)
    store = SqliteUsageStore(path)
    Bench(store)
    row = "INSERT INTO series VALUES ('held', '{}', 'acme', 'infra', '1', NULL)"
    with store._writing() as db:
        db.execute(row)
        assert not _another_process_can_write(path)
        # Everything an opening does before SQLite: the ownership, the making
        # of the file and the reading of its bytes.
        assert store._own().states == (State(APPLICATION, FORMAT, True),)
        assert states(path) == [State(APPLICATION, FORMAT, True)]
        assert not _another_process_can_write(path)
        # A whole second opening waits for the writer, as any writer does.
        opened: list[SqliteUsageStore] = []
        second = threading.Thread(target=lambda: opened.append(SqliteUsageStore(path)))
        second.start()
        second.join(1)
        assert second.is_alive() and not opened
        assert not _another_process_can_write(path)
    second.join(60)
    assert len(opened) == 1 and _another_process_can_write(path)
    assert ("held", (), Decimal(1)) in [(n, tuple(lab), v) for n, lab, v in store.series(ACME)]

    # What the precaution is against: the same look from inside this process.
    # (The writer has changed nothing here, so the lock it loses loses nothing.)
    with store._writing():
        assert not _another_process_can_write(path)
        os.close(os.open(path, os.O_RDONLY))
        assert _another_process_can_write(path)


def test_a_first_start_in_progress_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two processes that start a new store at once both get it, and so does one after a kill.

    Until the first start commits, the file is empty and a journal lies
    beside it. That journal holds no page: the database had none. It is not
    the journal of somebody's lost database, and the second start waits for
    the first one's lock as it waits for any writer.
    """
    path = tmp_path / "state" / USAGE_FILE
    path.parent.mkdir(mode=0o700)
    journal = Path(f"{path}-journal")
    reached, proceed = threading.Event(), threading.Event()
    connect = sqlite3.connect

    def pausing(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)

        def before(statement: str) -> None:
            # The schema is made and the file does not say yet whose it is.
            if statement.startswith("PRAGMA application_id =") and not reached.is_set():
                reached.set()
                proceed.wait(60)

        db.set_trace_callback(before)
        return db

    monkeypatch.setattr(sqlite3, "connect", pausing)
    started: list[SqliteUsageStore] = []
    failed: list[BaseException] = []

    def start() -> None:
        try:
            started.append(SqliteUsageStore(path))
        except BaseException as error:
            failed.append(error)

    first = threading.Thread(target=start)
    first.start()
    assert reached.wait(60)
    try:
        assert path.stat().st_size == 0 and journal.stat().st_size > 0
        assert states(path) == []
        # The bytes a start leaves when it is killed here, and the same
        # where the empty file was then removed.
        killed = _restored(path.parent, tmp_path / "killed")
        gone = _restored(path.parent, tmp_path / "gone")
        gone.unlink()
        second = threading.Thread(target=start)
        second.start()
        second.join(1)
        assert second.is_alive() and not failed
    finally:
        proceed.set()
    first.join(60)
    second.join(60)
    assert not failed and len(started) == 2
    db = connect(path)
    assert db.execute("PRAGMA application_id").fetchone() == (APPLICATION,)
    assert db.execute("PRAGMA user_version").fetchone() == (FORMAT,)
    assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    db.close()
    for store in started:
        Bench(store)

    # The start that was killed: nothing was in it, and the next one starts.
    assert killed.stat().st_size == 0 and Path(f"{killed}-journal").stat().st_size > 0
    for left_behind in (killed, gone):
        Bench(SqliteUsageStore(left_behind))
        assert not Path(f"{left_behind}-journal").exists()
    # A journal that says its database had pages is somebody's, also when no
    # page is in it, and stays where it is.
    for there in (True, False):
        left = tmp_path / f"left-{there}" / USAGE_FILE
        left.parent.mkdir(mode=0o700)
        Path(f"{left}-journal").write_bytes(_journal(b"\0" * 512, 7)[:512])
        if there:
            left.touch(mode=0o600)
        _refused_as_found(left, "not a usage store")


def _format_4(directory: Path) -> Path:
    """A store of format 4 as the release before TCD-108 (f8c283e) wrote it, with its own code
    (``tests/data/usage-format-4.sql``, its content as SQL): what the stores of an installation
    hold when this release first opens them."""
    directory.mkdir(mode=0o700)
    path = directory / USAGE_FILE
    db = sqlite3.connect(path)
    try:
        db.executescript((ROOT / "tests" / "data" / "usage-format-4.sql").read_text())
        db.execute(f"PRAGMA application_id = {APPLICATION}")
        db.execute("PRAGMA user_version = 4")
        db.commit()
    finally:
        db.close()
    os.chmod(path, 0o600)
    return path


def _tables(path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table of a file but those of the index of run ends."""
    db = sqlite3.connect(path)
    try:
        names = db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'run_ends%'"
        ).fetchall()
        return {name: db.execute(f'SELECT * FROM "{name}"').fetchall() for (name,) in names}
    finally:
        db.close()


def _old_prune(path: Path, run_id: str) -> None:
    """A run forgotten by a supervisor of the release before, still running: its rows go as
    that release's ``prune`` deletes them, with nothing of this release's code."""
    db = sqlite3.connect(path)
    try:
        db.execute("DELETE FROM accounts WHERE run_id = ?", (run_id,))
        db.execute("DELETE FROM events WHERE run_id = ?", (run_id,))
        db.commit()
    finally:
        db.close()


def test_a_store_of_the_release_before_is_brought_to_its_format_as_it_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An installation's stores are of format 4. This release opens one as the release before
    wrote it, with no step by hand: the transaction that opens it gives it the index of run
    ends, and nothing it held changes. Its account and receipts are this release's: the run
    opens again and a settlement offered again is the one it holds. The ends in its log are
    read into the index once, at the first cutoff by age; a cutoff after that reads only the
    ends written since, also those a supervisor of the release before, still running, writes,
    and an end that supervisor deletes leaves the index with it. Every cutoff answers what the
    release before answered for the same file, in its order."""
    from agent_router.budget import store as stores

    path = _format_4(tmp_path / "state")
    before = _tables(path)
    c1, c2, c5, c6 = (f"run_{'0' * 30}c{n}" for n in (1, 2, 5, 6))
    #: What the release before answered for the file (``ended``), by days after NOW.
    answered = {
        -1: [],
        0.01: [RUN],
        1.5: [RUN, c5],
        2.5: [RUN, c6, c5],
        5: [RUN, c1, c6, c5],
        30: [RUN, c1, c5, c6],
    }
    parse = stores.UsageEvent.parse
    parsed: list[str] = []

    def counted(body: str) -> UsageEvent:
        parsed.append(body)
        return parse(body)

    monkeypatch.setattr(stores, "UsageEvent", SimpleNamespace(parse=counted))
    again = SqliteUsageStore(path)
    db = sqlite3.connect(path)
    try:
        assert db.execute("PRAGMA user_version").fetchone() == (FORMAT,)
    finally:
        db.close()
    assert parsed == []  # opened without reading the log
    assert _tables(path) == before
    monkeypatch.setattr(stores, "UsageEvent", UsageEvent)
    bench = Bench(again)
    assert bench.account.outstanding
    lost = _metered(1, state="failed", error="timeout")
    second = _metered(2, "second", cost=_measured("0.0020"))
    assert [hold.agent_run_id for hold in bench.account.holds] == [
        lost.agent_run_id,
        second.agent_run_id,
    ]
    assert bench.settle(second) == bench.account
    assert _tables(path) == before
    monkeypatch.setattr(stores, "UsageEvent", SimpleNamespace(parse=counted))

    for days, runs in answered.items():
        assert again.ended(ACME, NOW + timedelta(days=days)) == runs, days
    assert len(parsed) == 5  # every end in the log, once
    assert again.ended(Scope("acme", frozenset({"elsewhere"})), NOW + timedelta(days=30)) == []
    assert len(parsed) == 5  # nothing written since: nothing read again
    # An end a supervisor of the release before writes, still running: a row as it writes it,
    # a week after the run ended (NOW + 5 minutes, as its result says).
    finished = next(
        UsageEvent.parse(row[-1]) for row in before["events"] if row[-2] == "run_finished"
    )

    written_late = finished.model_copy(update={"run_id": c2, "at": NOW + timedelta(days=7)})
    db = sqlite3.connect(path)
    try:
        db.execute(
            "INSERT INTO events (at, tenant, project, run_id, kind, body) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "2026-12-09T10:00:00.000000Z",
                written_late.tenant,
                written_late.project,
                c2,
                "run_finished",
                written_late.canonical_json(),
            ),
        )
        db.commit()
    finally:
        db.close()
    assert again.ended(ACME, NOW + timedelta(minutes=6)) == [RUN, c2]
    assert len(parsed) == 6  # that one alone
    assert again.ended(ACME, NOW + timedelta(days=30)) == [RUN, c1, c5, c6, c2]
    # A run that supervisor forgets leaves the index as its ends leave the log.
    _old_prune(path, c5)
    assert again.ended(ACME, NOW + timedelta(days=30)) == [RUN, c1, c6, c2]
    # Asked inside a write of this thread, the cutoff is made in it; inside one through
    # another object of the file, which it would wait for, it is refused at once.
    with again.transaction():
        assert again.ended(ACME, NOW + timedelta(days=30)) == [RUN, c1, c6, c2]
    refused = pytest.raises(UsageStoreError, match="inside a write of the same store")
    with SqliteUsageStore(path).transaction(), refused:
        again.ended(ACME, NOW + timedelta(days=30))
    assert len(parsed) == 6
    # The open hold is written off, then every run is forgotten, with its ends.
    written_off = Budgets(again).close_out(ACME, NOW + timedelta(days=30), OWNER, NOW)
    assert [run_id for run_id, _ in written_off] == [RUN]
    pruned = again.prune(ACME, NOW + timedelta(days=30))
    assert (pruned.runs, pruned.kept_open) == (4, ())
    assert again.prune(ACME, NOW + timedelta(days=30)) == Pruned(0, 0)
    assert again.ended(ACME, NOW + timedelta(days=30)) == []
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT count(*) FROM run_ends").fetchone() == (0,)
    finally:
        db.close()


def test_a_cutoff_seeks_the_ends_of_its_scope_alone(tmp_path: Path) -> None:
    """A cutoff of some projects seeks the ends of those projects by time, and one of a whole
    tenant the tenant's: neither reads the ends of runs outside it, also once the planner has
    statistics of a store whose ends are all in other projects (ADR 0010)."""
    path = tmp_path / USAGE_FILE
    store = SqliteUsageStore(path)
    finished = Bench(store).finish()
    store.append(
        [
            finished.model_copy(update={"run_id": f"run_{n:032x}", "project": project})
            for n, project in enumerate(["infra", "docs"] * 32, start=0x100)
        ]
    )
    nine = Scope("acme", frozenset(f"project-{n}" for n in range(9)))
    assert len(store.ended(ACME, NOW + timedelta(days=1))) == 65
    by_project = "USING INDEX run_ends_by_project (tenant=? AND project=? AND ended_at<?)"
    by_tenant = "USING INDEX run_ends_by_tenant (tenant=? AND ended_at<?)"
    db = sqlite3.connect(path)
    try:
        db.execute("ANALYZE")
        db.commit()
        for scope, used in (
            (nine, by_project),
            (Scope("acme", frozenset({"docs"})), by_project),
            (Scope("acme", frozenset({"docs", "infra"})), by_project),
            (ACME, by_tenant),
        ):
            query, values = SqliteUsageStore._ends_before(scope)
            plan = db.execute(f"EXPLAIN QUERY PLAN {query}", (*values, "2026")).fetchall()
            assert used in " ".join(str(row[-1]) for row in plan), plan
    finally:
        db.close()
    assert store.ended(nine, NOW + timedelta(days=1)) == []


def test_the_log_keeps_the_time_key_the_release_before_wrote(tmp_path: Path) -> None:
    """The time key of the log (``events.at``) is the one the release before wrote, in every
    year: a window or a cutoff of the log finds a record that release wrote, also of a year
    before 1000, which ``strftime`` may write in fewer digits. Only the index of run ends,
    which only this release writes, keys such a year in four digits (ADR 0010)."""
    path = tmp_path / USAGE_FILE
    store = SqliteUsageStore(path)
    moment = datetime(999, 4, 12, 10, tzinfo=UTC)
    Budgets(store, clock=lambda: moment).observe_client(
        "acme",
        "infra",
        FALLBACK.request.client,
        moment,
        basis="measured",
        installed_context_tokens=1200,
    )
    db = sqlite3.connect(path)
    try:
        (at,) = db.execute("SELECT at FROM events").fetchone()
    finally:
        db.close()
    assert at == moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")  # the key of the release before
    april = {"since": datetime(999, 4, 1, tzinfo=UTC), "until": datetime(999, 5, 1, tzinfo=UTC)}
    assert [one.at for one in store.events(ACME, **april)] == [moment]
    assert [one.at for one in store.events(ACME, **april, occurred=True)] == [moment]
    assert store.prune(ACME, datetime(999, 5, 1, tzinfo=UTC)) == Pruned(1, 0)


def test_the_format_covers_what_the_receipts_are_digests_of() -> None:
    """A record that is serialized differently has another digest, and that is another format.

    These are the digests an account keeps of one fixed run. When one of them
    changes because a contract writes a value differently, the files written
    before hold receipts nothing can be offered against any more: raise
    ``FORMAT`` with the change. When only the example changed, the numbers are
    updated.
    """
    bench = Bench(MemoryUsageStore())
    record = _metered(1, cost=_measured("0.004"))
    # 5 added an index of run ends (TCD-108), and no digest changed.
    assert FORMAT == 5
    assert (
        bench.identity.content_digest(),
        record.authorization(),
        record.content_digest(),
        blocked([record]).content_digest(),
    ) == GOLDEN


def test_a_field_added_to_a_result_leaves_the_digest_of_one_that_does_not_use_it() -> None:
    """A run that ended before ADR 0023 ends again with the result it recorded (TCD-88)."""
    record = blocked([_metered(1, cost=_measured("0.004"))])
    assert record.delivery is None and record.answer is None
    assert '"answer"' not in record.canonical_json()
    assert '"delivery"' not in record.canonical_json()
    assert '"investigation"' not in record.canonical_json()  # ADR 0025
    assert '"answer":null' in json.dumps(record.model_dump(mode="json"), separators=(",", ":"))
    found = Answer(text="found", digest=text_digest("found"), nodes=("fix-typo",))
    answered = record.model_copy(update={"answer": found})
    assert answered.content_digest() != record.content_digest()


def test_the_usage_store_is_a_file_of_the_routers_own(tmp_path: Path) -> None:
    path = tmp_path / "state" / USAGE_FILE
    with pytest.raises(UsageStoreError, match="the state directory is missing or unreadable"):
        SqliteUsageStore(path)
    path.parent.mkdir(mode=0o700)
    Bench(SqliteUsageStore(path))
    assert path.stat().st_mode & 0o777 == 0o600

    os.chmod(path, 0o660)
    with pytest.raises(UsageStoreError, match="the usage store is"):
        SqliteUsageStore(path)
    # A file that came back from a backup readable by others: the log names
    # people, tickets and amounts, and a reader's scope means nothing to cat.
    for mode in (0o640, 0o604):
        os.chmod(path, mode)
        with pytest.raises(UsageStoreError, match="readable by others than its owner"):
            SqliteUsageStore(path)
    os.chmod(path, 0o600)
    os.chmod(path.parent, 0o770)
    with pytest.raises(UsageStoreError, match="the state directory is"):
        SqliteUsageStore(path)
    os.chmod(path.parent, 0o700)

    elsewhere = tmp_path / "elsewhere.sqlite3"
    path.rename(elsewhere)
    path.symlink_to(elsewhere)
    with pytest.raises(UsageStoreError, match="the usage store cannot be opened"):
        SqliteUsageStore(path)


def test_a_store_that_cannot_be_written_is_refused_when_it_is_opened(tmp_path: Path) -> None:
    """Not at the first reservation: by then a run was accepted on the strength of it."""
    if os.geteuid() == 0:
        pytest.skip("root writes to a file whatever its mode says")
    path = tmp_path / "state" / USAGE_FILE
    path.parent.mkdir(mode=0o700)
    bench = Bench(SqliteUsageStore(path))
    os.chmod(path, 0o400)
    before = _files(path.parent)
    with pytest.raises(UsageStoreError, match="the usage store cannot be opened"):
        SqliteUsageStore(path)
    # Looking at it is still only reading, and nothing was changed by either.
    assert states(path) == [State(APPLICATION, FORMAT, True)]
    assert _files(path.parent) == before
    os.chmod(path, 0o600)
    bench.store = SqliteUsageStore(path)
    bench.budgets = Budgets(bench.store)
    assert bench.reserve(_metered(1)).outcome == "new"
    assert bench.kinds() == ["run_accepted", "dispatch_reserved", "dispatch_launched"]

    # A backup that came back read-only is still told for what it is, with
    # what its owner can do about it: that it cannot be written is not the news.
    legacy = tmp_path / "legacy" / USAGE_FILE
    legacy.parent.mkdir(mode=0o700)
    _format_2(legacy)
    other = tmp_path / "other" / USAGE_FILE
    other.parent.mkdir(mode=0o700)
    db = sqlite3.connect(other)
    db.execute("PRAGMA application_id = 17391")
    db.execute("CREATE TABLE theirs (kept TEXT)")
    db.commit()
    db.close()
    for backup, message in (
        (legacy, f"format 2 and this release reads format {FORMAT}"),
        (other, "not a usage store: it states SQLite application id 17391"),
    ):
        os.chmod(backup, 0o400)
        _refused_as_found(backup, message)
    # An empty file nobody can write is nobody's database, and no store either.
    empty = tmp_path / "empty" / USAGE_FILE
    empty.parent.mkdir(mode=0o700)
    empty.touch(mode=0o400)
    _refused_as_found(empty, "the usage store cannot be opened for writing")


def _recorded_late(store: UsageStore) -> Bench:
    """A run whose answer turned down at NOW + 1 minute was logged two days on, and whose end
    at NOW + 5 minutes three days on; a second answer says it was turned down a month after
    it was logged, which no record says of itself (``decided_at`` is when, never later)."""
    bench = Bench(store)
    answered = _metered(1, cost=_measured("0.0020"))
    future = _metered(2, "second", cost=_measured("0.0010"))
    for one in (answered, future):
        bench.reserve(one)
        bench.settle(one)
    logged = NOW + timedelta(days=2)
    decided = NOW + timedelta(minutes=1)
    bench.budgets.reject(RUN, answered, "not_a_plan", logged, decided_at=decided)
    later = logged + timedelta(days=30)
    bench.budgets.reject(RUN, future, "not_a_plan", logged, decided_at=later)
    bench.finish(after=timedelta(days=3))
    return bench


def test_the_log_is_read_by_when_what_it_records_happened(store: UsageStore) -> None:
    """``occurred``: an answer turned down days before it was logged is in a window of when it
    was decided, and a run's end in one of when the run ended. Every other event, and one
    that says a moment after it was written, is where it was written. The default window
    stays the time each was written (ADR 0029)."""
    bench = _recorded_late(store)
    late = ("answer_rejected", "run_finished")

    def said(**window: Any) -> list[tuple[str, str | None]]:
        return [
            (one.event.kind, getattr(one.event, "agent_run_id", None))
            for one in store.events(ACME, **window)
            if one.event.kind in late
        ]

    rejected = [one.event for one in bench.events() if one.event.kind == "answer_rejected"]
    first, second = (one.agent_run_id for one in rejected)
    day = {"since": NOW, "until": NOW + timedelta(days=1)}
    assert said(**day, occurred=True) == [("answer_rejected", first), ("run_finished", None)]
    assert said(**day) == []
    logged = {"since": NOW + timedelta(days=2), "until": NOW + timedelta(days=2, hours=1)}
    assert said(**logged) == [("answer_rejected", first), ("answer_rejected", second)]
    assert said(**logged, occurred=True) == [("answer_rejected", second)]
    month = {"since": NOW + timedelta(days=31), "until": NOW + timedelta(days=33)}
    assert said(**month, occurred=True) == []
    # Without a window, or with one end of it, each reading has every event it holds.
    assert len(store.events(ACME, occurred=True)) == len(store.events(ACME))
    assert said(until=NOW + timedelta(days=1), occurred=True) == said(**day, occurred=True)
    opened = [one for one in store.events(ACME, **day, occurred=True) if one.event.kind not in late]
    assert opened == [one for one in store.events(ACME, **day) if one.event.kind not in late]
    # A bound before the year 1000 is before every event, and a cutoff there ends no run.
    ancient = datetime(999, 1, 1, tzinfo=UTC)
    assert store.events(ACME, since=ancient, occurred=True) == store.events(ACME)
    assert store.events(ACME, until=ancient, occurred=True) == []
    assert store.ended(ACME, ancient) == []


def test_an_answer_the_router_did_not_take_is_recorded_once_by_reason_and_counts(
    store: UsageStore,
) -> None:
    """Of a dispatch settled as it answered, by the router's reason and counts and nothing it
    said (ADR 0029): its role and model are the hold's, it is recorded once, and metrics and
    reports count it by reason."""
    bench = Bench(store)
    answered = _metered(1, cost=_measured("0.0020"))
    bench.reserve(answered)
    # Nothing ended yet: there is no answer to turn down.
    with pytest.raises(BudgetError, match="settled with this record"):
        bench.budgets.reject(RUN, answered, "not_a_plan", NOW)
    bench.settle(answered)
    # Another record is not the one it was settled with.
    with pytest.raises(BudgetError, match="settled with this record"):
        bench.budgets.reject(RUN, _engine(answered, "kimi-other"), "not_a_plan", NOW)
    counts = {"nodes": 4, "at_fault": 4, "capabilities": 5}
    bench.budgets.reject(RUN, answered, "capability_not_given", NOW, **counts)
    # Once: asked again, nothing more is recorded; asked for another reason or with other
    # counts, it is refused, and the first stands.
    bench.budgets.reject(RUN, answered, "capability_not_given", NOW, **counts)
    with pytest.raises(BudgetError, match="another reason"):
        bench.budgets.reject(RUN, answered, "not_a_plan", NOW)
    with pytest.raises(BudgetError, match="another reason"):
        bench.budgets.reject(
            RUN, answered, "capability_not_given", NOW, nodes=4, at_fault=4, capabilities=6
        )
    turned = [one.event for one in bench.events() if one.event.kind == "answer_rejected"]
    assert [one.model_dump(mode="json") for one in turned] == [
        {
            "kind": "answer_rejected",
            "agent_run_id": answered.agent_run_id,
            "role": "implementer",
            "model": "kimi-coder",
            "reason": "capability_not_given",
            **counts,
            "decided_at": None,
        }
    ]
    hold = bench.budgets.account(RUN).hold(answered.agent_run_id)
    assert hold is not None and hold.rejected == turned[0]
    # A hold says why its own dispatch's answer was turned down, and no other's.
    stranger = {**hold.rejected.model_dump(mode="json"), "agent_run_id": "arun_" + "1" * 32}
    with pytest.raises(ValidationError, match="its own dispatch"):
        type(hold).parse({**hold.model_dump(mode="json"), "rejected": stranger})
    # A dispatch that failed gave no answer to turn down.
    failed = _metered(2, "second", state="failed", error="timeout")
    bench.reserve(failed)
    bench.settle(failed)
    with pytest.raises(BudgetError, match="did not succeed"):
        bench.budgets.reject(RUN, failed, "not_a_plan", NOW)
    # Counts that are not those of the reason are no record.
    other = _metered(3, "third", cost=_measured("0.0010"))
    bench.reserve(other)
    bench.settle(other)
    for reason, wrong in (
        ("not_a_plan", {"nodes": 2}),
        ("capability_not_given", {"nodes": 2}),
        ("capability_not_given", {"nodes": 2, "at_fault": 1}),
        ("over_the_ceiling", {"nodes": 2, "at_fault": 1, "capabilities": 1}),
        ("capability_not_given", {"nodes": 1, "at_fault": 2, "capabilities": 1}),
    ):
        with pytest.raises(ValidationError):
            bench.budgets.reject(RUN, other, reason, NOW, **wrong)  # type: ignore[arg-type]
    assert sum(1 for one in bench.events() if one.event.kind == "answer_rejected") == 1
    assert (
        total(
            store,
            "agent_router_answers_rejected_total",
            reason="capability_not_given",
            role="implementer",
            model="kimi-coder",
        )
        == 1
    )
    # A result names the answers turned down of its own dispatches that succeeded.
    named = {"role": "implementer", "model": "kimi-coder", "reason": "not_a_plan"}
    named.update(nodes=0, at_fault=0)
    document = json.loads(bench.result().canonical_json())
    taken = TaskResult.parse(
        {**document, "rejected": [{**named, "agent_run_id": answered.agent_run_id}]}
    )
    assert [one.agent_run_id for one in taken.rejected] == [answered.agent_run_id]
    with pytest.raises(ValidationError, match="an answer turned down is of a dispatch"):
        TaskResult.parse({**document, "rejected": [{**named, "agent_run_id": failed.agent_run_id}]})
    bench.finish()
    (row,) = report.runs(bench.events())
    assert row.as_dict()["answers_rejected"] == {"capability_not_given": 1}
    (kind,) = report.by_task_class(bench.events())
    assert kind.as_dict()["answers_rejected"] == {"capability_not_given": 1}


@pytest.mark.parametrize(
    "reason",
    [
        "split_outside_a_repository",
        "more_nodes_than_the_budget",
        "more_dispatches_than_left",
        "over_the_ceiling",
        "over_the_plan_limits",
        "risk_unsettled",
    ],
)
def test_an_answer_turned_down_whole_is_of_a_plan_with_a_node(reason: str) -> None:
    """Every reason but ``not_a_plan`` is of a proposal in the contract, which has a node at
    least: neither record of it counts none (ADR 0029)."""
    said = {
        "agent_run_id": "arun_" + "1" * 32,
        "role": "planner",
        "model": "claude-sonnet",
        "reason": reason,
        "at_fault": 0,
    }
    for contract, extra in ((RejectedAnswer, {}), (AnswerRejected, {"kind": "answer_rejected"})):
        assert contract.parse({**said, **extra, "nodes": 1}).nodes == 1
        with pytest.raises(ValidationError, match="any other has some"):
            contract.parse({**said, **extra, "nodes": 0})
