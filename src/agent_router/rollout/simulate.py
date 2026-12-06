"""Replay a rollout's timeline against ``next_step`` with a clock that is only the timeline's.

A timeline (``fixtures/v1/rollout/*.yaml``) names a valid ``CanaryPlan``
fixture and lists what happens, each at a number of seconds from ``start``::

    plan: web-tier.yaml
    plan_patch: []            # JSON patches, as for invalid fixtures: the plan authorized
    acceptance_patch: []      # on valid/RolloutAcceptance/<plan>: what the change was accepted with
    edit_patch: []            # on the plan after it was authorized: the plan proposed
    start: 2026-12-06T10:00:00Z
    events:
    - {at: 0, expect: promote}
    - {at: 30, read: {signal: error-rate, value: 0.001}}     # value null: no data
    - {at: 600, series: {from: 0, every: 60, values: {error-rate: 0.001}}}
    - {at: 45, approve: {approver: ops-lead, kind: person}}
    - {at: 50, deploys: "sha256:..."}                          # what the next step deploys
    - {at: 700, rolled_back: {succeeded: true}}               # attempt: the one under way
    - {at: 1000, expect: rolled_back, reason: rollback_verified, escalate: true}

The acceptance is the fixture of the same name, fixed apart from the plan:
only its ``rollout_digest`` is the authorized plan's, unless the patch sets
it. ``expect`` asks ``next_step`` at that moment and compares the action, and
the reason code and escalation when given. The simulator then does what was
decided and nothing else, through ``advance``: ``promote`` makes the next step
live with the artifact deployed (the accepted one unless ``deploys`` named
another), ``rollback`` enters a rollback attempt; every other ending ends the
timeline. An event after the end is a problem of the timeline.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ..contracts.base import utc
from ..contracts.harness import FIXTURE_DIR, apply_patch, describe
from ..contracts.rollout import (
    ApprovalEvent,
    CanaryPlan,
    RollbackReport,
    RolloutAcceptance,
    RolloutState,
    SignalReading,
    advance,
    next_step,
)

ENDED = {"refuse", "complete", "rolled_back", "halt_and_escalate"}
#: The attempt a report names when the rollout has none under way.
_NO_ATTEMPT = "rollback_" + "0" * 32


def timelines(root: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    for path in sorted((root / FIXTURE_DIR / "rollout").glob("*.yaml")):
        yield path.stem, yaml.safe_load(path.read_text(encoding="utf-8"))


def _valid(root: Path, contract: str, name: str) -> Any:
    return yaml.safe_load((root / FIXTURE_DIR / "valid" / contract / name).read_text("utf-8"))


def documents(
    root: Path, timeline: Mapping[str, Any]
) -> tuple[CanaryPlan, CanaryPlan, RolloutAcceptance]:
    """The authorized plan, the plan proposed, and what the change was accepted with."""
    base = _valid(root, "CanaryPlan", timeline["plan"])
    authorized = CanaryPlan.parse(apply_patch(base, timeline.get("plan_patch", [])))
    proposed = CanaryPlan.parse(
        apply_patch(authorized.model_dump(mode="json"), timeline.get("edit_patch", []))
    )
    accepted = _valid(root, "RolloutAcceptance", timeline["plan"])
    accepted["rollout_digest"] = authorized.content_digest()
    acceptance = RolloutAcceptance.parse(
        apply_patch(accepted, timeline.get("acceptance_patch", []))
    )
    return authorized, proposed, acceptance


def replay(root: Path, timeline: Mapping[str, Any]) -> list[str]:
    """The problems of a timeline: each step the rollout decided otherwise than it says."""
    try:
        _, plan, acceptance = documents(root, timeline)
    except ValidationError as error:
        return [f"a document does not validate: {describe(error)}"]
    start = utc(datetime.fromisoformat(str(timeline["start"])))
    state = RolloutState(steps=0)
    deploying = acceptance.deployable
    readings: list[SignalReading] = []
    approvals: list[ApprovalEvent] = []
    reports: list[RollbackReport] = []
    ended: str | None = None
    last = 0
    problems: list[str] = []
    for number, event in enumerate(timeline["events"], 1):
        at = int(event["at"])
        now = start + timedelta(seconds=at)
        where = f"event {number} (at {at} s)"
        if at < last:
            problems.append(f"{where}: the timeline goes back in time")
        last = max(last, at)
        if ended is not None:
            problems.append(f"{where}: the rollout ended with '{ended}' before it")
            break
        if "series" in event:
            # Readings of every signal named, every ``every`` seconds from ``from`` to ``at``.
            series = event["series"]
            for moment in range(int(series["from"]), at + 1, int(series.get("every", 60))):
                for name, value in series["values"].items():
                    signal = next(one for one in plan.signals if one.id == name)
                    readings.append(
                        SignalReading(
                            canary_id=plan.canary_id,
                            signal=name,
                            source=signal.source,
                            value=None if value is None else float(value),
                            observed_at=start + timedelta(seconds=moment),
                        )
                    )
        elif "read" in event:
            read = event["read"]
            named = next((one for one in plan.signals if one.id == read["signal"]), None)
            source = read.get("source", named.source.model_dump() if named else {})
            readings.append(
                SignalReading(
                    canary_id=read.get("canary_id", plan.canary_id),
                    signal=read["signal"],
                    source=source,
                    value=None if read["value"] is None else float(read["value"]),
                    observed_at=now - timedelta(seconds=int(read.get("age_s", 0))),
                )
            )
        elif "approve" in event:
            approve = event["approve"]
            approvals.append(
                ApprovalEvent(
                    canary_id=approve.get("canary_id", plan.canary_id),
                    plan_digest=approve.get("plan_digest", plan.content_digest()),
                    subject=approve.get("subject", acceptance.subject),
                    approver=approve["approver"],
                    approver_kind=approve["kind"],
                    authenticated_by=approve.get("by", "git_host"),
                    approved_at=now,
                )
            )
        elif "deploys" in event:
            deploying = event["deploys"]
        elif "rolled_back" in event:
            back = event["rolled_back"]
            under_way = state.rollback.attempt_id if state.rollback else _NO_ATTEMPT
            reports.append(
                RollbackReport(
                    canary_id=plan.canary_id,
                    attempt_id=back.get("attempt", under_way),
                    succeeded=bool(back["succeeded"]),
                    finished_at=now - timedelta(seconds=int(back.get("age_s", 0))),
                    received_at=now,
                )
            )
        elif "expect" in event:
            step = next_step(
                plan,
                acceptance,
                now=now,
                state=state,
                readings=readings,
                approvals=approvals,
                reports=reports,
            )
            codes = [reason.code for reason in step.reasons]
            if step.action != event["expect"]:
                problems.append(
                    f"{where}: expected '{event['expect']}', the rollout decided "
                    f"'{step.action}' ({', '.join(codes)})"
                )
                break
            if "reason" in event and event["reason"] not in codes:
                problems.append(f"{where}: expected reason '{event['reason']}', got {codes}")
            if "escalate" in event and bool(event["escalate"]) != step.escalate:
                problems.append(f"{where}: expected escalate={event['escalate']}")
            state = advance(plan, state, step, now, deployed=deploying)
            if step.action in ENDED:
                ended = step.action
        else:
            problems.append(f"{where}: no known event in {sorted(event)}")
    if not problems and ended is None and not timeline.get("open", False):
        problems.append("the timeline does not end the rollout")
    return problems
