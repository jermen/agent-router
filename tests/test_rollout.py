"""The canary and rollback contract, by simulation only (ADR 0020)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import yaml
from conftest import ROOT
from pydantic import ValidationError

from agent_router.contracts.evidence import GateEvidence
from agent_router.contracts.result import GateDecision
from agent_router.contracts.risk import RiskAssessment
from agent_router.contracts.rollout import (
    ApprovalEvent,
    CanaryPlan,
    RollbackReport,
    RolloutAcceptance,
    RolloutState,
    RolloutStep,
    SignalReading,
    accept,
    advance,
    next_step,
)
from agent_router.rollout import simulate

START = datetime(2026, 12, 6, 10, tzinfo=UTC)
TIMELINES = dict(simulate.timelines(ROOT))
VALID = ROOT / "fixtures" / "v1" / "valid"
PLAN_B = "sha256:" + "b1" * 32
PLAN_C = "sha256:" + "c1" * 32
BUILT = "sha256:" + "a1" * 32
REBUILT = "sha256:" + "a2" * 32


def _document(contract: str, name: str) -> dict[str, Any]:
    text = (VALID / contract / name).read_text(encoding="utf-8")
    document: dict[str, Any] = json.loads(text) if name.endswith(".json") else yaml.safe_load(text)
    return document


def _plan_document() -> dict[str, Any]:
    return _document("CanaryPlan", "web-tier.yaml")


def _plan(**changes: Any) -> CanaryPlan:
    return CanaryPlan.parse({**_plan_document(), **changes})


def _binding(**changes: Any) -> dict[str, Any]:
    return {**_plan_document()["binding"], **changes}


def _acceptance(plan: CanaryPlan, **changes: Any) -> RolloutAcceptance:
    """What the change was accepted with, the plan authorized as it is."""
    document = _document("RolloutAcceptance", "web-tier.yaml")
    return RolloutAcceptance.parse({**document, "rollout_digest": plan.content_digest(), **changes})


def _live(steps: int = 1, at: int = 0, **changes: Any) -> RolloutState:
    return RolloutState(steps=steps, since=START + timedelta(seconds=at), **changes)


def _decide(
    plan: CanaryPlan,
    *,
    at: int = 0,
    state: RolloutState | None = None,
    acceptance: RolloutAcceptance | None = None,
    readings: tuple[SignalReading, ...] = (),
    approvals: tuple[ApprovalEvent, ...] = (),
    reports: tuple[RollbackReport, ...] = (),
) -> RolloutStep:
    return next_step(
        plan,
        acceptance or _acceptance(plan),
        now=START + timedelta(seconds=at),
        state=state or RolloutState(steps=0),
        readings=readings,
        approvals=approvals,
        reports=reports,
    )


def _codes(step: RolloutStep) -> list[str]:
    return [reason.code for reason in step.reasons]


def _reading(
    plan: CanaryPlan, signal: str, value: float | None, at: int, **changes: Any
) -> SignalReading:
    source = next(one.source for one in plan.signals if one.id == signal)
    document = {
        "canary_id": plan.canary_id,
        "signal": signal,
        "source": source.model_dump(),
        "value": value,
        "observed_at": (START + timedelta(seconds=at)).isoformat(),
        **changes,
    }
    return SignalReading.parse(document)


def _steady(
    plan: CanaryPlan, start: int, end: int, *, value: bool = True, **changes: Any
) -> tuple[SignalReading, ...]:
    """Readings of every signal every minute from ``start`` to ``end``: good, or no data."""
    good = {"error-rate": 0.001, "p95-latency-ms": 300.0}
    return tuple(
        _reading(plan, signal, number if value else None, moment, **changes)
        for moment in range(start, end + 1, 60)
        for signal, number in good.items()
    )


def _approval(plan: CanaryPlan, **changes: Any) -> ApprovalEvent:
    document = {
        "canary_id": plan.canary_id,
        "plan_digest": plan.content_digest(),
        "subject": plan.binding.subject.model_dump(),
        "approver": "ops-lead",
        "approver_kind": "person",
        "authenticated_by": "git_host",
        "approved_at": START.isoformat(),
        **changes,
    }
    return ApprovalEvent.parse(document)


def _rolling_back(plan: CanaryPlan, at: int) -> RolloutState:
    """A first step live, rolled back at ``at`` as ``advance`` enters it."""
    rollback = RolloutStep.parse({"action": "rollback", "reasons": [_reason()], "escalate": True})
    return advance(plan, _live(), rollback, START + timedelta(seconds=at))


def _reason() -> dict[str, str]:
    return {"code": "threshold_crossed", "message": "signal 'error-rate' read 0.5"}


def _report(state: RolloutState, at: int, **changes: Any) -> RollbackReport:
    assert state.rollback is not None
    document = {
        "canary_id": "canary_0000000000000000000000000000c001",
        "attempt_id": state.rollback.attempt_id,
        "succeeded": True,
        "finished_at": (START + timedelta(seconds=at)).isoformat(),
        **changes,
    }
    document.setdefault("received_at", document["finished_at"])
    return RollbackReport.parse(document)


# --- timelines --------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(TIMELINES))
def test_a_rollout_timeline_replays_as_it_says(name: str) -> None:
    assert simulate.replay(ROOT, TIMELINES[name]) == []


@pytest.mark.parametrize("name", sorted(TIMELINES))
def test_a_timeline_that_expects_another_step_is_a_problem(name: str) -> None:
    """No timeline passes whatever the rollout decides."""
    timeline = copy.deepcopy(TIMELINES[name])
    last = [event for event in timeline["events"] if "expect" in event][-1]
    last["expect"] = "promote" if last["expect"] != "promote" else "hold"
    last.pop("reason", None)
    assert simulate.replay(ROOT, timeline)


def test_the_timelines_cover_every_way_a_rollout_ends() -> None:
    ends = {
        event["expect"]
        for timeline in TIMELINES.values()
        for event in timeline["events"]
        if "expect" in event
    }
    assert ends >= {"refuse", "hold", "promote", "complete", "rollback", "rolled_back"}
    assert "halt_and_escalate" in ends


def test_the_acceptance_fixture_is_of_the_plan_fixture_as_it_was_authorized() -> None:
    plan = _plan()
    fixed = RolloutAcceptance.parse(_document("RolloutAcceptance", "web-tier.yaml"))
    assert fixed.rollout_digest == plan.content_digest()


# --- what a rollout may be of -------------------------------------------------------------------


def _evidence(**changes: Any) -> GateEvidence:
    return GateEvidence.parse(
        {**_document("GateEvidence", "terraform-plan-passed.json"), **changes}
    )


def _second_plan() -> GateEvidence:
    """Another plan check of the same revision, with a plan of its own."""
    first = _document("GateEvidence", "terraform-plan-passed.json")
    artifacts = [{**one, "digest": PLAN_C} for one in first["artifacts"]]
    return _evidence(
        evidence_id="ev_" + "0" * 31 + "9",
        check="terraform-plan-prod",
        plan_digest=PLAN_C,
        artifacts=artifacts,
    )


def _gate(*evidence: GateEvidence, **changes: Any) -> GateDecision:
    """The gate's decision for the run and revision of the evidence fixture, made apart from
    any rollout plan."""
    cited = evidence or (_evidence(),)
    document = {
        "decided_by": "policy",
        "policy_version": "3/1",
        "run_id": cited[0].run_id,
        "subject": cited[0].subject.model_dump(mode="json"),
        "decision": "accepted",
        "required_checks": sorted({one.check for one in cited}),
        "evidence": [one.evidence_id for one in cited],
        **changes,
    }
    return GateDecision.parse(document)


def _assessment(**changes: Any) -> RiskAssessment:
    return RiskAssessment.parse({**_document("RiskAssessment", "diff-reassessed.json"), **changes})


def test_what_a_change_was_accepted_with_is_fixed_from_the_gate_not_the_plan() -> None:
    plan = _plan()
    made = accept(_gate(), (_evidence(),), _assessment(), plan, deployable=None)
    assert made == RolloutAcceptance.parse(_document("RolloutAcceptance", "web-tier.yaml"))


def test_every_plan_the_gate_accepted_is_named_by_the_rollout() -> None:
    plan_checks = (_evidence(), _second_plan())
    gate = _gate(*plan_checks)
    half = accept(gate, plan_checks, _assessment(), _plan(), deployable=None)
    assert isinstance(half, tuple) and "artifact_substitution" in [one.code for one in half]
    both = _plan(binding=_binding(plan_digests=[PLAN_B, PLAN_C]))
    made = accept(gate, plan_checks, _assessment(), both, deployable=None)
    assert isinstance(made, RolloutAcceptance) and made.plan_digests == (PLAN_B, PLAN_C)


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ((), "is not at hand"),
        (
            (_evidence(), _evidence(finished_at="2026-12-02T10:13:00Z")),
            "names two different records",
        ),
    ],
)
def test_evidence_the_gate_cites_resolves_to_one_record_or_to_nothing(
    given: tuple[GateEvidence, ...], why: str
) -> None:
    refused = accept(_gate(), given, _assessment(), _plan(), deployable=None)
    assert isinstance(refused, tuple)
    # Unresolved, the record shows no pass of the check it is of either.
    assert [one.code for one in refused] == ["evidence_unresolved", "check_not_passed"]
    assert why in refused[0].message


def test_a_change_accepted_with_evidence_or_risk_of_something_else_is_no_acceptance() -> None:
    other = "run_" + "b" * 32
    first = _document("GateEvidence", "terraform-plan-passed.json")
    other_run = _evidence(
        run_id=other, artifacts=[{**one, "run_id": other} for one in first["artifacts"]]
    )
    gate = _gate()
    refused = accept(gate, (other_run,), _assessment(), _plan(), deployable=None)
    assert isinstance(refused, tuple) and "binding_mismatch" in [one.code for one in refused]
    other_diff = _assessment(subject={"kind": "diff", "digest": "sha256:" + "d2" * 32})
    refused = accept(gate, (_evidence(),), other_diff, _plan(), deployable=None)
    assert isinstance(refused, tuple) and "binding_mismatch" in [one.code for one in refused]
    # An assessment of the same diff under another policy: its risk and its call for a
    # person are not the accepting policy's.
    stricter = _assessment()
    effective = {**stricter.effective.model_dump(mode="json"), "policy_version": "3/2"}
    stricter = _assessment(effective={**effective, "requires_human_approval": True})
    refused = accept(gate, (_evidence(),), stricter, _plan(), deployable=None)
    assert isinstance(refused, tuple) and [one.code for one in refused] == ["binding_mismatch"]
    assert "another policy" in refused[0].message
    blocked = _gate(
        decision="blocked", blockers=[{"code": "missing_evidence", "message": "no plan"}]
    )
    refused = accept(blocked, (_evidence(),), _assessment(), _plan(), deployable=None)
    assert isinstance(refused, tuple) and "gate_not_accepted" in [one.code for one in refused]


def test_evidence_the_gate_cites_must_show_every_required_check_passed() -> None:
    """Of the gate's run and revision is not enough: a required check that failed, or one the
    cited records do not show at all, is no acceptance."""
    failed = _evidence(status="failed")
    refused = accept(_gate(failed), (failed,), _assessment(), _plan(), deployable=None)
    assert isinstance(refused, tuple) and [one.code for one in refused] == ["check_not_passed"]
    unshown = _gate(required_checks=["terraform-plan", "lint"])
    refused = accept(unshown, (_evidence(),), _assessment(), _plan(), deployable=None)
    assert isinstance(refused, tuple) and [one.code for one in refused] == ["check_not_passed"]
    assert "'lint'" in refused[0].message


def test_an_application_build_is_rolled_out_only_as_the_artifact_it_was_built_into() -> None:
    plan = _plan(binding=_binding(deployable=BUILT))
    made = accept(_gate(), (_evidence(),), _assessment(), plan, deployable=BUILT)
    assert isinstance(made, RolloutAcceptance) and made.deployable == BUILT
    # The revision built again is another artifact: in the plan, or live.
    rebuilt = _plan(binding=_binding(deployable=REBUILT))
    step = _decide(rebuilt, acceptance=_acceptance(rebuilt, deployable=BUILT))
    assert step.action == "refuse" and "artifact_substitution" in _codes(step)
    live = _live(artifact=REBUILT)
    step = _decide(plan, at=60, state=live, acceptance=made)
    assert step.action == "rollback" and _codes(step) == ["artifact_substitution"]
    assert step.escalate
    good = _decide(
        plan, at=600, state=_live(artifact=BUILT), acceptance=made, readings=_steady(plan, 0, 600)
    )
    assert good.action == "promote"


# --- the plan is the authorized one -------------------------------------------------------------


def test_production_cannot_be_written_in_this_contract() -> None:
    with pytest.raises(ValidationError, match="activation"):
        _plan(activation="production")
    with pytest.raises(ValidationError):
        _plan(activation="canary")


@pytest.mark.parametrize(
    "change",
    [
        {"run_id": "run_" + "b" * 32},
        {"policy_version": "3/2"},
        {
            "subject": {
                "base_revision": "1" * 40,
                "head_revision": "3" * 40,
                "diff_digest": "sha256:" + "d1" * 32,
            }
        },
    ],
)
def test_a_plan_of_another_run_revision_or_policy_is_refused(change: dict[str, Any]) -> None:
    plan = _plan()
    step = _decide(plan, acceptance=_acceptance(plan, **change))
    assert step.action == "refuse" and "binding_mismatch" in _codes(step)


@pytest.mark.parametrize(
    "edit",
    [
        {"rollback": {**_plan_document()["rollback"], "steps": ["restart the web servers"]}},
        {"deploy_identity": "someone@infra-live"},
        {"resources": []},
        {"observe_for_s": 120},
        {
            "signals": [
                {**_plan_document()["signals"][0], "abort_at": 0.5},
                _plan_document()["signals"][1],
            ]
        },
        {
            "signals": [
                {**_plan_document()["signals"][0], "query": "share of 5xx answers, last day"},
                _plan_document()["signals"][1],
            ]
        },
    ],
)
def test_a_plan_changed_after_it_was_authorized_needs_an_authorization_of_its_own(
    edit: dict[str, Any],
) -> None:
    authorized = _plan()
    edited = _plan(**edit)
    assert edited.canary_id == authorized.canary_id
    step = _decide(edited, acceptance=_acceptance(authorized))
    assert step.action == "refuse" and "plan_not_authorized" in _codes(step)
    # Approved by a person as it is now, it is still not what was authorized.
    step = _decide(
        edited,
        acceptance=_acceptance(authorized, risk="high"),
        approvals=(_approval(edited),),
    )
    assert step.action == "refuse"


def test_the_thresholds_are_the_pinned_base_s() -> None:
    bypass = _plan(binding=_binding(thresholds_from="2" * 40))
    step = _decide(bypass)
    assert step.action == "refuse" and "threshold_bypass" in _codes(step)


def test_a_runbook_that_covers_a_shared_resource_lets_the_rollout_start() -> None:
    document = _plan_document()
    shared = [*document["resources"], {"name": "session database", "kind": "shared"}]
    assert _decide(_plan(resources=shared)).action == "refuse"
    runbook = {
        "url": "https://runbooks.example.com/web/sessions",
        "owner": "web platform",
        "covers": ["session database"],
    }
    assert _decide(_plan(resources=shared, runbook=runbook)).action == "promote"
    # A traffic share never stands in for a runbook.
    small = [
        {**step, "traffic_percent": share}
        for step, share in zip(document["steps"], (1, 2, 100), strict=True)
    ]
    assert _decide(_plan(resources=shared, steps=small)).action == "refuse"


# --- readings -----------------------------------------------------------------------------------


def test_readings_that_are_not_the_signal_s_do_not_count() -> None:
    plan = _plan()
    live = _live()
    assert _decide(plan, at=600, state=live, readings=_steady(plan, 0, 600)).action == "promote"
    other_source = {
        "source": {"endpoint": "other", "server": "zabbix", "capability": "monitoring-read"}
    }
    for readings in (
        _steady(plan, 0, 600, **other_source),
        _steady(plan, 0, 600, canary_id="canary_" + "f" * 32),
    ):
        step = _decide(plan, at=600, state=live, readings=readings)
        assert step.action == "hold" and "stale_signal" in _codes(step)


def test_a_reading_from_the_future_or_before_the_step_does_not_count() -> None:
    plan = _plan()
    live = _live(at=600)
    before = _steady(plan, 0, 599)
    future = _steady(plan, 1300, 1500)
    step = _decide(plan, at=1200, state=live, readings=before + future)
    assert step.action == "hold" and "stale_signal" in _codes(step)


def test_a_gap_in_the_readings_restarts_what_counts_as_watched() -> None:
    plan = _plan()
    live = _live()
    gap = _steady(plan, 0, 240) + _steady(plan, 480, 600)
    step = _decide(plan, at=600, state=live, readings=gap)
    assert step.action == "hold" and _codes(step) == ["observing", "observing"]
    step = _decide(plan, at=1080, state=live, readings=gap + _steady(plan, 660, 1080))
    assert step.action == "promote"


def test_a_value_that_is_no_number_is_no_reading_and_no_threshold() -> None:
    plan = _plan()
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError):
            _reading(plan, "error-rate", value, 0)
        with pytest.raises(ValidationError):
            _plan(signals=[{**_plan_document()["signals"][0], "abort_at": value}])


def test_no_data_between_good_readings_leaves_the_step_unshown() -> None:
    plan = _plan()
    live = _live()
    readings = (
        _steady(plan, 0, 240) + _steady(plan, 300, 420, value=False) + _steady(plan, 480, 600)
    )
    step = _decide(plan, at=600, state=live, readings=readings)
    assert step.action == "hold" and _codes(step) == ["observing", "observing"]
    # Only no data since the step went live: stale, and rolled back once it held too long.
    nothing = _steady(plan, 0, 960, value=False)
    assert _codes(_decide(plan, at=600, state=live, readings=nothing)) == ["stale_signal"] * 2
    assert _decide(plan, at=901, state=live, readings=nothing).action == "rollback"


def test_no_data_after_a_rollback_shows_nothing_of_it() -> None:
    plan = _plan()
    state = _rolling_back(plan, 300)
    report = _report(state, 400)
    readings = (
        _steady(plan, 400, 520) + _steady(plan, 580, 640, value=False) + _steady(plan, 700, 760)
    )
    step = _decide(plan, at=760, state=state, readings=readings, reports=(report,))
    assert step.action == "hold" and "rollback_verifying" in _codes(step)
    covered = readings + _steady(plan, 580, 640)
    step = _decide(plan, at=760, state=state, readings=covered, reports=(report,))
    assert step.action == "rolled_back"


def test_one_crossed_reading_rolls_back_however_good_the_rest_are() -> None:
    plan = _plan()
    readings = (*_steady(plan, 0, 600), _reading(plan, "p95-latency-ms", 801, 120))
    step = _decide(plan, at=600, state=_live(steps=2), readings=readings)
    assert step.action == "rollback" and step.escalate
    assert _codes(step) == ["threshold_crossed"]


def test_a_signal_that_aborts_below_its_value_rolls_back_below_it() -> None:
    document = _plan_document()
    document["signals"].append(
        {
            "id": "orders-per-minute",
            "source": document["signals"][0]["source"],
            "query": "orders placed, last minute",
            "abort_when": "below",
            "abort_at": 40,
        }
    )
    plan = CanaryPlan.parse(document)
    readings = (*_steady(plan, 0, 600), _reading(plan, "orders-per-minute", 12, 300))
    assert _decide(plan, at=600, state=_live(), readings=readings).action == "rollback"


# --- approval -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "accepted", [{"risk": "high"}, {"risk": "critical"}, {"human_approval": True}]
)
def test_risk_that_needs_a_person_promotes_only_with_their_approval(
    accepted: dict[str, Any],
) -> None:
    plan = _plan()
    acceptance = _acceptance(plan, **accepted)
    step = _decide(plan, acceptance=acceptance)
    assert step.action == "hold" and _codes(step) == ["approval_missing"]
    assert _decide(plan, acceptance=acceptance, approvals=(_approval(plan),)).action == "promote"
    # Each promotion needs it: a live step that was watched through still waits.
    step = _decide(
        plan, at=600, state=_live(), acceptance=acceptance, readings=_steady(plan, 0, 600)
    )
    assert step.action == "hold" and _codes(step) == ["approval_missing"]


@pytest.mark.parametrize(
    "change",
    [
        {"approver_kind": "router"},
        {"approver_kind": "service"},
        {"approver": "deploy@infra-live"},
        {"canary_id": "canary_" + "e" * 32},
        {"plan_digest": "sha256:" + "0" * 64},
        {
            "subject": {
                "base_revision": "1" * 40,
                "head_revision": "4" * 40,
                "diff_digest": "sha256:" + "d1" * 32,
            }
        },
        {"approved_at": (START + timedelta(seconds=1)).isoformat()},
    ],
)
def test_an_approval_that_is_not_a_person_s_for_this_plan_now_does_not_count(
    change: dict[str, Any],
) -> None:
    plan = _plan()
    step = _decide(
        plan, acceptance=_acceptance(plan, risk="high"), approvals=(_approval(plan, **change),)
    )
    assert step.action == "hold" and _codes(step) == ["approval_missing"]


def test_an_approval_never_overrides_a_crossed_threshold_or_a_refusal() -> None:
    plan = _plan()
    acceptance = _acceptance(plan, risk="high")
    readings = (*_steady(plan, 0, 600), _reading(plan, "error-rate", 0.5, 60))
    step = _decide(
        plan,
        at=600,
        state=_live(),
        acceptance=acceptance,
        readings=readings,
        approvals=(_approval(plan),),
    )
    assert step.action == "rollback"
    bypass = _plan(binding=_binding(thresholds_from="2" * 40))
    step = _decide(
        bypass, acceptance=_acceptance(bypass, risk="high"), approvals=(_approval(bypass),)
    )
    assert step.action == "refuse"


# --- a rollback is a state ------------------------------------------------------------------------


def test_a_rollback_is_entered_once_and_only_an_ending_leaves_it() -> None:
    plan = _plan()
    state = _rolling_back(plan, 300)
    assert state.rollback is not None and state.steps == 1
    assert state.rollback.requested_at == START + timedelta(seconds=300)
    again = RolloutStep.parse({"action": "rollback", "reasons": [_reason()]})
    later = START + timedelta(seconds=400)
    assert advance(plan, state, again, later) == state
    promote = RolloutStep.parse({"action": "promote", "reasons": [_reason()]})
    with pytest.raises(ValueError, match="rolled back"):
        advance(plan, state, promote, later)
    with pytest.raises(ValidationError):
        RolloutState(steps=0, rollback=state.rollback)


def test_a_rollback_never_acknowledged_halts_also_when_the_readings_come_back() -> None:
    plan = _plan()
    state = _rolling_back(plan, 1000)
    step = _decide(plan, at=1300, state=state)
    assert step.action == "hold" and _codes(step) == ["rollback_awaiting"] and step.escalate
    # The service looks healthy again, and the rollback is still not reported.
    healthy = _steady(plan, 1000, 1600)
    step = _decide(plan, at=1600, state=state, readings=healthy)
    assert step.action == "hold" and _codes(step) == ["rollback_awaiting"]
    for at in (1601, 1000 + 86_400):
        step = _decide(plan, at=at, state=state, readings=healthy)
        assert step.action == "halt_and_escalate" and _codes(step) == ["rollback_unacknowledged"]


def test_a_rollback_reported_after_its_deadline_acknowledges_nothing() -> None:
    """Asked at 1000 s, to be acknowledged within 600 s: a report finished at 1601 s is late,
    also for a rollout asked for the first time right after it."""
    plan = _plan()
    state = _rolling_back(plan, 1000)
    late = _report(state, 1601)
    healthy = _steady(plan, 1000, 2000)
    for at in (1603, 2000):
        step = _decide(plan, at=at, state=state, readings=healthy, reports=(late,))
        assert step.action == "halt_and_escalate" and _codes(step) == ["rollback_unacknowledged"]
    in_time = _report(state, 1600)
    step = _decide(plan, at=2000, state=state, readings=healthy, reports=(in_time,))
    assert step.action == "rolled_back"


def _bad(plan: CanaryPlan, at: int) -> SignalReading:
    return _reading(plan, "error-rate", 0.5, at)


def _samples(plan: CanaryPlan, *moments: int) -> tuple[SignalReading, ...]:
    return tuple(one for at in moments for one in _steady(plan, at, at))


def _endings(plan: CanaryPlan, state: RolloutState, polls: list[list[int]], **given: Any) -> set:
    """What each way of asking ends with: the first answer that is not a hold."""
    ended = set()
    for asked in polls:
        for at in asked:
            step = _decide(plan, at=at, state=state, **given)
            if step.action != "hold":
                ended.add((step.action, tuple(_codes(step))))
                break
        else:
            ended.add(("hold", ()))
    return ended


@pytest.mark.parametrize(
    ("samples", "crossing", "shown_at"),
    [
        # Shown when the window first fills, at 300 s, before the crossing at 310 s.
        ((60, 160, 250), 310, 300),
        # Shown once the gap before the first sample is no wider than its freshness: 680 s.
        ((500, 590, 670), 685, 680),
    ],
)
def test_a_rollback_is_shown_at_the_first_moment_its_window_fills_however_it_is_asked(
    samples: tuple[int, ...], crossing: int, shown_at: int
) -> None:
    plan = _plan()
    state = _rolling_back(plan, 1000)
    report = (_report(state, 1000),)
    readings = (*_samples(plan, *(1000 + one for one in samples)), _bad(plan, 1000 + crossing))
    polls = [
        [1000 + shown_at],
        [1000 + shown_at - 1, 1000 + crossing + 1],
        [1000 + crossing],
        [2500],
        [1010, 1290, 1700, 4000],
    ]
    assert _endings(plan, state, polls, readings=readings, reports=report) == {
        ("rolled_back", ("rollback_verified",))
    }


def test_a_report_counts_from_when_it_was_received_and_its_ending_does_not_move() -> None:
    plan = _plan()
    state = _rolling_back(plan, 1000)
    healthy = _steady(plan, 1000, 2000)
    # Received at 1700 s, after the deadline at 1600 s, saying it finished at 1300 s.
    late = (_report(state, 1300, received_at=(START + timedelta(seconds=1700)).isoformat()),)
    assert _endings(plan, state, [[1605], [1700], [2000]], readings=healthy, reports=late) == {
        ("halt_and_escalate", ("rollback_unacknowledged",))
    }
    # Shown at 1300 s; a failure received at 1450 s comes after the ending.
    failed_after = _report(
        state, 1400, succeeded=False, received_at=(START + timedelta(seconds=1450)).isoformat()
    )
    both = (_report(state, 1000), failed_after)
    shown = _steady(plan, 1000, 1300)
    assert _endings(plan, state, [[1300], [1460], [2000]], readings=shown, reports=both) == {
        ("rolled_back", ("rollback_verified",))
    }
    # Received before it was shown, the failure decides, also for a late question.
    failed_before = _report(
        state, 1100, succeeded=False, received_at=(START + timedelta(seconds=1200)).isoformat()
    )
    early = (_report(state, 1000), failed_before)
    assert _endings(plan, state, [[1250], [1300], [2000]], readings=shown, reports=early) == {
        ("halt_and_escalate", ("rollback_failed",))
    }


def test_a_report_is_received_after_what_it_reports() -> None:
    with pytest.raises(ValidationError, match="received after"):
        _report(
            _rolling_back(_plan(), 1000),
            1300,
            received_at=(START + timedelta(seconds=1200)).isoformat(),
        )


def test_an_ending_is_kept_and_nothing_after_it_changes_it() -> None:
    plan = _plan()
    state = _rolling_back(plan, 1000)
    halted = _decide(plan, at=1602, state=state)
    assert halted.action == "halt_and_escalate"
    ended = advance(plan, state, halted, START + timedelta(seconds=1602))
    assert ended.ended == "halted" and ended.rollback == state.rollback
    # Kept as the state is stored, and asked again with a report that came after it.
    stored = RolloutState.parse(json.loads(ended.model_dump_json()))
    later = _report(state, 1603)
    step = _decide(
        plan, at=1700, state=stored, readings=_steady(plan, 1000, 1700), reports=(later,)
    )
    assert step.action == "halt_and_escalate" and _codes(step) == ["rollout_ended"]
    assert step.escalate
    assert advance(plan, stored, step, START + timedelta(seconds=1700)) == stored
    promote = RolloutStep.parse({"action": "promote", "reasons": [_reason()]})
    with pytest.raises(ValueError, match="ended"):
        advance(plan, stored, promote, START + timedelta(seconds=1700))
    # A completed rollout stays complete.
    done = advance(
        plan, _live(), RolloutStep.parse({"action": "complete", "reasons": [_reason()]}), START
    )
    assert _decide(plan, at=60, state=done).action == "complete"


def test_a_rollback_is_verified_by_its_deadline_however_late_it_is_asked() -> None:
    """Reported at 1100 s: shown by 1100 + 300 + 900 s or not at all. Readings after that show
    nothing, so asking first long after gives what asking at the deadline gave."""
    plan = _plan()
    state = _rolling_back(plan, 1000)
    report = (_report(state, 1100),)
    after = _steady(plan, 2310, 2700)
    for at in (2301, 2700, 5000):
        step = _decide(plan, at=at, state=state, readings=after, reports=report)
        assert step.action == "halt_and_escalate" and "rollback_unverified" in _codes(step)
    shown = _steady(plan, 1100, 1500)
    step = _decide(plan, at=5000, state=state, readings=shown, reports=report)
    assert step.action == "rolled_back"


@pytest.mark.parametrize(
    "change",
    [
        {"attempt_id": "rollback_" + "f" * 32},
        {"finished_at": (START + timedelta(seconds=250)).isoformat()},
        {"finished_at": (START + timedelta(seconds=900)).isoformat()},
        {"canary_id": "canary_" + "e" * 32},
    ],
)
def test_a_report_of_another_attempt_or_moment_acknowledges_nothing(
    change: dict[str, Any],
) -> None:
    """Another attempt's, one that says it finished before the rollback was asked for or
    after now, another rollout's."""
    plan = _plan()
    state = _rolling_back(plan, 300)
    stray = _report(state, 400, **change)
    step = _decide(plan, at=700, state=state, readings=_steady(plan, 300, 700), reports=(stray,))
    assert step.action == "hold" and _codes(step) == ["rollback_awaiting"]
    right = _report(state, 400)
    step = _decide(
        plan, at=700, state=state, readings=_steady(plan, 300, 700), reports=(stray, right)
    )
    assert step.action == "rolled_back"


def test_a_failed_report_of_the_attempt_halts_whatever_else_is_reported() -> None:
    plan = _plan()
    state = _rolling_back(plan, 300)
    reports = (_report(state, 400), _report(state, 450, succeeded=False))
    step = _decide(plan, at=700, state=state, readings=_steady(plan, 300, 700), reports=reports)
    assert step.action == "halt_and_escalate" and _codes(step) == ["rollback_failed"]


def test_a_rollback_report_the_state_does_not_hold_halts() -> None:
    plan = _plan()
    report = RollbackReport(
        canary_id=plan.canary_id,
        attempt_id="rollback_" + "0" * 32,
        succeeded=True,
        finished_at=START + timedelta(seconds=60),
        received_at=START + timedelta(seconds=60),
    )
    step = _decide(plan, at=600, state=_live(), readings=_steady(plan, 0, 600), reports=(report,))
    assert step.action == "halt_and_escalate" and _codes(step) == ["state_mismatch"]


def test_a_rollback_report_of_another_rollout_is_not_this_one_s() -> None:
    plan = _plan()
    other = RollbackReport(
        canary_id="canary_" + "e" * 32,
        attempt_id="rollback_" + "0" * 32,
        succeeded=False,
        finished_at=START + timedelta(seconds=60),
        received_at=START + timedelta(seconds=60),
    )
    step = _decide(plan, at=600, state=_live(), readings=_steady(plan, 0, 600), reports=(other,))
    assert step.action == "promote"


# --- the decision ---------------------------------------------------------------------------------


def test_the_decision_is_a_function_of_its_inputs() -> None:
    plan = _plan()
    readings = _steady(plan, 0, 420)
    first = _decide(plan, at=600, state=_live(), readings=readings)
    again = _decide(plan, at=600, state=_live(), readings=tuple(reversed(readings)))
    assert first == again
