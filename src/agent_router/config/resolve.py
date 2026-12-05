"""From an authenticated caller and a request to the configuration a run is pinned to.

The order is the order of trust. Who the caller is and which project they may
select is decided from the operator's documents alone. Only then is the
repository asked what it says about itself, at one commit, and what it says can
only narrow what the operator allowed. Which models may receive the run's data
follows from that, before any model has seen a word of the task, and is asked
again for every model a run falls back to.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace

from .. import __version__
from ..contracts import (
    EffectivePolicy,
    ErrorCode,
    Mode,
    PolicyWideningError,
    Principal,
    Sensitivity,
    TaskRequest,
    UseMode,
    effective_policy,
    restricted,
)
from ..contracts.base import (
    RiskLevel,
    Role,
    accepted_part,
    restricting_part,
)
from ..contracts.dispatch import DispatchRefusal, DispatchTerms
from ..contracts.gate import GateInputs
from ..contracts.identity import ConfigVersions, RunIdentity, WorkspaceRef
from ..contracts.lifecycle import Authority, Grant, GrantedWorkspace
from ..contracts.registry import ExclusionReason
from ..contracts.result import GateDecision
from ..contracts.task import DataEligibility, ExcludedModel, TaskContext
from .documents import ConfigError, Problem
from .repository import (
    POLICY_FILE,
    PROJECT_FILE,
    GitError,
    ProjectDefinition,
    head,
    read_definition,
    toplevel,
)
from .snapshot import Snapshot
from .store import ConfigStore, Entry


class Refused(Exception):
    """A request the configuration does not allow, with the code the caller is given."""

    def __init__(self, code: ErrorCode, message: str, problems: tuple[Problem, ...] = ()) -> None:
        self.code = code
        self.problems = problems
        super().__init__(message)


@dataclass(frozen=True)
class RunConfiguration:
    """Everything a run is pinned to when it is accepted: one caller, one commit, one policy.

    A ledger records a run from one of these and from nothing else, so the
    workspace, the commit and the versions it records were read together.

    The pins say what the run may do at most. Before every dispatch the run is
    refreshed (``Configuration.refresh``), and what it is then asked answers for
    the pins and for the operator's documents of that moment together.
    """

    principal: Principal
    mode: Mode
    workspace: WorkspaceRef
    definition: ProjectDefinition
    #: The policy the run was accepted under, as its versions name it.
    accepted: EffectivePolicy
    #: What of it holds now: ``accepted``, less what the operator has taken since.
    #: Capabilities, profiles, context sources, budget and limits are read here.
    policy: EffectivePolicy
    versions: ConfigVersions
    #: The pinned registry and trusted policy, on the bindings of the machine.
    snapshot: Snapshot
    #: The operator's documents as they are now, once the run was refreshed.
    #: They can take from the run and never give.
    today: Snapshot | None = None

    @property
    def terms(self) -> DispatchTerms:
        """What a dispatch of this run is judged by: its pins, and today once it was refreshed.

        A run keeps its pins for what it may do at most. A restriction made
        since holds at once: ``policy`` is what today's trusted policy has left
        of the accepted one, today's registry takes a model that was disabled
        or whose ID now names something else, a mode whose terms were
        withdrawn, a lowered ceiling, qualification or fallback step, and a
        login the machine no longer has is no login. The gate judges what a
        run recorded by the same terms (``gate_inputs``).
        """
        registry, bindings = self.snapshot.registry, self.snapshot.bindings
        return DispatchTerms(
            policy=self.policy,
            registry=registry,
            in_force=None if self.today is None else self.today.registry,
            unbound=frozenset(
                entry.id for entry in registry.models if not entry.bound_on(bindings)
            ),
        )

    def exclusion(
        self, model: str, sensitivity: Sensitivity, use_mode: UseMode
    ) -> ExclusionReason | None:
        """Why one model may not receive this run's data. Asked again for every fallback."""
        return self.terms.exclusion(model, sensitivity, use_mode)

    def qualified(
        self, model: str, role: Role, risk: RiskLevel | None = None, task_class: str | None = None
    ) -> bool:
        """Whether the model is qualified for the work, by its pins and by today's registry."""
        return self.terms.qualified(model, role, risk, task_class)

    def may_replace(self, replaces: str, model: str) -> bool:
        """Whether ``model`` is a fallback of ``replaces``: an edge of the pins and of today."""
        return self.terms.may_replace(replaces, model)

    def paid_fallback(self, replaces: str, model: str) -> bool:
        """Whether the step needs the person's stated budget, by the pins or by today's prices."""
        return self.terms.paid_fallback(replaces, model)

    def dispatch_refusal(
        self,
        model: str,
        role: Role,
        *,
        sensitivity: Sensitivity,
        use_mode: UseMode,
        risk: RiskLevel | None = None,
        task_class: str | None = None,
        replaces: str | None = None,
        consent: bool = False,
    ) -> DispatchRefusal | None:
        """Why this dispatch may not happen now, or ``None``.

        The question for the moment before a dispatch, asked of a run that was
        refreshed for it: may the model have the data, is it qualified for the
        role at this risk, and, when it takes over from another model, is that
        a registered step the person has agreed to pay for. ``consent`` is the
        budget the request stated. The gate asks the same of what a run
        recorded (``gate.recorded_dispatch_blockers``).
        """
        return self.terms.refusal(
            model,
            role,
            sensitivity=sensitivity,
            use_mode=use_mode,
            risk=risk,
            task_class=task_class,
            replaces=replaces,
            consent=consent,
        )

    def check(self, identity: RunIdentity) -> None:
        """Raise ``ValueError`` unless the identity is the one a ledger recorded from this pin.

        The caller, the mode, the workspace with its commit and every pinned
        version are compared. The project configuration of this pin is the one
        committed at this pin's revision and says nothing about a run that
        started anywhere else.
        """
        of_this_pin = (
            self.principal,
            self.mode,
            self.accepted.project,
            self.workspace,
            self.versions,
        )
        if of_this_pin != (
            identity.principal,
            identity.mode,
            identity.project,
            identity.workspace,
            identity.config_versions,
        ):
            raise ValueError("the identity is not of the run this pin was made for")

    def gate_inputs(
        self,
        *,
        request: TaskRequest,
        identity: RunIdentity,
        context: TaskContext,
        changed_paths: Iterable[str] = (),
    ) -> GateInputs:
        """What the gate decides this run by, as the run is now.

        Asked of a run that was refreshed for the decision. The pins are the
        run's own; the policy in force, the operator's registry and the logins
        of the machine are of this moment, and the data's sensitivity is the
        one the run's eligibility was decided for. The decision names what of
        this is not in the pins, so ``Configuration.decided_on`` can put the
        same inputs together later.

        Raises ``ValueError`` when the request, the identity and the context
        are not of one run, or when that run is not the one of this pin
        (``check``).
        """
        self.check(identity)
        return GateInputs.for_run(
            request=request,
            identity=identity,
            context=context,
            project=self.definition.config,
            policy=self.policy,
            accepted=self.accepted,
            registry=self.snapshot.registry,
            in_force=None if self.today is None else self.today.registry,
            bindings=self.snapshot.bindings,
            changed_paths=changed_paths,
        )

    def eligibility(self, sensitivity: Sensitivity, use_mode: UseMode) -> DataEligibility:
        """Which models may receive data of this sensitivity in this use mode.

        Policy decides, and only policy: price, quota and quality are questions
        for routing, which chooses among what this returns and nowhere else.
        """
        # One reading of the machine's logins for the whole decision.
        terms = self.terms
        reasons = {
            entry.id: terms.exclusion(entry.id, sensitivity, use_mode)
            for entry in self.snapshot.registry.models
        }
        return DataEligibility(
            decided_by="policy",
            policy_version=self.policy.version,
            max_sensitivity=sensitivity,
            eligible_models=tuple(model for model, reason in reasons.items() if reason is None),
            excluded=tuple(
                ExcludedModel(model=model, reason=reason)
                for model, reason in reasons.items()
                if reason is not None
            ),
        )

    def authority(self) -> Authority:
        """This pin as the reference ledger asks for authority: one caller, one workspace, one mode.

        Together with ``versions`` it is everything a ledger records about where
        a run starts. Both come from one reading of one commit. The mode is the
        one that was authorized, whatever else the project would allow: a pin
        for a plan admits no execution.
        """
        grant = Grant(
            project=self.accepted.project,
            modes=frozenset({self.mode}),
            workspaces=(
                GrantedWorkspace(
                    repository=self.workspace.repository,
                    root=self.workspace.root,
                    base_revision=self.workspace.base_revision,
                ),
            ),
        )
        return {(self.principal.tenant, self.principal.id): (grant,)}


_NOT_AVAILABLE = "the project is not available to this caller"


def _admitted(snapshot: Snapshot, principal: Principal, project: str) -> bool:
    """Whether the operator's documents let this caller select the project on this machine."""
    trusted, bindings = snapshot.trusted, snapshot.bindings
    grant = next((g for g in trusted.grants if g.project == project), None)
    return (
        principal.tenant == trusted.tenant
        and any(
            (identity.principal, identity.tenant) == (principal.id, principal.tenant)
            for identity in bindings.identities
        )
        and grant is not None
        and principal.id in grant.principals
        and any(binding.project == project for binding in bindings.projects)
    )


def _bound(snapshot: Snapshot, project: str, root: str, repository: str | None) -> str | None:
    """The repository a directory is bound as for a project, or ``None``."""
    return next(
        (
            workspace.repository
            for binding in snapshot.bindings.projects
            if binding.project == project
            for workspace in binding.workspaces
            if workspace.path == root and repository in (None, workspace.repository)
        ),
        None,
    )


class Configuration:
    """The router's configuration as a run meets it."""

    def __init__(
        self,
        store: ConfigStore,
        *,
        router_version: str = __version__,
        client_bundle: str | None = None,
    ) -> None:
        self._store = store
        self._router_version = router_version
        self._client_bundle = client_bundle

    @property
    def snapshot(self) -> Snapshot:
        return self._store.current

    def _define(
        self,
        snapshot: Snapshot,
        principal: Principal,
        project: str,
        mode: Mode,
        workspace: WorkspaceRef,
    ) -> tuple[RunConfiguration, tuple[Entry, ...]]:
        """The project as committed at a revision, narrowed, with the versions it would use.

        Raises ``ConfigError``. Nothing is recorded: the versions get their
        meaning only when the request is accepted.
        """
        definition = read_definition(workspace.root, workspace.base_revision)
        problems = [
            Problem(document, "project", f"names another project than '{project}', bound here")
            for document, named in (
                (PROJECT_FILE, definition.config.project),
                (POLICY_FILE, definition.policy.project),
            )
            if named != project
        ]
        if workspace.repository not in {repo.id for repo in definition.config.repositories}:
            problems.append(
                Problem(
                    PROJECT_FILE,
                    "repositories",
                    f"does not define repository '{workspace.repository}', which the "
                    "workspace is bound as",
                )
            )
        if problems:
            raise ConfigError(problems)
        try:
            policy = effective_policy(snapshot.trusted, definition.policy, definition.config)
        except PolicyWideningError as error:
            raise ConfigError(
                [Problem(POLICY_FILE, "(policy)", violation) for violation in error.violations]
            ) from None
        # A repository's version names one content, like the operator's versions do.
        entries: tuple[Entry, ...] = (
            (f"{project}:{PROJECT_FILE}", definition.config.version, definition.config_digest),
            (f"{project}:{POLICY_FILE}", definition.policy.version, definition.policy_digest),
        )
        problems = self._store.log.admit(entries, record=False)
        if problems:
            raise ConfigError(problems)
        run = RunConfiguration(
            principal=principal,
            mode=mode,
            workspace=workspace,
            definition=definition,
            accepted=policy,
            policy=policy,
            versions=ConfigVersions(
                router=self._router_version,
                registry=snapshot.registry.version,
                trusted_policy=snapshot.trusted.version,
                project_config=definition.config.version,
                project_policy=definition.policy.version,
                client_bundle=self._client_bundle,
            ),
            snapshot=snapshot,
        )
        return run, entries

    def pin(self, principal: Principal, request: TaskRequest) -> RunConfiguration:
        """Authorize a request and fix what its run will be judged by.

        Raises ``Refused``. Nothing of the task has been read by then: the request
        text is not looked at, no context is loaded and no model is chosen.
        """
        return self.authorize(
            principal,
            project=request.project,
            mode=request.mode,
            cwd=request.workspace.cwd,
            repository=request.workspace.repository,
        )

    def authorize(
        self,
        principal: Principal,
        *,
        project: str,
        mode: Mode,
        cwd: str,
        repository: str | None = None,
        record: bool = True,
    ) -> RunConfiguration:
        """``pin`` for the four things of a request that authorization reads.

        Without ``record`` the answer is the same and the project's versions are
        only compared, not given their meaning: for showing what a run would be.
        """
        snapshot = self._store.current

        # 1. The caller, against the operator's documents. One answer for every
        #    way of not being allowed, so the answer does not list what exists.
        if not _admitted(snapshot, principal, project):
            raise Refused(ErrorCode.PROJECT_NOT_AUTHORIZED, _NOT_AVAILABLE)
        if mode not in snapshot.trusted.allowed_modes:
            raise Refused(ErrorCode.MODE_NOT_ALLOWED, f"mode '{mode}' is not allowed")

        # 2. The workspace: the repository that really contains the directory.
        root = toplevel(cwd)
        bound = None if root is None else _bound(snapshot, project, root, repository)
        if root is None or bound is None:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED, "workspace is not bound to the project"
            )
        try:
            revision = head(root)
        except GitError:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the workspace has no commit a run can start from",
            ) from None
        workspace = WorkspaceRef(repository=bound, root=root, base_revision=revision)

        # 3. What the repository says about itself at that commit, narrowing only.
        refusal = "the project's configuration at the pinned revision is refused"
        try:
            run, entries = self._define(snapshot, principal, project, mode, workspace)
        except ConfigError as error:
            raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, error.problems) from None
        if mode not in run.policy.allowed_modes:
            raise Refused(ErrorCode.MODE_NOT_ALLOWED, f"mode '{mode}' is not allowed")

        # 4. The request is accepted. Only now do the project's versions mean this
        #    commit's content, compared again and recorded as one step.
        if record:
            try:
                problems = self._store.log.admit(entries, record=True)
            except ConfigError as error:
                problems = list(error.problems)
            if problems:
                raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, tuple(problems))
        return run

    def restore(self, identity: RunIdentity) -> RunConfiguration:
        """The pin of a run the ledger recorded, made again from what the identity names.

        For a supervisor that takes a run from its queue: the run was pinned
        when it was accepted, maybe by an earlier process. The project is read
        again at the identity's commit, under the registry and trusted policy
        of the versions it names; the answer is the pin only when every version
        comes out as the identity recorded it. Raises ``Refused`` otherwise:
        the run was accepted under documents this process does not hold, and
        it is not run under others (``stale_evidence`` is the gate's word for
        that, ``invalid_configuration`` the request's).
        """
        versions = identity.config_versions
        snapshot = self._store.pinned(versions)
        if snapshot is None:
            current = self._store.current
            if (current.registry.version, current.trusted.version) != (
                versions.registry,
                versions.trusted_policy,
            ):
                raise Refused(
                    ErrorCode.INVALID_CONFIGURATION,
                    "the registry or trusted policy the run was accepted under is no longer "
                    "at hand; submit the task again",
                )
            snapshot = current
        workspace = identity.workspace
        try:
            run, _ = self._define(
                snapshot, identity.principal, identity.project, identity.mode, workspace
            )
        except ConfigError as error:
            raise Refused(
                ErrorCode.INVALID_CONFIGURATION,
                "the project's configuration at the pinned revision is refused",
                error.problems,
            ) from None
        if run.versions != versions:
            raise Refused(
                ErrorCode.INVALID_CONFIGURATION,
                "the configuration at hand is not the one the run was accepted under; submit "
                "the task again",
            )
        return run

    def refresh(self, run: RunConfiguration) -> RunConfiguration | None:
        """A run on the machine and under the restrictions of this moment.

        Asked immediately before every dispatch: the first one of a run that
        waited in the queue, every later one and every fallback. A pin that was
        not refreshed answers for the moment it was accepted and for no later one.

        The registry, the versions and the commit stay the run's own. The
        bindings are today's, and so is every restriction the operator has made
        since: ``policy`` is what is left of the accepted policy under today's
        trusted policy (``restricted``), and ``exclusion``, ``qualified``,
        ``may_replace`` and ``paid_fallback`` answer for the pinned registry
        and today's together. One reading of today's documents serves the whole
        refresh.

        A policy that lost something is another policy than the accepted one
        and has a name of its own: the accepted pair and the version that
        restricted it. Everything the run records from here on carries that
        name, and what it recorded before is of another policy: the gate asks
        for the risk to be assessed again (``stale_evidence``).

        ``None`` when the run cannot go on: its pinned versions are no longer at
        hand, or today's documents no longer let its caller select the project,
        the mode or the workspace. That holds whatever the run would use next:
        a provider's key gives access to a billing account, and it is the
        binding and the grant that give this caller the right to use it. A
        login is one person's, so a machine whose bindings now serve somebody
        else does not continue the run of the person before.
        """
        today = self._store.current
        pinned = self._store.pinned(run.versions, today)
        project = run.accepted.project
        policy = restricted(run.accepted, today.trusted)
        if (
            pinned is None
            or policy is None
            or run.mode not in policy.allowed_modes
            or not _admitted(today, run.principal, project)
            or _bound(today, project, run.workspace.root, run.workspace.repository) is None
        ):
            return None
        return replace(run, snapshot=pinned, today=today, policy=policy)

    def policy_named(self, run: RunConfiguration, policy_version: str) -> EffectivePolicy | None:
        """The policy one of the run's records names: what that record was decided under.

        A record names the accepted pair, or the pair and the version of the
        trusted policy that restricted the run. Either is one policy, whatever
        the operator's documents say today, so a decision can be made again
        later from what it names and comes out the same.

        ``None`` when the name is not of this run's pins, or when this process
        never loaded the restricting version, after a restart for instance.
        What a record names is kept with the run by the ledger (TCD-69).
        """
        if accepted_part(policy_version) != run.accepted.version:
            return None
        restricting = restricting_part(policy_version)
        if restricting is None:
            return run.accepted
        trusted = self._store.trusted(restricting)
        policy = None if trusted is None else restricted(run.accepted, trusted)
        return policy if policy is not None and policy.version == policy_version else None

    def decided_on(
        self,
        run: RunConfiguration,
        decision: GateDecision,
        *,
        request: TaskRequest,
        identity: RunIdentity,
        context: TaskContext,
        changed_paths: Iterable[str] = (),
    ) -> GateInputs | None:
        """The inputs one of the run's decisions was made on, put together again.

        A decision names what it was made under and is not in the run's pins:
        the policy by its name, the operator's registry of that moment where it
        had changed, and the models whose login the machine did not have. With
        the run's own records, its commit and the paths its diff changes, that
        is everything the gate reads, so ``gate.decide`` over these inputs
        gives the decision again whatever the operator's documents and the
        machine say today.

        ``None`` when there are no such inputs to give: the decision names a
        policy that is not of this run's pins, this process never loaded a
        version it names (after a restart for instance), or the decision was a
        refusal for inputs that were not the run's (``foreign_inputs``). That
        last one was made on nothing of the run and is complete as recorded;
        the run's own inputs would decide another question.
        The ledger keeps what a decision names with the run (TCD-69).

        Raises ``ValueError`` when the decision is of another run than the
        identity, or the identity of another run than the pin.
        """
        run.check(identity)
        if decision.run_id != identity.run_id:
            raise ValueError("the decision is not of this run")
        if decision.foreign_inputs:
            return None
        policy = self.policy_named(run, decision.policy_version)
        registry = (
            run.snapshot.registry
            if decision.registry_in_force is None
            else self._store.registry(decision.registry_in_force)
        )
        if policy is None or registry is None:
            return None
        then = replace(run, policy=policy)
        inputs = then.gate_inputs(
            request=request, identity=identity, context=context, changed_paths=changed_paths
        )
        return replace(inputs, in_force=registry, unbound=frozenset(decision.unbound))
