"""From an authenticated caller and a request to the configuration a run is pinned to.

The order is the order of trust. Who the caller is and which project they may
select is decided from the operator's documents alone. Only then is the
repository asked what it says about itself, at one commit, and what it says can
only narrow what the operator allowed. Which models may receive the run's data
follows from that, before any model has seen a word of the task, and is asked
again for every model a run falls back to.

Where no project's documents apply, the operator's default project does, when
the trusted policy names one (ADR 0024): the trusted policy as it is, with the
context sources of that grant and no checks. A checkout no project binds, and
a directory in no repository, which is pinned as a commit of the router's own
(``config.directory``).
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from .. import __version__
from ..basics import RUN_DIRECTORY, home_of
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
    sensitivity_rank,
)
from ..contracts.dispatch import DispatchRefusal, DispatchTerms
from ..contracts.gate import GateInputs
from ..contracts.identity import ConfigVersions, RunIdentity, WorkspaceRef
from ..contracts.lifecycle import Authority, Grant, GrantedWorkspace
from ..contracts.project import (
    CHILD_PROFILES,
    ContextConfig,
    ProjectConfig,
    ProjectPolicy,
    RepositoryDef,
    TrustedPolicy,
)
from ..contracts.registry import ExclusionReason
from ..contracts.result import GateDecision
from ..contracts.task import DataEligibility, ExcludedModel, TaskContext
from ..tools import rules as tool_rules
from . import directory as directories
from .documents import ConfigError, Problem, close, content_digest
from .repository import (
    POLICY_FILE,
    PROJECT_FILE,
    GitDirectory,
    GitError,
    ProjectDefinition,
    blob,
    committed,
    common_directory,
    git_directory,
    head,
    keep_operator_definition,
    kept_operator_definition,
    open_outside_repositories,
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


class _Unmatched(Exception):
    """A project the request named that this installation does not know, and the
    checkout's own documents are not shown to name: answered as any project not available."""


#: The commit of a directory a pin authorized without reading it (``captured``).
_UNREAD = "0" * 40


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
    #: For a directory in no repository, the router's store of its snapshots.
    repository: GitDirectory | None = None
    #: Whether the run is the operator's default project's (ADR 0024): the trusted
    #: policy as it is, made into documents here, or narrowed by the checkout's own.
    default: bool = False
    #: For a default run under a checkout's own documents: the project they name,
    #: which their versions are recorded apart under (``_history``). ``None``: no
    #: documents of its own.
    documents_of: str | None = None
    #: Whether the workspace is a directory in no repository, pinned as a commit
    #: of the router's own. Its edits are made in one step (``one_step``).
    directory: bool = False
    #: Whether the directory was read: a request whose key names a run is authorized
    #: as it is now and answered with that run; it makes none (``Configuration.keep``).
    captured: bool = True
    #: The versions of a checkout's own documents that ``Configuration.keep`` records
    #: once the run is accepted.
    entries: tuple[Entry, ...] = ()

    @property
    def one_step(self) -> bool:
        """Whether a plan that changes files must be one writer and nothing else but its
        review: so in a directory in no repository, which has no history to bring the
        work of several writers together in (ADR 0024). Text answers are not bound."""
        return self.directory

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
            tools=self.tools(),
        )

    def tools(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """By child profile, the tools a dispatch of it is given (ADR 0026), by their canonical
        names: none without a source of the person's bound for the profile, and none when the
        project's ceiling is below what the sources hold. A dispatch's size counts what it is
        handed of them (ADR 0029); the run's desk gives it no more (``Executor._desk``)."""
        policy = self.policy
        if sensitivity_rank(policy.source_sensitivity) > sensitivity_rank(policy.max_sensitivity):
            return ()
        rules = tool_rules.in_force(
            self.snapshot.trusted, self.today.trusted if self.today is not None else None
        )
        endpoints = self.snapshot.bindings.endpoints
        given: list[tuple[str, tuple[str, ...]]] = []
        for profile in CHILD_PROFILES:
            if not any(one.through_router and profile in one.profiles for one in endpoints):
                continue
            names = tuple(sorted(tool_rules.granted(rules, policy, profile, through=True)))
            if names:
                given.append((profile, names))
        return tuple(given)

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
            self.documents_of,
            self.workspace,
            self.versions,
        )
        if of_this_pin != (
            identity.principal,
            identity.mode,
            identity.project,
            identity.documents_of,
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
            documents_of=self.documents_of,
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
#: The same for a request that named no project, in words that say where to look.
_NOTHING_HERE = (
    f"this directory is in no project that is set up for routing (no {PROJECT_FILE} here or "
    "above), and the default project is not available to this caller"
)


#: For a request that named no project, from a caller no project is granted to here.
_NONE_AVAILABLE = "no project is available to this caller"


def _eligible(snapshot: Snapshot, principal: Principal) -> bool:
    """Whether the operator's documents let this caller select some project on this machine,
    a bound one or the default: asked before a request that names none is looked at."""
    return _default_admitted(snapshot, principal) is not None or any(
        _admitted(snapshot, principal, grant.project) for grant in snapshot.trusted.grants
    )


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
    # Nor does either hold the program that reads the router's ``vault:`` credentials
    # (ADR 0027), whatever binds it: a run that changed it would decide what the router
    # runs to read them, with the router's login to its store.
    program = _program_places(snapshot)
    if program is None or not (_apart(root, program) and _apart(common.path, program)):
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
    # As the kernel reads it: links first, then each ``..`` from where they led. A
    # spelling made shorter by its text alone (``os.path.abspath``) can be another file.
    here = path if os.path.isabs(path) else os.path.join(os.getcwd(), path)
    while True:
        try:
            real = os.path.realpath(here, strict=True)
        except FileNotFoundError:
            parent, name = os.path.split(here)
            if parent == here or os.path.lexists(here) or name in ("", ".", ".."):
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


# --- the default project (ADR 0024) ------------------------------------------------------------

#: The repository a workspace of the default project is bound as.
DEFAULT_REPOSITORY = "workspace"
#: The version of the default project's two documents. They are made of the trusted
#: policy, whose own version names their content, and are recorded in no version log.
DEFAULT_VERSION = "default"
#: The review rule of a run without project documents: from which risk level an
#: independent review is required. ``None`` is the trusted policy's ``review_from``,
#: as for a project that does not narrow it, which is how runs are reviewed today.
#: It stays ``None`` (TCD-87): whether a split plan is reviewed is decided from the plan
#: (``routing.planning``), not by a risk level.
DEFAULT_REVIEW_FROM: RiskLevel | None = None


def default_definition(trusted: TrustedPolicy, revision: str) -> ProjectDefinition:
    """The documents of the default project: the trusted policy as it is, made into a project.

    Every model the registry and the trusted policy allow, the default grant's
    context sources, no checks, the trusted budget and limits, and the review
    rule of ``DEFAULT_REVIEW_FROM``. A function of the trusted policy alone, so
    its version names this content. Raises ``ValueError`` when the policy names
    no default project.
    """
    project = trusted.default_project
    grant = next((g for g in trusted.grants if g.project == project), None)
    if project is None or grant is None:
        raise ValueError("the trusted policy names no default project")
    config = ProjectConfig(
        contract_version="1",
        project=project,
        version=DEFAULT_VERSION,
        # No branch of its own: nothing is pushed, and nothing reads it.
        repositories=(RepositoryDef(id=DEFAULT_REPOSITORY, default_branch="HEAD"),),
        context=ContextConfig(
            jira_projects=grant.jira_projects, openviking_roots=grant.openviking_roots
        ),
    )
    policy = ProjectPolicy(
        contract_version="1",
        project=project,
        version=DEFAULT_VERSION,
        review_from=DEFAULT_REVIEW_FROM,
    )
    return ProjectDefinition(
        revision=revision,
        config=config,
        policy=policy,
        config_digest=content_digest(config),
        policy_digest=content_digest(policy),
    )


def _default_admitted(snapshot: Snapshot, principal: Principal) -> str | None:
    """The default project, when the operator's documents let this caller route in it."""
    trusted, bindings = snapshot.trusted, snapshot.bindings
    project = trusted.default_project
    grant = next((g for g in trusted.grants if g.project == project), None)
    admitted = (
        principal.tenant == trusted.tenant
        and any(
            (identity.principal, identity.tenant) == (principal.id, principal.tenant)
            for identity in bindings.identities
        )
        and grant is not None
        and principal.id in grant.principals
    )
    return project if admitted else None


#: The scheme of a credential reference to a file (``config.credentials``).
_FILE_SCHEME = "file:"


def _credential_files(snapshot: Snapshot) -> list[str]:
    """Every file the operator's documents name a credential by, as written: as the loader
    opens it (``credentials.resolve``)."""
    bindings = snapshot.bindings
    references = [identity.credential for identity in bindings.identities]
    references += [endpoint.credential for endpoint in bindings.endpoints]
    references += [account.credential for account in bindings.accounts]
    references += [model.auth.credential for model in snapshot.registry.models]
    return [
        reference[len(_FILE_SCHEME) :]
        for reference in references
        if reference is not None and reference.startswith(_FILE_SCHEME)
    ]


#: Links followed to reach one place, at most, as the kernel follows them.
_LINKS = 40


def _links_on(path: str) -> list[str] | None:
    """Every link the kernel follows to reach a path, each where it lies itself (the
    directory it is in resolved). A snapshot keeps a link as a link, and a run that
    follows it reaches the place. ``None`` when that cannot be told."""
    found: list[str] = []
    here = "/"
    given = path if os.path.isabs(path) else os.path.join(os.getcwd(), path)
    pending = given.split("/")
    while pending:
        name = pending.pop(0)
        if name in ("", "."):
            continue
        if name == "..":
            here = os.path.dirname(here)
            continue
        candidate = os.path.join(here, name)
        try:
            status = os.lstat(candidate)
        except FileNotFoundError:
            return found  # nothing below a missing name is followed
        except OSError:
            return None
        if not stat.S_ISLNK(status.st_mode):
            here = candidate
            continue
        if len(found) == _LINKS:
            return None
        found.append(candidate)
        try:
            target = os.readlink(candidate)
        except OSError:
            return None
        if target.startswith("/"):
            here = "/"
        pending = target.split("/") + pending
    return found


def _private_groups(snapshot: Snapshot) -> bool:
    """Whether the operator said a group of the router's user's own is that user on the way to
    a directory (``LocalBindings.private_groups``, ADR 0024): never a project's word."""
    return snapshot.bindings.private_groups is True


def _vault_program(snapshot: Snapshot) -> list[str]:
    """The program that reads the router's ``vault:`` credentials, as written (ADR 0027)."""
    vault = snapshot.bindings.vault
    return [] if vault is None else [vault.program]


def _program_places(snapshot: Snapshot) -> list[str] | None:
    """The vault program with its links resolved, and every link on the way to it, where
    the link lies. ``None`` when that cannot be told."""
    found: list[str] = []
    for place in _vault_program(snapshot):
        resolved, links = _resolved(place), _links_on(place)
        if resolved is None or links is None:
            return None
        found += [resolved, *links]
    return found


def _guarded(snapshot: Snapshot) -> frozenset[tuple[int, int]]:
    """The credential files that are there, and the vault program, by device and inode: a
    snapshot never holds one, by any name (a hard link has no path to compare)."""
    found = set()
    for path in _credential_files(snapshot) + _vault_program(snapshot):
        try:
            status = os.stat(path)
        except (OSError, ValueError):
            continue
        if stat.S_ISREG(status.st_mode):
            found.add((status.st_dev, status.st_ino))
    return frozenset(found)


def _places(snapshot: Snapshot, config_dir: str) -> list[str]:
    """The router's own places, as written (``_protected``)."""
    bindings = snapshot.bindings
    places = [config_dir, bindings.state_dir, os.path.join(home_of(os.environ), RUN_DIRECTORY)]
    places += [account.home for account in bindings.accounts if account.home is not None]
    places += [endpoint.cwd for endpoint in bindings.endpoints if endpoint.cwd is not None]
    # The program that reads its ``vault:`` credentials (ADR 0027): a run that could change it
    # would decide what the router runs to read them.
    places += _vault_program(snapshot)
    return places + _credential_files(snapshot)


def _protected(snapshot: Snapshot, config_dir: str) -> tuple[str, ...] | None:
    """The router's own places, links resolved: where the default has no workspace.

    Its configuration and state directories, the login homes of its accounts,
    the directories its endpoints start in, every file a credential is read
    from and the directory of its sockets and of the hook's notes; each as the
    kernel resolves it, and every link on the way to one, where the link lies
    (a snapshot keeps a link as a link). A run's work comes back to its
    workspace, and a workspace that holds one of these would bring it to the
    router's own authority or give its secrets to a model. ``None`` when one
    cannot be resolved: then nothing is known to be clear of it.
    """
    found: list[str] = []
    for place in _places(snapshot, config_dir):
        resolved, links = _resolved(place), _links_on(place)
        if resolved is None or links is None:
            return None
        found += [resolved, *links]
    return tuple(found)


def _apart(path: str, places: Iterable[str]) -> bool:
    """Whether a path neither is, nor lies in, nor holds any of the places."""
    return all(_outside(path, place) and not _below(place, path) for place in places)


def _spelled(directories: Iterable[str]) -> list[str]:
    """Each directory as written and with its links resolved, where it can be."""
    return [
        spelled
        for directory in directories
        for spelled in {directory, _real(directory) or directory}
    ]


def _bound_repositories(workspaces: Iterable[str]) -> list[str]:
    """Where the checkouts bound by their path keep their commits: their common git
    directories, links resolved. A bound path with no repository there has none."""
    found = []
    for path in workspaces:
        top = toplevel(path)
        common = None if top is None else common_directory(top)
        if common is not None:
            found.append(_real(common) or common)
    return found


@dataclass(frozen=True)
class _Default:
    """How a workspace is the default project's: the checkout's top level and where git keeps
    its commits, or a directory in no repository (whose store is the router's). ``own``:
    the checkout commits project documents of its own, which narrow the default (P)."""

    root: str
    common: GitDirectory | None
    directory: bool
    own: bool = False


def _defaulted(
    snapshot: Snapshot, config_dir: str, where: str, revision: str | None
) -> _Default | str:
    """How a workspace is the default project's, or why it is not. One rule for pin, restore
    and refresh.

    ``where`` is the request's directory when a run is pinned, and the pinned
    root afterwards. The default never replaces a project, nor takes what a
    project's binding holds: nothing that is, lies in or holds a directory a
    project is bound by (as a path or ``under``), and no checkout that keeps its
    commits in the repository of a checkout bound by its path, or in or below
    an ``under`` directory. Neither is anything that is, lies in or holds one of
    the router's own places (``_protected``). A directory in no repository is
    the default's when the walk of the operator's documents shows it to be in
    no repository (``open_outside_repositories``): that git does not answer is
    no such showing. A checkout that commits project documents at ``revision``
    (its ``HEAD`` when ``None``) is the default's with them (``own``): they
    narrow it. What cannot be told is no workspace.
    """
    protected = _protected(snapshot, config_dir)
    if protected is None:
        return "the router's own directories cannot be resolved"
    workspaces = [w for binding in snapshot.bindings.projects for w in binding.workspaces]
    unders = [w.under for w in workspaces if w.under is not None]
    paths = [w.path for w in workspaces if w.path is not None]
    bound = _spelled([*unders, *paths])
    top = toplevel(where)
    if top is None:
        real = _real(where)
        if real is None or real == "/":
            return "the directory cannot be resolved"
        if not _apart(real, protected):
            return "the directory is, holds or lies in one of the router's own directories"
        if not _apart(real, bound):
            return "the directory is, holds or lies in a directory a project is bound by"
        if not _apart(real, _bound_repositories(paths)):
            return (
                "the directory is, holds or lies in the repository of a workspace bound to a "
                "project"
            )
        try:
            close(open_outside_repositories(real, private_groups=_private_groups(snapshot)))
        except ValueError as why:
            return f"the directory is not shown to be in no repository: {why}"
        return _Default(real, None, directory=True)
    found = common_directory(top)
    common = None if found is None else git_directory(found)
    if common is None:
        return "the repository the checkout keeps its commits in cannot be found"
    if not (_apart(top, protected) and _apart(common.path, protected)):
        return "the checkout is, holds or lies in one of the router's own directories"
    if _covered(top, paths):
        return "the checkout is, or lies in, a workspace bound to a project; name the project"
    if not _apart(top, bound) or _covered(common.path, unders):
        return "the checkout is, holds or lies in a directory a project is bound by"
    if not _apart(common.path, _bound_repositories(paths)):
        return "the checkout keeps its commits in the repository of a workspace bound to a project"
    try:
        start = revision or head(top)
        # Anything committed at either name is documents of its own: a directory or a link
        # there is refused as documents, never taken for none.
        own = any(committed(top, start, name) for name in (PROJECT_FILE, POLICY_FILE))
    except GitError:
        return "the checkout's commit cannot be read"
    return _Default(top, common, directory=False, own=own)


def _covered(path: str, directories: Iterable[str]) -> bool:
    """Whether a path is one of the directories or lies below one, by spelling or real path."""
    return any(not _outside(path, spelled) for spelled in _spelled(directories))


def _granted_elsewhere(snapshot: Snapshot, named: str) -> bool:
    """Whether a checkout's own documents name a project this installation grants, other
    than the default: their terms are that grant's, which may be narrower."""
    trusted = snapshot.trusted
    return named != trusted.default_project and any(
        grant.project == named for grant in trusted.grants
    )


def _named(version: str, digest: str) -> str:
    """A version of a checkout's own document as the default's runs name it: its version
    and its content. Any checkout may write any version; under the one default grant only
    the content tells two documents apart, in every record that names them (``Version``:
    at most 64 characters; the content's part is 80 bits of its digest)."""
    return f"{version[:43]}+{digest.removeprefix('sha256:')[:20]}"


def _both(config_digest: str, policy_digest: str) -> str:
    """One digest of the two documents: the policy a run is held to is made of both (the
    configuration's context sources among them), so its name says both."""
    joined = f"{config_digest}\n{policy_digest}".encode()
    return hashlib.sha256(joined).hexdigest()


def _as_default(definition: ProjectDefinition, project: str) -> ProjectDefinition:
    """A checkout's own documents, made the default project's: of that project, and of
    versions named by their content too (``_named``). Their digests stay those of the
    documents as committed."""
    return replace(
        definition,
        config=definition.config.model_copy(
            update={
                "project": project,
                "version": _named(definition.config.version, definition.config_digest),
            }
        ),
        policy=definition.policy.model_copy(
            update={
                "project": project,
                "version": _named(
                    definition.policy.version,
                    _both(definition.config_digest, definition.policy_digest),
                ),
            }
        ),
    )


def _history(project: str, named: str) -> str:
    """Where the version log keeps the versions of a checkout's own documents: apart from
    any project of the operator's, under the default project that ran them."""
    return f"{project}/{named}"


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

    def hidden(self) -> tuple[Path, ...]:
        """The router's own places of this moment, links resolved: hidden from every sandboxed
        child wherever it would see one, in the system every sandbox shows (``exposed``) or
        in a place it is given, a server's Python included (``Sandbox.masks``). A run reads
        no credential of the router's there, whichever its workspace is (ADR 0024, ADR
        0026)."""
        found = []
        for place in _places(self._store.current, os.fspath(self._store.directory)):
            real = _resolved(place)
            if real is not None:
                found.append(Path(real))
        return tuple(found)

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
        default: bool = False,
        documents_of: str | None = None,
    ) -> tuple[RunConfiguration, tuple[Entry, ...]]:
        """A project's documents, narrowed, with the versions they would be recorded under.

        ``definition`` is the project as committed at the workspace's revision,
        or, for a repository bound by a directory (``operators``), the
        operator's documents, the revision then being only where the run
        starts. For the default project (``default``) it is the default's
        documents, made of the trusted policy, whose version names them: they
        have no entries of their own; or, with ``documents_of``, a checkout's
        own documents made the default's (``_as_default``), recorded apart
        (``_history``). Raises ``ConfigError``. Nothing is recorded: the
        versions get their meaning only when the request is accepted.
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
        logged = project if documents_of is None else _history(project, documents_of)
        entries: tuple[Entry, ...] = (
            ()
            if default and documents_of is None
            else (
                (f"{logged}:{PROJECT_FILE}", definition.config.version, definition.config_digest),
                (f"{logged}:{POLICY_FILE}", definition.policy.version, definition.policy_digest),
            )
        )
        problems = self._store.log.admit(entries, record=False) if entries else []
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
            default=default,
            documents_of=documents_of,
        )
        return run, entries

    def pin(
        self, principal: Principal, request: TaskRequest, *, capture: bool = True
    ) -> RunConfiguration:
        """Authorize a request and fix what its run will be judged by.

        Raises ``Refused``. Nothing of the task has been read by then: the request
        text is not looked at, no context is loaded and no model is chosen.
        Without ``capture`` a directory is authorized and not read: for a request
        whose key already names a run, which is answered with that run
        (``RunConfiguration.captured``).
        """
        return self.authorize(
            principal,
            project=request.project,
            mode=request.mode,
            cwd=request.workspace.cwd,
            repository=request.workspace.repository,
            capture=capture,
        )

    def authorize(
        self,
        principal: Principal,
        *,
        project: str | None,
        mode: Mode,
        cwd: str,
        repository: str | None = None,
        record: bool = True,
        capture: bool = True,
    ) -> RunConfiguration:
        """``pin`` for the four things of a request that authorization reads.

        Without ``project`` the project is the one a binding of the workspace
        names, or the operator's default where none does (ADR 0024). Without
        ``record`` the answer is the same and the project's versions are only
        compared, not given their meaning, and a directory's snapshot is made
        in a store of its own that is removed: for showing what a run would be.
        """
        snapshot = self._store.current
        default = snapshot.trusted.default_project
        named = project is not None

        # 1. The caller, against the operator's documents, before anything of the directory
        #    is looked at. One answer for every way of not being allowed, so the answer does
        #    not list what exists. A request that names no project is looked at only for a
        #    caller some project is granted to here.
        asked = None
        if project is None:
            if not _eligible(snapshot, principal):
                raise Refused(ErrorCode.PROJECT_NOT_AUTHORIZED, _NONE_AVAILABLE)
        elif project == default:
            if _default_admitted(snapshot, principal) is None:
                raise Refused(ErrorCode.PROJECT_NOT_AUTHORIZED, _NOT_AVAILABLE)
        elif not _admitted(snapshot, principal, project):
            # A project this installation does not know may be what a checkout's own
            # documents name: they narrow the default, for a caller it is granted to.
            known = any(grant.project == project for grant in snapshot.trusted.grants)
            if known or _default_admitted(snapshot, principal) is None:
                raise Refused(ErrorCode.PROJECT_NOT_AUTHORIZED, _NOT_AVAILABLE)
            asked = project
        # A name this installation does not know is answered as any name not available,
        # whatever else is wrong, until the checkout's own documents are shown to name it.
        if asked is None and mode not in snapshot.trusted.allowed_modes:
            raise Refused(ErrorCode.MODE_NOT_ALLOWED, f"mode '{mode}' is not allowed")

        # The repository that really contains the directory, at its commit (read once: the
        # binding and the pin are of the same commit).
        root = toplevel(cwd)
        try:
            revision = None if root is None else head(root)
        except GitError:
            revision = None
        if project is None:
            project = self._selected(snapshot, root, repository, revision)
        if asked is not None or project is None or project == default:
            unavailable = _NOT_AVAILABLE if named else _NOTHING_HERE
            try:
                return self._default(
                    snapshot,
                    principal,
                    mode,
                    cwd,
                    repository,
                    revision,
                    record=record,
                    capture=capture,
                    unavailable=unavailable,
                    asked=asked,
                )
            except _Unmatched:
                raise Refused(ErrorCode.PROJECT_NOT_AUTHORIZED, _NOT_AVAILABLE) from None
        # A workspace a project binds stays that project's, whoever asks: the default
        # does not take it for a caller the project is not granted to.
        if not _admitted(snapshot, principal, project):
            raise Refused(ErrorCode.PROJECT_NOT_AUTHORIZED, _NOT_AVAILABLE)

        # 2. The workspace, bound as its commit is.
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
                else read_operator_definition(
                    bound.under, revision, private_groups=_private_groups(snapshot)
                )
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

        # 4. The versions were compared (``_define``). They are given their meaning, and the
        #    operator's documents kept, only for a run that is made (``keep``): a replay, a
        #    refusal or a preview gives no version a meaning.
        return replace(run, captured=capture, entries=entries)

    def _selected(
        self, snapshot: Snapshot, root: str | None, repository: str | None, revision: str | None
    ) -> str | None:
        """The project a binding of the checkout names, for a request that named none.

        ``None`` when no project binds it: the default's, if there is one. More
        than one is a question only the person can answer.
        """
        if root is None:
            return None
        projects = sorted({binding.project for binding in snapshot.bindings.projects})
        found = [p for p in projects if _bound(snapshot, p, root, repository, revision)]
        if len(found) > 1:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "more than one project binds this workspace; name the project",
            )
        return found[0] if found else None

    def _default(
        self,
        snapshot: Snapshot,
        principal: Principal,
        mode: Mode,
        cwd: str,
        repository: str | None,
        revision: str | None,
        *,
        record: bool,
        capture: bool = True,
        unavailable: str = _NOT_AVAILABLE,
        asked: str | None = None,
    ) -> RunConfiguration:
        """``authorize`` for the operator's default project (ADR 0024).

        ``asked`` is a project the request named that this installation does
        not know: only a checkout whose own documents name it is routed, under
        the default. Until they are shown to, every refusal is ``_Unmatched``:
        the answer any project not available gets, so the answer does not tell
        a name granted to somebody else from one nobody has.

        The caller must be granted it. The workspace is a checkout no project
        binds, pinned at its ``HEAD``, or a directory in no repository, pinned
        as a commit of the router's own store (with ``record``, in the state
        directory; without, in a store of its own that is removed; without
        ``capture``, not read at all: a request answered with the run its key
        names). Its documents are the trusted policy's, made by
        ``default_definition``, and nothing is recorded in the version log; or
        the checkout's own, which narrow the default (``_own_terms``). A
        directory's snapshot, and a checkout's own versions, are kept only once
        a run is accepted on them (``keep``).
        """
        project = _default_admitted(snapshot, principal)
        if project is None:
            raise Refused(ErrorCode.PROJECT_NOT_AUTHORIZED, unavailable)
        config_dir = os.fspath(self._store.directory)
        place = _defaulted(snapshot, config_dir, cwd, revision)
        if asked is not None and (isinstance(place, str) or not place.own):
            raise _Unmatched
        if isinstance(place, str):
            raise Refused(ErrorCode.WORKSPACE_NOT_AUTHORIZED, place)
        if not place.own and repository not in (None, DEFAULT_REPOSITORY):
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                f"the default project's workspace is the repository '{DEFAULT_REPOSITORY}'",
            )
        common = place.common
        if place.directory:
            guarded = _guarded(snapshot)
            try:
                if not capture:
                    # Authorized as it is now, not read: the run the key names keeps its own.
                    store = directories.open_store(snapshot.bindings.state_dir, make=False)
                    revision = _UNREAD
                elif record:
                    store = directories.open_store(snapshot.bindings.state_dir, make=True)
                    revision = directories.pin(
                        place.root, store, guarded, private_groups=_private_groups(snapshot)
                    )
                else:
                    with directories.scratch_store() as store:
                        revision = directories.pin(
                            place.root, store, guarded, private_groups=_private_groups(snapshot)
                        )
            except directories.DirectoryError as why:
                raise Refused(ErrorCode.WORKSPACE_NOT_AUTHORIZED, str(why)) from None
            if capture and _guarded(snapshot) != guarded:
                # A credential replaced while the directory was read: what was read was held
                # to the files that were there before, not to the one there now.
                raise Refused(
                    ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                    "a file the router reads a credential from or with changed while the "
                    "directory was read; ask again",
                )
            common = store
        if revision is None or common is None:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the workspace has no commit a run can start from",
            )
        if place.own:
            run, entries = self._own_terms(
                snapshot, principal, project, mode, place.root, repository, revision, asked
            )
        else:
            workspace = WorkspaceRef(
                repository=DEFAULT_REPOSITORY, root=place.root, base_revision=revision
            )
            try:
                run, entries = self._define(
                    snapshot,
                    principal,
                    project,
                    mode,
                    workspace,
                    default_definition(snapshot.trusted, revision),
                    operators=False,
                    default=True,
                )
            except ConfigError as error:
                raise Refused(
                    ErrorCode.INVALID_CONFIGURATION,
                    "the default project's terms are refused",
                    error.problems,
                ) from None
        if mode not in run.policy.allowed_modes:
            raise Refused(ErrorCode.MODE_NOT_ALLOWED, f"mode '{mode}' is not allowed")
        return replace(
            run,
            repository=common,
            directory=place.directory,
            captured=capture,
            entries=entries,
        )

    def _record(self, entries: tuple[Entry, ...], refusal: str) -> None:
        """Give a project's versions their meaning: the request is accepted."""
        try:
            problems = self._store.log.admit(entries, record=True)
        except ConfigError as error:
            problems = list(error.problems)
        if problems:
            raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, tuple(problems))

    def _own_terms(
        self,
        snapshot: Snapshot,
        principal: Principal,
        project: str,
        mode: Mode,
        root: str,
        repository: str | None,
        revision: str,
        asked: str | None,
    ) -> tuple[RunConfiguration, tuple[Entry, ...]]:
        """The default's terms narrowed by a checkout's own documents at ``revision`` (ADR 0024).

        Documents that cannot be read or do not validate are refused, never
        passed over. Documents that name a project this installation grants on
        its own are refused: that grant's terms are the checkout's, and they may
        be narrower than the default's. Documents that name the default project
        or one this installation does not know narrow the default's grant,
        which they cannot widen; their versions are named by their content too
        (``_named``) and kept apart (``_history``). They define the one
        repository the checkout is: which of several it is, only a binding
        says, and the request's word would choose its required checks. With
        ``asked``, documents that are not shown to name it are ``_Unmatched``.
        """
        refusal = "the checkout's own project documents are refused"
        try:
            definition = read_definition(root, revision)
        except ConfigError as error:
            if asked is not None:
                raise _Unmatched from None
            raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, error.problems) from None
        named = definition.config.project
        if asked is not None and named != asked:
            raise _Unmatched
        problems = []
        if definition.policy.project != named:
            problems.append(
                Problem(POLICY_FILE, "project", "names another project than the configuration")
            )
        problems += [
            Problem(document, "version", f"'{DEFAULT_VERSION}' names the default project's terms")
            for document, version in (
                (PROJECT_FILE, definition.config.version),
                (POLICY_FILE, definition.policy.version),
            )
            if version == DEFAULT_VERSION
        ]
        if problems:
            raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, tuple(problems))
        if _granted_elsewhere(snapshot, named):
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the checkout's project documents name a project this installation grants "
                "on its own; bind the checkout to that project",
            )
        defined = [entry.id for entry in definition.config.repositories]
        if len(defined) != 1:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the checkout's project documents define more than one repository; which one "
                "the checkout is, a binding of the operator's says",
            )
        chosen = repository or defined[0]
        workspace = WorkspaceRef(repository=chosen, root=root, base_revision=revision)
        try:
            return self._define(
                snapshot,
                principal,
                project,
                mode,
                workspace,
                _as_default(definition, project),
                operators=False,
                default=True,
                documents_of=named,
            )
        except ConfigError as error:
            raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, error.problems) from None

    def keep(self, run: RunConfiguration) -> None:
        """Keep what a run was pinned to once it is accepted: the operator's documents of a
        project bound by a directory, the project's versions (compared again and recorded as
        one step) and a directory's snapshot.

        Asked in the step that records the run, so a request that is answered
        with an earlier run, or refused, keeps nothing, and what this raises
        makes no run. A pin that did not read its directory (``captured``)
        makes none either: its key named a run that is gone. Raises
        ``Refused``.
        """
        if not run.captured:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the run this request's key named is no longer there; submit the task again",
            )
        refusal = (
            "the project's configuration at the pinned revision is refused"
            if run.documents_of is None
            else "the checkout's own project documents are refused"
        )
        if run.operators:
            # Kept first: a run is restored from them, not from the files.
            try:
                keep_operator_definition(run.snapshot.bindings.state_dir, run.definition)
            except ConfigError as error:
                raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, error.problems) from None
        if run.entries:
            self._record(run.entries, refusal)
        if not run.directory or run.repository is None:
            return
        try:
            directories.keep(run.repository, run.workspace.base_revision)
        except directories.DirectoryError as why:
            raise Refused(ErrorCode.WORKSPACE_NOT_AUTHORIZED, str(why)) from None

    def _default_today(
        self, today: Snapshot, workspace: WorkspaceRef, directory: bool
    ) -> tuple[GitDirectory, bool] | str:
        """Where a default run's commits go today, by the rule it was pinned by, and whether
        the checkout has documents of its own, or why the workspace is not the default's any
        more. For restore and refresh alike."""
        place = _defaulted(
            today, os.fspath(self._store.directory), workspace.root, workspace.base_revision
        )
        if isinstance(place, str):
            return place
        if place.root != workspace.root or place.directory != directory:
            return "the workspace is not the one the run was accepted for"
        if not place.directory:
            if place.common is None:
                return "the repository the checkout keeps its commits in is gone"
            return place.common, place.own
        try:
            store = directories.open_store(today.bindings.state_dir, make=False)
        except directories.DirectoryError as why:
            return str(why)
        if not directories.holds(store, workspace.base_revision):
            return "the directory's snapshot is no longer kept"
        return store, False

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
        if identity.project == snapshot.trusted.default_project:
            return self._restore_default(identity, snapshot, today, repository)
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

    def _restore_default(
        self,
        identity: RunIdentity,
        snapshot: Snapshot,
        today: Snapshot,
        repository: GitDirectory | None,
    ) -> RunConfiguration:
        """``restore`` for a run of the default project: the same rule for its workspace,
        today, and its documents made again of the trusted policy it was accepted under, or
        read again at its commit and compared with what was recorded."""
        versions, workspace = identity.config_versions, identity.workspace
        # A directory has no top level of its own; a checkout is its own.
        directory = toplevel(workspace.root) is None
        found = self._default_today(today, workspace, directory)
        if isinstance(found, str):
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                f"the workspace is no longer the default project's ({found}); submit the "
                "task again",
            )
        where, own = found
        if repository is None or where != repository:
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the repository the run's commits go to is not the one it was accepted for"
                + (" (none was kept with it)" if repository is None else "")
                + "; submit the task again",
            )
        if own:
            run = self._restore_own(identity, snapshot, today)
        else:
            try:
                run, _ = self._define(
                    snapshot,
                    identity.principal,
                    identity.project,
                    identity.mode,
                    workspace,
                    default_definition(snapshot.trusted, workspace.base_revision),
                    operators=False,
                    default=True,
                )
            except ConfigError as error:
                raise Refused(
                    ErrorCode.INVALID_CONFIGURATION,
                    "the default project's terms are refused",
                    error.problems,
                ) from None
        if run.versions != versions:
            raise Refused(
                ErrorCode.INVALID_CONFIGURATION,
                "the configuration at hand is not the one the run was accepted under; submit "
                "the task again",
            )
        return replace(run, repository=repository, directory=directory)

    def _restore_own(
        self, identity: RunIdentity, snapshot: Snapshot, today: Snapshot
    ) -> RunConfiguration:
        """A default run's terms under its checkout's own documents, read again at its commit:
        recorded as accepted, and still of no project granted on its own today."""
        versions, workspace = identity.config_versions, identity.workspace
        refusal = "the project's configuration the run was accepted under is refused"
        try:
            definition = read_definition(workspace.root, workspace.base_revision)
            named = definition.config.project
            logged = _history(identity.project, named)
            digests = (
                self._store.log.digest_of(f"{logged}:{PROJECT_FILE}", versions.project_config),
                self._store.log.digest_of(f"{logged}:{POLICY_FILE}", versions.project_policy),
            )
            if (definition.config_digest, definition.policy_digest) != digests:
                raise ConfigError(
                    [Problem(PROJECT_FILE, "version", "not the content the run was accepted under")]
                )
        except ConfigError as error:
            raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, error.problems) from None
        if identity.documents_of != named:
            raise Refused(
                ErrorCode.INVALID_CONFIGURATION,
                "the checkout's project documents are not the ones the run was accepted under; "
                "submit the task again",
            )
        if _granted_elsewhere(today, named):
            raise Refused(
                ErrorCode.WORKSPACE_NOT_AUTHORIZED,
                "the checkout's project documents now name a project this installation grants "
                "on its own; submit the task again",
            )
        try:
            run, _ = self._define(
                snapshot,
                identity.principal,
                identity.project,
                identity.mode,
                workspace,
                _as_default(definition, identity.project),
                operators=False,
                default=True,
                documents_of=named,
            )
        except ConfigError as error:
            raise Refused(ErrorCode.INVALID_CONFIGURATION, refusal, error.problems) from None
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
        if pinned is None or policy is None or run.mode not in policy.allowed_modes:
            return None
        if run.default:
            # Still the default today, for this caller, with the workspace the default's.
            if _default_admitted(today, run.principal) != project:
                return None
            found = self._default_today(today, run.workspace, run.directory)
            if isinstance(found, str) or found != (run.repository, run.documents_of is not None):
                return None
            if run.documents_of is not None and _granted_elsewhere(today, run.documents_of):
                return None
            return replace(run, snapshot=pinned, today=today, policy=policy)
        if not _admitted(today, run.principal, project):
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
