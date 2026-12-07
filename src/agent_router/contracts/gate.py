"""Reference decisions of the router: may this model be dispatched, may this branch be
pushed, may this patch be handed over as a merge request?

Document validation makes a record consistent with itself. That is not enough to
decide anything: a record cannot vouch for which checks its project requires, who
was allowed to run them, or whether its reviewer was qualified. These functions
decide from the records together with trusted inputs the router holds: the run
identity, the project configuration read at the pinned base revision, the
policy the run was accepted under and what is in force of it, the pinned
registry and the operator's registry of the moment, the logins the machine can
use, the eligibility decision and the sensitivity it was taken for, the budget
the caller stated, the requirements of the task and the paths the diff changes.

They are the executable definition for the tickets that implement routing
(``dispatch_blocker``), external checks (``push_blockers``) and the gate
(``decide``). Each of them first checks that the inputs are the ones the run
pinned and belong together (``pin_blockers``). ``decide`` is about the hand-over
only. Merging and deploying are decided outside the router.

A decision is made under what holds when it is made, for everything the run
recorded, and it names what that was: the policy by its name, the registry of
the moment and the logins that were missing where they are not the pins'
(``GateDecision``). Whoever has what it names reaches the same decision again.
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
    Sensitivity,
    UseMode,
    accepted_part,
    glob_matches,
    risk_rank,
)
from .dispatch import DispatchRefusal, DispatchTerms
from .evidence import GateEvidence, RevisionSubject
from .identity import RunIdentity
from .plan import listed
from .project import CheckDef, EffectivePolicy, LocalBindings, ProjectConfig, RepositoryDef
from .registry import ModelRegistry
from .result import (
    FOREIGN_INPUT_BLOCKERS,
    Blocker,
    BlockerCode,
    Candidate,
    GateDecision,
    GateInput,
)
from .review import ReviewResult, left_open
from .risk import RiskAssessment
from .run import AgentRun
from .task import TaskContext, TaskRequest


@dataclass(frozen=True)
class GateInputs:
    """Trusted facts about a run. None of them comes from a model or from the patch.

    Two of them come in pairs, what the run was pinned to and what holds when
    the question is asked: the policy and the registry. The pins say what the
    run could ever do, the present can only take from that, and a decision is
    made under both. Every fact here is named by a version, kept with the run
    or recorded in the decision, so the same inputs can be put together again
    later (ADR 0009, "One name, one policy").
    """

    identity: RunIdentity
    #: Project configuration as committed at ``identity.workspace.base_revision``.
    project: ProjectConfig
    #: The policy in force: the accepted one, or what a later trusted policy left of it.
    policy: EffectivePolicy
    #: The registry the run pinned.
    registry: ModelRegistry
    #: Models of the pinned registry whose native login the machine cannot use now.
    unbound: frozenset[str]
    #: Models the run's eligibility decision allowed to receive its data.
    eligible_models: frozenset[str]
    #: The sensitivity of the data that decision was taken for: what the models were given.
    sensitivity: Sensitivity
    #: The amount the caller stated in the request, if any. Stating one is the
    #: consent a fallback from a subscription to a model that may bill needs.
    stated_budget: Decimal | None
    #: Digests of everything a review must have been given (``TaskContext.requirements``).
    requirements: frozenset[str]
    #: Repository-relative paths the final diff changes, as the router reads them from it.
    changed_paths: frozenset[str]
    #: The policy the run was accepted under, where ``policy`` is a restricted one.
    accepted: EffectivePolicy | None = None
    #: The operator's registry of the moment, where it is another than the pinned one.
    in_force: ModelRegistry | None = None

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
        accepted: EffectivePolicy | None = None,
        in_force: ModelRegistry | None = None,
        changed_paths: Iterable[str] = (),
    ) -> Self:
        """The inputs of one run, derived in one place from the documents the router holds.

        What the caller stated, who may receive the data, how sensitive it is
        and what a review must cover are read from the request and the context
        here, and which logins the machine has from its bindings, so that no
        caller derives them a second way. Raises ``ValueError`` when the
        request, the identity and the context are not of one run, or when a
        restricted policy comes without the accepted policy it is named after.
        Whether the configuration, policy and registry are the ones the run
        pinned is part of every decision (``pin_blockers``).
        """
        fingerprint = request.fingerprint()
        if (
            identity.request_fingerprint != fingerprint
            or context.request_fingerprint != fingerprint
            or context.run_id != identity.run_id
            or context.tenant != identity.principal.tenant
            or request.mode != identity.mode
            or not identity.selected_by(request.project)
        ):
            raise ValueError("the request, the identity and the context are not of one run")
        if policy.restricted_by is None:
            if accepted is not None and accepted != policy:
                raise ValueError("a policy that is not restricted is the accepted one")
            accepted = None
        elif (
            accepted is None
            or accepted.restricted_by is not None
            or accepted.version != accepted_part(policy.version)
        ):
            raise ValueError("a restricted policy comes with the accepted policy it is named after")
        budget = request.budget
        return cls(
            identity=identity,
            project=project,
            policy=policy,
            registry=registry,
            unbound=frozenset(
                entry.id for entry in registry.models if not entry.bound_on(bindings)
            ),
            eligible_models=frozenset(context.eligibility.eligible_models),
            sensitivity=context.eligibility.max_sensitivity,
            stated_budget=budget.max_cost_usd if budget else None,
            requirements=context.requirements(request),
            changed_paths=frozenset(changed_paths),
            accepted=accepted,
            in_force=in_force,
        )

    @property
    def pins(self) -> DispatchTerms:
        """What the run could ever do: the policy it was accepted under and its registry."""
        return DispatchTerms(policy=self.accepted or self.policy, registry=self.registry)

    @property
    def terms(self) -> DispatchTerms:
        """What the run may do now: the pins and the present together."""
        return DispatchTerms(
            policy=self.policy,
            registry=self.registry,
            in_force=self.in_force,
            unbound=self.unbound,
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


def foreign_inputs(inputs: GateInputs) -> tuple[GateInput, ...]:
    """The inputs that are not the run's, in the order of ``FOREIGN_INPUT_BLOCKERS``.

    A registry, policy or project configuration of another version than the run
    pinned says nothing about that run, and a project configuration that is not
    the one the policy was derived from would let one document decide which
    checks are required while another is compared with the pins.
    """
    identity, policy, project = inputs.identity, inputs.policy, inputs.project
    pins = identity.config_versions
    same_project = len({identity.project, policy.project, project.project}) == 1
    foreign: dict[GateInput, bool] = {
        "registry": pins.registry != inputs.registry.version,
        "trusted_policy": pins.trusted_policy != policy.trusted_version,
        "project_policy": pins.project_policy != policy.project_version,
        "project_config": pins.project_config != project.version,
        "project": (
            not same_project
            or policy.config_version != project.version
            or identity.principal.tenant != policy.tenant
        ),
        "repository": inputs.repository is None,
    }
    return tuple(name for name in FOREIGN_INPUT_BLOCKERS if foreign[name])


def pin_blockers(inputs: GateInputs) -> tuple[Blocker, ...]:
    """Where the trusted inputs are not the run's, or do not belong together.

    Every decision below starts here, and where this finds something it also
    ends here: inputs that are not the run's are no ground for saying anything
    further about it.
    """
    return tuple(FOREIGN_INPUT_BLOCKERS[name] for name in foreign_inputs(inputs))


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

    The rule is the one a run is asked before it dispatches
    (``DispatchTerms.refusal``), put twice: by the pins, and by the pins and
    the present together. The data's sensitivity is the run's own
    (``GateInputs.sensitivity``).
    """

    def deny(code: BlockerCode, reason: str) -> Blocker:
        return Blocker(code=code, message=f"'{model}' as {role}: {reason}")

    def refusal(terms: DispatchTerms) -> DispatchRefusal | None:
        return terms.refusal(
            model,
            role,
            sensitivity=inputs.sensitivity,
            use_mode=use_mode,
            risk=risk,
            replaces=replaces,
            consent=inputs.stated_budget is not None and inputs.stated_budget > 0,
        )

    pins = pin_blockers(inputs)
    if pins:
        return pins[0]
    if inputs.registry.get(model) is None:
        return deny("policy_denied", "the model is not in the pinned registry")
    if model not in inputs.eligible_models:
        return deny("policy_denied", "the model may not receive this run's data")
    # First by the run's pins alone: was this ever the run's to do.
    reason = refusal(inputs.pins)
    if reason == "qualification":
        return deny("policy_denied", "the model is not qualified for the role at this risk")
    if reason == "fallback":
        return deny("policy_denied", f"not a registered fallback of '{replaces}'")
    if reason == "paid_fallback_consent":
        return deny(
            "paid_fallback_consent",
            f"a fallback from '{replaces}' to a model that may bill needs a stated budget",
        )
    if reason is not None:
        return deny("policy_denied", "disabled, unverified for this use or not allowed")
    # Then as things are: what the operator has taken since the run was
    # accepted, and what the machine no longer has. The reason is named, so a
    # later withdrawal reads as one and not as a dispatch that was never allowed.
    reason = refusal(inputs.terms)
    if reason is not None:
        return deny(
            "paid_fallback_consent" if reason == "paid_fallback_consent" else "policy_denied",
            f"within the run's pins and not allowed now ({reason})",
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
      replaces, that attempt failed (or, for a planner, gave an answer the
      router could not take as a plan), and the dispatch is decided with
      ``replaces``: a registered edge, and the caller's budget when it goes from
      a subscription to a model that may bill.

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
        replaceable = ("failed", "succeeded") if run.role is Role.PLANNER else ("failed",)
        if replaced is not None and (
            run.fallback_of != replaced.agent_run_id or replaced.state not in replaceable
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


def redefined_checks(inputs: GateInputs) -> tuple[str, ...]:
    """Required checks whose definition the diff changes: a CI job's or a local check's files."""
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

    Inputs that are not the run's end the decision here as they end every
    other: what another configuration says a CI job is, is not looked at.
    """
    pins = pin_blockers(inputs)
    if pins:
        return pins
    definitions = {check.id: check for check in inputs.project.checks}
    return tuple(
        Blocker(
            code="missing_evidence",
            message=f"check '{check_id}' is a CI job this patch redefines; not pushed for CI",
        )
        for check_id in redefined_checks(inputs)
        if definitions[check_id].ci_job is not None
    )


# --- the gate -------------------------------------------------------------------------------------


def produced_as_defined(evidence: GateEvidence, check: CheckDef) -> bool:
    """Evidence counts for a check only from the runner the project defines for it."""
    if evidence.check != check.id or evidence.kind is not check.kind:
        return False
    if check.ci_job is None:
        return evidence.producer.kind == "trusted_runner"
    return evidence.producer.kind == "external_ci" and evidence.producer.job == check.ci_job


def unshown_checks(
    review: ReviewResult, evidence: Iterable[GateEvidence], required: Iterable[CheckDef]
) -> tuple[str, ...]:
    """The required checks a review was given no evidence of, of the revision it read.

    A reviewer starts only with evidence of every required check of that revision,
    from the runner the project defines for it (``review_evidence``): a review of
    one part's work of a split plan as much as one of all of it (ADR 0022).
    """
    given = set(review.inputs.evidence)
    shown = [
        item for item in evidence if item.evidence_id in given and item.subject == review.subject
    ]
    return tuple(
        check.id
        for check in required
        if not any(produced_as_defined(item, check) for item in shown)
    )


def review_evidence(
    evidence: Iterable[GateEvidence], inputs: GateInputs, subject: RevisionSubject
) -> tuple[tuple[GateEvidence, ...], tuple[str, ...]]:
    """The evidence a review of a revision is given, and the required checks that have none.

    By the gate's own rule: what the runner the pinned configuration defines for a
    required check produced for exactly this revision. A check whose CI job the
    change redefines has none, whatever ran. ``inputs`` are taken with the paths
    this revision changes; evidence of another run is none. A reviewer starts only when
    nothing is missing
    (ADR 0008); a failed check is evidence too, and the reviewer is told of it.
    A check whose own files the change redefines has none either.
    """
    evidence = tuple(evidence)
    redefined = redefined_checks(inputs)
    given: list[GateEvidence] = []
    missing: list[str] = []
    for check in inputs.required_checks:
        current = [
            one
            for one in evidence
            if one.run_id == inputs.identity.run_id
            and one.subject == subject
            and produced_as_defined(one, check)
        ]
        if check.id in redefined or not current:
            missing.append(check.id)
        else:
            given.extend(current)
    return tuple(dict.fromkeys(given)), tuple(missing)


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
    # A rule is known by its id and the later version it is from. A rule the
    # operator changed since the run was accepted stands beside what it was.
    known = {(rule.id, revision): rule.min_risk for rule, revision in policy.floors()}
    applied = {(floor.rule, floor.revision): floor.min_risk for floor in risk.floors}
    if any(known.get(rule) is not minimum for rule, minimum in applied.items()):
        deny("a recorded floor is not a floor of the policy")
    for rule, revision in policy.floors():
        hit = any(glob_matches(glob, path) for glob in rule.paths for path in inputs.changed_paths)
        if hit and (
            (rule.id, revision) not in applied or risk_rank(level) < risk_rank(rule.min_risk)
        ):
            deny(f"floor '{rule.id}' matches the diff and was not applied")
    return found


def _examine(
    candidate: Candidate, inputs: GateInputs
) -> tuple[tuple[Blocker, ...], tuple[str, ...], tuple[GateInput, ...]]:
    """Every reason against the hand-over, the evidence the answer rests on, and
    the inputs that were not the run's, where that is the reason."""
    found: list[Blocker] = []
    used: list[str] = []

    def block(code: BlockerCode, message: str) -> None:
        found.append(Blocker(code=code, message=message))

    identity, policy = inputs.identity, inputs.policy
    if (candidate.run_id, candidate.project) != (identity.run_id, identity.project):
        # A decision names one run. Records of one run and the pins of another
        # are no question about either, and no record comes of asking it.
        raise ValueError("the candidate is not of the run the gate is asked about")
    foreign = foreign_inputs(inputs)
    if foreign:
        # Another registry, policy or project configuration says nothing about
        # this run. What the candidate would be worth under it is not looked
        # at: the refusal names the inputs and is complete with that.
        return tuple(FOREIGN_INPUT_BLOCKERS[name] for name in foreign), (), foreign
    if identity.mode is not Mode.EXECUTE:
        block("policy_denied", "the records do not belong to an execute run")
        return tuple(found), (), ()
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
    redefined = redefined_checks(inputs)
    for check_id in required:
        if check_id in redefined:
            # The check ran what the patch says it should run.
            what = "ran in a CI job" if definitions[check_id].ci_job else "is defined by files"
            block("missing_evidence", f"check '{check_id}' {what} this patch redefines")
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

    # Every dispatch was an attempt of a node of the plan, of the investigation it was made
    # after (ADR 0025) or one of the router's own steps, and used a model the run was allowed
    # to use, at the final risk.
    level = RiskLevel(risk.effective.risk)
    nodes = candidate.roles()
    if any(nodes.get(run.node) is not run.role for run in candidate.agent_runs):
        block("policy_denied", "a dispatch is not an attempt of a node of the run's plan")
    found.extend(recorded_dispatch_blockers(candidate.agent_runs, inputs, level))
    writers = candidate.writers()
    if not writers or writers != {c.model: c.manufacturer for c in candidate.contributors}:
        block("policy_denied", "contributors differ from the models whose writable runs succeeded")

    # Independent review of this revision, against the whole task, by a reviewer
    # qualified for the final risk. Which review is listed first does not matter.
    # A split plan owes an approval of all the work at any risk, and one of each part's work
    # (ADR 0022).
    if policy.controls(level)[0] or candidate.is_split():
        qualified = [
            review
            for review in candidate.approvals(subject, used)
            if set(review.inputs.requirements) == inputs.requirements
            and inputs.terms.qualified(review.reviewer.registry_id, Role.REVIEWER, level)
        ]
        if not qualified:
            block(
                "missing_independent_review",
                "no approval of this diff against every requirement by a qualified reviewer "
                "independent of all contributors",
            )
    for work in candidate.unreviewed_work():
        block(
            "missing_independent_review",
            f"the plan is split, and has no review of the work of {listed(sorted(work))}",
        )
    for node_id, review in candidate.part_approvals().items():
        if (
            review is None
            or set(review.inputs.requirements) != inputs.requirements
            or not inputs.terms.qualified(review.reviewer.registry_id, Role.REVIEWER, level)
        ):
            block(
                "missing_independent_review",
                f"the plan is split, and its review '{node_id}' of one part's work has no "
                "approval against every requirement by a qualified reviewer independent of the "
                "work it read",
            )
        elif unshown_checks(review, candidate.evidence, inputs.required_checks):
            block(
                "missing_independent_review",
                f"the plan is split, and its review '{node_id}' of one part's work was not "
                "given evidence of every required check of the revision it read",
            )
    if any(r.subject == subject and r.opinion.unresolved_blockers for r in candidate.reviews):
        block("unresolved_findings", "a review of this diff has an unresolved blocker")
    # Reviews are not counted against each other: an approval does not outvote a
    # review of the same diff that asks for changes.
    if any(
        r.subject == subject and r.opinion.verdict == "request_changes" for r in candidate.reviews
    ):
        block("unresolved_findings", "a review of this diff asks for changes")
    # An approval settles the blockers its own review's last request named, or none.
    left = left_open(
        candidate.reviews,
        {run.agent_run_id: (run.node, run.attempt) for run in candidate.agent_runs},
        subject,
    )
    if left:
        block(
            "unresolved_findings",
            f"an approval of this diff does not settle blocker(s) {', '.join(left[:5])} of its "
            "review's earlier request for changes",
        )
    return tuple(dict.fromkeys(found)), tuple(dict.fromkeys(used)), ()


def gate_blockers(candidate: Candidate, inputs: GateInputs) -> tuple[Blocker, ...]:
    """Every reason the patch of an execute run may not be handed over.

    Raises ``ValueError`` for a candidate of another run than the inputs are for.
    """
    return _examine(candidate, inputs)[0]


def decide(candidate: Candidate, inputs: GateInputs) -> GateDecision:
    """The gate's decision for the candidate's revision.

    It names the run and the evidence it rests on. The ledger records it for
    that run and opens a merge request only for a head it accepted
    (``Ledger.record_gate``); the terminal result is written afterwards and is
    validated against the same evidence.

    The candidate is the one of the run the inputs are for. For another run's
    candidate there is no decision, of either run: ``ValueError``, as for
    documents that are not of one run (``GateInputs.for_run``). That is asked
    before anything else, so no refusal carries one run's id under the pins of
    another.

    A decision is made for the run under the policy versions the run pinned, and
    carries those. When the policy at hand is another one, that is a blocker of
    the decision, which names the input that differs; the refusal is still this
    run's and can be recorded and returned like any other.

    A policy that a later trusted policy has restricted is still the run's: its
    pins are the accepted ones, and the decision names the restricting version
    as well. One name is one policy, so the decision can be made again from
    what it names: the same candidate under the policy of the same name gives
    the same decision, and under the policy of another name a refusal that
    says so (``stale_evidence``).

    What else held at that moment and is in none of the run's pins is named
    beside it: the operator's registry, where it had changed, and the models
    among the run's dispatches whose login the machine did not have.

    Inputs that are not the run's are another matter. The decision is then a
    refusal that names them (``foreign_inputs``) and nothing else: the
    candidate was not examined under them, and no inputs of the run give it
    again. It is complete as it is recorded. It carries the run's accepted
    pair and no third part, whatever the policy at hand is called: a policy of
    another project can have the same version numbers, and only the pins are
    certainly the run's.
    """
    blockers, evidence, foreign = _examine(candidate, inputs)
    pins = inputs.identity.config_versions
    if foreign:
        return GateDecision(
            decided_by="policy",
            policy_version=f"{pins.trusted_policy}/{pins.project_policy}",
            foreign_inputs=foreign,
            run_id=candidate.run_id,
            subject=candidate.patch.subject,
            decision="blocked",
            required_checks=(),
            blockers=blockers,
        )
    repository = inputs.repository
    in_force = inputs.in_force
    dispatched = {run.model.registry_id for run in candidate.agent_runs}
    return GateDecision(
        decided_by="policy",
        # The inputs are the run's, so the policy is: the accepted one, or what
        # a later trusted policy left of it.
        policy_version=inputs.policy.version,
        registry_in_force=(
            None if in_force is None or in_force.version == pins.registry else in_force.version
        ),
        unbound=tuple(sorted(dispatched & inputs.unbound)),
        run_id=candidate.run_id,
        subject=candidate.patch.subject,
        decision="blocked" if blockers else "accepted",
        required_checks=repository.required_checks if repository else (),
        evidence=evidence,
        blockers=blockers,
    )
