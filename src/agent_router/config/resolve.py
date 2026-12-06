"""From an authenticated caller and a request to the configuration a run is pinned to.

The order is the order of trust. Who the caller is and which project they may
select is decided from the operator's documents alone. Only then is the
repository asked what it says about itself, at one commit, and what it says can
only narrow what the operator allowed. Which models may receive the run's data
follows from that, before any model has seen a word of the task, and is asked
again for every model a run falls back to.
"""

from __future__ import annotations

import os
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
    GitDirectory,
    GitError,
    ProjectDefinition,
    blob,
    common_directory,
    git_directory,
    head,
    keep_operator_definition,
    kept_operator_definition,
    read_definition,
    read_operator_definition,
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
    #: Whether the project's documents are the operator's (a workspace bound by a
    #: directory, ADR 0019) rather than the repository's own at the pinned commit.
    operators: bool = False
    #: Where git keeps the checkout's commits (its common git directory, links
    #: resolved, and which directory it was) as the run was accepted: the run's
    #: commits go there and nowhere else. Kept with the run (``REPOSITORY_NOTE``).
    repository: GitDirectory | None = None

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


@dataclass(frozen=True)
class _Bound:
    """How a repository is a workspace of a project here.

    ``under`` is the operator's directory, named by its real path, when the
    repository is bound by one: then the project's documents are the
    operator's, in ``<under>/.agent-router/``. ``common`` is where git keeps the
    checkout's commits, links resolved, and which directory it is.
    """

    repository: str
    common: GitDirectory
    under: str | None = None


def _bound(
    snapshot: Snapshot, project: str, root: str, repository: str | None, revision: str | None
) -> _Bound | None:
    """How a checkout is bound for a project, or ``None``. One rule for pin, restore and refresh.

    ``root`` must still be the top level of a checkout, links resolved: a
    checkout that moved away from it is not the one that was bound. Neither
    the checkout nor the repository its commits are handed to (its common git
    directory: a linked worktree's or a submodule's lies elsewhere) is in the
    router's state directory, whatever binds it. A checkout bound by its path
    is the workspace of that project, which also names the repository it
    belongs to, wherever that is kept. A checkout below a directory of the
    operator's (``under``) is a workspace of that directory's project when its
    repository is kept below the directory too, no project binds the checkout
    by its path, and it does not commit project documents of its own at
    ``revision`` (its HEAD when ``None``): such a repository speaks for itself
    and is a project of its own, bound by its path or not at all. Anything that
    cannot be told is no binding.
    """
    # A state directory not made yet holds no repository; its name still counts, links resolved.
    state = _resolved(snapshot.bindings.state_dir)
    if state is None or not _outside(root, state) or toplevel(root) != root:
        return None
    found = common_directory(root)
    common = None if found is None else git_directory(found)
    if common is None or not _outside(common.path, state):
        return None
    workspaces = [
        workspace
        for binding in snapshot.bindings.projects
        if binding.project == project
        for workspace in binding.workspaces
        if repository in (None, workspace.repository)
    ]
    for workspace in workspaces:
        if workspace.path == root:
            return _Bound(workspace.repository, common)
    if any(w.path == root for b in snapshot.bindings.projects for w in b.workspaces):
        return None
    for workspace in workspaces:
        under = workspace.under
        # Named by its real path: who controls a link's name and the directories above
        # it is not shown by the walk to the directory it leads to.
        if under is None or under == "/" or _real(under) != under:
            continue
        if not (_below(root, under) and _below(common.path, under)):
            continue
        try:
            own = blob(root, revision or head(root), PROJECT_FILE)
        except GitError:
            return None
        return None if own is not None else _Bound(workspace.repository, common, under)
    return None


def _aliased(snapshot: Snapshot, project: str, root: str) -> str | None:
    """A directory the project would bind ``root`` by that is named through a link."""
    for binding in snapshot.bindings.projects:
        for workspace in binding.workspaces if binding.project == project else ():
            if workspace.under is None:
                continue
            real = _real(workspace.under)
            if real is not None and real != workspace.under and _below(root, real):
                return workspace.under
    return None


def _real(path: str) -> str | None:
    """A directory with every link resolved, as a repository's top level is; ``None`` when
    it is not there or cannot be resolved."""
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        return None


def _resolved(path: str) -> str | None:
    """A directory that may not be made yet, with every link resolved.

    The part that is there is resolved strictly; only names missing at its end
    may follow it. A name that cannot be searched, a link that leads nowhere
    yet, a loop or an error of the file system leaves it unknown: ``None``,
    never the spelling as written.
    """
    missing: list[str] = []
    here = os.path.abspath(path)
    while True:
        try:
            real = os.path.realpath(here, strict=True)
        except FileNotFoundError:
            parent, name = os.path.split(here)
            if parent == here or os.path.lexists(here):
                # A link whose target is not there yet: where it leads is not known.
                return None
            missing.append(name)
            here = parent
            continue
        except (OSError, ValueError):
            return None
        return os.path.join(real, *reversed(missing))


def _below(root: str, directory: str) -> bool:
    """Whether a path lies below a directory, the directory itself not."""
    return root.startswith(directory.rstrip("/") + "/")


def _outside(path: str, directory: str) -> bool:
    """Whether a path is neither a directory nor below it."""
    return path != directory and not _below(path, directory)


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
        definition: ProjectDefinition,
        *,
        operators: bool,
    ) -> tuple[RunConfiguration, tuple[Entry, ...]]:
        """A project's documents, narrowed, with the versions they would be recorded under.

        ``definition`` is the project as committed at the workspace's revision,
        or, for a repository bound by a directory (``operators``), the
        operator's documents, the revision then being only where the run
        starts. Raises ``ConfigError``. Nothing is recorded: the versions get
        their meaning only when the request is accepted.
        """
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
            operators=operators,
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

        # 2. The workspace: the repository that really contains the directory, bound as
        #    its commit is (read once: the binding and the pin are of the same commit).
        root = toplevel(cwd)
        try:
            revision = None if root is None else head(root)
        except GitError:
            revision = None
        bound = None if root is None else _bound(snapshot, project, root, repository, revision)
        if root is None or bound is None:
            aliased = None if root is None else _aliased(snapshot, project, root)
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "workspace is not bound to the project"
                + (
                    ""
                    if aliased is None
                    else f": the directory {aliased} is named through a link; bind it by its "
                    "real path"
                ),
            )
        if revision is None:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the workspace has no commit a run can start from",
            )
        workspace = WorkspaceRef(repository=bound.repository, root=root, base_revision=revision)

        # 3. What the repository says about itself at that commit, narrowing only. For
        #    a repository bound by a directory, what the operator says about the project.
        refusal = "the project's configuration at the pinned revision is refused"
        try:
            definition = (
                read_definition(root, revision)
                if bound.under is None
                else read_operator_definition(bound.under, revision)
            )
            run, entries = self._define(
                snapshot,
                principal,
                project,
                mode,
                workspace,
                definition,
                operators=bound.under is not None,
            )
            run = replace(run, repository=bound.common)
        except ConfigError as error:
            raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, error.problems) from None
        if mode not in run.policy.allowed_modes:
            raise Refused(ErrorCode.MODE_NOT_ALLOWED, f"mode '{mode}' is not allowed")

        # 4. The request is accepted. Only now do the project's versions mean this
        #    commit's content, compared again and recorded as one step. The operator's
        #    documents are kept first: a run is restored from them, not from the files.
        if record:
            try:
                if run.operators:
                    keep_operator_definition(snapshot.bindings.state_dir, definition)
                problems = self._store.log.admit(entries, record=True)
            except ConfigError as error:
                problems = list(error.problems)
            if problems:
                raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, tuple(problems))
        return run

    def restore(self, identity: RunIdentity, repository: GitDirectory | None) -> RunConfiguration:
        """The pin of a run the ledger recorded, made again from what the identity names.

        For a supervisor that takes a run from its queue: the run was pinned
        when it was accepted, maybe by an earlier process. The project is read
        again at the identity's commit, under the registry and trusted policy
        of the versions it names; the answer is the pin only when every version
        comes out as the identity recorded it. ``repository`` is where the
        run's commits go as it was accepted, kept with the run
        (``REPOSITORY_NOTE``): the checkout must keep its commits in that very
        directory still, and a run without one is not restored. Raises
        ``Refused`` otherwise:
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
        today = self._store.current
        # The workspace must still be bound today, by the same rule as when it was pinned.
        bound = _bound(
            today, identity.project, workspace.root, workspace.repository, workspace.base_revision
        )
        if bound is None:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the workspace is no longer bound to the project; submit the task again",
            )
        if repository is None or bound.common != repository:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the repository the run's commits go to is not the one it was accepted for"
                + (" (none was kept with it)" if repository is None else "")
                + "; submit the task again",
            )
        # What the run was accepted under was recorded before it was accepted: the digests
        # its versions stood for then. Without them nothing is known of it.
        refusal = "the project's configuration the run was accepted under is refused"
        project = identity.project
        try:
            digests = (
                self._store.log.digest_of(f"{project}:{PROJECT_FILE}", versions.project_config),
                self._store.log.digest_of(f"{project}:{POLICY_FILE}", versions.project_policy),
            )
            config_digest, policy_digest = digests
            if config_digest is None or policy_digest is None:
                raise ConfigError(
                    [Problem(PROJECT_FILE, "version", "not recorded as accepted by this router")]
                )
            # The operator's documents as they were kept when the run was accepted, never
            # the files as they are now; a repository's at the pinned commit.
            definition = (
                read_definition(workspace.root, workspace.base_revision)
                if bound.under is None
                else kept_operator_definition(
                    today.bindings.state_dir,
                    config_digest,
                    policy_digest,
                    workspace.base_revision,
                )
            )
            if (definition.config_digest, definition.policy_digest) != digests:
                raise ConfigError(
                    [Problem(PROJECT_FILE, "version", "not the content the run was accepted under")]
                )
            run, _ = self._define(
                snapshot,
                identity.principal,
                project,
                identity.mode,
                workspace,
                definition,
                operators=bound.under is not None,
            )
            run = replace(run, repository=repository)
        except ConfigError as error:
            raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, error.problems) from None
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
        ):
            return None
        # Bound today by the same rule, with its documents from the same source.
        workspace = run.workspace
        bound = _bound(
            today, project, workspace.root, workspace.repository, workspace.base_revision
        )
        if (
            bound is None
            or (bound.under is not None) != run.operators
            or (run.repository is not None and bound.common != run.repository)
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
