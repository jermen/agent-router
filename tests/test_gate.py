"""The router's decisions: before a dispatch, before a push, and at the gate."""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Callable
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
    ModelRegistry,
    ProjectConfig,
    ProjectPolicy,
    RiskLevel,
    Role,
    RunIdentity,
    Sensitivity,
    TaskContext,
    TaskResult,
    TrustedPolicy,
    UseMode,
    decide,
    dispatch_blocker,
    effective_policy,
    harness,
    push_blockers,
    restricted,
)
from agent_router.contracts.base import (
    WRITING_ROLES,
    accepted_part,
    restricting_part,
    text_digest,
)
from agent_router.contracts.gate import GateInputs, gate_blockers, pin_blockers, redefined_checks
from agent_router.contracts.plan import ProposedNode
from agent_router.contracts.result import FOREIGN_INPUT_BLOCKERS, CostSummary
from agent_router.contracts.run import AgentRun

VALID = ROOT / "fixtures/v1/valid"
JOURNEYS = dict(harness.journeys(ROOT))
ACCEPTED = harness.load_journey(ROOT, JOURNEYS["execute-accepted"])
FALLBACK = harness.load_journey(ROOT, JOURNEYS["execute-accepted-paid-fallback"])
CORRECTED = harness.load_journey(ROOT, JOURNEYS["execute-accepted-after-fix"])
PLAN = harness.load_journey(ROOT, JOURNEYS["plan-only"])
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
    bindings = LocalBindings.parse(document)
    other = dataclasses.replace(ACCEPTED, bindings=bindings).gate_inputs()
    entry = inputs.registry.get("gpt-codex")
    assert entry is not None
    assert (
        entry.exclusion(other.policy, bindings, sensitivity="internal", use_mode=INTERACTIVE)
        == "account"
    )
    # The registry also lists a model nobody has a login for on this machine.
    assert (inputs.unbound, other.unbound) == ({"gemini-cli"}, {"gemini-cli", "gpt-codex"})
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
        inputs.policy, ACCEPTED.bindings, sensitivity="internal", use_mode=INTERACTIVE
    )
    there = codex.exclusion(inputs.policy, laptop, sensitivity="internal", use_mode=INTERACTIVE)
    assert (here, there) == (None, "account")
    elsewhere = dataclasses.replace(ACCEPTED, bindings=laptop).gate_inputs()
    blocker = dispatch_blocker(elsewhere, "gpt-codex", Role.IMPLEMENTER, INTERACTIVE)
    assert blocker is not None and (blocker.code, blocker.message) == (
        "policy_denied",
        "'gpt-codex' as implementer: within the run's pins and not allowed now (account)",
    )


# --- before the push for CI ---------------------------------------------------------------------


def test_a_patch_that_redefines_its_ci_job_is_not_pushed_for_ci() -> None:
    inputs = ACCEPTED.gate_inputs()
    assert push_blockers(inputs) == ()
    for path in (".gitlab-ci.yml", "ci/terraform/plan.yml"):
        changed = dataclasses.replace(inputs, changed_paths=inputs.changed_paths | {path})
        assert [blocker.code for blocker in push_blockers(changed)] == ["missing_evidence"], path


@pytest.mark.parametrize(
    ("argv", "defining"),
    [
        (["ruff", "check", "--config", "ci/style.toml", "."], "ci/style.toml"),
        (["ruff", "check", "--config=ci/style.toml", "."], "ci/style.toml"),
        (["python3", "-I", "ci/verify.py"], "ci/verify.py"),
        (["python", "-m", "pytest", "-c", "ci/pytest.ini"], "ci/pytest.ini"),
        (["pytest", "-cci/pytest.ini"], "ci/pytest.ini"),
        (["pytest", "-q"], "pytest.toml"),
        (["pytest", "-q"], "sub/.pytest.toml"),
        (["mypy", "--config-file", "ci/mypy.ini", "src"], "ci/mypy.ini"),
        # A configuration ruff's own one extends, of any name.
        (["ruff", "check", "."], "ci/lint/base.toml"),
        # A directory Python runs, and what it imports beside its ``__main__.py``.
        (["python3", "tools/checker"], "tools/checker/__main__.py"),
        (["python3", "tools/checker"], "tools/checker/rules.py"),
    ],
)
def test_a_file_a_known_tool_is_given_to_judge_by_redefines_the_check(
    argv: list[str], defining: str
) -> None:
    """What the gate sees as the check's own: the file its invocation names, and the names
    the tool looks for by itself."""
    inputs = ACCEPTED.gate_inputs()
    document = _yaml("ProjectConfig/infra.yaml")
    [lint] = [one for one in document["checks"] if one["id"] == "lint"]
    lint["argv"] = argv
    pinned = dataclasses.replace(inputs, project=ProjectConfig.parse(document))
    assert "lint" not in redefined_checks(pinned)
    changed = dataclasses.replace(pinned, changed_paths=pinned.changed_paths | {defining})
    assert "lint" in redefined_checks(changed)


@pytest.mark.parametrize(
    ("argv", "declared", "defining"),
    [
        # A form the router does not follow names its definition; what it knows stays.
        (["pytest", "-p", "tests.plugin"], ["tests/plugin.py"], "pytest.ini"),
        (["pytest", "-p", "tests.plugin"], ["tests/plugin.py"], "tests/plugin.py"),
        (["pytest", "@ci/args.txt"], ["tests/**"], "ci/args.txt"),
        (["pytest", "@ci/args.txt"], ["tests/**"], "conftest.py"),
    ],
)
def test_a_declared_definition_keeps_what_the_router_knows_the_tool_reads(
    argv: list[str], declared: list[str], defining: str
) -> None:
    inputs = ACCEPTED.gate_inputs()
    document = _yaml("ProjectConfig/infra.yaml")
    [lint] = [one for one in document["checks"] if one["id"] == "lint"]
    lint.update(argv=argv, definition=declared)
    pinned = dataclasses.replace(inputs, project=ProjectConfig.parse(document))
    assert "lint" not in redefined_checks(pinned)
    changed = dataclasses.replace(pinned, changed_paths=pinned.changed_paths | {defining})
    assert "lint" in redefined_checks(changed)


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
    # The decision says which inputs were not the run's. What the other
    # configuration requires is not this run's to be told.
    assert (decision.foreign_inputs, decision.required_checks) == (
        ("project_config", "project"),
        (),
    )
    assert _code(dispatch_blocker(later, "gpt-codex", Role.IMPLEMENTER, INTERACTIVE)) is not None
    ci = dataclasses.replace(later, changed_paths=later.changed_paths | {".gitlab-ci.yml"})
    assert _codes(push_blockers(ci)) == ["policy_denied", "stale_evidence"]
    # Nor what it says a CI job is. The other configuration still defines the
    # job this patch would rewrite, and the check before the push ends at the
    # inputs as every decision does.
    document = _yaml("ProjectConfig/infra.yaml")
    document["version"] = "v-new"
    same_jobs = dataclasses.replace(ci, project=ProjectConfig.parse(document))
    assert _codes(push_blockers(dataclasses.replace(same_jobs, project=inputs.project))) == [
        "missing_evidence"
    ]
    assert push_blockers(same_jobs) == pin_blockers(same_jobs)
    assert _codes(push_blockers(same_jobs)) == ["policy_denied", "stale_evidence"]

    # A repository the configuration does not cover is a refusal, not an empty list of checks.
    document = _yaml("ProjectConfig/infra.yaml")
    document["repositories"][0]["id"] = "infra-modules"
    elsewhere = dataclasses.replace(inputs, project=ProjectConfig.parse(document))
    assert _codes(push_blockers(elsewhere)) == ["policy_denied"]
    refused = decide(candidate, elsewhere)
    assert (refused.decision, refused.foreign_inputs) == ("blocked", ("repository",))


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
    # The evidence of the final diff: that of a part's revision was its review's (ADR 0022).
    assert set(decision.evidence) == {
        item.evidence_id for item in candidate.evidence if item.subject == decision.subject
    }


def _later_trusted(version: str, **changes: Any) -> TrustedPolicy:
    """The journey's trusted policy as the operator has it later, under another version."""
    document = ACCEPTED.trusted_policy.model_dump(mode="json")
    return TrustedPolicy.parse({**document, "version": version, **changes})


def _under(trusted: TrustedPolicy, journey: harness.Journey = ACCEPTED) -> GateInputs:
    """A journey's gate inputs once a later trusted policy of the operator is in force."""
    return dataclasses.replace(journey, later_policies=(trusted,)).gate_inputs()


def _later_registry(
    version: str, change: Any, journey: harness.Journey = ACCEPTED
) -> ModelRegistry:
    """A journey's registry as the operator has it later, under another version."""
    document = journey.registry.model_dump(mode="json")
    document["version"] = version
    change({entry["id"]: entry for entry in document["models"]})
    return ModelRegistry.parse(document)


def _messages(decision: Any, about: str) -> list[str]:
    return [blocker.message for blocker in decision.blockers if about in blocker.message]


def test_a_decision_under_a_restricted_policy_can_be_made_again() -> None:
    """The operator tightened the policy while the run was in flight, and the run went on.

    What the run records from then on names the policy it was decided under,
    and one name is one policy: the decision comes out the same whenever it is
    made again from what it names, and never as its opposite.
    """
    accepted = ACCEPTED.policy()
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None and candidate.risk is not None
    level = RiskLevel(candidate.risk.effective.risk)
    assert (level, accepted.controls(level)) == (RiskLevel.MEDIUM, (True, False))

    documents = {"4": _later_trusted("4", human_approval_from="medium")}
    policy = restricted(accepted, documents["4"])
    assert policy is not None and policy.controls(level) == (True, True)
    assert (accepted.version, policy.version) == ("3/1", "3/1/4")

    # The run assessed its risk again, under the policy it now has.
    records = candidate.model_dump(mode="json")
    records["risk"]["effective"].update(policy_version="3/1/4", requires_human_approval=True)
    recorded = Candidate.parse(records)
    inputs = _under(documents["4"])
    assert (inputs.policy, inputs.accepted) == (policy, accepted)
    decision = decide(recorded, inputs)
    assert (decision.decision, decision.policy_version) == ("accepted", "3/1/4")

    # Later, whatever is in force by then: the decision says what it was made
    # under, and from the run's accepted policy and that one version of the
    # trusted policy it is the same policy and the same decision again.
    assert accepted_part(decision.policy_version) == accepted.version
    restricting = restricting_part(decision.policy_version)
    assert restricting == "4"
    named = restricted(accepted, documents[restricting])
    assert named == policy
    assert decide(recorded, dataclasses.replace(inputs, policy=named)) == decision

    # Under the policy of another name the same records are another policy's,
    # and the gate says that. The accepted policy is such a one.
    elsewhere = decide(recorded, ACCEPTED.gate_inputs())
    assert (elsewhere.decision, elsewhere.policy_version) == ("blocked", "3/1")
    assert "stale_evidence" in _codes(elsewhere.blockers)
    # So is what the run had recorded before the restriction, under it.
    earlier = decide(candidate, inputs)
    assert (earlier.decision, earlier.policy_version) == ("blocked", "3/1/4")
    assert "stale_evidence" in _codes(earlier.blockers)


def test_work_of_a_model_the_operator_took_since_is_not_handed_over() -> None:
    """The gate decides under the policy in force, for the whole of what the run recorded."""
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    writers = {run.model.manufacturer for run in candidate.agent_runs if run.role in WRITING_ROLES}
    assert writers == {"openai"}
    inputs = _under(_later_trusted("4", allowed_manufacturers=["anthropic"]))
    policy = inputs.policy
    assert policy.allowed_manufacturers == ("anthropic",)
    records = candidate.model_dump(mode="json")
    records["risk"]["effective"]["policy_version"] = policy.version
    refusal = decide(Candidate.parse(records), inputs)
    assert (refusal.decision, refusal.policy_version) == ("blocked", "3/1/4")
    # The refusal says that the work was the run's to do and is not any more.
    # A dispatch the run was never allowed reads differently.
    assert _messages(refusal, "gpt-codex") == [
        "'gpt-codex' as implementer: within the run's pins and not allowed now (manufacturer)",
        "'gpt-codex' as integrator: within the run's pins and not allowed now (manufacturer)",
    ]
    pinned = _later_registry("2026.12.1", lambda models: models["gpt-codex"].update(enabled=False))
    never = dataclasses.replace(ACCEPTED, registry=pinned)
    assert _messages(decide(candidate, never.gate_inputs()), "gpt-codex") == [
        "'gpt-codex' as implementer: disabled, unverified for this use or not allowed",
        "'gpt-codex' as integrator: disabled, unverified for this use or not allowed",
    ]


def test_a_decision_names_what_it_was_made_on_beyond_the_pins() -> None:
    """The machine changes, and a decision says what it was when it was made.

    The same candidate under the same policy name is accepted while the
    writer's login is on the machine and refused once it is gone. These are
    two records, not one name with two answers: each names the logins that
    were missing, and from what it names it is reached again on any machine.
    """
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    inputs = ACCEPTED.gate_inputs()
    accepted = decide(candidate, inputs)
    assert (accepted.decision, accepted.registry_in_force, accepted.unbound) == (
        "accepted",
        None,
        (),
    )

    bindings = ACCEPTED.bindings.model_dump(mode="json")
    bindings["accounts"] = [a for a in bindings["accounts"] if a["name"] != "alice-codex"]
    without = dataclasses.replace(ACCEPTED, bindings=LocalBindings.parse(bindings)).gate_inputs()
    refused = decide(candidate, without)
    assert (refused.decision, refused.policy_version, refused.unbound) == (
        "blocked",
        "3/1",
        ("gpt-codex",),
    )
    assert _messages(refused, "gpt-codex") == [
        "'gpt-codex' as implementer: within the run's pins and not allowed now (account)",
        "'gpt-codex' as integrator: within the run's pins and not allowed now (account)",
    ]
    for machine in (inputs, without):
        then = dataclasses.replace(machine, unbound=frozenset(accepted.unbound))
        assert decide(candidate, then) == accepted
        then = dataclasses.replace(machine, unbound=frozenset(refused.unbound))
        assert decide(candidate, then) == refused
    # A login the run never used is none of the decision's business.
    idle = dataclasses.replace(inputs, unbound=frozenset({"kimi-coder", "gemini-cli"}))
    assert decide(candidate, idle) == accepted
    with pytest.raises(ValidationError, match="whose login is not at hand"):
        type(accepted).parse({**accepted.model_dump(mode="json"), "unbound": ["gpt-codex"]})


def test_what_the_registry_took_since_counts_at_the_gate() -> None:
    """The gate asks what the router asks before a dispatch: the pins and the registry of today.

    One rule serves both (``DispatchTerms``), so a qualification, a model, a
    ceiling or a fallback step the operator has withdrawn is seen at the
    hand-over as it is before a dispatch, and the decision names the registry.
    """
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None

    def decided(change: Any, journey: harness.Journey = ACCEPTED) -> Any:
        later = _later_registry("2026.12.2", change, journey)
        records = journey.result.candidate()
        assert records is not None
        decision = decide(
            records, dataclasses.replace(journey, registry_in_force=later).gate_inputs()
        )
        assert decision.registry_in_force == "2026.12.2"
        return decision

    def role(models: dict[str, Any], model: str, name: str) -> dict[str, Any]:
        found: dict[str, Any] = next(
            q for q in models[model]["qualifications"] if q["role"] == name
        )
        return found

    # A later registry that takes nothing changes no decision. It is named all the same.
    assert decided(lambda models: None).decision == "accepted"

    # The reviewer is not qualified for this risk any more: its approval does not count.
    unreviewed = decided(
        lambda models: role(models, "claude-sonnet", "reviewer").update(max_risk="low")
    )
    assert _codes(unreviewed.blockers) == ["missing_independent_review"]

    since = "within the run's pins and not allowed now"
    lowered = decided(
        lambda models: role(models, "gpt-codex", "implementer").update(max_risk="low")
    )
    assert [b.message for b in lowered.blockers] == [
        f"'gpt-codex' as implementer: {since} (qualification)"
    ]
    disabled = decided(lambda models: models["gpt-codex"].update(enabled=False))
    assert _messages(disabled, "gpt-codex") == [
        f"'gpt-codex' as implementer: {since} (disabled)",
        f"'gpt-codex' as integrator: {since} (disabled)",
    ]
    public = decided(lambda models: models["claude-haiku"].update(max_sensitivity="public"))
    assert _messages(public, "claude-haiku") == [
        f"'claude-haiku' as classifier: {since} (sensitivity)",
        f"'claude-haiku' as investigator: {since} (sensitivity)",
    ]
    # The ID names another model now: what the registry says of that one is not about this.
    renamed = decided(lambda models: models["gpt-codex"].update(model="gpt-codex-next"))
    assert _messages(renamed, "gpt-codex")[0] == f"'gpt-codex' as implementer: {since} (disabled)"

    # A fallback the run took along an edge the operator has removed since.
    step = decided(lambda models: models["gpt-codex"].update(fallback=[]), FALLBACK)
    assert [b.message for b in step.blockers] == [
        f"'kimi-coder' as implementer: {since} (fallback)"
    ]
    # In the pinned registry none of this is found: these were the run's to do.
    assert decide(candidate, ACCEPTED.gate_inputs()).decision == "accepted"


def test_a_dispatch_is_judged_by_the_data_the_run_was_given() -> None:
    """The gate reads how sensitive the run's data was, not what a model could have taken."""
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    inputs = ACCEPTED.gate_inputs()
    assert inputs.sensitivity is Sensitivity.INTERNAL
    assert inputs.sensitivity == ACCEPTED.context.eligibility.max_sensitivity

    # Data above a model's pinned ceiling was never that model's to be given.
    secret = dataclasses.replace(inputs, sensitivity=Sensitivity.RESTRICTED)
    assert _messages(decide(candidate, secret), "gpt-codex") == [
        "'gpt-codex' as implementer: disabled, unverified for this use or not allowed",
        "'gpt-codex' as integrator: disabled, unverified for this use or not allowed",
    ]
    # The operator has lowered the tenant's ceiling below the data since.
    lowered = _under(_later_trusted("4", max_sensitivity="public"))
    assert lowered.policy.version == "3/1/4"
    refusal = decide(candidate, lowered)
    since = "within the run's pins and not allowed now (sensitivity)"
    assert _messages(refusal, "as implementer") == [f"'gpt-codex' as implementer: {since}"]
    assert _messages(refusal, "as reviewer") == [f"'claude-sonnet' as reviewer: {since}"]


def test_a_refusal_for_a_policy_of_another_run_keeps_the_runs_own_name() -> None:
    """A decision is named after the run. A policy that is not the run's gives it no name."""
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    limits = ACCEPTED.trusted_policy.model_dump(mode="json")["limits"]
    more = _later_trusted("4", limits={**limits, "max_retries": limits["max_retries"] + 1})
    back = _later_trusted("5")
    # Version 5 takes nothing from the run that was accepted under version 3.
    assert restricted(ACCEPTED.policy(), back) is not None
    assert restricted(ACCEPTED.policy(), back) == ACCEPTED.policy()

    other = dataclasses.replace(ACCEPTED, trusted_policy=more, later_policies=(back,))
    assert other.in_force().version == "4/1/5"
    refusal = decide(candidate, other.gate_inputs())
    assert (refusal.decision, refusal.policy_version) == ("blocked", "3/1")
    # It says which input was not the run's, and that is all it says.
    assert refusal.foreign_inputs == ("trusted_policy",)
    assert [blocker.message for blocker in refusal.blockers] == [
        "the trusted policy at hand is not the version the run was pinned to"
    ]


def test_a_refusal_for_inputs_that_are_not_the_runs_says_nothing_else() -> None:
    """Inputs of another run are no ground for a statement about this one.

    The gate does not examine the candidate under them. What it would have
    found is not this run's to be told, and a refusal that held it could not be
    reached again from anything the run has.
    """
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    inputs = ACCEPTED.gate_inputs()
    # A candidate with real faults: nobody reviewed it and a login is gone.
    faulty = Candidate.parse(
        {
            **candidate.model_dump(mode="json"),
            "reviews": [],
            "agent_runs": [
                run.model_dump(mode="json")
                for run in candidate.agent_runs
                if run.role is not Role.REVIEWER
            ],
        }
    )
    unbound = dataclasses.replace(inputs, unbound=inputs.unbound | {"gpt-codex"})
    own = decide(faulty, unbound)
    assert _codes(own.blockers) == ["missing_independent_review", "policy_denied"]
    assert (own.foreign_inputs, own.unbound) == ((), ("gpt-codex",))

    other_registry = _later_registry("2026.12.2", lambda models: None)
    other_project = ProjectConfig.parse({**_yaml("ProjectConfig/infra.yaml"), "version": "9"})
    renamed = _yaml("ProjectConfig/infra.yaml")
    renamed["repositories"][0]["id"] = "infra-modules"
    project_policy = ProjectPolicy.parse(
        {**ACCEPTED.project_policy.model_dump(mode="json"), "version": "7"}
    )
    of_another_trusted = dataclasses.replace(ACCEPTED, trusted_policy=_later_trusted("4"))
    of_another_project = dataclasses.replace(ACCEPTED, project_policy=project_policy)
    principal = ACCEPTED.identity.principal.model_copy(update={"tenant": "globex"})
    tenant = ACCEPTED.identity.model_copy(update={"principal": principal})
    given: dict[tuple[str, ...], GateInputs] = {
        ("registry",): dataclasses.replace(unbound, registry=other_registry),
        ("trusted_policy",): dataclasses.replace(unbound, policy=of_another_trusted.policy()),
        ("project_policy",): dataclasses.replace(unbound, policy=of_another_project.policy()),
        ("project_config", "project"): dataclasses.replace(unbound, project=other_project),
        ("project",): dataclasses.replace(unbound, identity=tenant),
        ("repository",): dataclasses.replace(unbound, project=ProjectConfig.parse(renamed)),
    }
    for names, foreign in given.items():
        refusal = decide(faulty, foreign)
        assert refusal.foreign_inputs == names, names
        assert (refusal.decision, refusal.policy_version) == ("blocked", "3/1"), names
        # Nothing of the candidate, of the machine or of the operator's present.
        assert len(refusal.blockers) == len(names), names
        assert (refusal.evidence, refusal.required_checks) == ((), ()), names
        assert (refusal.unbound, refusal.registry_in_force) == ((), None), names
        assert gate_blockers(faulty, foreign) == refusal.blockers
        # One wording for each input, for the gate and for whoever reads the record.
        assert refusal.blockers == tuple(FOREIGN_INPUT_BLOCKERS[name] for name in names), names
    # The candidate's faults are found again as soon as the inputs are the run's.
    assert decide(faulty, unbound) == own

    # The record of such a refusal is all there is of it, so it has one form:
    # the blocker of each input it names, in the gate's order, under the run's
    # accepted pair, and nothing about a candidate nobody looked at.
    recorded = refusal.model_dump(mode="json")
    lint = {"code": "failed_check", "message": "check 'lint' failed"}
    for wrong in (
        {"decision": "accepted", "blockers": []},
        {"evidence": [candidate.evidence[0].evidence_id]},
        {"required_checks": ["lint"]},
        {"unbound": ["gpt-codex"]},
        {"registry_in_force": "2026.12.2"},
        {"foreign_inputs": ["registry", "registry"]},
        {"foreign_inputs": ["bindings"]},
        {"blockers": [lint]},
        {"blockers": [*recorded["blockers"], lint]},
        {"blockers": [{**recorded["blockers"][0], "message": "the registry changed"}]},
        {"foreign_inputs": ["registry"]},
        {"foreign_inputs": ["repository", "registry"]},
        {"policy_version": "3/1/4"},
        # Without the name it would read as an ordinary refusal, and be made
        # again on the run's own inputs as something else.
        {"foreign_inputs": []},
        {
            "foreign_inputs": [],
            "required_checks": ["lint"],
            "blockers": [*recorded["blockers"], lint],
        },
    ):
        document = {**recorded, **wrong}
        with pytest.raises(ValidationError):
            type(refusal).parse(document)
    assert type(refusal).parse(recorded) == refusal


def test_the_gate_decides_about_the_candidate_of_the_run_it_is_asked_about() -> None:
    """A decision names one run. One run's records under another run's pins are no decision.

    Asked before anything else: also where the inputs are not the run's, no
    refusal comes out that carries one run's id under the pins of the other.
    """
    ours, theirs = ACCEPTED.result.candidate(), FALLBACK.result.candidate()
    assert ours is not None and theirs is not None
    assert (ours.run_id, ACCEPTED.policy().version) != (theirs.run_id, FALLBACK.policy().version)
    inputs = ACCEPTED.gate_inputs()
    stale = dataclasses.replace(inputs, registry=_later_registry("2026.12.2", lambda models: None))
    assert decide(ours, stale).foreign_inputs == ("registry",)
    elsewhere = ours.model_copy(update={"project": "elsewhere"})
    for given in (inputs, stale):
        for candidate in (theirs, elsewhere):
            for ask in (decide, gate_blockers):
                with pytest.raises(ValueError, match="not of the run the gate is asked about"):
                    ask(candidate, given)
    for given in (FALLBACK.gate_inputs(), inputs):
        own = theirs if given is not inputs else ours
        decision = decide(own, given)
        assert (decision.run_id, decision.decision) == (given.identity.run_id, "accepted")

    # A run that is not an execute run has no patch to hand over. That is a
    # refusal of that run, under its pins.
    planning = dataclasses.replace(
        inputs, identity=inputs.identity.model_copy(update={"mode": PLAN.identity.mode})
    )
    refusal = decide(ours, planning)
    assert (refusal.run_id, refusal.policy_version) == (ours.run_id, "3/1")
    assert [blocker.message for blocker in refusal.blockers] == [
        "the records do not belong to an execute run"
    ]


def test_a_refusal_for_a_policy_of_another_project_is_named_by_the_runs_own_pair() -> None:
    """Version numbers say nothing across projects.

    Two projects of one tenant were accepted under the same pair. A later
    trusted policy takes something from the second and nothing from the first.
    Given the second project's policy, the gate refuses for the first: under
    the first run's pair, and not under what was left for the other project.
    """
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None
    infra = ACCEPTED.trusted_policy.model_dump(mode="json")["grants"][0]
    web = {**infra, "project": "web"}
    both = _later_trusted("3", grants=[infra, web])
    narrowed = _later_trusted("4", grants=[infra, {**web, "principals": ["bob"]}])
    ours = dataclasses.replace(ACCEPTED, trusted_policy=both)
    assert ours.policy() == ACCEPTED.policy()
    stays = restricted(ours.policy(), narrowed)
    assert stays is not None and stays.version == "3/1"

    theirs = effective_policy(
        both,
        ProjectPolicy.parse({"contract_version": "1", "project": "web", "version": "1"}),
        ProjectConfig.parse({**_yaml("ProjectConfig/infra.yaml"), "project": "web"}),
    )
    left = restricted(theirs, narrowed)
    assert theirs.version == "3/1" and left is not None and left.version == "3/1/4"

    given = dataclasses.replace(ours.gate_inputs(), policy=left, accepted=theirs)
    refusal = decide(candidate, given)
    assert refusal.foreign_inputs == ("project",)
    assert (refusal.decision, refusal.policy_version) == ("blocked", "3/1")
    assert refusal.blockers == (FOREIGN_INPUT_BLOCKERS["project"],)


def test_gate_inputs_under_a_restricted_policy_come_with_the_accepted_one() -> None:
    documents = {
        "request": ACCEPTED.request,
        "identity": ACCEPTED.identity,
        "context": ACCEPTED.context,
        "project": ACCEPTED.project,
        "registry": ACCEPTED.registry,
        "bindings": ACCEPTED.bindings,
    }
    accepted = ACCEPTED.policy()
    policy = restricted(accepted, _later_trusted("4", human_approval_from="medium"))
    assert policy is not None
    assert GateInputs.for_run(**documents, policy=policy, accepted=accepted).accepted == accepted
    assert GateInputs.for_run(**documents, policy=accepted, accepted=accepted).accepted is None
    named = "a restricted policy comes with the accepted policy it is named after"
    for wrong in (None, policy, FALLBACK.policy()):
        with pytest.raises(ValueError, match=named):
            GateInputs.for_run(**documents, policy=policy, accepted=wrong)
    with pytest.raises(ValueError, match="a policy that is not restricted is the accepted one"):
        GateInputs.for_run(**documents, policy=accepted, accepted=FALLBACK.policy())


def test_a_floor_of_a_later_policy_is_recorded_as_what_it_is() -> None:
    """A rule the operator changed under the id it had stands beside what it was."""
    floors = [dict(rule) for rule in ACCEPTED.trusted_policy.model_dump(mode="json")["risk_floors"]]
    changed = next(rule for rule in floors if rule["id"] == "ci-and-policy")
    changed.update(min_risk="medium", reason="Documentation", paths=["docs/**"], keywords=[])
    inputs = _under(_later_trusted("4", risk_floors=floors))
    assert inputs.policy.version == "3/1/4"
    assert "docs/network.md" in inputs.changed_paths
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None

    def refusals(*floors: dict[str, Any]) -> list[str]:
        records = candidate.model_dump(mode="json")
        records["risk"]["effective"]["policy_version"] = "3/1/4"
        records["risk"]["floors"] += floors
        return [blocker.message for blocker in decide(Candidate.parse(records), inputs).blockers]

    later = {
        "rule": "ci-and-policy",
        "origin": "trusted",
        "revision": "4",
        "min_risk": "medium",
        "reason": "Documentation",
    }
    unapplied = "floor 'ci-and-policy' matches the diff and was not applied"
    # The diff touches documentation: the rule of version 4 matches it, the
    # accepted rule of the same id (pipeline definitions, high) does not.
    assert refusals() == [unapplied]
    assert refusals(later) == []
    # Recorded as the accepted rule it is neither: that rule has another level.
    assert refusals({**later, "revision": None}) == [
        "a recorded floor is not a floor of the policy",
        unapplied,
    ]
    # As a rule of a version that did not restrict this policy it is no record at all.
    with pytest.raises(ValidationError, match="of the version that restricts the policy"):
        refusals({**later, "revision": "5"})
    with pytest.raises(ValidationError, match="a floor of a later version is the trusted policy"):
        Candidate.parse(
            {
                **candidate.model_dump(mode="json"),
                "risk": {
                    **candidate.model_dump(mode="json")["risk"],
                    "floors": [{**later, "origin": "project"}],
                },
            }
        )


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
    strong_review, *parts = result["reviews"]

    def decision(reviews: list[dict[str, Any]]) -> str:
        # The reviews of each part of the split plan stay (ADR 0022).
        document = {**base.model_dump(mode="json"), "reviews": [*reviews, *parts]}
        return decide(Candidate.parse(document), inputs).decision

    assert decision([weak_review, strong_review]) == "accepted"
    assert decision([strong_review, weak_review]) == "accepted"
    assert decision([weak_review]) == "blocked"


def test_the_gate_demands_the_reviews_of_a_split_plan() -> None:
    """Each part's work and all of it, by another manufacturer, whatever the risk (ADR 0022)."""
    candidate = ACCEPTED.result.candidate()
    assert candidate is not None and candidate.is_split()
    assert candidate.unreviewed_work() == ()
    assert set(candidate.part_approvals()) == {"review-add-rule", "review-update-docs"}
    records = candidate.model_dump(mode="json")
    run_of = {run["node"]: run for run in records["agent_runs"]}
    registry = yaml.safe_load((VALID / "ModelRegistry/three-manufacturers.yaml").read_text())

    def reviewing(level: str) -> harness.Journey:
        """Haiku qualified to review up to ``level`` besides."""
        to = {**registry["models"][0]["qualifications"][2], "max_risk": level}
        return harness.load_journey(
            ROOT,
            JOURNEYS["execute-accepted"],
            {"registry": [{"op": "add", "path": "/models/1/qualifications/-", "value": to}]},
        )

    # Review starts at high for one step: this medium change is reviewed only as it is split.
    later = harness.load_journey(
        ROOT,
        JOURNEYS["execute-accepted"],
        {
            "trusted_policy": [{"op": "replace", "path": "/review_from", "value": "high"}],
            "project_policy": [{"op": "replace", "path": "/review_from", "value": "high"}],
        },
    )
    assert not later.policy().controls(RiskLevel.MEDIUM)[0]

    def blocked(
        change: Callable[[dict[str, Any]], None], journey: harness.Journey = ACCEPTED
    ) -> list[str]:
        document = copy.deepcopy(records)
        change(document)
        decision = decide(Candidate.parse(document), journey.gate_inputs())
        return [b.message for b in decision.blockers if b.code == "missing_independent_review"]

    def part(document: dict[str, Any]) -> dict[str, Any]:
        mine = run_of["review-add-rule"]["agent_run_id"]
        return next(r for r in document["reviews"] if r["reviewer"]["agent_run_id"] == mine)

    def unplanned(document: dict[str, Any]) -> None:
        mine = run_of["review-add-rule"]["agent_run_id"]
        document["plan"]["nodes"] = [
            {**node, "depends_on": [d for d in node["depends_on"] if d != "review-add-rule"]}
            for node in document["plan"]["nodes"]
            if node["id"] != "review-add-rule"
        ]
        document["agent_runs"] = [r for r in document["agent_runs"] if r["agent_run_id"] != mine]
        document["reviews"] = [
            r for r in document["reviews"] if r["reviewer"]["agent_run_id"] != mine
        ]

    def by(model: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
        def change(document: dict[str, Any]) -> None:
            mine = run_of["review-add-rule"]["agent_run_id"]
            run = next(r for r in document["agent_runs"] if r["agent_run_id"] == mine)
            run["model"] = model
            part(document)["reviewer"].update(
                registry_id=model["registry_id"], manufacturer=model["manufacturer"]
            )

        return change

    def again(first: str, last: str) -> Callable[[dict[str, Any]], None]:
        """The review of the part read twice: its opinions in the order of its attempts."""

        def change(document: dict[str, Any]) -> None:
            run = copy.deepcopy(run_of["review-add-rule"])
            run.update(agent_run_id=f"arun_{0x78:032x}", attempt=2)
            second = {**copy.deepcopy(part(document)), "review_id": f"rev_{0x78:032x}"}
            second["reviewer"]["agent_run_id"] = run["agent_run_id"]
            part(document)["opinion"]["verdict"] = first
            second["opinion"]["verdict"] = last
            document["agent_runs"].append(run)
            # Listed first: the order of the list is not the order of the readings.
            document["reviews"].insert(0, second)

        return change

    def unread(document: dict[str, Any]) -> None:
        """The review of the part read again, and its second dispatch gave no opinion."""
        run = copy.deepcopy(run_of["review-add-rule"])
        run.update(agent_run_id=f"arun_{0x79:032x}", attempt=2)
        document["agent_runs"].append(run)

    def read(document: dict[str, Any], revision: str) -> None:
        mine = run_of["review-add-rule"]["agent_run_id"]
        run = next(r for r in document["agent_runs"] if r["agent_run_id"] == mine)
        run["workspace"]["base_revision"] = revision

    def unsaid(document: dict[str, Any]) -> None:
        part(document)["inputs"]["requirements"] = part(document)["inputs"]["requirements"][:1]

    said = "its review 'review-add-rule' of one part's work has no approval"
    assert blocked(lambda document: None) == []
    assert blocked(unplanned) == ["the plan is split, and has no review of the work of add-rule"]
    assert blocked(lambda d: part(d)["opinion"].update(verdict="abstain")) == [
        f"the plan is split, and {said} against every requirement by a qualified reviewer "
        "independent of the work it read"
    ]
    haiku = run_of["classify"]["model"]
    for change, journey in (
        # It says it reviewed another manufacturer's work than the part's.
        (lambda d: part(d).update(contributors=["moonshot"]), ACCEPTED),
        # Its dispatch read another revision than the review names.
        (lambda d: read(d, "2" * 40), ACCEPTED),
        (by(haiku), reviewing("low")),
        (unsaid, ACCEPTED),
        (again("approve", "abstain"), ACCEPTED),
        (unread, ACCEPTED),
    ):
        assert [said in message for message in blocked(change, journey)] == [True]
    assert blocked(by(haiku), reviewing("medium")) == []
    # It read the run branch with another part's work on it as well: it still counts.
    assert blocked(lambda d: part(d).update(contributors=["moonshot", "openai"])) == []
    assert blocked(again("abstain", "approve")) == []
    # All of the work is reviewed too, though the policy would not review one step at this risk.
    whole = run_of["review"]["agent_run_id"]

    def unwhole(document: dict[str, Any]) -> None:
        document["reviews"] = [
            r for r in document["reviews"] if r["reviewer"]["agent_run_id"] != whole
        ]

    assert blocked(lambda document: None, later) == []
    assert [
        message.startswith("no approval of this diff") for message in blocked(unwhole, later)
    ] == [True]
    # Every review read the final revision: those of the parts judged only their part, and the
    # review of all of it is the one that counts for the final diff.
    final = records["patch"]["subject"]

    def shared(document: dict[str, Any]) -> None:
        of_all = next(r for r in document["reviews"] if r["reviewer"]["agent_run_id"] == whole)
        for name in ("review-add-rule", "review-update-docs"):
            mine = run_of[name]["agent_run_id"]
            run = next(r for r in document["agent_runs"] if r["agent_run_id"] == mine)
            run["workspace"]["base_revision"] = final["head_revision"]
            review = next(r for r in document["reviews"] if r["reviewer"]["agent_run_id"] == mine)
            review["subject"] = dict(final)
            review["inputs"]["evidence"] = list(of_all["inputs"]["evidence"])

    def abstained(document: dict[str, Any]) -> None:
        shared(document)
        next(r for r in document["reviews"] if r["reviewer"]["agent_run_id"] == whole)["opinion"][
            "verdict"
        ] = "abstain"

    assert blocked(shared) == []
    assert [message.startswith("no approval of this diff") for message in blocked(abstained)] == [
        True
    ]

    # The review of all of it read the same revision again: only its last dispatch counts.
    def whole_again(verdict: str | None) -> Callable[[dict[str, Any]], None]:
        def change(document: dict[str, Any]) -> None:
            run = copy.deepcopy(run_of["review"])
            run.update(agent_run_id=f"arun_{0x7A:032x}", attempt=2)
            document["agent_runs"].append(run)
            if verdict is not None:
                first = next(
                    r for r in document["reviews"] if r["reviewer"]["agent_run_id"] == whole
                )
                second = {**copy.deepcopy(first), "review_id": f"rev_{0x7A:032x}"}
                second["reviewer"]["agent_run_id"] = run["agent_run_id"]
                second["opinion"]["verdict"] = verdict
                document["reviews"].append(second)

        return change

    for verdict in (None, "abstain"):
        assert [
            message.startswith("no approval of this diff")
            for message in blocked(whole_again(verdict))
        ] == [True], verdict
    assert blocked(whole_again("approve")) == []

    # A part's review given no evidence of a required check of the revision it read.
    def unshown(document: dict[str, Any]) -> None:
        part(document)["inputs"]["evidence"] = part(document)["inputs"]["evidence"][1:]

    assert blocked(unshown) == [
        "the plan is split, and its review 'review-add-rule' of one part's work was not given "
        "evidence of every required check of the revision it read"
    ]


# --- what a run is recorded to have done ----------------------------------------------------------


def _changed(name: str, node: str, attempt: int = 1, **fields: str) -> TaskResult:
    document = _raw(name)
    for run in document["agent_runs"]:
        if (run["node"], run["attempt"]) == (node, attempt):
            run.update(fields)
    return TaskResult.parse(document)


def at(minute: int, second: int = 0) -> str:
    return f"2026-12-02T10:{minute:02d}:{second:02d}Z"


def test_a_node_of_a_plan_started_before_its_planner_ended_is_no_record() -> None:
    """A plan is the planner's once its dispatch ended: work it planned that began before is
    no record of a run (ADR 0025), so the journey check is never shown it."""
    with pytest.raises(ValidationError, match="'plan' ends before the work of the plan it made"):
        _changed("execute-accepted.json", "inspect-network", started_at=at(1))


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


def test_a_review_without_the_evidence_of_the_revision_it_reads_is_noticed() -> None:
    """No reviewer starts without evidence of every required check of the revision it reads
    (``review_evidence``): a review of one part's work of a split plan too (ADR 0022)."""
    document = _raw("execute-accepted.json")
    for review in document["reviews"]:
        if review["reviewer"]["agent_run_id"].endswith("c1"):
            review["inputs"]["evidence"] = review["inputs"]["evidence"][1:]
    # Read as kept: a decision made on it would refuse it too (``TaskResult._accepted``).
    assert harness.unshown_evidence(TaskResult.recorded(document), REQUIRED) == [
        "schedule: 'review-add-rule' starts without evidence of lint of the revision it reads"
    ]
    assert harness.unshown_evidence(ACCEPTED.result, REQUIRED) == []
    # Evidence of every check, of another revision than the one it reads: none of it counts.
    other = TaskResult.recorded(_raw("execute-accepted.json"))
    (part,) = [one for one in other.reviews if one.reviewer.agent_run_id.endswith("c1")]
    whole = other.reviews[0]
    assert other.gate is not None and whole.subject == other.gate.subject
    shown = part.model_copy(update={"inputs": whole.inputs})
    swapped = other.model_copy(
        update={"reviews": tuple(shown if one is part else one for one in other.reviews)}
    )
    assert harness.unshown_evidence(swapped, REQUIRED) == [
        "schedule: 'review-add-rule' starts without evidence of lint, terraform-validate, "
        "terraform-plan of the revision it reads"
    ]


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


#: A review given a required CI job's result of a head the run had not pushed.
UNPUSHED = ["schedule: a review is given a CI job's result of a head the run had not pushed"]


def test_a_ci_job_only_checks_a_head_the_run_pushed() -> None:
    document = _raw("execute-accepted-after-fix.json")
    _without_the_first_push(document)
    assert _schedule(document) == [*REVISED_UNASKED, *UNPUSHED]


@pytest.mark.parametrize(
    "part", ["4444444444444444444444444444444444444444", "5555555555555555555555555555555555555555"]
)
def test_a_part_review_is_given_a_ci_job_s_result_of_a_pushed_head(part: str) -> None:
    """Each part's revision went through its pipeline: the run pushed it first (ADR 0022)."""
    document = _raw("execute-accepted.json")
    assert _schedule(document) == []
    document["external_actions"] = [
        action for action in document["external_actions"] if action.get("revision") != part
    ]
    assert _schedule(document) == UNPUSHED
    # Checked locally, the part's revision needs no push.
    assert _schedule(document, tuple(c for c in REQUIRED if c.ci_job is None)) == []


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
        else type(check).parse(
            {"id": check.id, "kind": check.kind.value, "argv": ["true"], "definition": ["ci/**"]}
        )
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
