"""Reference decisions of the router: may this model be dispatched, may this branch be
pushed, may this patch be handed over as a merge request?

Document validation makes a record consistent with itself. That is not enough to
decide anything: a record cannot vouch for which checks its project requires, who
was allowed to run them, or whether its reviewer was qualified. These functions
decide from the records together with trusted inputs the router holds: the run
identity, the project configuration read at the pinned base revision, the
effective policy, the pinned registry, the local bindings, the eligibility
decision, the budget the caller stated, the requirements of the task and the
paths the diff changes.

They are the executable definition for the tickets that implement routing
(``dispatch_blocker``), external checks (``push_blockers``) and the gate
(``decide``). Each of them first checks that the inputs are the ones the run
pinned and belong together (``pin_blockers``). ``decide`` is about the hand-over
only. Merging and deploying are decided outside the router.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Self

from .base import (
    WRITING_ROLES,
    CheckKind,
    Mode,
    RiskLevel,
    Role,
    UseMode,
    glob_matches,
    risk_rank,
)
from .evidence import GateEvidence
from .identity import RunIdentity
from .project import CheckDef, EffectivePolicy, LocalBindings, ProjectConfig, RepositoryDef
from .registry import ModelRegistry
from .result import Blocker, BlockerCode, Candidate, GateDecision
from .risk import RiskAssessment
from .run import ROUTER_NODES, AgentRun
from .task import TaskContext, TaskRequest


@dataclass(frozen=True)
class GateInputs:
    """Trusted facts about a run. None of them comes from a model or from the patch."""

    identity: RunIdentity
    #: Project configuration as committed at ``identity.workspace.base_revision``.
    project: ProjectConfig
    policy: EffectivePolicy
    registry: ModelRegistry
    #: Bindings of the machine the run executes on: which native logins exist here.
    bindings: LocalBindings
    #: Models the run's eligibility decision allowed to receive its data.
    eligible_models: frozenset[str]
    #: The amount the caller stated in the request, if any. Stating one is the
    #: consent a fallback from a subscription to a metered model needs.
    stated_budget: Decimal | None
    #: Digests of everything a review must have been given (``TaskContext.requirements``).
    requirements: frozenset[str]
    #: Repository-relative paths the final diff changes, as the router reads them from it.
    changed_paths: frozenset[str]

    @classmethod
    def for_run(
        cls,
        *,
        request: TaskRequest,
        identity: RunIdentity,
        context: TaskContext,
        project: ProjectConfig,
        policy: EffectivePolicy,
        registry: ModelRegistry,
        bindings: LocalBindings,
        changed_paths: Iterable[str] = (),
    ) -> Self:
        """The inputs of one run, derived in one place from the documents the router holds.

        What the caller stated, who may receive the data and what a review must
        cover are read from the request and the context here, so that no caller
        derives them a second way. Raises ``ValueError`` when the request, the
        identity and the context are not of one run. Whether the configuration,
        policy and registry are the ones the run pinned is part of every
        decision (``pin_blockers``).
        """
        fingerprint = request.fingerprint()
        if (
            identity.request_fingerprint != fingerprint
            or context.request_fingerprint != fingerprint
            or context.run_id != identity.run_id
            or context.tenant != identity.principal.tenant
            or (request.mode, request.project) != (identity.mode, identity.project)
        ):
            raise ValueError("the request, the identity and the context are not of one run")
        budget = request.budget
        return cls(
            identity=identity,
            project=project,
            policy=policy,
            registry=registry,
            bindings=bindings,
            eligible_models=frozenset(context.eligibility.eligible_models),
            stated_budget=budget.max_cost_usd if budget else None,
            requirements=context.requirements(request),
            changed_paths=frozenset(changed_paths),
        )

    @property
    def repository(self) -> RepositoryDef | None:
        wanted = self.identity.workspace.repository
        return next((repo for repo in self.project.repositories if repo.id == wanted), None)

    @property
    def required_checks(self) -> tuple[CheckDef, ...]:
        """The checks the pinned configuration requires for this repository, as defined."""
        repository = self.repository
        definitions = {check.id: check for check in self.project.checks}
        return tuple(
            definitions[check_id] for check_id in (repository.required_checks if repository else ())
        )


# --- the inputs themselves --------------------------------------------------------------------


def pin_blockers(inputs: GateInputs) -> tuple[Blocker, ...]:
    """Where the trusted inputs are not the run's, or do not belong together.

    Every decision below starts here. A registry, policy or project configuration
    of another version than the run pinned says nothing about that run, and a
    project configuration that is not the one the policy was derived from would
    let one document decide which checks are required while another is compared
    with the pins.
    """
    identity, policy, project = inputs.identity, inputs.policy, inputs.project
    pins = identity.config_versions
    found: list[Blocker] = []
    at_hand = {
        "registry": (pins.registry, inputs.registry.version),
        "trusted policy": (pins.trusted_policy, policy.trusted_version),
        "project policy": (pins.project_policy, policy.project_version),
        "project configuration": (pins.project_config, project.version),
    }
    for name, (pinned, given) in at_hand.items():
        if pinned != given:
            found.append(
                Blocker(
                    code="stale_evidence",
                    message=f"the {name} at hand is not the version the run was pinned to",
                )
            )
    same_project = len({identity.project, policy.project, project.project}) == 1
    if (
        not same_project
        or policy.config_version != project.version
        or identity.principal.tenant != policy.tenant
    ):
        found.append(
            Blocker(
                code="policy_denied",
                message="the policy, the project configuration and the run do not belong together",
            )
        )
    if inputs.repository is None:
        found.append(
            Blocker(
                code="policy_denied",
                message="the run's repository is not part of the project configuration",
            )
        )
    return tuple(found)


# --- before a dispatch ------------------------------------------------------------------------


def dispatch_blocker(
    inputs: GateInputs,
    model: str,
    role: Role,
    use_mode: UseMode,
    *,
    risk: RiskLevel | None = None,
    replaces: str | None = None,
) -> Blocker | None:
    """Why a model must not be dispatched for a role, or ``None`` when it may be.

    Asked before every dispatch, retry, fallback and escalation.

    ``risk`` is the effective risk known at that moment, and the model must be
    qualified for the role up to it; the first classification runs before there
    is one. ``replaces`` names the model of the node's
    previous attempt whenever this attempt runs on another model. The router
    knows that from its own record of attempts, and it is not optional: v1
    changes the model of a node only after a failed attempt, along an edge the
    registry names. Budget reservation (TCD-73) happens after this decision and
    is not part of it.
    """

    def deny(code: BlockerCode, reason: str) -> Blocker:
        return Blocker(code=code, message=f"'{model}' as {role}: {reason}")

    pins = pin_blockers(inputs)
    if pins:
        return pins[0]
    entry = inputs.registry.get(model)
    if entry is None:
        return deny("policy_denied", "the model is not in the pinned registry")
    if entry.id not in inputs.eligible_models:
        return deny("policy_denied", "the model may not receive this run's data")
    if entry.exclusion(
        inputs.policy, inputs.bindings, sensitivity=entry.max_sensitivity, use_mode=use_mode
    ):
        return deny("policy_denied", "disabled, unverified for this use, unbound or not allowed")
    if not entry.qualified(role, risk):
        return deny("policy_denied", "the model is not qualified for the role at this risk")
    if replaces is not None:
        previous = inputs.registry.get(replaces)
        if previous is None or model not in previous.fallback:
            return deny("policy_denied", f"not a registered fallback of '{replaces}'")
        consent = inputs.stated_budget is not None and inputs.stated_budget > 0
        if inputs.registry.paid_fallback(replaces, model) and not consent:
            return deny(
                "paid_fallback_consent",
                f"falling back from '{replaces}' to a metered model needs a budget in the request",
            )
    return None


def recorded_dispatch_blockers(
    runs: tuple[AgentRun, ...], inputs: GateInputs, risk: RiskLevel | None = None
) -> list[Blocker]:
    """The same decision, replayed over what a run recorded.

    A plan run and a run that ended early sent data to models too, so this is
    checked for every run, not only for one that reached the gate. ``risk`` is
    the run's effective risk as it ended and is applied to the dispatches that
    wrote: a patch whose final risk is above what its writers are qualified for
    is not handed over on their work, even though the risk known when they were
    dispatched was lower. A reviewer below the risk harms nothing; its approval
    simply does not count (``gate_blockers``).

    What kind of dispatch an attempt was is read from the attempts of its node,
    not from a link the record may or may not carry:

    * the first attempt is the initial choice;
    * a later attempt on the same model is a retry after a failure, or a revision
      of finished work that a review asked for;
    * a later attempt on another model is a fallback. It names the attempt it
      replaces, that attempt failed, and the dispatch is decided with
      ``replaces``: a registered edge, and the caller's budget when it goes from
      a subscription to a metered model.

    v1 has no other way for a node to change its model.
    """
    found: list[Blocker] = []

    def deny(message: str) -> None:
        found.append(Blocker(code="policy_denied", message=message))

    attempts: dict[str, list[AgentRun]] = {}
    for run in sorted(runs, key=lambda run: run.attempt):
        attempts.setdefault(run.node, []).append(run)
    for run in runs:
        entry = inputs.registry.get(run.model.registry_id)
        recorded = (run.model.manufacturer, run.model.runtime_adapter, run.model.requested_model)
        if entry is not None and recorded != (
            entry.manufacturer,
            entry.runtime_adapter,
            entry.model,
        ):
            deny(f"dispatch of '{run.node}' differs from its registry entry")
        earlier = [other for other in attempts[run.node] if other.attempt < run.attempt]
        previous = earlier[-1] if earlier else None
        switched = previous is not None and previous.model.registry_id != run.model.registry_id
        replaced = previous if switched else None
        if replaced is not None and (
            run.fallback_of != replaced.agent_run_id or replaced.state != "failed"
        ):
            deny(f"'{run.node}' changed model without replacing a failed attempt it names")
        if replaced is None and run.fallback_of is not None:
            deny(f"dispatch of '{run.node}' names a fallback but replaces no other model")
        blocker = dispatch_blocker(
            inputs,
            run.model.registry_id,
            run.role,
            run.use_mode,
            risk=risk if run.role in WRITING_ROLES else None,
            replaces=replaced.model.registry_id if replaced else None,
        )
        if blocker is not None:
            found.append(blocker)
    return list(dict.fromkeys(found))


# --- before the run branch is pushed for CI -------------------------------------------------------


def redefined_ci_checks(inputs: GateInputs) -> tuple[str, ...]:
    """Required CI checks whose definition the diff changes."""
    repository = inputs.repository
    definitions = {check.id: check for check in inputs.project.checks}
    return tuple(
        check_id
        for check_id in (repository.required_checks if repository else ())
        if definitions[check_id].defined_by(inputs.changed_paths)
    )


def push_blockers(inputs: GateInputs) -> tuple[Blocker, ...]:
    """Why the run branch must not be pushed for CI.

    CI runs what the pushed revision defines. A patch that rewrites a required
    job would have that job executed before anyone looked at it, so the router
    does not push it: the patch is returned for a person, who can push it
    themselves. Rejecting it after the pipeline ran would protect nothing.

    This is the part of the decision that follows from the pinned configuration
    and the changed paths. That the local checks passed for this head and that
    the diff stayed inside its write scope are facts of the trusted runner
    (TCD-72) and precede the push as well.
    """
    redefined = tuple(
        Blocker(
            code="missing_evidence",
            message=f"check '{check_id}' is a CI job this patch redefines; not pushed for CI",
        )
        for check_id in redefined_ci_checks(inputs)
    )
    return (*pin_blockers(inputs), *redefined)


# --- the gate -------------------------------------------------------------------------------------


def produced_as_defined(evidence: GateEvidence, check: CheckDef) -> bool:
    """Evidence counts for a check only from the runner the project defines for it."""
    if evidence.check != check.id or evidence.kind is not check.kind:
        return False
    if check.ci_job is None:
        return evidence.producer.kind == "trusted_runner"
    return evidence.producer.kind == "external_ci" and evidence.producer.job == check.ci_job


def risk_blockers(risk: RiskAssessment, inputs: GateInputs) -> list[Blocker]:
    """Where a risk assessment does not follow from the policy and the changed paths.

    Keyword floors need the diff's content and are matched where it is read
    (TCD-67). Path floors and the two required controls are checked here again,
    so an assessment cannot record less than the policy demands.
    """
    policy, effective = inputs.policy, risk.effective
    found: list[Blocker] = []

    def deny(message: str) -> None:
        found.append(Blocker(code="policy_denied", message=message))

    if effective.policy_version != policy.version:
        found.append(
            Blocker(code="stale_evidence", message="risk was decided under another policy version")
        )
    level = RiskLevel(effective.risk)
    if (
        effective.requires_independent_review,
        effective.requires_human_approval,
    ) != policy.controls(level):
        deny("the recorded review and approval requirements are not the policy's")
    known = {rule.id: rule.min_risk for rule in policy.risk_floors}
    applied = {floor.rule: floor.min_risk for floor in risk.floors}
    if any(known.get(rule) is not minimum for rule, minimum in applied.items()):
        deny("a recorded floor is not a floor of the policy")
    for rule in policy.risk_floors:
        hit = any(glob_matches(glob, path) for glob in rule.paths for path in inputs.changed_paths)
        if hit and (rule.id not in applied or risk_rank(level) < risk_rank(rule.min_risk)):
            deny(f"floor '{rule.id}' matches the diff and was not applied")
    return found


def _examine(
    candidate: Candidate, inputs: GateInputs
) -> tuple[tuple[Blocker, ...], tuple[str, ...]]:
    """Every reason against the hand-over, and the evidence the answer rests on."""
    found: list[Blocker] = []
    used: list[str] = []

    def block(code: BlockerCode, message: str) -> None:
        found.append(Blocker(code=code, message=message))

    identity, policy = inputs.identity, inputs.policy
    mine = (identity.run_id, identity.project, Mode.EXECUTE)
    if (candidate.run_id, candidate.project, identity.mode) != mine:
        block("policy_denied", "the records do not belong to this execute run")
        return tuple(found), ()
    found.extend(pin_blockers(inputs))
    patch, risk = candidate.patch, candidate.risk
    subject = patch.subject

    if subject.base_revision != identity.workspace.base_revision:
        block("stale_evidence", "the patch does not start from the run's pinned base revision")
    if risk.subject.kind != "diff" or risk.subject.digest != subject.diff_digest:
        block("stale_evidence", "risk was not reassessed on the final diff")
    found.extend(risk_blockers(risk, inputs))

    # Required checks come from the pinned configuration, never from the records.
    # Evidence counts from the runner the project defines for the check; a result
    # of the same name from anywhere else is not looked at, for or against.
    repository = inputs.repository
    required = repository.required_checks if repository else ()
    definitions = {check.id: check for check in inputs.project.checks}
    redefined = redefined_ci_checks(inputs)
    for check_id in required:
        if check_id in redefined:
            # The pipeline ran what the patch says it should run.
            block("missing_evidence", f"check '{check_id}' ran in a CI job this patch redefines")
            continue
        genuine = [e for e in candidate.evidence if produced_as_defined(e, definitions[check_id])]
        current = [e for e in genuine if e.subject == subject]
        used.extend(e.evidence_id for e in current)
        if not current:
            code: BlockerCode = "stale_evidence" if genuine else "missing_evidence"
            block(code, f"check '{check_id}' has no evidence from its defined runner for this diff")
        elif any(e.status != "passed" for e in current):
            block("failed_check", f"check '{check_id}' did not pass")
    if any(
        e.subject == subject and e.kind is CheckKind.TERRAFORM_PLAN and e.destructive_changes
        for e in candidate.evidence
    ):
        block("destructive_change", "the infrastructure plan deletes or replaces resources")

    # Every dispatch was an attempt of a node of the plan or one of the router's
    # own steps, and used a model the run was allowed to use, at the final risk.
    level = RiskLevel(risk.effective.risk)
    nodes = {node.id: Role(node.role) for node in candidate.plan.nodes} | ROUTER_NODES
    if any(nodes.get(run.node) is not run.role for run in candidate.agent_runs):
        block("policy_denied", "a dispatch is not an attempt of a node of the run's plan")
    found.extend(recorded_dispatch_blockers(candidate.agent_runs, inputs, level))
    writers = candidate.writers()
    if not writers or writers != {c.model: c.manufacturer for c in candidate.contributors}:
        block("policy_denied", "contributors differ from the models whose writable runs succeeded")

    # Independent review of this revision, against the whole task, by a reviewer
    # qualified for the final risk. Which review is listed first does not matter.
    if policy.controls(level)[0]:
        qualified = [
            review
            for review in candidate.approvals(subject, used)
            if set(review.inputs.requirements) == inputs.requirements
            and (entry := inputs.registry.get(review.reviewer.registry_id)) is not None
            and entry.qualified(Role.REVIEWER, level)
        ]
        if not qualified:
            block(
                "missing_independent_review",
                "no approval of this diff against every requirement by a qualified reviewer "
                "independent of all contributors",
            )
    if any(r.subject == subject and r.opinion.unresolved_blockers for r in candidate.reviews):
        block("unresolved_findings", "a review of this diff has an unresolved blocker")
    return tuple(dict.fromkeys(found)), tuple(dict.fromkeys(used))


def gate_blockers(candidate: Candidate, inputs: GateInputs) -> tuple[Blocker, ...]:
    """Every reason the patch of an execute run may not be handed over."""
    return _examine(candidate, inputs)[0]


def decide(candidate: Candidate, inputs: GateInputs) -> GateDecision:
    """The gate's decision for the candidate's revision.

    It names the run and the evidence it rests on. The ledger records it for
    that run and opens a merge request only for a head it accepted
    (``Ledger.record_gate``); the terminal result is written afterwards and is
    validated against the same evidence.

    A decision is made for the run under the policy versions the run pinned, and
    carries those. When the policy at hand is another one, that is a blocker of
    the decision, which names the input that differs; the refusal is still this
    run's and can be recorded and returned like any other.
    """
    blockers, evidence = _examine(candidate, inputs)
    repository = inputs.repository
    pins = inputs.identity.config_versions
    return GateDecision(
        decided_by="policy",
        policy_version=f"{pins.trusted_policy}/{pins.project_policy}",
        run_id=candidate.run_id,
        subject=candidate.patch.subject,
        decision="blocked" if blockers else "accepted",
        required_checks=repository.required_checks if repository else (),
        evidence=evidence,
        blockers=blockers,
    )
