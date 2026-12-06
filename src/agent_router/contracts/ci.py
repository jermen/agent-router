"""What the git host has to enforce before a run branch may be pushed to it (ADR 0020).

The router's gate is the router's word. What keeps a change out of the default
branch and out of production whatever the router says is the host: branch
protection, required approvals by people, code owners of the files that define
CI and the router's policy, and deployment approval by somebody who is not the
router. ``HostSettings`` is how those settings read, as the host reports them;
``host_blockers`` says which of them do not hold. A setting the host did not
report is not known to hold, and blocks like one that does not.

Reading the settings from a real host belongs to the push (TCD-75); this
version pushes nothing (``deployed`` is always false), so nothing reads them yet.
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field

from .base import VersionedContract, glob_matches
from .project import ProjectConfig
from .result import Blocker

#: The router's own documents in a repository: a change of them needs a code owner.
ROUTER_DOCUMENTS = ".agent-router/**"


class HostSettings(VersionedContract):
    """The settings of one repository on its git host, as the host reports them.

    ``None`` is a setting the host did not report: not known to hold.
    """

    #: Nobody pushes to the default branch; it moves only by merge.
    default_branch_protected: bool | None = None
    #: A merge needs a pipeline of the merged revision that succeeded.
    pipeline_must_succeed: bool | None = None
    #: How many people's approvals a merge needs.
    approvals_required: int | None = Field(default=None, ge=0, le=20)
    #: Whether the author or a committer of a change may approve it.
    author_may_approve: bool | None = None
    #: Whether a new commit takes the approvals given before it back.
    approvals_reset_on_push: bool | None = None
    #: The paths a code owner must approve a change of, as the host's rules name them.
    code_owner_paths: tuple[str, ...] | None = None
    #: Whether a pipeline of a run branch (``autoroute/*``) can read a protected
    #: variable or reach a deployment environment.
    run_branch_secrets: bool | None = None
    #: Whether a deployment needs a person's approval.
    deployment_approval_required: bool | None = None
    #: Whether the router's own identity may deploy or approve a deployment.
    router_may_deploy: bool | None = None


_MAGIC = frozenset("*?[")


def _literal(path: str) -> bool:
    return not _MAGIC & set(path)


def _contains(owned: str, required: str) -> bool:
    """Whether every path ``required`` names is a path ``owned`` names, as far as can be shown.

    Shown only by rules that hold for every path: the same glob; ``**``; a
    directory's ``dir/**`` for anything below that directory; any glob for a
    single path it matches. Anything else is not shown, and blocks: ``ci/*``
    does not cover ``ci/**``, whose files may lie deeper.
    """
    if owned in (required, "**") or (_literal(required) and glob_matches(owned, required)):
        return True
    if owned.endswith("/**"):
        directory = owned[: -len("**")]
        return _literal(directory) and required.startswith(directory)
    return False


def _covered(path: str, owned: Iterable[str]) -> bool:
    """Whether the code owners' paths are shown to name every path a required glob names."""
    return any(_contains(glob, path) for glob in owned)


def host_blockers(project: ProjectConfig, settings: HostSettings) -> tuple[Blocker, ...]:
    """Which of the host's settings do not hold, each a blocker of a push for CI."""
    found: list[str] = []
    if settings.default_branch_protected is not True:
        found.append("the default branch is not known to be protected")
    if settings.pipeline_must_succeed is not True:
        found.append("a merge is not known to need a pipeline that succeeded")
    if settings.approvals_required is None or settings.approvals_required < 1:
        found.append("a merge is not known to need a person's approval")
    if settings.author_may_approve is not False:
        found.append("the author of a change is not known to be unable to approve it")
    if settings.approvals_reset_on_push is not True:
        found.append("an approval is not known to be taken back by a later commit")
    owned = settings.code_owner_paths
    defining = {
        ROUTER_DOCUMENTS,
        *(path for check in project.checks for path in check.ci_definition),
    }
    if owned is None:
        found.append("the code owners' paths are not known")
    else:
        for path in sorted(defining):
            if not _covered(path, owned):
                found.append(f"a change of {path} is not known to need a code owner's approval")
    if settings.run_branch_secrets is not False:
        found.append("a run branch's pipeline is not known to be kept from protected secrets")
    if settings.deployment_approval_required is not True:
        found.append("a deployment is not known to need a person's approval")
    if settings.router_may_deploy is not False:
        found.append("the router's identity is not known to be unable to deploy")
    return tuple(Blocker(code="policy_denied", message=message) for message in found)
