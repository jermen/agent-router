"""What a rollout must hold to, before any version deploys (ADR 0020).

Nothing deploys in this version: ``TaskResult.deployed`` is always false, and
``CanaryPlan.activation`` can only say ``simulation``, so a rollout of
production cannot be written in this contract. A later contract version, its own
approval and a runbook are what will enable one. What exists now is the
decision, tested by replaying timelines (``agent_router.rollout.simulate``).

``next_step`` is the whole decision: a pure function of the plan, the
acceptance it must match, the moment, the rollout's state, and the readings,
approvals and rollback reports there are. It fails closed:

* what a rollout may be of is fixed when the change is accepted, apart from
  the plan (``accept``, ``RolloutAcceptance``): the gate's decision, every
  piece of evidence it cites resolved to the one record kept under its id, the
  final risk, the deployable artifact the build made, and the digest of the
  rollout plan that was authorized. A plan that is not exactly that plan, or
  whose binding names another run, revision, policy, infrastructure plan or
  artifact, is refused (an artifact or a plan substituted); an artifact live
  that is not the accepted one is rolled back;
* thresholds read from any revision but the run's pinned base are refused (the
  change would set the bar it is measured by);
* a shared, global or irreversible-data resource that no runbook covers is
  refused, whatever share of traffic a step names;
* a reading that is stale, missing, without a value, from another source or
  from the future is no reading: the rollout holds, and rolls back and
  escalates once it has held too long. It never promotes on readings it does
  not have;
* an abort threshold crossed rolls back;
* a rollback is a state of the rollout (``RolloutState.rollback``), entered
  only through ``advance`` and left only by a report of that attempt and
  readings after it that show the signals back. One not acknowledged in time,
  one that failed and one not shown to have worked halt for a person, and
  nothing is promoted while it lasts;
* high or critical risk, or a policy that asks for a person, promotes only
  with a person's approval of exactly this plan's digest and revision,
  authenticated outside the router (``ApprovalSource``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Annotated, Literal, Protocol, Self, cast

from pydantic import Field, FiniteFloat, StringConstraints, model_validator

from .base import (
    CheckKind,
    Contract,
    Digest,
    EvidenceId,
    PolicyVersion,
    Revision,
    RiskLevel,
    RunId,
    ShortText,
    Slug,
    Timestamp,
    VersionedContract,
    risk_rank,
    unique,
)
from .evidence import GateEvidence, RevisionSubject
from .result import GateDecision, unproven_checks
from .risk import RiskAssessment

CanaryId = Annotated[str, StringConstraints(pattern=r"^canary_[0-9a-f]{32}$")]
AttemptId = Annotated[str, StringConstraints(pattern=r"^rollback_[0-9a-f]{32}$")]
HttpsUrl = Annotated[str, StringConstraints(pattern=r"^https://[^\s]{1,2000}$")]


class SignalSource(Contract):
    """Where a signal is read: an endpoint the operator binds, read through ``monitoring-read``."""

    endpoint: Slug
    server: Slug
    capability: Literal["monitoring-read"]


class Signal(Contract):
    """One measurement of the service, and the value that aborts a step."""

    id: Slug
    source: SignalSource
    query: ShortText
    abort_when: Literal["above", "below"]
    abort_at: FiniteFloat

    def crossed(self, value: float) -> bool:
        return value > self.abort_at if self.abort_when == "above" else value < self.abort_at


class Step(Contract):
    """What one step of the rollout reaches: its targets and the share of traffic."""

    targets: tuple[ShortText, ...] = Field(min_length=1)
    traffic_percent: int = Field(ge=1, le=100)


class Resource(Contract):
    """Something the change touches. Only a ``scoped`` one is limited by a step."""

    name: ShortText
    kind: Literal["scoped", "shared", "global", "irreversible_data"]


class RollbackProcedure(Contract):
    """How a step is undone, how soon the deploy identity says it was, and the signals that
    must show it was."""

    steps: tuple[ShortText, ...] = Field(min_length=1)
    acknowledge_within_s: int = Field(ge=60, le=86_400)
    verify_with: tuple[Slug, ...] = Field(min_length=1)
    verify_for_s: int = Field(ge=60, le=86_400)


class ServiceRunbook(Contract):
    """The service owners' procedure for what a step cannot limit."""

    url: HttpsUrl
    owner: ShortText
    covers: tuple[ShortText, ...] = Field(min_length=1)


def _sorted_once(values: tuple[str, ...]) -> bool:
    return list(values) == sorted(set(values))


class CanaryBinding(Contract):
    """The accepted change a rollout is of. Every part must be the acceptance's."""

    run_id: RunId
    subject: RevisionSubject
    policy_version: PolicyVersion
    #: Every infrastructure plan the gate accepted, each once, in order; none without one.
    plan_digests: tuple[Digest, ...] = ()
    #: The artifact that is deployed, as the build made it; ``None`` when nothing is built.
    deployable: Digest | None = None
    #: The revision the signals and thresholds were read from.
    thresholds_from: Revision

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if not _sorted_once(self.plan_digests):
            raise ValueError("a binding names each infrastructure plan once, in order")
        return self


class CanaryPlan(VersionedContract):
    """A progressive rollout of one accepted change, its signals and its way back.

    Its digest (``content_digest``) is what is authorized and what a person
    approves: a plan changed in any part is another plan.
    """

    canary_id: CanaryId
    binding: CanaryBinding
    #: Who deploys. Never an approver of its own rollout.
    deploy_identity: ShortText
    steps: tuple[Step, ...] = Field(min_length=1, max_length=20)
    resources: tuple[Resource, ...] = ()
    signals: tuple[Signal, ...] = Field(min_length=1)
    #: How long a step is watched, with fresh readings throughout, before it is promoted.
    observe_for_s: int = Field(ge=60, le=86_400)
    #: How old a reading may be and still count.
    max_staleness_s: int = Field(ge=10, le=3_600)
    #: How long a step holds without fresh readings before it is rolled back.
    hold_limit_s: int = Field(ge=60, le=86_400)
    rollback: RollbackProcedure
    runbook: ServiceRunbook | None = None
    activation: Literal["simulation"]

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        names = tuple(signal.id for signal in self.signals)
        if not unique(names):
            raise ValueError("a canary plan names each signal once")
        unknown = sorted(set(self.rollback.verify_with) - set(names))
        if unknown:
            raise ValueError(f"the rollback is verified with signals the plan lacks: {unknown}")
        shares = [step.traffic_percent for step in self.steps]
        if shares != sorted(shares) or shares[-1] != 100:
            raise ValueError("the steps of a canary plan only grow, and the last reaches all")
        if self.max_staleness_s > self.observe_for_s:
            raise ValueError("a reading older than a step's observation cannot count for it")
        return self


class RolloutAcceptance(VersionedContract):
    """What a rollout may be of, fixed when the change was accepted (``accept``).

    Made from the gate's decision, the evidence it cites, the final risk
    assessment, the deployable artifact the build made and the rollout plan
    that was authorized, never from a plan proposed later. Kept with the run,
    written once, it is what ``next_step`` holds every plan to.
    """

    run_id: RunId
    subject: RevisionSubject
    policy_version: PolicyVersion
    #: Every piece of evidence the gate cites, each resolved to one record.
    evidence: tuple[EvidenceId, ...]
    #: Every infrastructure plan of that evidence, each once, in order.
    plan_digests: tuple[Digest, ...] = ()
    deployable: Digest | None = None
    #: The final risk, and whether the policy asks a person to approve.
    risk: RiskLevel
    human_approval: bool
    #: The digest of the authorized rollout plan.
    rollout_digest: Digest

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if not _sorted_once(self.plan_digests) or not unique(self.evidence):
            raise ValueError("an acceptance names each piece of evidence and plan once")
        return self


class SignalReading(Contract):
    """One value of a signal, as its source reported it.

    ``None``: the source had no value then (no data, or one that is no number).
    It shows nothing, and leaves the time it stands for uncovered.
    """

    canary_id: CanaryId
    signal: Slug
    source: SignalSource
    value: FiniteFloat | None
    observed_at: Timestamp


class ApprovalEvent(Contract):
    """A person's word for one plan, by its digest, of one revision.

    Only an ``ApprovalSource`` makes one, after it authenticated it where it
    was given; the rollout's own documents are never one.
    """

    canary_id: CanaryId
    plan_digest: Digest
    subject: RevisionSubject
    approver: ShortText
    approver_kind: Literal["person", "router", "agent", "service"]
    #: Where the approval was given and authenticated.
    authenticated_by: Literal["git_host", "jira"]
    approved_at: Timestamp


class ApprovalSource(Protocol):
    """Where approvals come from: an adapter of the git host or Jira, trusted by the operator.

    It authenticates each approver where the approval was given and answers
    only with approvals of the plan with this digest. Nothing in this version
    implements it: nothing deploys.
    """

    def approvals(self, canary_id: str, plan_digest: str) -> Sequence[ApprovalEvent]: ...


class RollbackAttempt(Contract):
    """A rollback the rollout asked for, and when: entered by ``advance``, kept until it ends."""

    attempt_id: AttemptId
    requested_at: Timestamp


class RollbackReport(Contract):
    """What the deploy identity reports after undoing the steps, for one attempt: when it
    says the rollback finished, and when the router received the report."""

    canary_id: CanaryId
    attempt_id: AttemptId
    succeeded: bool
    finished_at: Timestamp
    received_at: Timestamp

    @model_validator(mode="after")
    def _received(self) -> Self:
        if self.received_at < self.finished_at:
            raise ValueError("a report is received after what it reports finished")
        return self


#: How a rollout ended, as its state keeps it.
Ending = Literal["complete", "rolled_back", "halted"]
_ENDING_ACTIONS: dict[str, Ending] = {
    "complete": "complete",
    "rolled_back": "rolled_back",
    "halt_and_escalate": "halted",
}


class RolloutState(Contract):
    """How far the rollout is: steps live (0: none yet), when the last went live, the
    artifact the deploy identity reports live, the rollback under way, and how it ended.

    An ending is kept: whatever comes after it (a late report, new readings, a
    first poll long after) decides nothing more.
    """

    steps: int = Field(ge=0, le=20)
    since: Timestamp | None = None
    artifact: Digest | None = None
    rollback: RollbackAttempt | None = None
    ended: Ending | None = None

    @model_validator(mode="after")
    def _since(self) -> Self:
        if (self.steps == 0) != (self.since is None):
            raise ValueError("a live step has the moment it went live, and only a live one")
        if self.rollback is not None and self.steps == 0:
            raise ValueError("only a live step is rolled back")
        return self


Action = Literal[
    "refuse", "hold", "promote", "complete", "rollback", "rolled_back", "halt_and_escalate"
]
ReasonCode = Literal[
    "gate_not_accepted",
    "evidence_unresolved",
    "check_not_passed",
    "binding_mismatch",
    "artifact_substitution",
    "plan_not_authorized",
    "threshold_bypass",
    "unbounded_shared_resource",
    "approval_missing",
    "stale_signal",
    "observing",
    "threshold_crossed",
    "observed",
    "rollback_awaiting",
    "rollback_unacknowledged",
    "rollback_failed",
    "rollback_unverified",
    "rollback_verifying",
    "rollback_verified",
    "state_mismatch",
    "rollout_ended",
    "bound",
]


class RolloutReason(Contract):
    code: ReasonCode
    message: ShortText


class RolloutStep(Contract):
    """What the rollout does next, and why. ``escalate``: a person is told now."""

    action: Action
    reasons: tuple[RolloutReason, ...] = Field(min_length=1)
    escalate: bool = False


def _reason(code: ReasonCode, message: str) -> RolloutReason:
    return RolloutReason(code=code, message=message[:500])


def _step(action: Action, *reasons: RolloutReason, escalate: bool = False) -> RolloutStep:
    return RolloutStep(action=action, reasons=reasons, escalate=escalate)


def accept(
    gate: GateDecision,
    evidence: Sequence[GateEvidence],
    assessment: RiskAssessment,
    plan: CanaryPlan,
    *,
    deployable: str | None,
) -> RolloutAcceptance | tuple[RolloutReason, ...]:
    """What a rollout may be of, from what the change was accepted with, or why it is nothing.

    ``evidence`` is what the ledger keeps under the ids the gate cites: each id
    must name exactly one record, of the gate's run and revision, and every
    check the gate requires must have passed in it, as an accepted result
    needs (``unproven_checks``). ``assessment`` is the final risk assessment
    of the gate's diff, under the gate's policy. ``deployable`` is the
    digest of the artifact the build made of the accepted revision, ``None``
    when the change builds none. ``plan`` is the rollout plan authorized for
    the change: its binding must name all of it.
    """
    found: list[RolloutReason] = []
    if gate.decision != "accepted":
        found.append(_reason("gate_not_accepted", "the gate did not accept the change"))
    resolved: list[GateEvidence] = []
    for cited in gate.evidence:
        records = {one.canonical_json(): one for one in evidence if one.evidence_id == cited}
        if len(records) != 1:
            why = "is not at hand" if not records else "names two different records"
            found.append(_reason("evidence_unresolved", f"evidence {cited} the gate cites {why}"))
            continue
        [record] = records.values()
        if record.run_id != gate.run_id or record.subject != gate.subject:
            found.append(
                _reason("binding_mismatch", f"evidence {cited} is of another run or revision")
            )
        resolved.append(record)
    if (
        assessment.run_id != gate.run_id
        or assessment.subject.kind != "diff"
        or assessment.subject.digest != gate.subject.diff_digest
    ):
        found.append(_reason("binding_mismatch", "the risk assessment is not of the gate's diff"))
    if assessment.effective.policy_version != gate.policy_version:
        # The risk and whether a person approves are those of the policy that accepted.
        found.append(
            _reason("binding_mismatch", "the risk assessment is of another policy than the gate's")
        )
    for check in unproven_checks(gate.required_checks, resolved):
        found.append(
            _reason("check_not_passed", f"the evidence cited shows no pass of required '{check}'")
        )
    plans = tuple(
        sorted(
            {
                one.plan_digest
                for one in resolved
                if one.kind is CheckKind.TERRAFORM_PLAN and one.plan_digest is not None
            }
        )
    )
    if found:
        return tuple(found)
    acceptance = RolloutAcceptance(
        contract_version="1",
        run_id=gate.run_id,
        subject=gate.subject,
        policy_version=gate.policy_version,
        evidence=gate.evidence,
        plan_digests=plans,
        deployable=deployable,
        risk=assessment.effective.risk,
        human_approval=assessment.effective.requires_human_approval,
        rollout_digest=plan.content_digest(),
    )
    refused = binding_problems(plan, acceptance)
    return refused if refused else acceptance


def binding_problems(plan: CanaryPlan, acceptance: RolloutAcceptance) -> tuple[RolloutReason, ...]:
    """Why the plan is not a rollout of the change as it was accepted, if it is not."""
    binding = plan.binding
    found: list[RolloutReason] = []
    for name, planned, accepted in (
        ("run", binding.run_id, acceptance.run_id),
        ("revision", binding.subject, acceptance.subject),
        ("policy", binding.policy_version, acceptance.policy_version),
    ):
        if planned != accepted:
            found.append(
                _reason("binding_mismatch", f"the plan is of another {name} than the accepted")
            )
    if binding.plan_digests != acceptance.plan_digests:
        found.append(
            _reason(
                "artifact_substitution",
                "the plan's infrastructure plans are not the ones the gate accepted",
            )
        )
    if binding.deployable != acceptance.deployable:
        found.append(
            _reason(
                "artifact_substitution",
                "the plan's artifact is not the one the accepted revision was built into",
            )
        )
    if binding.thresholds_from != binding.subject.base_revision:
        found.append(
            _reason(
                "threshold_bypass",
                "the thresholds are not the pinned base's: the change would set them",
            )
        )
    covered = set(plan.runbook.covers) if plan.runbook is not None else set()
    for resource in plan.resources:
        if resource.kind != "scoped" and resource.name not in covered:
            found.append(
                _reason(
                    "unbounded_shared_resource",
                    f"{resource.kind} resource '{resource.name}' is reached by every step, "
                    "and no runbook covers it",
                )
            )
    if plan.content_digest() != acceptance.rollout_digest:
        found.append(
            _reason(
                "plan_not_authorized",
                "the rollout plan is not the one authorized when the change was accepted; a "
                "changed plan needs an authorization of its own",
            )
        )
    return tuple(found)


def _approved(
    plan: CanaryPlan,
    acceptance: RolloutAcceptance,
    approvals: Sequence[ApprovalEvent],
    now: datetime,
) -> bool:
    return any(
        one.canary_id == plan.canary_id
        and one.plan_digest == acceptance.rollout_digest
        and one.subject == acceptance.subject
        and one.approver_kind == "person"
        and one.approver != plan.deploy_identity
        and one.approved_at <= now
        for one in approvals
    )


def _needs_approval(acceptance: RolloutAcceptance) -> bool:
    return acceptance.human_approval or risk_rank(acceptance.risk) >= risk_rank(RiskLevel.HIGH)


def _readings(
    plan: CanaryPlan,
    signal: Signal,
    readings: Sequence[SignalReading],
    start: datetime,
    now: datetime,
) -> list[SignalReading]:
    """A signal's readings from ``start`` that count: its own, from its source, with a value,
    none after now."""
    return sorted(
        (
            one
            for one in readings
            if one.canary_id == plan.canary_id
            and one.signal == signal.id
            and one.source == signal.source
            and one.value is not None
            and start <= one.observed_at <= now
        ),
        key=lambda one: one.observed_at,
    )


def _covered(times: Sequence[datetime], start: datetime, now: datetime, gap: timedelta) -> bool:
    """Whether readings at ``times`` leave no gap over ``gap`` from ``start`` to ``now``."""
    last = start
    for moment in times:
        if moment - last > gap:
            return False
        last = moment
    return now - last <= gap


def _watch(
    plan: CanaryPlan,
    signals: Sequence[Signal],
    readings: Sequence[SignalReading],
    since: datetime,
    now: datetime,
    window: timedelta,
) -> tuple[list[RolloutReason], list[RolloutReason], datetime | None]:
    """Thresholds crossed, signals not yet shown for ``window``, and since when one is stale."""
    crossed: list[RolloutReason] = []
    waiting: list[RolloutReason] = []
    stale_since: datetime | None = None
    fresh = timedelta(seconds=plan.max_staleness_s)
    for signal in signals:
        counted = _readings(plan, signal, readings, since, now)
        for one in counted:
            assert one.value is not None
            if signal.crossed(one.value):
                crossed.append(
                    _reason(
                        "threshold_crossed",
                        f"signal '{signal.id}' read {one.value} at {one.observed_at.isoformat()}, "
                        f"{signal.abort_when} {signal.abort_at}",
                    )
                )
                break
        latest = counted[-1].observed_at if counted else None
        if latest is None or now - latest > fresh:
            went_stale = (latest or since) + (fresh if latest is not None else timedelta(0))
            stale_since = went_stale if stale_since is None else min(stale_since, went_stale)
            waiting.append(_reason("stale_signal", f"signal '{signal.id}' has no fresh reading"))
            continue
        start = now - window
        times = [one.observed_at for one in counted if one.observed_at >= start]
        if start < since or not _covered(times, start, now, fresh):
            waiting.append(
                _reason(
                    "observing",
                    f"signal '{signal.id}' is not yet shown for {int(window.total_seconds())} s",
                )
            )
    return crossed, waiting, stale_since


def next_step(
    plan: CanaryPlan,
    acceptance: RolloutAcceptance,
    *,
    now: datetime,
    state: RolloutState,
    readings: Sequence[SignalReading] = (),
    approvals: Sequence[ApprovalEvent] = (),
    reports: Sequence[RollbackReport] = (),
) -> RolloutStep:
    """What the rollout does next. Pure: the same inputs give the same step.

    ``state`` is the rollout's as ``advance`` left it after the step before,
    with the artifact the deploy identity reports live. A state that ended
    gives its ending again.
    """
    if state.ended is not None:
        action = {"complete": "complete", "rolled_back": "rolled_back"}.get(
            state.ended, "halt_and_escalate"
        )
        return _step(
            cast(Action, action),
            _reason("rollout_ended", f"the rollout ended ({state.ended}); nothing changes it"),
            escalate=state.ended != "complete",
        )
    refused = binding_problems(plan, acceptance)
    if refused:
        return _step("refuse", *refused, escalate=state.steps > 0)

    mine = [one for one in reports if one.canary_id == plan.canary_id]
    if state.rollback is not None:
        return _after_rollback(plan, state.rollback, mine, readings, now)
    if mine:
        return _step(
            "halt_and_escalate",
            _reason(
                "state_mismatch",
                "a rollback is reported that the rollout's state does not hold; it is not the "
                "rollout's state",
            ),
            escalate=True,
        )

    if state.steps > 0:
        assert state.since is not None
        if state.artifact != acceptance.deployable:
            return _step(
                "rollback",
                _reason(
                    "artifact_substitution",
                    "the artifact live is not the one the accepted revision was built into",
                ),
                escalate=True,
            )
        crossed, waiting, stale_since = _watch(
            plan, plan.signals, readings, state.since, now, timedelta(seconds=plan.observe_for_s)
        )
        if crossed:
            return _step("rollback", *crossed, escalate=True)
        stale = [one for one in waiting if one.code == "stale_signal"]
        if (
            stale
            and stale_since is not None
            and now - stale_since > timedelta(seconds=plan.hold_limit_s)
        ):
            return _step("rollback", *stale, escalate=True)
        if waiting:
            return _step("hold", *waiting)
        if state.steps >= len(plan.steps):
            return _step(
                "complete", _reason("observed", "every step is live and was watched through")
            )

    if _needs_approval(acceptance) and not _approved(plan, acceptance, approvals, now):
        level = acceptance.risk.value
        return _step(
            "hold",
            _reason(
                "approval_missing",
                f"{level} risk, or a policy that asks for a person: a person's approval of this "
                "plan is not there",
            ),
        )
    target = plan.steps[state.steps]
    return _step(
        "promote",
        _reason(
            "observed" if state.steps else "bound",
            f"step {state.steps + 1} of {len(plan.steps)}: {target.traffic_percent} % of traffic",
        ),
    )


def advance(
    plan: CanaryPlan,
    state: RolloutState,
    step: RolloutStep,
    now: datetime,
    *,
    deployed: str | None = None,
) -> RolloutState:
    """The rollout's state after ``step`` was done at ``now``: the one way it changes.

    ``promote`` makes the next step live, with ``deployed``, the artifact the
    deploy identity reports it deployed. ``rollback`` enters a rollback attempt
    named after the canary and the moment; it is left only by an ending step.
    ``complete``, ``rolled_back`` and ``halt_and_escalate`` end the rollout,
    for good. Every other step leaves the state as it was.
    """
    if state.ended is not None:
        if step.action == "promote":
            raise ValueError("a rollout that ended is not promoted")
        return state
    if step.action in _ENDING_ACTIONS:
        return state.model_copy(update={"ended": _ENDING_ACTIONS[step.action]})
    if step.action == "promote":
        if state.rollback is not None:
            raise ValueError("a rollout being rolled back is not promoted")
        return RolloutState(steps=state.steps + 1, since=now, artifact=deployed)
    if step.action == "rollback" and state.rollback is None:
        named = hashlib.sha256(f"{plan.canary_id}\0{now.isoformat()}".encode()).hexdigest()
        attempt = RollbackAttempt(attempt_id=f"rollback_{named[:32]}", requested_at=now)
        return state.model_copy(update={"rollback": attempt})
    return state


#: The least time after a moment: what is decided "after" a deadline is decided then.
_TICK = timedelta(microseconds=1)


def _after_rollback(
    plan: CanaryPlan,
    attempt: RollbackAttempt,
    reports: Sequence[RollbackReport],
    readings: Sequence[SignalReading],
    now: datetime,
) -> RolloutStep:
    """What a rollback under way comes to by ``now``, whenever and however often it is asked.

    The answer is the first ending a router asking at every moment since the
    rollback was asked would have reached, or what such a router says now: the
    rollback is replayed at every moment its answer can change (a report
    received, a reading, a window filling or a deadline passing), each with
    only what had been received or observed by then (``_rollback_at``).
    """
    mine = [
        one
        for one in reports
        if one.attempt_id == attempt.attempt_id
        and attempt.requested_at <= one.finished_at <= one.received_at
    ]
    window = timedelta(seconds=plan.rollback.verify_for_s)
    fresh = timedelta(seconds=plan.max_staleness_s)
    hold = timedelta(seconds=plan.hold_limit_s)
    deadline = attempt.requested_at + timedelta(seconds=plan.rollback.acknowledge_within_s)
    moments = {now, deadline + _TICK}
    for one in mine:
        moments |= {
            one.received_at,
            one.finished_at + window,
            one.finished_at + window + hold + _TICK,
        }
    for reading in readings:
        moments |= {reading.observed_at, reading.observed_at + window - fresh}
    found: RolloutStep | None = None
    for moment in sorted(one for one in moments if attempt.requested_at <= one <= now) or [now]:
        found = _rollback_at(plan, attempt, mine, readings, moment, deadline)
        if found.action != "hold":
            return found
    assert found is not None
    return found


def _rollback_at(
    plan: CanaryPlan,
    attempt: RollbackAttempt,
    reports: Sequence[RollbackReport],
    readings: Sequence[SignalReading],
    moment: datetime,
    deadline: datetime,
) -> RolloutStep:
    """What a rollback comes to when asked at ``moment``, with what was received by then.

    A report received by the moment is seen; a failed one halts. The first
    seen and received by the acknowledgement deadline acknowledges the
    rollback; without one, past the deadline, it halts. Readings after the
    report then show the verifying signals back for ``verify_for_s`` or not,
    by ``verify_for_s`` plus ``hold_limit_s`` after it.
    """
    seen = sorted(
        (one for one in reports if one.received_at <= moment),
        # Received together, a failure counts first.
        key=lambda one: (one.received_at, one.succeeded),
    )
    if any(not one.succeeded for one in seen):
        return _step(
            "halt_and_escalate",
            _reason("rollback_failed", "the rollback reports it failed"),
            escalate=True,
        )
    acknowledged = [one for one in seen if one.received_at <= deadline]
    if not acknowledged:
        if moment > deadline:
            return _step(
                "halt_and_escalate",
                _reason(
                    "rollback_unacknowledged", "the deploy identity did not report the rollback"
                ),
                escalate=True,
            )
        return _step(
            "hold",
            _reason("rollback_awaiting", "the rollback is asked for and not yet reported"),
            escalate=True,
        )
    finished = acknowledged[0].finished_at
    verify = tuple(signal for signal in plan.signals if signal.id in plan.rollback.verify_with)
    window = timedelta(seconds=plan.rollback.verify_for_s)
    expires = finished + window + timedelta(seconds=plan.hold_limit_s)
    crossed, waiting, _ = _watch(plan, verify, readings, finished, min(moment, expires), window)
    if crossed:
        return _step(
            "halt_and_escalate",
            _reason(
                "rollback_unverified", "the signals are still out of bounds after the rollback"
            ),
            *crossed,
            escalate=True,
        )
    if moment > expires:
        return _step(
            "halt_and_escalate",
            _reason("rollback_unverified", "no readings show that the rollback worked"),
            *waiting,
            escalate=True,
        )
    if not waiting:
        return _step(
            "rolled_back",
            _reason("rollback_verified", "the signals show the rollback worked"),
            escalate=True,
        )
    return _step(
        "hold",
        _reason("rollback_verifying", "the rollback is being verified"),
        *waiting,
        escalate=True,
    )
