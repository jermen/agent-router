"""Lifecycle scenarios run against the reference ledger.

A persistent ledger joins ``STORES`` and has to pass the same scenarios,
including the ones that close the store and open it again.
"""

from __future__ import annotations

import json
import tempfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conftest import ROOT
from pydantic import ValidationError

from agent_router.budget.store import USAGE_FILE, SqliteUsageStore
from agent_router.contracts import (
    GateDecision,
    Principal,
    TaskRequest,
    TaskResult,
    decide,
    harness,
)
from agent_router.contracts.api import ErrorCode
from agent_router.contracts.lifecycle import Caller, LedgerError, LedgerStore
from agent_router.contracts.run import AgentRun
from agent_router.ledger.store import SqliteStore

WORLD = harness.load_world(ROOT)
SCENARIOS = dict(harness.scenarios(ROOT))


def sqlite_store(authority: Any, versions: Any, resolve: Any, retention: timedelta) -> LedgerStore:
    """The persistent store, in a directory of its own for each scenario."""
    directory = Path(tempfile.mkdtemp(prefix="ledger-"))
    directory.chmod(0o700)
    return SqliteStore(
        SqliteUsageStore(directory / USAGE_FILE), authority, versions, resolve, retention
    )


STORES: dict[str, harness.StoreFactory] = {
    "reference": harness.reference_store,
    "sqlite": sqlite_store,
}
ALICE = Caller(Principal.parse(WORLD["callers"]["alice"]["principal"]), 0)
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)

#: Situations the contract fixtures must cover.
REQUIRED = {
    "plan-to-execute-escalation",
    "duplicate-submission",
    "reconnect-result-retrieval",
    "cancellation-racing-completion",
    "cancellation-racing-external-action",
    "cross-run-access",
    "uncertain-external-action",
    "corrected-revision-after-review",
    "recovery-keeps-the-record",
}


def test_required_scenarios_exist() -> None:
    assert set(SCENARIOS) >= REQUIRED


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_scenario(name: str, store: str) -> None:
    assert harness.run_scenario(SCENARIOS[name], WORLD, STORES[store]) == []


def test_runner_reports_a_wrong_expectation() -> None:
    """The runner itself must not pass vacuously."""
    scenario: dict[str, Any] = {
        "steps": [
            {"op": "submit", "as": "alice", "request": "plan-ops", "expect": {"created": False}},
            {"op": "status", "as": "bob", "run_id": "run_" + "0" * 31 + "1"},
        ]
    }
    problems = harness.run_scenario(scenario, WORLD)
    assert len(problems) == 2
    assert "expected created=False" in problems[0]
    assert "unexpected error 'not_found'" in problems[1]


@pytest.mark.parametrize("store", STORES)
def test_restart_cuts_off_the_old_process(store: str) -> None:
    """After a restart only the new ledger sees later writes: the store is reopened, not reused."""
    scenario: dict[str, Any] = {
        "steps": [
            {"op": "submit", "as": "alice", "request": "plan-ops", "save_run": "run"},
            {"op": "start", "run": "run", "expect": {"state": "running"}},
            {"op": "restart", "expect": {"recovered": True}},
            # The interrupted run was closed by recovery, with a result a client can read.
            {"op": "status", "as": "alice", "run": "run", "expect": {"state": "failed"}},
            {
                "op": "result",
                "as": "alice",
                "run": "run",
                "expect": {"status": "failed", "failure": "interrupted", "actions": {}},
            },
            # The same request with the same key still answers with that run.
            {
                "op": "submit",
                "as": "alice",
                "request": "plan-ops",
                "expect": {"created": False, "run": "run", "state": "failed"},
            },
        ]
    }
    assert harness.run_scenario(scenario, WORLD, STORES[store]) == []


def test_results_offered_to_the_ledger_are_typed() -> None:
    """Every result template of the scenario world is a valid ``TaskResult`` fixture."""
    valid = {f.id for f in harness.fixtures(ROOT) if f.valid}
    assert WORLD["results"]
    for name, template in WORLD["results"].items():
        assert template["mode"] in ("plan", "execute"), name
    assert {
        "valid/TaskResult/plan-completed.json",
        "valid/TaskResult/execute-accepted.json",
    } <= valid


def test_run_ids_do_not_repeat_across_stores() -> None:
    """A run ID names the run branch on a shared git host, so two routers never agree on one."""
    from datetime import UTC, datetime

    from agent_router.contracts import Principal, TaskRequest
    from agent_router.contracts.lifecycle import Caller
    from agent_router.contracts.result import run_branch

    caller = Caller(Principal.parse(WORLD["callers"]["alice"]["principal"]), 0)
    request = TaskRequest.parse(WORLD["requests"]["execute-ops"])
    now = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    issued = [
        harness.world_store(WORLD).open().submit(caller, request, now).run_id for _ in range(3)
    ]
    assert len(set(issued)) == 3
    assert all(run_branch(run_id) == f"autoroute/{run_id}" for run_id in issued)


def _running(kind: str, request: str = "execute-ops") -> tuple[Any, Any, str]:
    """A fresh store with one running run: the store, its ledger and the run ID."""
    store = harness.world_store(WORLD, STORES[kind])
    ledger = store.open()
    run_id = ledger.submit(ALICE, TaskRequest.parse(WORLD["requests"][request]), NOW).run_id
    ledger.start(run_id, NOW)
    return store, ledger, run_id


def _attempts(run_id: str) -> list[dict[str, Any]]:
    """The failed subscription attempt and its metered fallback, as this run's."""
    paid = harness.rebind(WORLD["results"]["execute-paid-fallback"], run_id)
    return [run for run in paid["agent_runs"] if run["node"] == "fix-typo"]


def _work(ledger: Any, run_id: str, documents: list[dict[str, Any]]) -> None:
    for document in documents:
        ledger.authorize_dispatch(run_id, AgentRun.parse(harness.opened(document)))
        ledger.record_agent_run(run_id, AgentRun.parse(document))


def _failed(run_id: str, attempts: list[dict[str, Any]], **fields: Any) -> TaskResult:
    failed = harness.rebind(WORLD["results"]["execute-failed"], run_id)
    return TaskResult.parse({**failed, "agent_runs": attempts, **fields})


def _before_parts(result: dict[str, Any]) -> dict[str, Any]:
    """A split result as kept before its parts were owed reviews: without the part reviews,
    their dispatches, the evidence they were given and the diffs of the parts (ADR 0022)."""
    out: dict[str, Any] = json.loads(json.dumps(result))
    parts = {node["id"] for node in out["plan"]["nodes"] if node["id"].startswith("review-")}
    runs = {run["agent_run_id"] for run in out["agent_runs"] if run["node"] in parts}
    dropped = [review for review in out["reviews"] if review["reviewer"]["agent_run_id"] in runs]
    given = {evidence_id for review in dropped for evidence_id in review["inputs"]["evidence"]}
    heads = {review["subject"]["head_revision"] for review in dropped}
    nodes = [node for node in out["plan"]["nodes"] if node["id"] not in parts]
    for node in nodes:
        if "depends_on" in node:
            node["depends_on"] = [one for one in node["depends_on"] if one not in parts]
    out["plan"]["nodes"] = nodes
    out["agent_runs"] = [run for run in out["agent_runs"] if run["agent_run_id"] not in runs]
    out["reviews"] = [
        review for review in out["reviews"] if review["reviewer"]["agent_run_id"] not in runs
    ]
    out["evidence"] = [item for item in out["evidence"] if item["evidence_id"] not in given]
    for run in out["agent_runs"]:
        kept = [one for one in run.get("artifacts", ()) if one.get("head_revision") not in heads]
        if kept:
            run["artifacts"] = kept
        else:
            run.pop("artifacts", None)
    return out


def test_a_split_result_kept_before_its_parts_were_owed_reviews_is_still_read() -> None:
    """The ledger reads a result by the rules it was accepted under, not today's (ADR 0022)."""
    store, ledger, run_id = _running("sqlite")
    accepted = harness.rebind(WORLD["results"]["execute-accepted"], run_id)
    _work(ledger, run_id, accepted["agent_runs"])
    ledger.record_gate(run_id, GateDecision.parse(accepted["gate"]))
    for action in accepted["external_actions"]:
        ledger.begin_action(run_id, action["key"], action.get("revision"))
        ledger.resolve_action(run_id, action["key"], "present", action.get("revision"))
    ledger.finish(run_id, TaskResult.parse(accepted), NOW)
    kept = _before_parts(accepted)
    with pytest.raises(ValidationError, match="split plan"):
        TaskResult.parse(kept)
    # The row as the version before kept it.
    with store.file.transaction() as db:
        (body,) = db.execute("SELECT body FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        row = json.loads(body)
        row["result"] = TaskResult.recorded(kept).model_dump(mode="json")
        body = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        db.execute("UPDATE runs SET body = ? WHERE run_id = ?", (body, run_id))
    assert ledger.status(ALICE, run_id, NOW).state.value == "completed"
    read = ledger.result(ALICE, run_id, NOW)
    assert [node.id for node in read.plan.nodes if node.role == "reviewer"] == ["review"]
    assert len(read.reviews) == 1 and read.is_split()
    assert read.model_dump(mode="json") == row["result"]
    with store.file.transaction() as db:
        assert db.execute("SELECT body FROM runs WHERE run_id = ?", (run_id,)).fetchone() == (body,)


@pytest.mark.parametrize("kind", STORES)
def test_a_result_is_priced_by_the_ledger(kind: str) -> None:
    """The stored cost is that of the recorded dispatches, whatever the offered result says."""
    _store, ledger, run_id = _running(kind)
    attempts = _attempts(run_id)
    _work(ledger, run_id, attempts)
    free = {"measured": {"basis": "measured", "usd": "0"}, "estimated": {"basis": "unknown"}}
    offered = _failed(run_id, attempts, cost=free)
    assert offered.cost.measured.usd == Decimal("0")
    ledger.finish(run_id, offered, NOW)
    stored = ledger.result(ALICE, run_id, NOW)
    assert stored.cost.measured.usd == Decimal("0.0072")
    assert stored.cost.unknown_usage_runs == 1


@pytest.mark.parametrize("kind", STORES)
@pytest.mark.parametrize("ending", ["finish", "restart"])
def test_what_the_ledger_accepted_it_can_always_report(ending: str, kind: str) -> None:
    """Two receipts, each the largest amount one dispatch can report, still add up."""
    store, ledger, run_id = _running(kind)
    attempts = _attempts(run_id)
    for document in attempts:
        document["usage"] = {**document["usage"], "cost": {"basis": "estimated", "usd": "999999"}}
    _work(ledger, run_id, attempts)
    if ending == "finish":
        ledger.finish(run_id, _failed(run_id, attempts), NOW)
    else:
        ledger = store.open()
        ledger.recover(NOW, lambda _run, _key, _revision: "unknown")
    stored = ledger.result(ALICE, run_id, NOW)
    assert stored.status == "failed"
    assert stored.cost.estimated.usd == Decimal("1999998")


@pytest.mark.parametrize("kind", STORES)
def test_a_receipt_ends_the_dispatch_that_was_authorized(kind: str) -> None:
    """The end reports state, usage and the answering model. It does not change what was asked."""
    store, ledger, run_id = _running(kind)
    first, second = _attempts(run_id)
    ledger.authorize_dispatch(run_id, AgentRun.parse(harness.opened(second)))
    renamed = {**second["model"], "requested_model": "other", "actual_model": "other"}
    for changed in ({"use_mode": "unattended"}, {"model": renamed}, {"attempt": 3}):
        with pytest.raises(LedgerError) as refused:
            ledger.record_agent_run(run_id, AgentRun.parse({**second, **changed}))
        assert refused.value.code is ErrorCode.INTERNAL, changed
    # The runtime may say which model really answered.
    ledger.record_agent_run(run_id, AgentRun.parse(second))

    # A dispatch that is only starting has nothing to report yet, a charge least of all.
    early = {**harness.opened(first), "usage": second["usage"]}
    with pytest.raises(LedgerError) as refused:
        ledger.authorize_dispatch(run_id, AgentRun.parse(early))
    assert refused.value.code is ErrorCode.INTERNAL
    ledger = store.open()
    ledger.recover(NOW, lambda _run, _key, _revision: "unknown")
    stored = ledger.result(ALICE, run_id, NOW)
    assert [run.use_mode.value for run in stored.agent_runs] == ["personal_interactive"]


@pytest.mark.parametrize("kind", STORES)
def test_a_refusal_under_another_policy_is_still_the_run_s_decision(kind: str) -> None:
    """The policy changed while the run was in flight: the gate refuses, and that is recorded."""
    journeys = dict(harness.journeys(ROOT))
    later = harness.load_journey(
        ROOT,
        journeys["execute-accepted"],
        {"trusted_policy": [{"op": "replace", "path": "/version", "value": "4"}]},
    )
    candidate = later.result.candidate()
    assert candidate is not None
    refusal = decide(candidate, later.gate_inputs())
    assert (refusal.decision, refusal.policy_version) == ("blocked", "3/1")
    assert {blocker.code for blocker in refusal.blockers} == {"stale_evidence"}
    assert refusal.foreign_inputs == ("trusted_policy",)

    _store, ledger, run_id = _running(kind)

    def mine(decision: GateDecision, **subject: str) -> GateDecision:
        document = harness.rebind(decision.model_dump(mode="json"), run_id)
        document["subject"] = {**document["subject"], **subject}
        return GateDecision.parse(document)

    elsewhere = "9" * 40
    accepted = later.result.gate
    assert accepted is not None and accepted.decision == "accepted"
    with pytest.raises(LedgerError) as refused:
        ledger.record_gate(run_id, mine(accepted, base_revision=elsewhere))
    assert refused.value.code is ErrorCode.INTERNAL
    # A refusal is recorded as it is, also for a patch that starts somewhere else.
    ledger.record_gate(run_id, mine(refusal, base_revision=elsewhere))
    ledger.record_gate(run_id, mine(refusal))

    # A decision under the run's pins as a later trusted policy restricted them
    # is the run's as well. One under other pins is not. A refusal for inputs
    # that were not the run's is made under no policy of the run: it has the
    # accepted pair for a name and never what a later policy left of it.
    blocked = harness.load_journey(ROOT, journeys["execute-blocked-mixed-manufacturers"])
    ordinary = blocked.result.gate
    assert ordinary is not None
    assert (ordinary.decision, ordinary.policy_version, ordinary.foreign_inputs) == (
        "blocked",
        "3/1",
        (),
    )

    def named(policy_version: str, decision: GateDecision = ordinary) -> GateDecision:
        document = mine(decision).model_dump(mode="json")
        return GateDecision.parse({**document, "policy_version": policy_version})

    ledger.record_gate(run_id, named("3/1/4"))
    with pytest.raises(ValidationError, match="no restricting version"):
        named("3/1/4", refusal)
    with pytest.raises(LedgerError) as refused:
        ledger.record_gate(run_id, named("4/1", refusal))
    assert refused.value.code is ErrorCode.INTERNAL
    # A refusal for an input that was not the run's does not pass for an
    # ordinary one by leaving the input's name out.
    with pytest.raises(ValidationError, match="comes with the input's name"):
        GateDecision.parse({**mine(refusal).model_dump(mode="json"), "foreign_inputs": []})
    for foreign in ("4/1", "4/1/3", "3/2/4"):
        with pytest.raises(LedgerError) as refused:
            ledger.record_gate(run_id, named(foreign))
        assert refused.value.code is ErrorCode.INTERNAL
    with pytest.raises(ValidationError):
        named("3/1/4/5")
    with pytest.raises(LedgerError) as denied:
        ledger.begin_action(run_id, "open-merge-request")
    assert denied.value.code is ErrorCode.DISPATCH_DENIED


@pytest.mark.parametrize("kind", STORES)
def test_the_working_tree_is_written_for_an_accepted_patch_and_a_later_cancel_waits(
    kind: str,
) -> None:
    """ADR 0023: the write into the caller's working tree is an external action of the run.

    It begins only for a running run whose recorded gate decision accepts the
    patch. Once it has begun, a cancellation does not take effect: the run ends
    with what the write did, so the caller is never told "cancelled" about a
    tree that was written.
    """
    journeys = dict(harness.journeys(ROOT))
    accepted = harness.load_journey(ROOT, journeys["execute-accepted"]).result.gate
    refused = harness.load_journey(
        ROOT, journeys["execute-blocked-mixed-manufacturers"]
    ).result.gate
    assert accepted is not None and refused is not None

    def mine(decision: GateDecision, run_id: str) -> GateDecision:
        return GateDecision.parse(harness.rebind(decision.model_dump(mode="json"), run_id))

    _store, ledger, run_id = _running(kind)
    with pytest.raises(LedgerError) as denied:
        ledger.begin_action(run_id, "write-working-tree")
    assert denied.value.code is ErrorCode.DISPATCH_DENIED
    ledger.record_gate(run_id, mine(refused, run_id))
    with pytest.raises(LedgerError) as denied:
        ledger.begin_action(run_id, "write-working-tree")
    assert denied.value.code is ErrorCode.DISPATCH_DENIED

    _store, ledger, run_id = _running(kind)
    ledger.record_gate(run_id, mine(accepted, run_id))
    assert ledger.begin_action(run_id, "write-working-tree") == "pending"
    answer = ledger.cancel(ALICE, run_id, NOW)
    assert not answer.effective and answer.state == "running"
    assert ledger.resolve_action(run_id, "write-working-tree", "present") == "confirmed"
    assert ledger.cancel(ALICE, run_id, NOW).effective is False

    # A write that wrote nothing (a conflict) has begun all the same: the run ends with it.
    _store, ledger, run_id = _running(kind)
    ledger.record_gate(run_id, mine(accepted, run_id))
    ledger.begin_action(run_id, "write-working-tree")
    assert ledger.resolve_action(run_id, "write-working-tree", "absent") == "absent"
    answer = ledger.cancel(ALICE, run_id, NOW)
    assert not answer.effective and answer.state == "running"
    # The run ends with what the write did: a result that leaves out the delivery is refused.
    with pytest.raises(LedgerError, match="leaves out the delivery the run began") as refused:
        ledger.finish(run_id, _failed(run_id, []), NOW)
    assert refused.value.code is ErrorCode.INTERNAL

    # A cancellation that came first leaves nothing to begin.
    _store, ledger, run_id = _running(kind)
    ledger.record_gate(run_id, mine(accepted, run_id))
    assert ledger.cancel(ALICE, run_id, NOW).effective
    with pytest.raises(LedgerError) as denied:
        ledger.begin_action(run_id, "write-working-tree")
    assert denied.value.code is ErrorCode.DISPATCH_DENIED
