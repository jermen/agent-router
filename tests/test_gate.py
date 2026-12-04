"""The router's decisions: before a dispatch, before a push, and at the gate."""

from __future__ import annotations

import dataclasses
import json
from decimal import Decimal
from typing import Any

import pytest
import yaml
from conftest import ROOT
from pydantic import ValidationError

from agent_router.contracts import (
    Candidate,
    Cost,
    ExecutionPlan,
    LocalBindings,
    ProjectConfig,
    RiskLevel,
    Role,
    RunIdentity,
    TaskContext,
    TaskResult,
    UseMode,
    decide,
    dispatch_blocker,
    harness,
    push_blockers,
)
from agent_router.contracts.base import text_digest
from agent_router.contracts.gate import GateInputs
from agent_router.contracts.plan import ProposedNode
from agent_router.contracts.result import CostSummary
from agent_router.contracts.run import AgentRun

VALID = ROOT / "fixtures/v1/valid"
JOURNEYS = dict(harness.journeys(ROOT))
ACCEPTED = harness.load_journey(ROOT, JOURNEYS["execute-accepted"])
FALLBACK = harness.load_journey(ROOT, JOURNEYS["execute-accepted-paid-fallback"])
CORRECTED = harness.load_journey(ROOT, JOURNEYS["execute-accepted-after-fix"])
REQUIRED = CORRECTED.gate_inputs().required_checks
REVISED_UNASKED = ["schedule: 'integrate' is revised before a review asked for it"]
INTERACTIVE = UseMode.PERSONAL_INTERACTIVE


def _raw(name: str) -> dict[str, Any]:
    document: dict[str, Any] = json.loads((VALID / "TaskResult" / name).read_text())
    return document


def _code(blocker: Any) -> str | None:
    return blocker.code if blocker else None


def _codes(blockers: Any) -> list[str]:
    return sorted({blocker.code for blocker in blockers})


def _yaml(name: str) -> dict[str, Any]:
    document: dict[str, Any] = yaml.safe_load((VALID / name).read_text())
    return document


# --- before a dispatch ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "role", "code"),
    [
        ("gpt-codex", "implementer", None),
        ("claude-sonnet", "reviewer", None),
        ("claude-haiku", "implementer", "policy_denied"),  # not qualified for the role
        ("kimi-coder", "implementer", "policy_denied"),  # excluded by the project's policy
        ("gemini-cli", "investigator", "policy_denied"),  # disabled in the registry
        ("gpt-7", "implementer", "policy_denied"),  # not in the registry at all
    ],
)
def test_a_dispatch_is_decided_before_it_happens(model: str, role: str, code: str | None) -> None:
    blocker = dispatch_blocker(ACCEPTED.gate_inputs(), model, Role(role), INTERACTIVE)
    assert _code(blocker) == code


@pytest.mark.parametrize(
    ("budget", "code"),
    [
        (Decimal("1.00"), None),
        (None, "paid_fallback_consent"),
        (Decimal("0"), "paid_fallback_consent"),  # a budget of nothing consents to nothing
    ],
)
def test_a_metered_fallback_needs_a_stated_budget(budget: Decimal | None, code: str | None) -> None:
    inputs = dataclasses.replace(FALLBACK.gate_inputs(), stated_budget=budget)
    blocker = dispatch_blocker(
        inputs, "kimi-coder", Role.IMPLEMENTER, INTERACTIVE, replaces="gpt-codex"
    )
    assert _code(blocker) == code


def test_a_fallback_between_subscriptions_needs_no_budget() -> None:
    inputs = dataclasses.replace(FALLBACK.gate_inputs(), stated_budget=None)
    assert (
        dispatch_blocker(
            inputs, "gpt-codex", Role.IMPLEMENTER, INTERACTIVE, replaces="claude-sonnet"
        )
        is None
    )
    # Only a model the registry names as the fallback of the failed one.
    unrelated = dispatch_blocker(
        inputs, "kimi-coder", Role.IMPLEMENTER, INTERACTIVE, replaces="claude-sonnet"
    )
    assert _code(unrelated) == "policy_denied"


def test_a_change_of_model_is_decided_as_a_fallback_whether_or_not_it_says_so() -> None:
    """Leaving out the link to the failed attempt does not make the question go away."""
    candidate = FALLBACK.result.candidate()
    assert candidate is not None
    inputs = FALLBACK.gate_inputs()
    assert decide(candidate, inputs).decision == "accepted"
    document = candidate.model_dump(mode="json")
    second = next(run for run in document["agent_runs"] if run["attempt"] == 2)
    del second["fallback_of"]
    unlinked = Candidate.parse(document)
    assert _codes(decide(unlinked, inputs).blockers) == ["policy_denied"]
    silent = dataclasses.replace(inputs, stated_budget=None)
    assert _codes(decide(unlinked, silent).blockers) == ["paid_fallback_consent", "policy_denied"]
    # Nor does a fallback of an attempt that did not fail exist.
    first = next(run for run in document["agent_runs"] if run["node"] == second["node"])
    first.update(state="succeeded", error=None)
    second["fallback_of"] = first["agent_run_id"]
    document["agent_runs"] = [
        {key: value for key, value in run.items() if value is not None}
        for run in document["agent_runs"]
    ]
    assert "policy_denied" in _codes(decide(Candidate.parse(document), inputs).blockers)


def test_a_model_is_qualified_up_to_the_risk_known_at_dispatch() -> None:
    """Kimi may implement low-risk work. The same fallback at medium risk is refused."""
    inputs = FALLBACK.gate_inputs()

    def fallback(risk: RiskLevel | None) -> str | None:
        return _code(
            dispatch_blocker(
                inputs,
                "kimi-coder",
                Role.IMPLEMENTER,
                INTERACTIVE,
                risk=risk,
                replaces="gpt-codex",
            )
        )

    assert (fallback(RiskLevel.LOW), fallback(RiskLevel.MEDIUM)) == (None, "policy_denied")
    # A classifier runs before there is a risk, and is asked without one.
    assert dispatch_blocker(inputs, "claude-haiku", Role.CLASSIFIER, INTERACTIVE) is None


def test_an_account_is_one_login() -> None:
    """The registry and the machine name the same account but different logins: neither is used."""
    inputs = ACCEPTED.gate_inputs()
    document = _yaml("LocalBindings/gateway.yaml")
    codex = next(account for account in document["accounts"] if account["name"] == "alice-codex")
    codex["credential"] = "native:bob-codex"
    other = dataclasses.replace(inputs, bindings=LocalBindings.parse(document))
    entry = inputs.registry.get("gpt-codex")
    assert entry is not None
    assert (
        entry.exclusion(other.policy, other.bindings, sensitivity="internal", use_mode=INTERACTIVE)
        == "account"
    )
    blocker = dispatch_blocker(other, "gpt-codex", Role.IMPLEMENTER, INTERACTIVE)
    assert _code(blocker) == "policy_denied"


def test_a_subscription_runs_only_where_its_account_is_bound() -> None:
    """The registry is portable. Bob's laptop has no login for Alice's Codex account."""
    inputs = ACCEPTED.gate_inputs()
    laptop = LocalBindings.parse(
        yaml.safe_load((VALID / "LocalBindings/laptop-direct-mcp.yaml").read_text())
    )
    codex = inputs.registry.get("gpt-codex")
    assert codex is not None
    here = codex.exclusion(
        inputs.policy, inputs.bindings, sensitivity="internal", use_mode=INTERACTIVE
    )
    there = codex.exclusion(inputs.policy, laptop, sensitivity="internal", use_mode=INTERACTIVE)
    assert (here, there) == (None, "account")
    elsewhere = dataclasses.replace(inputs, bindings=laptop)
    blocker = dispatch_blocker(elsewhere, "gpt-codex", Role.IMPLEMENTER, INTERACTIVE)
    assert _code(blocker) == "policy_denied"


# --- before the push for CI ---------------------------------------------------------------------


def test_a_patch_that_redefines_its_ci_job_is_not_pushed_for_ci() -> None:
    inputs = ACCEPTED.gate_inputs()
    assert push_blockers(inputs) == ()
    for path in (".gitlab-ci.yml", "ci/terraform/plan.yml"):
        changed = dataclasses.replace(inputs, changed_paths=inputs.changed_paths | {path})
        assert [blocker.code for blocker in push_blockers(changed)] == ["missing_evidence"], path


def test_decisions_are_made_with_the_configuration_the_run_pinned() -> None:
    """A valid project configuration of another version does not get to decide for this run."""
    inputs = ACCEPTED.gate_inputs()
    document = _yaml("ProjectConfig/infra.yaml")
    document["version"] = "v-new"
    document["repositories"][0]["required_checks"] = []
    later = dataclasses.replace(inputs, project=ProjectConfig.parse(document))
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    decision = decide(candidate, later)
    assert decision.decision == "blocked"
    assert _codes(decision.blockers) == ["policy_denied", "stale_evidence"]
    assert _code(dispatch_blocker(later, "gpt-codex", Role.IMPLEMENTER, INTERACTIVE)) is not None
    ci = dataclasses.replace(later, changed_paths=later.changed_paths | {".gitlab-ci.yml"})
    assert _codes(push_blockers(ci)) == ["policy_denied", "stale_evidence"]

    # A repository the configuration does not cover is a refusal, not an empty list of checks.
    document = _yaml("ProjectConfig/infra.yaml")
    document["repositories"][0]["id"] = "infra-modules"
    elsewhere = dataclasses.replace(inputs, project=ProjectConfig.parse(document))
    assert _codes(push_blockers(elsewhere)) == ["policy_denied"]
    assert decide(candidate, elsewhere).decision == "blocked"


def test_gate_inputs_are_derived_from_one_run() -> None:
    def build(identity: RunIdentity) -> GateInputs:
        return GateInputs.for_run(
            request=ACCEPTED.request,
            identity=identity,
            context=ACCEPTED.context,
            project=ACCEPTED.project,
            policy=ACCEPTED.policy(),
            registry=ACCEPTED.registry,
            bindings=ACCEPTED.bindings,
            changed_paths=ACCEPTED.changed_paths,
        )

    assert build(ACCEPTED.identity) == ACCEPTED.gate_inputs()
    with pytest.raises(ValueError, match="not of one run"):
        build(FALLBACK.identity)
    # Same run and request, but the context was assembled for another tenant.
    foreign = ACCEPTED.context.model_dump(mode="json")
    foreign["tenant"] = "other"
    for item in foreign["items"]:
        item["tenant"] = "other"
    with pytest.raises(ValueError, match="not of one run"):
        GateInputs.for_run(
            request=ACCEPTED.request,
            identity=ACCEPTED.identity,
            context=TaskContext.parse(foreign),
            project=ACCEPTED.project,
            policy=ACCEPTED.policy(),
            registry=ACCEPTED.registry,
            bindings=ACCEPTED.bindings,
        )


def test_what_was_asked_is_required_by_where_it_comes_from() -> None:
    """The request's own words and its issue are requirements however an item is labelled."""
    request, context = ACCEPTED.request, ACCEPTED.context
    assert request.task.text is not None
    issue = next(item for item in context.items if item.source.kind == "jira")
    required = context.requirements(request)
    assert required == {issue.digest, text_digest(request.task.text)}

    document = context.model_dump(mode="json")
    for item in document["items"]:
        if item["source"]["kind"] == "jira":
            item["purpose"] = "reference"
    assert TaskContext.parse(document).requirements(request) == required
    document = context.model_dump(mode="json")
    for item in document["items"]:
        if item["source"]["kind"] == "user":
            item["purpose"] = "reference"
    with pytest.raises(ValidationError, match="is a requirement, never less"):
        TaskContext.parse(document)
    # A context that left the person's words out still requires them.
    document = context.model_dump(mode="json")
    document["items"] = [item for item in document["items"] if item["source"]["kind"] != "user"]
    document["tokens_used"] = sum(item["tokens"] for item in document["items"])
    assert text_digest(request.task.text) in TaskContext.parse(document).requirements(request)


# --- the gate -----------------------------------------------------------------------------------


def test_the_gate_produces_the_decision_a_result_records() -> None:
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    decision = decide(candidate, ACCEPTED.gate_inputs())
    assert decision == ACCEPTED.result.gate
    assert (decision.decision, decision.blockers) == ("accepted", ())
    assert (decision.subject, decision.policy_version) == (candidate.patch.subject, "3/1")
    assert decision.run_id == candidate.run_id
    assert set(decision.evidence) == {item.evidence_id for item in candidate.evidence}


def test_a_decision_belongs_to_the_run_it_was_made_for() -> None:
    """Two runs on the same revision with the same inputs do not share a decision."""
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    inputs = ACCEPTED.gate_inputs()
    other_id = "run_" + "9" * 32
    twin = Candidate.parse(harness.rebind(candidate.model_dump(mode="json"), other_id))
    identity = RunIdentity.parse(harness.rebind(inputs.identity.model_dump(mode="json"), other_id))
    theirs = decide(twin, dataclasses.replace(inputs, identity=identity))
    ours = decide(candidate, inputs)
    assert (ours.decision, theirs.decision) == ("accepted", "accepted")
    assert ours != theirs and theirs.run_id == other_id
    with pytest.raises(ValidationError, match="another run's gate decision"):
        TaskResult.parse(
            {**ACCEPTED.result.model_dump(mode="json"), "gate": theirs.model_dump(mode="json")}
        )


def test_an_accepted_decision_can_always_be_returned() -> None:
    """Candidate, decision and result agree on which evidence counts.

    Lint passed on the runner the project defines. A pipeline job of the same
    name failed. The gate rests on the former and says so, and the result that
    carries the decision is valid with both pieces of evidence in it.
    """
    result = ACCEPTED.result.model_dump(mode="json")
    lint = next(item for item in result["evidence"] if item["check"] == "lint")
    advisory = {
        **lint,
        "evidence_id": f"ev_{0x7F:032x}",
        "status": "failed",
        "producer": {
            "kind": "external_ci",
            "id": "gitlab:pipeline/48611",
            "job": "lint",
            "url": "https://gitlab.example.com/acme/infra-live/-/pipelines/48611",
        },
    }
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    records = candidate.model_dump(mode="json")
    records["evidence"].append(advisory)
    decision = decide(Candidate.parse(records), ACCEPTED.gate_inputs())
    assert decision.decision == "accepted"
    assert advisory["evidence_id"] not in decision.evidence
    assert lint["evidence_id"] in decision.evidence
    returned = TaskResult.parse(
        {
            **result,
            "evidence": [*result["evidence"], advisory],
            "gate": decision.model_dump(mode="json"),
        }
    )
    assert returned.gate == decision
    # Without the citation the result would be judged on evidence the gate set aside.
    with pytest.raises(ValidationError, match="'lint' has no passing evidence"):
        TaskResult.parse(
            {
                **result,
                "evidence": [*result["evidence"], advisory],
                "gate": {**decision.model_dump(mode="json"), "evidence": [advisory["evidence_id"]]},
            }
        )


def test_every_dispatch_is_an_attempt_of_a_plan_node() -> None:
    """A model change cannot hide as the first attempt of a node nobody planned."""
    candidate = FALLBACK.result.candidate()
    assert candidate is not None
    document = candidate.model_dump(mode="json")
    second = next(run for run in document["agent_runs"] if run["attempt"] == 2)
    second.update(node="fix-typo-again", attempt=1)
    del second["fallback_of"]
    silent = dataclasses.replace(FALLBACK.gate_inputs(), stated_budget=None)
    assert _codes(decide(Candidate.parse(document), silent).blockers) == ["policy_denied"]


def test_a_candidate_carries_no_verdict() -> None:
    """The gate is asked about records. It is not handed the answer it should give."""
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    document = candidate.model_dump(mode="json")
    assert not {"gate", "status", "blockers", "external_actions", "cost"} & set(document)
    assert "merge_request_url" not in document["patch"]
    assert harness.load_journey(ROOT, JOURNEYS["plan-only"]).result.candidate() is None


def test_the_order_of_reviews_does_not_change_the_decision() -> None:
    """An approval by a reviewer too weak for the risk, listed first, hides nothing."""
    result = _raw("execute-accepted.json")
    dispatch = next(run for run in result["agent_runs"] if run["node"] == "review")
    classifier = next(run for run in result["agent_runs"] if run["node"] == "classify")
    weak_run = {
        **dispatch,
        "agent_run_id": f"arun_{0x77:032x}",
        "node": "second-review",
        "model": classifier["model"],
    }
    planned = next(node for node in result["plan"]["nodes"] if node["id"] == "review")
    weak_review = {
        **result["reviews"][0],
        "review_id": f"rev_{0x77:032x}",
        "reviewer": {
            "registry_id": "claude-haiku",
            "manufacturer": "anthropic",
            "agent_run_id": weak_run["agent_run_id"],
        },
    }
    registry = yaml.safe_load((VALID / "ModelRegistry/three-manufacturers.yaml").read_text())
    low = {**registry["models"][0]["qualifications"][2], "max_risk": "low"}
    journey = harness.load_journey(
        ROOT,
        JOURNEYS["execute-accepted"],
        {
            "registry": [{"op": "add", "path": "/models/1/qualifications/-", "value": low}],
            "result": [
                {"op": "add", "path": "/agent_runs/-", "value": weak_run},
                {"op": "add", "path": "/plan/nodes/-", "value": {**planned, "id": "second-review"}},
            ],
        },
    )
    inputs = journey.gate_inputs()
    base = journey.result.candidate()
    assert base is not None
    strong_review = result["reviews"][0]

    def decision(reviews: list[dict[str, Any]]) -> str:
        document = {**base.model_dump(mode="json"), "reviews": reviews}
        return decide(Candidate.parse(document), inputs).decision

    assert decision([weak_review, strong_review]) == "accepted"
    assert decision([strong_review, weak_review]) == "accepted"
    assert decision([weak_review]) == "blocked"


# --- what a run is recorded to have done ----------------------------------------------------------


def _changed(name: str, node: str, attempt: int = 1, **fields: str) -> TaskResult:
    document = _raw(name)
    for run in document["agent_runs"]:
        if (run["node"], run["attempt"]) == (node, attempt):
            run.update(fields)
    return TaskResult.parse(document)


def at(minute: int, second: int = 0) -> str:
    return f"2026-12-02T10:{minute:02d}:{second:02d}Z"


@pytest.mark.parametrize(
    ("result", "parallel", "problem"),
    [
        (
            _changed("execute-accepted.json", "add-rule", started_at=at(2)),
            3,
            "'add-rule' starts before 'inspect-network' has finished",
        ),
        (
            _changed("execute-accepted.json", "plan", started_at=at(0, 10)),
            3,
            "'plan' starts before 'classify' has finished",
        ),
        (
            _changed("execute-accepted.json", "inspect-network", started_at=at(1)),
            3,
            "'inspect-network' starts before 'plan' has finished",
        ),
        (ACCEPTED.result, 1, "2 dispatches at once, policy allows 1"),
        (
            _changed("execute-accepted.json", "review", started_at=at(11)),
            3,
            "a reviewer starts before the evidence it was given exists",
        ),
        (
            _changed("execute-accepted.json", "integrate", finished_at=at(9, 30)),
            3,
            "check 'lint' starts before its diff exists",
        ),
        (
            _changed("execute-accepted-paid-fallback.json", "fix-typo", 2, started_at=at(0, 30)),
            4,
            "fallback of 'fix-typo' starts before the attempt failed",
        ),
        (
            # The review that asked for the correction runs until 10:14.
            _changed("execute-accepted-after-fix.json", "integrate", 2, started_at=at(12, 1)),
            4,
            "'integrate' is revised before a review asked for it",
        ),
        (
            _changed("execute-accepted-after-fix.json", "review", 2, started_at=at(13)),
            4,
            "attempt 2 of 'review' starts before the one before",
        ),
    ],
)
def test_an_impossible_schedule_is_noticed(result: TaskResult, parallel: int, problem: str) -> None:
    problems = harness.schedule_problems(result, parallel)
    assert any(problem in line for line in problems), problems


@pytest.mark.parametrize("name", sorted(JOURNEYS))
def test_the_recorded_schedules_are_possible(name: str) -> None:
    journey = harness.load_journey(ROOT, JOURNEYS[name])
    parallel = journey.policy().budget.max_parallel
    required = journey.gate_inputs().required_checks
    assert harness.schedule_problems(journey.result, parallel, required) == []


def _schedule(document: dict[str, Any], required: Any = REQUIRED) -> list[str]:
    """The schedule problems of a variant of the corrected journey."""
    return harness.schedule_problems(TaskResult.parse(document), 4, required)


def test_only_a_review_that_asked_for_changes_explains_a_revision() -> None:
    """An abstention about the first head is no reason to do finished work again."""
    document = _raw("execute-accepted-after-fix.json")
    first = document["reviews"][0]
    assert first["opinion"]["verdict"] == "request_changes"
    first["opinion"] = {**first["opinion"], "verdict": "abstain", "findings": []}
    problems = _schedule(document)
    assert problems == REVISED_UNASKED


def test_a_revision_answers_a_review_of_the_revision_the_run_had() -> None:
    """Same diff bytes on another commit are another revision, and no reason for this one."""
    document = _raw("execute-accepted-after-fix.json")
    first = document["reviews"][0]
    reviewer = next(
        run
        for run in document["agent_runs"]
        if run["agent_run_id"] == first["reviewer"]["agent_run_id"]
    )
    elsewhere = "4" * 40
    first["subject"] = {**first["subject"], "head_revision": elsewhere}
    reviewer["workspace"] = {**reviewer["workspace"], "base_revision": elsewhere}
    problems = _schedule(document)
    assert problems == REVISED_UNASKED


def _with_a_draft(filler: str, *, checked_locally: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    """The corrected journey, whose first integration also kept an earlier diff.

    The pushed head and its CI job stay as they are. With ``checked_locally`` the
    trusted runner also validated the draft, and finished after the CI job did.
    """
    document = _raw("execute-accepted-after-fix.json")
    integration = next(
        run for run in document["agent_runs"] if (run["node"], run["attempt"]) == ("integrate", 1)
    )
    submitted = next(a for a in integration["artifacts"] if a["kind"] == "diff")
    draft = {
        **submitted,
        "artifact_id": f"art_{filler * 32}",
        "digest": "sha256:" + filler * 64,
        "head_revision": "4" * 40,
        "created_at": at(8),
    }
    integration["artifacts"] = [draft, submitted]
    if checked_locally:
        validate = next(
            item
            for item in document["evidence"]
            if item["check"] == "terraform-validate"
            and item["subject"]["head_revision"] == submitted["head_revision"]
        )
        document["evidence"].append(
            {
                **validate,
                "evidence_id": "ev_" + "d" * 32,
                "subject": {
                    **validate["subject"],
                    "head_revision": draft["head_revision"],
                    "diff_digest": draft["digest"],
                },
                "started_at": at(9, 20),
                "finished_at": at(13),
            }
        )
        reviewer = _first_reviewer(document)
        reviewer["started_at"] = at(13, 1)
    return document, draft


def _first_reviewer(document: dict[str, Any]) -> dict[str, Any]:
    wanted = document["reviews"][0]["reviewer"]["agent_run_id"]
    return next(run for run in document["agent_runs"] if run["agent_run_id"] == wanted)


@pytest.mark.parametrize("checked_locally", [False, True])
@pytest.mark.parametrize("filler", ["0", "f"])  # a draft digest sorting before, and one after
def test_a_revision_answers_a_review_of_the_pushed_revision_not_of_a_draft(
    filler: str, checked_locally: bool
) -> None:
    """Only the head that was pushed was submitted, whatever ran on a draft and when."""
    document, draft = _with_a_draft(filler, checked_locally=checked_locally)
    # The change request is about the head that was pushed and went through CI.
    assert _schedule(document) == []

    # The same records, but the change request is about the draft and its local check.
    first = document["reviews"][0]
    first["subject"] = {
        **first["subject"],
        "head_revision": draft["head_revision"],
        "diff_digest": draft["digest"],
    }
    if checked_locally:
        first["inputs"] = {**first["inputs"], "evidence": ["ev_" + "d" * 32]}
    reviewer = _first_reviewer(document)
    reviewer["workspace"] = {**reviewer["workspace"], "base_revision": draft["head_revision"]}
    problems = _schedule(document)
    assert problems == REVISED_UNASKED


def test_a_revision_answers_a_review_of_exactly_what_the_ci_job_checked() -> None:
    """Two diffs recorded for the pushed head: the one the CI job checked was submitted."""
    document, draft = _with_a_draft("0", checked_locally=False)
    integration = next(
        run for run in document["agent_runs"] if (run["node"], run["attempt"]) == ("integrate", 1)
    )
    first = document["reviews"][0]
    for artifact in integration["artifacts"]:
        artifact["head_revision"] = first["subject"]["head_revision"]
    first["subject"] = {**first["subject"], "diff_digest": draft["digest"]}
    problems = _schedule(document)
    assert problems == REVISED_UNASKED


def _without_the_first_push(document: dict[str, Any]) -> None:
    first = document["reviews"][0]["subject"]["head_revision"]
    document["external_actions"] = [
        action for action in document["external_actions"] if action.get("revision") != first
    ]


def test_a_ci_job_only_checks_a_head_the_run_pushed() -> None:
    document = _raw("execute-accepted-after-fix.json")
    _without_the_first_push(document)
    assert _schedule(document) == REVISED_UNASKED


def test_a_locally_checked_revision_is_reviewed_before_its_first_push() -> None:
    """No required check is a CI job: nothing is pushed for a pipeline before the review."""
    document = _raw("execute-accepted-after-fix.json")
    _without_the_first_push(document)
    runner = next(item["producer"] for item in document["evidence"] if item["check"] == "lint")
    for item in document["evidence"]:
        item["producer"] = runner
    local = tuple(
        check
        if check.ci_job is None
        else type(check).parse({"id": check.id, "kind": check.kind.value, "argv": ["true"]})
        for check in REQUIRED
    )
    assert any(check.ci_job for check in REQUIRED) and not any(check.ci_job for check in local)
    assert _schedule(document, local) == []
    # Under the configuration that requires the CI job, the same records are no journey.
    assert _schedule(document) == REVISED_UNASKED


def test_a_job_the_project_does_not_require_has_no_say_in_what_was_submitted() -> None:
    """An advisory job reported the pushed head against another base. Nobody asked it."""
    document = _raw("execute-accepted-after-fix.json")
    integration = next(
        run for run in document["agent_runs"] if (run["node"], run["attempt"]) == ("integrate", 1)
    )
    submitted = next(a for a in integration["artifacts"] if a["kind"] == "diff")
    other = {
        **submitted,
        "artifact_id": "art_" + "e" * 32,
        "digest": "sha256:" + "e" * 64,
        "base_revision": "9" * 40,
    }
    integration["artifacts"] = [other, submitted]
    plan = next(
        item
        for item in document["evidence"]
        if item["producer"].get("job")
        and item["subject"]["head_revision"] == submitted["head_revision"]
    )
    document["evidence"].append(
        {
            **plan,
            "evidence_id": "ev_" + "e" * 32,
            "producer": {**plan["producer"], "job": "plan:sandbox"},
            "artifacts": [
                {**artifact, "artifact_id": "art_" + "a" * 32, "base_revision": "9" * 40}
                for artifact in plan["artifacts"]
            ],
            "subject": {
                **plan["subject"],
                "base_revision": other["base_revision"],
                "diff_digest": other["digest"],
            },
        }
    )
    assert _schedule(document) == []


def test_a_change_request_follows_every_required_check_of_its_revision() -> None:
    """Without the result of the required CI job nothing was submitted for review yet."""
    document = _raw("execute-accepted-after-fix.json")
    first = document["reviews"][0]
    job = next(
        item
        for item in document["evidence"]
        if item["producer"].get("job") and item["subject"] == first["subject"]
    )
    document["evidence"].remove(job)
    first["inputs"] = {
        **first["inputs"],
        "evidence": [i for i in first["inputs"]["evidence"] if i != job["evidence_id"]],
    }
    assert _schedule(document) == REVISED_UNASKED


def test_a_dispatch_reports_one_charge_and_a_summary_takes_it_as_it_is() -> None:
    charge = Cost(basis="measured", usd=Decimal("0.0072"))
    summary = CostSummary(measured=charge, estimated=Cost(basis="unknown"))
    assert summary.measured == charge
    usage = FALLBACK.result.agent_runs[2].usage
    assert usage is not None
    total = Cost(basis="measured", usd=Decimal("1000000"))
    # Over the wire and through the constructor alike.
    with pytest.raises(ValidationError, match="more is a sum"):
        type(usage).parse({**usage.model_dump(mode="json"), "cost": total.model_dump(mode="json")})
    with pytest.raises(ValidationError, match="more is a sum"):
        type(usage)(cost=total)


def test_a_result_contains_only_what_was_recorded_before_it() -> None:
    document = _raw("execute-accepted.json")
    document["reviews"][0]["created_at"] = "2026-12-03T10:00:00Z"
    problems = harness.schedule_problems(TaskResult.parse(document), 3)
    assert problems == ["schedule: the result is finished before its work"]


def test_an_estimate_is_not_a_measurement_and_not_nothing() -> None:
    document = FALLBACK.result.agent_runs[2].model_dump(mode="json")
    document["usage"]["cost"] = {"basis": "estimated", "usd": "0.05"}
    estimated = AgentRun.parse(document)
    cost = CostSummary.of([estimated, FALLBACK.result.agent_runs[1]])
    assert cost.measured == Cost(basis="unknown")
    assert cost.estimated == Cost(basis="estimated", usd=Decimal("0.05"))
    assert cost.unknown_usage_runs == 1
    assert {entry.model: entry.cost.basis for entry in cost.by_model} == {
        "gpt-codex": "unknown",
        "kimi-coder": "estimated",
    }


def test_cost_is_what_the_dispatches_report() -> None:
    cost = CostSummary.of(FALLBACK.result.agent_runs)
    assert cost == FALLBACK.result.cost
    assert cost.measured == Cost(basis="measured", usd=Decimal("0.0072"))
    # The attempt that ran out of quota reported nothing: counted, not priced at zero.
    assert cost.unknown_usage_runs == 1
    assert {entry.model: entry.cost.basis for entry in cost.by_model} == {
        "claude-haiku": "subscription",
        "gpt-codex": "unknown",
        "kimi-coder": "measured",
    }
    assert CostSummary.of(()).measured == Cost(basis="unknown")


def test_the_direct_path_builds_its_plan_without_a_planner() -> None:
    document = json.loads((VALID / "ExecutionPlan/direct-single-node.json").read_text())
    fixture = ExecutionPlan.parse(document)
    node = {k: v for k, v in document["nodes"][0].items() if k not in ("routing", "estimate")}
    plan = ExecutionPlan.direct(
        ProposedNode.parse(node),
        plan_id=fixture.plan_id,
        run_id=fixture.run_id,
        mode=fixture.mode,
        limits=fixture.limits,
        estimate=fixture.estimate,
        routing=fixture.nodes[0].routing,
    )
    assert plan == fixture
    assert (plan.origin.source, plan.origin.model) == ("direct", None)
