"""Portable project configuration, policy layers and machine-local bindings.

Three documents with three owners:

* ``ProjectConfig`` and ``ProjectPolicy`` live in the repository and are portable:
  no paths, endpoints or secrets.
* ``TrustedPolicy`` belongs to the operator of an installation and is the
  permission ceiling for a tenant.
* ``LocalBindings`` belongs to the machine: workspace paths, endpoints and
  references to credentials held elsewhere.

A project policy and a project configuration can only narrow the trusted policy;
see ``effective_policy``.
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, ClassVar, Literal, Self
from urllib.parse import urlsplit

from pydantic import ConfigDict, Field, StringConstraints, model_validator

from .base import (
    CheckKind,
    Contract,
    CredentialRef,
    Mode,
    RiskLevel,
    Sensitivity,
    ShortText,
    Slug,
    Usd,
    Version,
    VersionedContract,
    absent,
    glob_matches,
    is_canonical_path,
    is_relative_glob,
    risk_rank,
    sensitivity_rank,
    unique,
)
from .identity import MAX_LINEAGE_DEPTH
from .tools import (
    RESERVED_SERVER,
    ArgumentName,
    CanonicalToolName,
    Effect,
    ServerName,
    ToolRule,
    classified_once,
)

GitRemote = Annotated[
    str,
    StringConstraints(pattern=r"^(https://[^\s@]+|ssh://git@[^\s@]+|git@[^\s@:]+:[^\s@]+)$"),
]
#: Every Jira project, or every OpenViking root: what the person's own session reads. An
#: explicit entry of a list, alone in it (ADR 0026). An explicit list keeps narrowing.
EVERY = "*"
JiraProject = Annotated[str, StringConstraints(pattern=r"^([A-Z][A-Z0-9]{1,15}|\*)$")]
VikingRoot = Annotated[str, StringConstraints(pattern=r"^(viking://[^\s?#]+|\*)$", max_length=500)]


def _within(uri: str, root: str) -> bool:
    """``uri`` is ``root`` or lies below it, compared by whole path segments. Everything lies
    in ``EVERY``, and ``EVERY`` lies in nothing else."""
    if ".." in uri.split("/"):
        return False
    if root == EVERY:
        return True
    return uri.rstrip("/") == root.rstrip("/") or uri.startswith(root.rstrip("/") + "/")


def listed(key: str, projects: Iterable[str]) -> bool:
    """Whether a Jira project is one of a list: named in it, or the list grants ``EVERY``."""
    found = tuple(projects)
    return key in found or EVERY in found


def _alone(what: str, values: tuple[str, ...]) -> None:
    """``EVERY`` says all there is to say of a list: nothing stands beside it."""
    if EVERY in values and len(values) > 1:
        raise ValueError(f"{what}: '{EVERY}' grants every one, and stands alone in its list")


# --- portable project configuration -----------------------------------------------------------


#: What controls a known tool's run besides its argument vector, by the names the tool looks
#: for, wherever in the repository they lie: a file a patch adds is matched as much as one it
#: changes. The tool is the program the check runs, or the module ``python -m`` runs; a word
#: elsewhere in the argument vector names no tool. ADR 0020 lists them.
TOOL_DEFINITIONS: dict[str, tuple[str, ...]] = {
    "pytest": (
        "**/conftest.py",
        "**/pytest.toml",
        "**/.pytest.toml",
        "**/pytest.ini",
        "**/.pytest.ini",
        "**/pyproject.toml",
        "**/tox.ini",
        "**/setup.cfg",
    ),
    # A configuration may ``extend`` another, of any name: every TOML file may be one.
    "ruff": ("**/pyproject.toml", "**/ruff.toml", "**/.ruff.toml", "**/*.toml"),
    "mypy": ("**/mypy.ini", "**/.mypy.ini", "**/pyproject.toml", "**/setup.cfg"),
    "terraform": ("**/.terraform/**", "**/.terraformrc", "**/terraform.rc"),
}
#: What Python itself reads before the program it runs, when it starts in the repository.
PYTHON_DEFINITIONS = ("**/sitecustomize.py", "**/usercustomize.py", "**/*.pth")
_PYTHONS = frozenset({"python", "python3"})
#: The options of a known tool whose value is a file it reads to decide how it judges.
_FILE_OPTIONS: dict[str, frozenset[str]] = {
    "pytest": frozenset({"-c", "--config-file"}),
    "ruff": frozenset({"--config"}),
    "mypy": frozenset({"--config-file"}),
    "terraform": frozenset(),
}
#: Options the router does not follow: what they load is not known from the argument vector.
_UNFOLLOWED: dict[str, frozenset[str]] = {
    "pytest": frozenset({"-p"}),
    "ruff": frozenset(),
    "mypy": frozenset(),
    "terraform": frozenset(),
}
#: Python's own options without a value, and those with one.
_PYTHON_FLAGS = frozenset(
    {"-b", "-bb", "-B", "-d", "-E", "-i", "-I", "-O", "-OO", "-P", "-q", "-s", "-S", "-u", "-v"}
)
_PYTHON_VALUED = frozenset({"-W", "-X"})


class CheckDef(Contract):
    """A deterministic check: an argument vector run by the trusted runner, or a CI job.

    The argument vector of a local check is read from the pinned base revision,
    so a patch cannot change it. What the program it names reads from the
    revision can: a script, a linter's configuration, a test helper. Those
    files are the check's definition: what ``definition`` names, and for a tool
    the router knows, what it reads besides (``TOOL_DEFINITIONS``). A local
    check of another program names its definition: one that names none is not
    taken, as nothing would tell a patch that changes how it judges from one
    it judges. Everything else the check reads is what it judges.

    A CI job is different again: the pipeline runs whatever the pushed
    revision defines, and ``ci_definition`` names the files that define the
    job. A patch that changes a file of either list is not accepted on that
    check's evidence (``agent_router.contracts.gate``): the change goes to a
    person.
    """

    id: Slug
    kind: CheckKind
    argv: tuple[Annotated[str, StringConstraints(min_length=1, max_length=500)], ...] | None = None
    ci_job: ShortText | None = None
    ci_definition: tuple[str, ...] = ()
    definition: tuple[str, ...] = ()
    timeout_s: int = Field(ge=1, le=7200, default=900)

    @model_validator(mode="after")
    def _one_runner(self) -> Self:
        if (self.argv is None) == (self.ci_job is None) or self.argv == ():
            raise ValueError("a check is either an argument vector or a CI job")
        if (self.ci_job is not None) != bool(self.ci_definition):
            raise ValueError("a CI job names the files that define it, a local check has none")
        if self.ci_job is not None and self.definition:
            raise ValueError(
                "a CI job's files are its ci_definition; definition is a local check's"
            )
        if not all(is_relative_glob(p) for p in (*self.ci_definition, *self.definition)):
            raise ValueError("a check has a definition path outside the repository")
        if self.argv is not None and not self.definition and not reading(self.argv).followed:
            raise ValueError(
                "a local check names the files that decide how it judges (definition), unless "
                "it runs a tool the router knows in a form it follows"
            )
        program = self.argv[0] if self.argv else ""
        if "/" in program and not program.startswith("/"):
            # A program of the repository is the check's own file: a change of it is a change
            # of the check, which only a definition that names it can tell.
            name = posixpath.normpath(program)
            if name.startswith("../") or not any(glob_matches(g, name) for g in self.definition):
                raise ValueError("a check's program in the repository is part of its definition")
        return self

    def definitions(self) -> tuple[str, ...]:
        """The globs of this check's definition: its own, and what the tool it runs reads."""
        implied = reading(self.argv).globs if self.argv else ()
        return tuple(dict.fromkeys((*self.ci_definition, *self.definition, *implied)))

    def defined_by(self, paths: Iterable[str]) -> bool:
        """Whether any of the paths is part of this check's definition."""
        globs = self.definitions()
        return any(glob_matches(glob, path) for path in paths for glob in globs)


@dataclass(frozen=True)
class Reading:
    """What a check's invocation shows it reads.

    ``globs``: the files of the repository it reads to decide, as far as the
    router can name them. ``followed``: the router can name all of them;
    otherwise the check names its definition, and what is known is kept
    beside it. ``operators``: files it is given by their whole path, which
    must be the operator's installation, outside the revision (the runner
    holds them to that before it runs the check).
    """

    globs: tuple[str, ...]
    followed: bool
    operators: tuple[str, ...] = ()


def reading(argv: tuple[str, ...]) -> Reading:
    """What a known tool run by ``argv`` reads to decide (``Reading``).

    Followed: ``<tool> ...`` and ``python[3] [options] -m <tool> ...`` for the
    tools of ``TOOL_DEFINITIONS``, and ``python[3] [options] <script>``, where
    the script may be a directory Python runs (its ``__main__.py``, and what
    it imports beside it). A file of the repository the tool is given to
    decide by (a configuration, a pytest argument file ``@<file>``, the
    script) is part of it, as are the names the tool looks for; one named by
    its whole path is the operator's. Not followed: a wrapper (``make``,
    ``sh``, ``env``), another module, ``-c``, an option whose effect is not
    known, a file named above the repository's root or by a pattern.
    """
    found: list[str] = []
    operators: list[str] = []

    def unfollowed() -> Reading:
        return Reading(tuple(dict.fromkeys(found)), False, tuple(operators))

    program = argv[0]
    if "/" in program and not program.startswith("/"):
        return unfollowed()
    name = posixpath.basename(program)
    rest = list(argv[1:])
    if name in _PYTHONS:
        found += PYTHON_DEFINITIONS
        while rest and rest[0] in _PYTHON_FLAGS | _PYTHON_VALUED:
            option = rest.pop(0)
            if option in _PYTHON_VALUED:
                if not rest:
                    return unfollowed()
                rest.pop(0)
        if not rest or rest[0].startswith("-") and rest[0] != "-m":
            return unfollowed()
        if rest[0] != "-m":
            if rest[0].startswith("/"):
                operators.append(rest[0])
                return Reading(tuple(found), True, tuple(operators))
            script = _repository_file(rest[0])
            if script is None:
                return unfollowed()
            # A directory runs its ``__main__.py`` and imports what lies beside it.
            found += (script, f"{script}/**")
            return Reading(tuple(found), True)
        if len(rest) < 2:
            return unfollowed()
        name, rest = rest[1], rest[2:]
    if name not in TOOL_DEFINITIONS:
        return unfollowed()
    found += TOOL_DEFINITIONS[name]
    files, skipped = _FILE_OPTIONS[name], _UNFOLLOWED[name]
    followed = True
    words = iter(rest)
    for word in words:
        if name == "pytest" and word.startswith("@"):
            # An argument file: its lines are arguments the router does not read.
            named = _repository_file(word[1:])
            if word[1:].startswith("/"):
                operators.append(word[1:])
            elif named is not None:
                found.append(named)
            followed = False
            continue
        option, given, value = word.partition("=")
        # A short option may hold its value: ``-ptests.plugin``, ``-cci/pytest.ini``.
        short = word[:2]
        if len(word) > 2 and not word.startswith("--") and short in skipped | files:
            option, given, value = short, "=", word[2:]
        if option in skipped:
            followed = False
            continue
        if option not in files:
            continue
        value = value if given else next(words, "")
        if name == "ruff" and "=" in value and not value.endswith(".toml"):
            # Ruff takes a setting inline as well: ``--config "line-length = 100"``.
            continue
        if value.startswith("/"):
            operators.append(value)
            continue
        named = _repository_file(value)
        if named is None:
            followed = False
            continue
        found.append(named)
    return Reading(tuple(dict.fromkeys(found)), followed, tuple(operators))


def _repository_file(word: str) -> str | None:
    """A file of the repository a word names, as a definition matches it, or ``None``."""
    if not word or word.startswith("/") or any(mark in word for mark in "*?[]{}"):
        return None
    path = posixpath.normpath(word)
    if path in (".", "..") or path.startswith("../"):
        return None
    return path


class RepositoryDef(Contract):
    id: Slug
    default_branch: ShortText
    remote: GitRemote | None = None
    required_checks: tuple[Slug, ...] = ()


class ContextConfig(Contract):
    """Where a project's context comes from. Bounded by the grant in the trusted policy."""

    jira_projects: tuple[JiraProject, ...]
    openviking_roots: tuple[VikingRoot, ...] = ()
    token_budget: int = Field(ge=1000, le=2_000_000, default=60_000)

    @model_validator(mode="after")
    def _every_alone(self) -> Self:
        _alone("context.jira_projects", self.jira_projects)
        _alone("context.openviking_roots", self.openviking_roots)
        return self


class ProjectConfig(VersionedContract):
    """A repository's own description of its project.

    It is read from a commit anybody with push access can write, and the text
    of a refusal goes to the caller's agent, to logs and to tickets. What a
    rule here says about a document it refuses therefore names places, never
    values. The same holds for every contract a project document is made of.
    """

    project: Slug
    version: Version
    repositories: tuple[RepositoryDef, ...] = Field(min_length=1)
    checks: tuple[CheckDef, ...] = ()
    context: ContextConfig

    @model_validator(mode="after")
    def _references(self) -> Self:
        checks = tuple(check.id for check in self.checks)
        if not unique(checks) or not unique(tuple(repo.id for repo in self.repositories)):
            raise ValueError("repository and check ids must be unique")
        for place, repo in enumerate(self.repositories):
            missing = [
                str(item + 1)
                for item, check in enumerate(repo.required_checks)
                if check not in checks
            ]
            if missing:
                raise ValueError(
                    f"repositories: item {place + 1} requires undefined checks "
                    f"(required_checks: item {', '.join(missing)})"
                )
        return self


# --- policy layers ----------------------------------------------------------------------------


class RiskFloorRule(Contract):
    """Deterministic floor: matching paths or keywords raise the minimum risk."""

    id: Slug
    min_risk: RiskLevel
    reason: ShortText
    paths: tuple[str, ...] = ()
    keywords: tuple[Annotated[str, StringConstraints(min_length=2, max_length=80)], ...] = ()

    @model_validator(mode="after")
    def _matches_something(self) -> Self:
        if not self.paths and not self.keywords:
            raise ValueError("a risk floor matches nothing")
        if not all(is_relative_glob(pattern) for pattern in self.paths):
            raise ValueError("a risk floor has a path outside the repository")
        return self


class Budget(Contract):
    max_cost_usd: Usd
    max_agent_runs: int = Field(ge=1, le=64)
    max_parallel: int = Field(ge=1, le=16)


class DelegationLimits(Contract):
    max_nodes: int = Field(ge=1, le=64)
    max_depth: int = Field(ge=1, le=16)
    max_fan_out: int = Field(ge=1, le=16)
    max_retries: int = Field(ge=0, le=5)
    max_lineage_depth: int = Field(ge=1, le=MAX_LINEAGE_DEPTH)


#: The child runtimes a tool profile is for. The router's own profile reads
#: context and is not something a run's models are given.
ChildProfile = Literal["planner", "reviewer", "worker"]
CHILD_PROFILES: tuple[ChildProfile, ...] = ("planner", "reviewer", "worker")


class ProfileCapabilities(Contract):
    """What the child runtimes of one tool profile may be given.

    The profile of a role is portable; the endpoints that serve it are local
    (``EndpointBinding.profiles``). The operator sets each profile's ceiling in
    the trusted policy and a repository can narrow it for its own project, so
    two projects on one machine can give their reviewers different reach.
    """

    profile: ChildProfile
    capabilities: tuple[Slug, ...]

    @model_validator(mode="after")
    def _listed_once(self) -> Self:
        if not unique(self.capabilities):
            raise ValueError(f"profile '{self.profile}' lists a capability twice")
        return self


def _profiles_once(profiles: tuple[ProfileCapabilities, ...]) -> None:
    if not unique(tuple(entry.profile for entry in profiles)):
        raise ValueError("a profile is defined once")


class ProjectGrant(Contract):
    """Which principals may select a project, and what the project may read.

    Selecting a project grants nothing more. ``jira_projects`` and
    ``openviking_roots`` are the ceiling for the context sources a repository's
    own configuration can name, so two projects behind the same credentials still
    read only what the operator gave each of them.

    ``source_sensitivity`` is the operator's word on what those sources hold:
    nothing more sensitive than this. Without it, the tenant's ceiling. It is
    the label of what is read from them; a project whose own ceiling is lower
    reads nothing from them (ADR 0015).
    """

    project: Slug
    principals: tuple[Slug, ...] = Field(min_length=1)
    jira_projects: tuple[JiraProject, ...] = ()
    openviking_roots: tuple[VikingRoot, ...] = ()
    source_sensitivity: Sensitivity | None = None

    @model_validator(mode="after")
    def _every_alone(self) -> Self:
        _alone(f"grant '{self.project}': jira_projects", self.jira_projects)
        _alone(f"grant '{self.project}': openviking_roots", self.openviking_roots)
        return self


class TrustedPolicy(VersionedContract):
    """Permission ceiling for one tenant, owned by the installation's operator."""

    tenant: Slug
    version: Version
    grants: tuple[ProjectGrant, ...]
    allowed_modes: tuple[Mode, ...] = Field(min_length=1)
    allowed_manufacturers: tuple[Slug, ...] = Field(min_length=1)
    #: Who may serve a model. A reseller of an allowed manufacturer is a separate decision.
    allowed_providers: tuple[Slug, ...] = Field(min_length=1)
    allowed_capabilities: tuple[Slug, ...]
    #: Per tool profile, the part of ``allowed_capabilities`` its child runtimes
    #: may be given. A profile that is not listed may be given all of them.
    profiles: tuple[ProfileCapabilities, ...] = ()
    #: Which tools of which MCP server realize a capability, and what a call to
    #: one does. A tool no rule names is given to nobody (``contracts.tools``).
    tools: tuple[ToolRule, ...] = ()
    max_sensitivity: Sensitivity
    budget: Budget
    limits: DelegationLimits
    review_from: RiskLevel
    human_approval_from: RiskLevel
    risk_floors: tuple[RiskFloorRule, ...] = ()
    #: The grant that holds where no project's documents apply: its principals
    #: may route in a checkout no project binds, or in a directory in no
    #: repository, under this policy as it is and that grant's context sources
    #: (ADR 0024). ``None``: nobody routes outside a project.
    default_project: Slug | None = Field(default=None, exclude_if=absent)

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not unique(tuple(grant.project for grant in self.grants)):
            raise ValueError("a project is granted once")
        if self.default_project is not None and self.default_project not in {
            grant.project for grant in self.grants
        }:
            raise ValueError("default_project names no grant")
        _profiles_once(self.profiles)
        for entry in self.profiles:
            if set(entry.capabilities) - set(self.allowed_capabilities):
                raise ValueError(
                    f"profile '{entry.profile}' has a capability outside allowed_capabilities"
                )
        for rule in self.tools:
            if rule.capability not in self.allowed_capabilities:
                raise ValueError(
                    f"a tool rule names capability '{rule.capability}' outside allowed_capabilities"
                )
        twice = classified_once(self.tools)
        if twice is not None:
            raise ValueError(f"tool '{twice}' is classified twice")
        if not unique(tuple(rule.id for rule in self.risk_floors)):
            raise ValueError("risk floor ids must be unique")
        if risk_rank(self.human_approval_from) > risk_rank(RiskLevel.HIGH):
            raise ValueError("human approval starts at high risk or lower")
        if risk_rank(self.review_from) > risk_rank(self.human_approval_from):
            raise ValueError("independent review starts no later than human approval")
        return self


class ProjectPolicy(VersionedContract):
    """Repository-owned policy. Every field can only narrow the trusted policy.

    ``None`` inherits the ceiling; an empty list of capabilities means none at
    all. A profile that is listed is narrowed to what is listed, one that is not
    inherits. Risk floors are added to the trusted ones.
    """

    project: Slug
    version: Version
    allowed_modes: tuple[Mode, ...] | None = None
    allowed_manufacturers: tuple[Slug, ...] | None = None
    allowed_providers: tuple[Slug, ...] | None = None
    #: The registry's models, by ID, that may be given this project's work. ``None``:
    #: every model the registry and the rest of the policy allow. It narrows that and
    #: adds nothing: an ID the registry does not have, or has disabled, is no model.
    allowed_models: tuple[Slug, ...] | None = Field(default=None, min_length=1, exclude_if=absent)
    allowed_capabilities: tuple[Slug, ...] | None = None
    profiles: tuple[ProfileCapabilities, ...] = ()
    max_sensitivity: Sensitivity | None = None
    budget: Budget | None = None
    review_from: RiskLevel | None = None
    human_approval_from: RiskLevel | None = None
    risk_floors: tuple[RiskFloorRule, ...] = ()

    @model_validator(mode="after")
    def _sound(self) -> Self:
        _profiles_once(self.profiles)
        if self.allowed_models is not None and not unique(self.allowed_models):
            raise ValueError("allowed_models lists a model twice")
        return self


class EffectivePolicy(Contract):
    """Result of narrowing; recorded with the run by the versions of its sources.

    ``version`` names exactly one policy. The policy a run was accepted under
    is the pair of its sources. What is left of it under a later trusted policy
    (``restricted``) is another policy and says which version restricted it, so
    a decision made under it can be made again from what the decision names.
    """

    tenant: Slug
    project: Slug
    trusted_version: Version
    project_version: Version
    config_version: Version
    #: The later version of the trusted policy this policy was restricted by.
    #: ``None``: the policy as it was accepted.
    restricted_by: Version | None = None
    principals: tuple[Slug, ...]
    allowed_modes: tuple[Mode, ...]
    allowed_manufacturers: tuple[Slug, ...]
    allowed_providers: tuple[Slug, ...]
    #: The models by ID the project allows; ``None``: every model the rest allows.
    allowed_models: tuple[Slug, ...] | None = Field(default=None, exclude_if=absent)
    allowed_capabilities: tuple[Slug, ...]
    #: Every child profile, with what its runtimes may be given in this project.
    profiles: tuple[ProfileCapabilities, ...]
    jira_projects: tuple[JiraProject, ...]
    openviking_roots: tuple[VikingRoot, ...]
    max_sensitivity: Sensitivity
    #: What the granted Jira projects and OpenViking roots hold, in the operator's word.
    source_sensitivity: Sensitivity
    budget: Budget
    limits: DelegationLimits
    review_from: RiskLevel
    human_approval_from: RiskLevel
    #: The floors the run was accepted with. Nothing is taken from them later.
    risk_floors: tuple[RiskFloorRule, ...]
    #: The floors of the restricting version that the accepted ones do not
    #: contain word for word. They apply beside the accepted floors, each by
    #: its own matchers, at its own level and for its own reason.
    later_floors: tuple[RiskFloorRule, ...] = ()

    @model_validator(mode="after")
    def _every_profile(self) -> Self:
        if tuple(entry.profile for entry in self.profiles) != CHILD_PROFILES:
            raise ValueError("an effective policy states every child profile, once and in order")
        for entry in self.profiles:
            if set(entry.capabilities) - set(self.allowed_capabilities):
                raise ValueError(
                    f"profile '{entry.profile}' has a capability outside allowed_capabilities"
                )
        if self.restricted_by == self.trusted_version:
            raise ValueError("a policy is restricted by another version than its own")
        if self.later_floors and self.restricted_by is None:
            raise ValueError("later floors come from the version that restricts the policy")
        if not unique(tuple(rule.id for rule in self.later_floors)):
            raise ValueError("risk floor ids must be unique")
        return self

    @property
    def version(self) -> str:
        """What a decision records as its ``policy_version``. One name, one policy."""
        accepted = f"{self.trusted_version}/{self.project_version}"
        return accepted if self.restricted_by is None else f"{accepted}/{self.restricted_by}"

    def floors(self) -> tuple[tuple[RiskFloorRule, Version | None], ...]:
        """Every floor that applies, with the later version it is from (``None``: as accepted).

        A rule is known by its id and that version together: the operator may
        have changed a rule since under the id it had, and then both apply.
        """
        return (
            *((rule, None) for rule in self.risk_floors),
            *((rule, self.restricted_by) for rule in self.later_floors),
        )

    def capabilities_of(self, profile: ChildProfile) -> tuple[Slug, ...]:
        """What the child runtimes of a tool profile may be given in this project."""
        return next(entry.capabilities for entry in self.profiles if entry.profile == profile)

    def controls(self, risk: RiskLevel) -> tuple[bool, bool]:
        """What a risk level demands: (independent review, human approval).

        One place for the rule, so the assessment that records the two flags and
        the gate that checks them cannot drift apart.
        """
        rank = risk_rank(risk)
        return rank >= risk_rank(self.review_from), rank >= risk_rank(self.human_approval_from)


class PolicyWideningError(ValueError):
    """The project policy asks for more than the trusted policy allows."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = violations
        super().__init__("project policy widens the trusted policy: " + "; ".join(violations))


def effective_policy(
    trusted: TrustedPolicy, project: ProjectPolicy, config: ProjectConfig
) -> EffectivePolicy:
    """Combine the layers, rejecting any attempt to widen the ceiling.

    ``project`` and ``config`` are the repository's own documents, read from the
    run's pinned base revision. A widening document is an error and not silently
    clamped: an unsafe configuration must be noticed, not quietly ignored.
    """
    violations: list[str] = []
    if config.project != project.project:
        violations.append("project configuration and project policy name different projects")
    grant = next((g for g in trusted.grants if g.project == project.project), None)
    if grant is None:
        violations.append(f"the project is not granted to tenant '{trusted.tenant}'")

    def beyond(name: str, places: list[int], ceiling: str = "the ceiling") -> None:
        # A violation says where, not what: the value is somebody's text, and a
        # refusal repeats nothing of a document.
        if places:
            items = ", ".join(str(place + 1) for place in places)
            violations.append(f"{name}: item {items} is outside {ceiling}")

    def subset[T](
        name: str, wanted: tuple[T, ...] | None, ceiling: tuple[T, ...], *, may_be_empty: bool
    ) -> tuple[T, ...]:
        if wanted is None:
            return ceiling
        beyond(name, [place for place, value in enumerate(wanted) if value not in ceiling])
        if not wanted and not may_be_empty:
            violations.append(f"{name} is empty")
        return tuple(value for value in ceiling if value in wanted)

    modes = subset(
        "allowed_modes", project.allowed_modes, trusted.allowed_modes, may_be_empty=False
    )
    manufacturers = subset(
        "allowed_manufacturers",
        project.allowed_manufacturers,
        trusted.allowed_manufacturers,
        may_be_empty=False,
    )
    providers = subset(
        "allowed_providers",
        project.allowed_providers,
        trusted.allowed_providers,
        may_be_empty=False,
    )
    capabilities = subset(
        "allowed_capabilities",
        project.allowed_capabilities,
        trusted.allowed_capabilities,
        may_be_empty=True,
    )

    # A profile's ceiling is the operator's, inside what the project left of the
    # capabilities; the project can take from it and add nothing.
    operator = {entry.profile: entry.capabilities for entry in trusted.profiles}
    narrowed = {entry.profile: entry.capabilities for entry in project.profiles}
    profiles = tuple(
        ProfileCapabilities(
            profile=name,
            capabilities=subset(
                f"profiles.{name}",
                narrowed.get(name),
                tuple(
                    capability
                    for capability in operator.get(name, trusted.allowed_capabilities)
                    if capability in capabilities
                ),
                may_be_empty=True,
            ),
        )
        for name in CHILD_PROFILES
    )

    granted_jira = grant.jira_projects if grant else ()
    granted_roots = grant.openviking_roots if grant else ()
    beyond(
        "context.jira_projects",
        [
            place
            for place, key in enumerate(config.context.jira_projects)
            if not listed(key, granted_jira)
        ],
        "the grant",
    )
    beyond(
        "context.openviking_roots",
        [
            place
            for place, root in enumerate(config.context.openviking_roots)
            if not any(_within(root, ceiling) for ceiling in granted_roots)
        ],
        "the grant",
    )

    sensitivity = project.max_sensitivity or trusted.max_sensitivity
    if sensitivity_rank(sensitivity) > sensitivity_rank(trusted.max_sensitivity):
        violations.append("max_sensitivity is above the ceiling")

    budget = project.budget or trusted.budget
    for name in ("max_cost_usd", "max_agent_runs", "max_parallel"):
        if getattr(budget, name) > getattr(trusted.budget, name):
            violations.append(f"budget.{name} is above the ceiling")

    def earliest(name: str, wanted: RiskLevel | None, ceiling: RiskLevel) -> RiskLevel:
        if wanted is None:
            return ceiling
        if risk_rank(wanted) > risk_rank(ceiling):
            violations.append(f"{name} starts later than the ceiling")
        return wanted

    review_from = earliest("review_from", project.review_from, trusted.review_from)
    human_from = earliest(
        "human_approval_from", project.human_approval_from, trusted.human_approval_from
    )
    if risk_rank(review_from) > risk_rank(human_from):
        violations.append("review_from starts later than human_approval_from")

    trusted_ids = {rule.id for rule in trusted.risk_floors}
    project_ids = tuple(rule.id for rule in project.risk_floors)
    if not unique(project_ids) or trusted_ids & set(project_ids):
        violations.append("risk floor ids repeat or replace a trusted floor")

    if violations:
        raise PolicyWideningError(violations)
    return EffectivePolicy(
        tenant=trusted.tenant,
        project=project.project,
        trusted_version=trusted.version,
        project_version=project.version,
        config_version=config.version,
        principals=grant.principals if grant else (),
        allowed_modes=modes,
        allowed_manufacturers=manufacturers,
        allowed_providers=providers,
        allowed_models=project.allowed_models,
        allowed_capabilities=capabilities,
        profiles=profiles,
        jira_projects=config.context.jira_projects,
        openviking_roots=config.context.openviking_roots,
        max_sensitivity=sensitivity,
        source_sensitivity=(
            grant.source_sensitivity if grant and grant.source_sensitivity else None
        )
        or trusted.max_sensitivity,
        budget=budget,
        limits=trusted.limits,
        review_from=review_from,
        human_approval_from=human_from,
        risk_floors=trusted.risk_floors + project.risk_floors,
    )


def _outermost(roots: Iterable[str]) -> tuple[str, ...]:
    """The roots that lie in no other of them, each once: the same subtrees, said shortest."""
    kept: list[str] = []
    for root in roots:
        if not any(_within(root, other) for other in kept):
            kept = [other for other in kept if not _within(other, root)] + [root]
    return tuple(kept)


def restricted(policy: EffectivePolicy, trusted: TrustedPolicy) -> EffectivePolicy | None:
    """What is left of an accepted policy under the operator's policy of today.

    A run keeps the policy it was accepted under for what it may do at most.
    The operator's policy of today can only take from it: every list is the
    part both allow, every number and level the stricter of the two, and the
    floors of today apply beside the accepted ones. Nothing that was added to
    the ceiling since is given to the run.

    The result is a function of its two arguments and of nothing else, and it
    is named after both: the accepted versions stay, they say what the run was
    pinned to, and ``restricted_by`` says whose restrictions were applied. A
    record made under it names it (``EffectivePolicy.version``), and whoever
    has the accepted policy and that version of the trusted policy gets the
    same policy again. A version names one content, so the trusted policy of
    the accepted version restricts nothing.

    ``None`` when the project is no longer the tenant's or no longer granted,
    or when no mode is left: there is nothing to continue under.
    """
    if policy.restricted_by is not None:
        raise ValueError("a policy is restricted from the one that was accepted")
    if trusted.version == policy.trusted_version:
        return policy
    grant = next((g for g in trusted.grants if g.project == policy.project), None)
    modes = tuple(mode for mode in policy.allowed_modes if mode in trusted.allowed_modes)
    if trusted.tenant != policy.tenant or grant is None or not modes:
        return None

    def both[T](pinned: tuple[T, ...], today: tuple[T, ...]) -> tuple[T, ...]:
        return tuple(value for value in pinned if value in today)

    def projects(pinned: tuple[str, ...], today: tuple[str, ...]) -> tuple[str, ...]:
        # What both grant: every project of the one, where the other grants every one.
        if EVERY in today:
            return pinned
        if EVERY in pinned:
            return today
        return both(pinned, today)

    capabilities = both(policy.allowed_capabilities, trusted.allowed_capabilities)
    operator = {entry.profile: entry.capabilities for entry in trusted.profiles}
    profiles = tuple(
        ProfileCapabilities(
            profile=entry.profile,
            capabilities=tuple(
                capability
                for capability in entry.capabilities
                if capability in capabilities
                and capability in operator.get(entry.profile, trusted.allowed_capabilities)
            ),
        )
        for entry in policy.profiles
    )

    def lower(pinned: RiskLevel, today: RiskLevel) -> RiskLevel:
        return pinned if risk_rank(pinned) <= risk_rank(today) else today

    # Of two roots where one lies inside the other, the inner one is what both
    # allow. A grant that was narrowed to a subtree leaves that subtree. A grant
    # that names a subtree beside the root around it allows what it allowed
    # before: roots are compared by what they cover, not by how they are listed.
    inner: list[str] = []
    for root in policy.openviking_roots:
        for ceiling in grant.openviking_roots:
            if _within(root, ceiling):
                inner.append(root)
            elif _within(ceiling, root):
                inner.append(ceiling)
    covered = _outermost(inner)
    roots = (
        policy.openviking_roots
        if set(covered) == set(_outermost(policy.openviking_roots))
        else covered
    )

    stricter_sensitivity = min(
        policy.max_sensitivity, trusted.max_sensitivity, key=sensitivity_rank
    )
    left = {
        "restricted_by": trusted.version,
        "principals": both(policy.principals, grant.principals),
        "allowed_modes": modes,
        "allowed_manufacturers": both(policy.allowed_manufacturers, trusted.allowed_manufacturers),
        "allowed_providers": both(policy.allowed_providers, trusted.allowed_providers),
        "allowed_capabilities": capabilities,
        "profiles": profiles,
        "jira_projects": projects(policy.jira_projects, grant.jira_projects),
        "openviking_roots": roots,
        "max_sensitivity": stricter_sensitivity,
        # The operator's label of the sources only ever goes up: a run reads no less carefully.
        "source_sensitivity": max(
            policy.source_sensitivity,
            grant.source_sensitivity or trusted.max_sensitivity,
            key=sensitivity_rank,
        ),
        "budget": Budget(
            **{
                name: min(getattr(policy.budget, name), getattr(trusted.budget, name))
                for name in Budget.model_fields
            }
        ),
        "limits": DelegationLimits(
            **{
                name: min(getattr(policy.limits, name), getattr(trusted.limits, name))
                for name in DelegationLimits.model_fields
            }
        ),
        "review_from": lower(policy.review_from, trusted.review_from),
        "human_approval_from": lower(policy.human_approval_from, trusted.human_approval_from),
        # A rule the operator changed under the id it had is not merged with
        # what it was: a merged rule would give a path a level and a reason
        # that neither version gave it. Both stay, and each matches for itself.
        "later_floors": tuple(
            rule for rule in trusted.risk_floors if rule not in policy.risk_floors
        ),
    }
    if all(
        getattr(policy, name) == value for name, value in left.items() if name != "restricted_by"
    ):
        # Today's policy takes nothing from this run. It goes on under the
        # policy it was accepted under, and under that policy's name: what was
        # recorded so far is not made stale by a change that is not about it.
        return policy
    return EffectivePolicy(
        **{name: getattr(policy, name) for name in EffectivePolicy.model_fields} | left
    )


def source_allowed(policy: EffectivePolicy, kind: str, uri: str) -> bool:
    """Whether a context source lies inside what the policy lets this project read.

    Jira and OpenViking are bounded by the grant, and by what the operator says
    they hold (``source_sensitivity``): above the project's ceiling, none of
    them is read or shown, whatever its key or root. The request itself, the
    workspace's own repository and monitoring reads are bounded elsewhere (the
    caller, the workspace binding, the role's tool profile).
    """
    if kind in ("jira", "openviking") and sensitivity_rank(
        policy.source_sensitivity
    ) > sensitivity_rank(policy.max_sensitivity):
        return False
    if kind == "jira":
        key = uri.removeprefix("jira:").split("#")[0]
        return uri.startswith("jira:") and listed(key.split("-")[0], policy.jira_projects)
    if kind == "openviking":
        return any(_within(uri, root) for root in policy.openviking_roots)
    return kind in ("user", "repository", "monitoring")


def whole(policy: EffectivePolicy, kind: str) -> bool:
    """Whether the policy lets this project read every source of a kind (``EVERY``).

    Then a read that names no source, a search of everything, reads nothing
    the project was not given. Under a list it must name one, and a source
    above the project's ceiling is read under neither (``source_allowed``).
    """
    if sensitivity_rank(policy.source_sensitivity) > sensitivity_rank(policy.max_sensitivity):
        return False
    if kind == "jira":
        return EVERY in policy.jira_projects
    if kind == "openviking":
        return EVERY in policy.openviking_roots
    return False


# --- machine-local bindings -------------------------------------------------------------------


class IdentityBinding(Contract):
    """Maps how a caller authenticates to the principal it is.

    ``credential`` is the reference to the secret a caller that is not a local
    process must present. Without one the binding applies to the owner of the
    local process. Every front end there is asks as a local process, the one a
    gateway starts included: a gateway hands the router no credential and no
    caller (ADR 0012).
    """

    principal: Slug
    tenant: Slug
    credential: CredentialRef | None = None


class WorkspaceBinding(Contract):
    """Where a project's repository is here: one checkout, or every one below a directory.

    ``path`` is the top level of one repository, which commits the project's
    documents itself. ``under`` is a directory of the operator's: every
    repository whose top level lies below it is a workspace of the project, and
    the project's documents are the operator's files in ``<under>/.agent-router/``,
    read like the router's own configuration and never from a commit (ADR 0019).
    """

    # The rules below, as far as a schema can say them: one of the two, never the root.
    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {"properties": {"path": {"type": "string"}}, "required": ["path"]},
                {"properties": {"under": {"type": "string"}}, "required": ["under"]},
            ],
            "not": {
                "anyOf": [
                    {"properties": {"path": {"const": "/"}}, "required": ["path"]},
                    {"properties": {"under": {"const": "/"}}, "required": ["under"]},
                ]
            },
        }
    )

    repository: Slug
    path: str | None = None
    under: str | None = None

    @model_validator(mode="after")
    def _canonical(self) -> Self:
        if (self.path is None) == (self.under is None):
            raise ValueError("a workspace binding has a path or an under, not both and not neither")
        where = self.path if self.path is not None else self.under
        if where is None or not is_canonical_path(where):
            raise ValueError("a workspace binding is a canonical absolute path")
        if where == "/":
            raise ValueError("a workspace binding is not the root directory")
        return self


class ProjectBinding(Contract):
    # A project bound by a directory has that one workspace, in the schema too.
    model_config = ConfigDict(
        json_schema_extra={
            "if": {
                "properties": {
                    "workspaces": {
                        "contains": {
                            "properties": {"under": {"type": "string"}},
                            "required": ["under"],
                        }
                    }
                },
                "required": ["workspaces"],
            },
            "then": {"properties": {"workspaces": {"maxItems": 1}}},
        }
    )

    project: Slug
    workspaces: tuple[WorkspaceBinding, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        # A project's documents come from one place. Commits of several repositories
        # and the operator's own files would name the same versions for other content.
        if len(self.workspaces) > 1 and any(w.under is not None for w in self.workspaces):
            raise ValueError(
                "a project whose documents the operator holds is bound by one 'under' and "
                "nothing else"
            )
        return self


#: Who may be handed an endpoint: the router itself (context reads), or the child
#: runtimes of a role's tool profile. A classifier gets no tools at all.
ToolProfile = Literal["router", "planner", "reviewer", "worker"]

#: What the tools of a profile may do at most, whatever a rule or a capability
#: says. Every profile reads, and none is given a tool that changes anything.
#: A worker changes its worktree with its runtime's own file tools, inside the
#: boundary a supervisor puts around that worktree. A tool of an MCP server
#: that "writes the workspace" writes wherever its server can: nothing a call
#: carries binds it to one run's worktree, so it is given to nobody until
#: something does (ADR 0012). The router itself pushes and opens the merge
#: request, and nothing deploys.
PROFILE_EFFECTS: dict[ToolProfile, tuple[Effect, ...]] = {
    "router": ("read",),
    "planner": ("read",),
    "reviewer": ("read",),
    "worker": ("read",),
}


#: Names a stdio endpoint's credential is not handed over under. The value is
#: put into the environment of a client's process, under the name the
#: endpoint's server reads. Under a name that process and the servers it
#: starts have anyway, it is every server's: Codex gives each stdio server
#: ``HOME`` and ``PATH`` whatever its entry names. Under a name a client, a
#: shell or a loader reads itself, it changes what they do (an API key in
#: the client's own variable is the account the client then runs as, and a
#: value in an interpreter's is a path it loads code from). And
#: ``AGENT_ROUTER_`` is where the router puts the tokens of HTTP endpoints.
#: The names are about where a credential is put. A launcher still gives a
#: process its ordinary ``HOME`` and ``PATH``.
RESERVED_VARIABLES: frozenset[str] = frozenset(
    {
        "HOME", "PATH", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LANGUAGE", "TMPDIR", "TMP",
        "TEMP", "TZ", "PWD", "OLDPWD", "SHLVL", "HOSTNAME", "DISPLAY", "EDITOR", "VISUAL",
        "PAGER", "MAIL", "IFS", "ENV", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "NODE_OPTIONS", "NODE_PATH", "NODE_EXTRA_CA_CERTS", "RUBYOPT", "RUBYLIB", "PERL5LIB",
        "PERL5OPT", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "CLASSPATH", "GEM_HOME", "GEM_PATH",
    }
)  # fmt: skip
RESERVED_VARIABLE_PREFIXES: tuple[str, ...] = (
    "AGENT_ROUTER_", "ANTHROPIC_", "BASH_", "CLAUDE_", "CODEX_", "DYLD_", "LC_", "LD_",
    "OPENAI_", "PYTHON", "SSH_", "XDG_",
)  # fmt: skip

#: Where a stdio endpoint's program is started when its binding names no
#: directory. It is there on every machine and holds nothing of the user's.
STDIO_DIRECTORY = "/"


def reserved_variable(name: str) -> bool:
    """Whether a variable name is one no endpoint's credential is handed over under."""
    return name in RESERVED_VARIABLES or name.startswith(RESERVED_VARIABLE_PREFIXES)


class EndpointBinding(Contract):
    """An MCP server the router or its child runtimes may reach.

    ``profiles`` says who gets it. Isolation between roles comes from separate
    endpoints with separate credentials, each serving only that role's tools: a
    gateway group or a client label on a shared credential is not a boundary.

    ``server`` says which MCP server a direct endpoint is, as the tool rules of
    the trusted policy name it. Without it the endpoint is a gateway that serves
    several servers and names their tools ``<server>__<tool>``.

    A stdio endpoint is a program somebody starts: the router to ask what it
    serves and to call it, a native client for a run. What was checked is what
    runs only when both start the same file in the same directory. So the
    program is named by its whole path (a bare name is looked up along a
    ``PATH``, and the router's is not a client's), and it is started in
    ``directory``: ``cwd``, or ``STDIO_DIRECTORY`` when the binding names none.

    ``through_router``: one of the person's own sources, their gateway or
    OpenViking's endpoint (ADR 0026). It is never handed to a client: every call
    to it goes through the run's broker, which holds each one against the rules.
    So it is used whatever else it serves, and over HTTP it needs no credential.
    """

    added_fields: ClassVar[frozenset[str]] = frozenset({"through_router"})

    name: Slug
    profiles: tuple[ToolProfile, ...] = Field(min_length=1)
    server: ServerName | None = None
    transport: Literal["stdio", "streamable_http", "sse"]
    url: Annotated[str, StringConstraints(pattern=r"^https?://[^\s@]+$", max_length=500)] | None = (
        None
    )
    command: tuple[Annotated[str, StringConstraints(min_length=1, max_length=500)], ...] | None = (
        Field(default=None, min_length=1)
    )
    #: For a stdio endpoint: the directory its program is started in.
    cwd: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    credential: CredentialRef | None = None
    #: For a stdio endpoint with a credential: the variable its process finds
    #: the value in. Over HTTP a credential is sent as a bearer token. Not a
    #: name every process has or a client reads itself (``RESERVED_VARIABLES``).
    credential_env: Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")] | None = (
        None
    )
    through_router: bool = False

    @model_validator(mode="after")
    def _transport(self) -> Self:
        if (self.transport == "stdio") != (self.command is not None) or (
            self.transport != "stdio"
        ) != (self.url is not None):
            raise ValueError(f"endpoint '{self.name}': stdio takes a command, HTTP takes a URL")
        if self.url is not None:
            try:
                # Its host and port, as every part of the router reads them.
                parts = urlsplit(self.url)
                parts.port  # noqa: B018
            except ValueError:
                parts = None
            if parts is None or not parts.hostname:
                raise ValueError(
                    f"endpoint '{self.name}': its URL cannot be read as a host and a port"
                )
        if self.server == RESERVED_SERVER:
            raise ValueError(
                f"endpoint '{self.name}': the router's own server is bound for no profile"
            )
        if self.command is not None and not is_canonical_path(self.command[0]):
            raise ValueError(
                f"endpoint '{self.name}': a stdio endpoint names its program by its whole "
                "path. A bare name is looked up where whoever starts it looks, and the "
                "router and a client do not look in the same places"
            )
        if self.cwd is not None and (self.command is None or not is_canonical_path(self.cwd)):
            raise ValueError(
                f"endpoint '{self.name}': cwd is the directory a stdio endpoint's program is "
                "started in, by its whole path"
            )
        if (self.transport == "stdio" and self.credential is not None) != (
            self.credential_env is not None
        ):
            raise ValueError(
                f"endpoint '{self.name}': a stdio endpoint with a credential names the "
                "variable it is given in (credential_env), and no other endpoint does"
            )
        if self.credential_env is not None and reserved_variable(self.credential_env):
            raise ValueError(
                f"endpoint '{self.name}': credential_env '{self.credential_env}' is a "
                "variable every server a client starts has anyway, or one a client reads "
                "itself: a credential there is not this endpoint's alone"
            )
        return self

    @property
    def directory(self) -> str:
        """Where a stdio endpoint's program is started, by whoever starts it."""
        return self.cwd or STDIO_DIRECTORY


#: An address as a client reports a login's: something before and after one ``@``.
LoginEmail = Annotated[str, StringConstraints(pattern=r"^[^@\s]{1,64}@[^@\s]{1,189}$")]
#: An organization's or workspace's identifier as a client reports it.
LoginOrganization = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
]


#: Upper-case ASCII letters to lower-case, and nothing else.
_ASCII_LOWER = {ord(upper): ord(upper.lower()) for upper in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}


class AccountIdentity(Contract):
    """Who a native login is signed in as, in the words its client says it.

    The adapter asks the client before every dispatch on the login, and a
    session it cannot tie to this identity gets no task (ADR 0014). The
    address is compared as ``admits`` says. ``organization`` is the
    identifier of the organization or workspace the login works in (Claude
    Code's ``orgId``, Codex's ChatGPT account ID); named, it has to match
    exactly too. Left out, the address is admitted in every organization or
    workspace its account works in, as the operator chose.
    """

    email: LoginEmail
    organization: LoginOrganization | None = None

    def admits(self, email: object) -> bool:
        """Whether an address a client said is this identity's.

        ASCII letters are compared without regard to case, every other
        character exactly: no provider is known to treat two spellings of
        any other character as one account, so none is taken for another.
        """
        return isinstance(email, str) and (
            email.translate(_ASCII_LOWER) == self.email.translate(_ASCII_LOWER)
        )


class AccountBinding(Contract):
    """A native runtime login. ``native:`` keeps the runtime's own supported auth.

    ``identity`` is the account the operator admitted. A binding without one
    is used by no dispatch: which account a client is signed in to is then
    nobody's to say.
    """

    name: Slug
    runtime_adapter: Slug
    tenant: Slug
    credential: CredentialRef
    home: str | None = None
    identity: AccountIdentity | None = None

    @model_validator(mode="after")
    def _canonical(self) -> Self:
        if self.home is not None and not is_canonical_path(self.home):
            raise ValueError("an account home is a canonical absolute path")
        return self


class RuntimeBinding(Contract):
    """Where a runtime adapter's client is on this machine.

    The program is named by its whole path and never looked up on a ``PATH``:
    the client a run is started with is the one the operator checked
    (``agent-router runtime check``), not whatever a variable finds first.
    """

    runtime_adapter: Slug
    program: str

    @model_validator(mode="after")
    def _canonical(self) -> Self:
        if not is_canonical_path(self.program):
            raise ValueError("a runtime names its program by its whole path")
        return self


class VaultBinding(Contract):
    """How this machine reads a ``vault:`` reference: a program of the operator's (ADR 0027).

    The program is named by its whole path and never looked up on a ``PATH``.
    It is given the reference's path and field as two arguments, and what it
    prints is the value. It finds its own login to the store; the router holds
    none of it.
    """

    #: A file, and so a name besides slashes: the root directory is no program.
    program: Annotated[str, StringConstraints(pattern=r"[^/]")]
    #: How long the program has to print the value, in seconds. Absent: 10.
    timeout_seconds: int | None = Field(default=None, ge=1, le=60, exclude_if=absent)

    @model_validator(mode="after")
    def _canonical(self) -> Self:
        if not is_canonical_path(self.program):
            raise ValueError("the vault program is named by its whole path")
        return self


class JiraReader(Contract):
    """One Jira site the router reads the issues of a request from (ADR 0028).

    ``tool`` is named as the trusted policy's rules name it, and is called on
    ``endpoint`` alone, which is bound for the router's own profile. The key
    is given in ``key``; ``arguments`` are given to every read as they are (the
    site's ``cloudId``, say) and cannot name the key. ``projects`` are the Jira
    projects whose issues are read on this site, or ``'*'`` for every project
    no other reader lists: a key is asked of one site only.
    """

    endpoint: Slug
    tool: CanonicalToolName
    key: ArgumentName = "issueIdOrKey"
    arguments: dict[ArgumentName, Annotated[str, StringConstraints(max_length=500)]] = Field(
        default_factory=dict, max_length=16
    )
    projects: tuple[JiraProject, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _sound(self) -> Self:
        _alone(f"context reader '{self.tool}': projects", self.projects)
        if self.key in self.arguments:
            raise ValueError(
                f"context reader '{self.tool}': the fixed arguments of a Jira read cannot name "
                "the issue"
            )
        return self


class OpenVikingReader(Contract):
    """How the router searches and reads OpenViking for a run's context (ADR 0015, ADR 0028).

    ``search`` is called with ``query`` and, under a grant that lists roots,
    with each root in ``root``; ``read`` with a found address in ``uri``.
    OpenViking's ``search`` records a session and is marked by its server as
    changing something, so the broker never offers it: ``find`` is the search.
    """

    search: CanonicalToolName = "openviking__find"
    query: ArgumentName = "query"
    root: ArgumentName = "target_uri"
    read: CanonicalToolName = "openviking__read"
    uri: ArgumentName = "uri"
    #: At most this many searches are made, and documents read.
    searches: int = Field(default=4, ge=0, le=16)
    resources: int = Field(default=4, ge=0, le=16)

    @model_validator(mode="after")
    def _apart(self) -> OpenVikingReader:
        if self.query == self.root:
            # The root would be written over the words searched for, or they over it.
            raise ValueError("context: OpenViking's search cannot take its query and root in one")
        return self


class ContextReaders(Contract):
    """The tools the router reads a run's context with, on this machine (ADR 0028).

    Each is held to the grant by the trusted policy's rules (``Readers.check``).
    Absent from the bindings: a request that names an issue is refused.
    """

    jira: tuple[JiraReader, ...] = Field(min_length=1, max_length=8)
    #: Absent: OpenViking is not read for a run's context.
    openviking: OpenVikingReader | None = Field(default=None, exclude_if=absent)
    #: At most this many issues besides the one the request names are read.
    links: int = Field(default=8, ge=0, le=32)

    @model_validator(mode="after")
    def _one_site_per_project(self) -> Self:
        held = shared_project(tuple(reader.projects for reader in self.jira))
        if held is not None:
            raise ValueError(
                f"context: Jira project '{held}' is read by two readers, and a key is asked of "
                "one site only"
            )
        return self


def shared_project(sites: tuple[tuple[str, ...], ...]) -> str | None:
    """A Jira project, or ``'*'``, that two sites' lists both name, if any (ADR 0028)."""
    seen: set[str] = set()
    for projects in sites:
        for project in dict.fromkeys(projects):
            if project in seen:
                return project
            seen.add(project)
    return None


class LocalBindings(VersionedContract):
    """Machine-local, never committed and never sent to a model."""

    identities: tuple[IdentityBinding, ...] = Field(min_length=1)
    projects: tuple[ProjectBinding, ...] = ()
    endpoints: tuple[EndpointBinding, ...] = ()
    accounts: tuple[AccountBinding, ...] = ()
    #: The client of each runtime adapter. An adapter without one runs nothing here.
    runtimes: tuple[RuntimeBinding, ...] = ()
    state_dir: str
    #: The operator's word that this machine's account files (``/etc/passwd``,
    #: ``/etc/group``) list every account that can write to a directory on the way
    #: to a workspace or an operator's directory, and that no other view of such a
    #: directory (another root, another mount, one that maps IDs) lets another
    #: account write: then a group of the router's user's own, with nobody else in
    #: it, is that user there (ADR 0024). Absent or false: a directory its group may
    #: write to is refused.
    private_groups: bool | None = Field(default=None, exclude_if=absent)
    #: The program that reads a ``vault:`` reference on this machine (ADR 0027). Absent: a
    #: ``vault:`` reference is not read here.
    vault: VaultBinding | None = Field(default=None, exclude_if=absent)
    #: The tools the router reads a run's context with (ADR 0028). Absent: a request that
    #: names an issue is refused.
    context: ContextReaders | None = Field(default=None, exclude_if=absent)

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not is_canonical_path(self.state_dir):
            raise ValueError("state_dir is a canonical absolute path")
        names = (
            tuple(binding.project for binding in self.projects),
            tuple(endpoint.name for endpoint in self.endpoints),
            tuple(account.name for account in self.accounts),
            tuple(identity.credential for identity in self.identities),
        )
        if not all(unique(group) for group in names):
            raise ValueError("binding names and identity credentials must be unique")
        if not unique(tuple(runtime.runtime_adapter for runtime in self.runtimes)):
            raise ValueError("a runtime adapter has one client on a machine")
        tools = tuple(e.credential for e in self.endpoints if e.credential is not None)
        callers = {identity.credential for identity in self.identities}
        if not unique(tools) or callers & set(tools):
            raise ValueError(
                "an endpoint credential belongs to one endpoint and is never a caller's credential"
            )
        return self
