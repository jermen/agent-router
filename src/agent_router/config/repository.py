"""What a repository says about itself, read from a commit and never from a worktree.

A project's configuration and policy are judged as they were committed at the
revision a run is pinned to. A worker's worktree, the index and uncommitted
edits do not exist for this module: it asks git for objects.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..contracts import ProjectConfig, ProjectPolicy
from .documents import MAX_BYTES, ConfigError, Problem, content_digest, decode, parse

PROJECT_FILE = ".agent-router/project.yaml"
POLICY_FILE = ".agent-router/policy.yaml"

_REVISION = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_REGULAR_FILE_MODES = {"100644", "100755"}


#: Reading configuration contacts nobody. A partial clone would fetch a missing
#: object from its remote, so two things say no. An allowlist of transports that
#: is set and names none lets no protocol through, whatever a repository's or a
#: user's configuration allows (``protocol.<name>.allow`` does not override it).
#: That one does not depend on how new git is. And lazy fetching is switched off
#: where git knows the switch, which the git of the CI image (2.39.5) does.
#: Either is enough for a missing object to be an error.
_NO_TRANSPORT = {"GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"}


class GitError(Exception):
    """git did not answer. The message never contains repository content."""


def _git(root: str, *arguments: str) -> bytes:
    """Run a read-only git command in a repository, inheriting nothing that could redirect it."""
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/nonexistent"),
        "LC_ALL": "C",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        **_NO_TRANSPORT,
    }
    # A replacement ref would let a commit be read as a tree it does not have.
    command = [
        "git",
        "--no-optional-locks",
        "--no-replace-objects",
        "-c",
        "core.fsmonitor=false",
        "-C",
        root,
        *arguments,
    ]
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, arguments validated by the callers
            command, env=environment, capture_output=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitError(f"git {arguments[0]} did not run: {type(error).__name__}") from None
    if done.returncode != 0:
        raise GitError(f"git {arguments[0]} failed with status {done.returncode}")
    return done.stdout


def toplevel(cwd: str) -> str | None:
    """The repository that really contains a directory, with every link resolved.

    ``None`` when the directory does not exist or is in no repository. A linked
    worktree and a repository nested in another one have their own top level;
    neither is the repository around it.
    """
    try:
        # A relative path is read against the process's own directory, and that
        # can be gone: no directory, no repository.
        real = os.path.realpath(cwd)
    except OSError:
        return None
    if not os.path.isdir(real):
        return None
    try:
        answer = _git(real, "rev-parse", "--show-toplevel")
    except GitError:
        return None
    path = answer.decode("utf-8", "replace").rstrip("\n")
    if not path:
        return None
    try:
        top = os.path.realpath(path)
    except OSError:
        return None
    # A repository can be configured to call any directory its work tree. The top
    # level counts only when the directory that was asked about is inside it.
    if real != top and not real.startswith(top.rstrip(os.sep) + os.sep):
        return None
    return top


def head(root: str) -> str:
    """The commit a workspace is at: the revision a run submitted now is pinned to."""
    answer = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").decode().strip()
    if not _REVISION.fullmatch(answer):
        raise GitError("git rev-parse did not name a commit")
    return answer


def blob(root: str, revision: str, path: str) -> bytes | None:
    """A regular file as committed at a revision, or ``None`` when the commit has none there.

    A symbolic link is not a file here: a repository cannot point its policy at
    something outside of what was committed.
    """
    if not _REVISION.fullmatch(revision):
        raise GitError("not a full revision")
    listing = _git(root, "ls-tree", "-z", "--full-tree", revision, "--", path)
    if not listing:
        return None
    meta, _, name = listing.rstrip(b"\0").partition(b"\t")
    mode, kind, object_id = meta.decode().split()
    if name.decode("utf-8", "replace") != path or kind != "blob":
        return None
    if mode not in _REGULAR_FILE_MODES:
        raise GitError("the path is not a regular file in that commit")
    size = int(_git(root, "cat-file", "-s", object_id).decode().strip())
    if size > MAX_BYTES:
        raise GitError("the file is larger than a configuration document")
    return _git(root, "cat-file", "blob", object_id)


@dataclass(frozen=True)
class ProjectDefinition:
    """A repository's configuration and policy at one revision."""

    revision: str
    config: ProjectConfig
    policy: ProjectPolicy
    config_digest: str
    policy_digest: str


def files(root: str, revision: str) -> frozenset[str]:
    """The paths of every file a commit has, relative to the repository root."""
    if not _REVISION.fullmatch(revision):
        raise GitError("not a full revision")
    listing = _git(root, "ls-tree", "-r", "-z", "--name-only", "--full-tree", revision)
    return frozenset(name.decode("utf-8", "replace") for name in listing.split(b"\0") if name)


def read_definition(root: str | Path, revision: str) -> ProjectDefinition:
    """Both project documents as committed at ``revision``.

    Raises ``ConfigError`` when one is missing, is not a regular file, or does
    not validate. There is no default policy: a repository that says nothing has
    not opted in.
    """
    problems: list[Problem] = []
    documents = {}
    for name, contract in ((PROJECT_FILE, ProjectConfig), (POLICY_FILE, ProjectPolicy)):
        try:
            data = blob(str(root), revision, name)
        except GitError as error:
            problems.append(Problem(name, "(file)", str(error)))
            continue
        if data is None:
            problems.append(Problem(name, "(file)", "not committed at the pinned revision"))
            continue
        try:
            documents[name] = parse(contract, decode(data, name), name, foreign=True)
        except ConfigError as error:
            problems.extend(error.problems)
    if problems:
        raise ConfigError(problems)
    config, policy = documents[PROJECT_FILE], documents[POLICY_FILE]
    assert isinstance(config, ProjectConfig)
    assert isinstance(policy, ProjectPolicy)
    return ProjectDefinition(
        revision=revision,
        config=config,
        policy=policy,
        config_digest=content_digest(config),
        policy_digest=content_digest(policy),
    )
