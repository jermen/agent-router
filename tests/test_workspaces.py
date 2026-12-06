"""Workspaces of a run: its own repository, writers' directories, snapshots, integration."""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

import pytest

from agent_router.config.repository import GitDirectory, git_directory
from agent_router.ledger.artifacts import ArtifactError, Artifacts, digest
from agent_router.ledger.workspaces import (
    Change,
    Conflict,
    Refused,
    WorkspaceError,
    Workspaces,
    sweep,
)

RUN = "run_" + "5" * 32


def _into(spaces: Workspaces) -> GitDirectory:
    """The person's repository as a run is accepted for it: which directory it is now."""
    found = git_directory(os.fspath(spaces.person))
    assert found is not None
    return found


def _git(root: Path, *arguments: str) -> str:
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.fspath(root.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Person",
        "GIT_AUTHOR_EMAIL": "person@example.org",
        "GIT_COMMITTER_NAME": "Person",
        "GIT_COMMITTER_EMAIL": "person@example.org",
    }
    done = subprocess.run(
        ["git", "-C", os.fspath(root), *arguments],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _private(spaces: Workspaces, *arguments: str) -> str:
    """git in the run's own repository."""
    return _git(spaces.git_dir, "--git-dir", os.fspath(spaces.git_dir), *arguments)


@pytest.fixture(params=["sha1", "sha256"])
def repository(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    """A person's repository with two files and an ignore rule, in either object format."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main", f"--object-format={request.param}")
    (root / "docs").mkdir()
    (root / "docs" / "a.md").write_text("a\n")
    (root / "src").mkdir()
    (root / "src" / "b.py").write_text("b = 1\n")
    (root / ".gitignore").write_text("build/\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "first")
    return root


def _workspaces(repository: Path, tmp_path: Path) -> Workspaces:
    directory = tmp_path / "state" / "runs" / RUN
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    spaces = Workspaces(repository, directory, RUN, _git(repository, "rev-parse", "HEAD"))
    spaces.open()
    return spaces


def _seen(root: Path) -> tuple[str, str, str, list[str]]:
    """What the person sees of their checkout: HEAD, branch, status and branches."""
    return (
        _git(root, "rev-parse", "HEAD"),
        _git(root, "rev-parse", "--abbrev-ref", "HEAD"),
        _git(root, "status", "--porcelain"),
        sorted(_git(root, "branch", "--format=%(refname)").splitlines()),
    )


def test_a_writer_s_work_is_checked_committed_and_handed_over_once(
    repository: Path, tmp_path: Path
) -> None:
    (repository / "docs" / "a.md").write_text("the person's own edit\n")
    before = _seen(repository)
    refs = _git(repository, "for-each-ref")
    spaces = _workspaces(repository, tmp_path)
    lease = spaces.worktree("arun_1", spaces.base)
    assert (lease.path / "docs" / "a.md").read_text() == "a\n"
    assert not (lease.path / ".git").exists()
    (lease.path / "docs" / "a.md").write_text("A\n")
    (lease.path / "docs" / "new.md").write_text("new\n")
    (lease.path / "build").mkdir()
    (lease.path / "build" / "out.bin").write_bytes(b"\0")
    change = spaces.collect(lease, ["docs/**"])
    assert isinstance(change, Change)
    assert change.paths == ("docs/a.md", "docs/new.md")
    assert change.ignored == ("build/",) or "build/out.bin" in change.ignored[0]
    assert _private(spaces, "rev-parse", f"{change.commit}^") == spaces.base
    assert _private(spaces, "rev-parse", spaces.ref("arun_1")) == change.commit
    head = spaces.integrate(change, "integrate")
    assert head == change.commit == spaces.head()
    spaces.release(lease)
    assert not lease.path.exists()
    # During the run nothing of it is in the person's repository: no ref, no object.
    assert _git(repository, "for-each-ref") == refs
    with pytest.raises(subprocess.CalledProcessError):
        _git(repository, "cat-file", "-e", head)
    branch = spaces.publish(head, _into(spaces))
    assert branch == f"refs/heads/autoroute/{RUN}"
    assert spaces.publish(head, _into(spaces)) == branch
    assert _git(repository, "rev-parse", branch) == head
    assert _git(repository, "fsck", "--no-progress", "--connectivity-only") == ""
    # The person's checkout, edit and branch are as they were; only the run branch is new.
    after = _seen(repository)
    assert after[:3] == before[:3]
    assert after[3] == sorted([*before[3], branch])
    assert (repository / "docs" / "a.md").read_text() == "the person's own edit\n"
    assert b"+A" in spaces.diff(spaces.base, head)
    assert spaces.changed(spaces.base, head) == ("docs/a.md", "docs/new.md")


def test_the_repository_s_own_programs_are_never_run(repository: Path, tmp_path: Path) -> None:
    """Filters, hooks and text conversion the person's repository configures run for no run."""
    ran = tmp_path / "ran"
    (repository / ".gitattributes").write_text("*.md filter=boom diff=boom\n")
    _git(repository, "add", ".gitattributes")
    _git(repository, "commit", "-q", "-m", "attributes")
    hooks = repository / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    for hook in ("post-checkout", "pre-commit", "reference-transaction", "post-index-change"):
        (hooks / hook).write_text(f"#!/bin/sh\ntouch {ran}-{hook}\n")
        (hooks / hook).chmod(0o755)
    for setting, value in (
        ("filter.boom.clean", f"touch {ran}-clean; cat"),
        ("filter.boom.smudge", f"touch {ran}-smudge; cat"),
        ("filter.boom.process", f"touch {ran}-process"),
        ("diff.boom.textconv", f"touch {ran}-textconv; cat"),
        ("core.fsmonitor", f"touch {ran}-fsmonitor"),
    ):
        _git(repository, "config", setting, value)
    spaces = _workspaces(repository, tmp_path)
    lease = spaces.worktree("arun_1", spaces.base)
    (lease.path / "docs" / "a.md").write_text("A\n")
    change = spaces.collect(lease, ["docs/**"])
    assert isinstance(change, Change)
    head = spaces.integrate(change, "one")
    assert isinstance(head, str)
    spaces.snapshot(head)
    spaces.diff(spaces.base, head)
    spaces.publish(head, _into(spaces))
    assert spaces.contains_base()
    assert sorted(path.name for path in tmp_path.iterdir() if path.name.startswith("ran")) == []
    # Written as the writer left it, not as a clean filter would have made it.
    assert _git(repository, "cat-file", "-p", f"{head}:docs/a.md") == "A"


@pytest.mark.parametrize(
    ("make", "why"),
    [
        (lambda w: (w / "src" / "b.py").write_text("b = 2\n"), "outside its write scope"),
        (lambda w: (w / "docs" / "out").symlink_to("../../etc"), "leads out of the repository"),
        (lambda w: (w / "docs" / "abs").symlink_to("/etc/passwd"), "leads out of the repository"),
        (
            lambda w: (
                subprocess.run(["git", "init", "-q", os.fspath(w / "docs" / "nested")], check=True)
                and (w / "docs" / "nested" / "f").write_text("x")
                and subprocess.run(
                    [
                        "git",
                        "-C",
                        os.fspath(w / "docs" / "nested"),
                        "-c",
                        "user.name=x",
                        "-c",
                        "user.email=x@x",
                        "commit",
                        "-q",
                        "--allow-empty",
                        "-m",
                        "x",
                    ],
                    check=True,
                )
            ),
            "repository inside the repository",
        ),
    ],
    ids=["outside-scope", "relative-link-out", "absolute-link", "nested-repository"],
)
def test_work_that_breaks_the_rules_is_refused_and_not_kept(
    repository: Path, tmp_path: Path, make: object, why: str
) -> None:
    spaces = _workspaces(repository, tmp_path)
    lease = spaces.worktree("arun_1", spaces.base)
    make(lease.path)  # type: ignore[operator]
    refused = spaces.collect(lease, ["docs/**"])
    assert isinstance(refused, Refused) and why in refused.reason
    with pytest.raises(subprocess.CalledProcessError):
        _private(spaces, "rev-parse", "--verify", "--quiet", spaces.ref("arun_1"))
    assert spaces.head() == spaces.base


def test_a_link_is_followed_through_the_tree_it_will_be_in(
    repository: Path, tmp_path: Path
) -> None:
    """Where a link leads is read from the committed tree, links on its way included."""
    (repository / "up").symlink_to("..")
    (repository / "docs" / "here").symlink_to("a.md")
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", "links")
    for name, make, kept in (
        # The person's own link that leaves the repository is theirs, as it was.
        ("untouched", lambda w: (w / "docs" / "a.md").write_text("A\n"), True),
        ("through-own-link", lambda w: (w / "docs" / "x").symlink_to("../up/etc"), False),
        ("chain", lambda w: (w / "docs" / "y").symlink_to("here/../../.."), False),
        ("inside-chain", lambda w: (w / "docs" / "z").symlink_to("here"), True),
        ("cycle", lambda w: _cycle(w / "docs"), False),
        ("into-git", lambda w: (w / "docs" / "g").symlink_to("../.git/config"), False),
        ("dangling", lambda w: (w / "docs" / "d").symlink_to("missing/file"), True),
    ):
        spaces = Workspaces(
            repository,
            tmp_path / "state" / name,
            RUN,
            _git(repository, "rev-parse", "HEAD"),
        )
        (tmp_path / "state" / name).mkdir(parents=True)
        spaces.open()
        lease = spaces.worktree("arun_1", spaces.base)
        make(lease.path)
        got = spaces.collect(lease, ["docs/**"])
        assert isinstance(got, Change) is kept, (name, got)


def _cycle(directory: Path) -> None:
    (directory / "c1").symlink_to("c2")
    (directory / "c2").symlink_to("c1")


def test_a_link_inside_the_repository_is_work_like_any_other(
    repository: Path, tmp_path: Path
) -> None:
    spaces = _workspaces(repository, tmp_path)
    lease = spaces.worktree("arun_1", spaces.base)
    (lease.path / "docs" / "link.md").symlink_to("a.md")
    change = spaces.collect(lease, ["docs/**"])
    assert isinstance(change, Change) and change.paths == ("docs/link.md",)


def test_a_git_pointer_a_writer_leaves_does_not_redirect_the_router(
    repository: Path, tmp_path: Path
) -> None:
    """A writer can leave a ``.git`` that points elsewhere. The router does not read it."""
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    spaces = _workspaces(repository, tmp_path)
    lease = spaces.worktree("arun_1", spaces.base)
    (lease.path / ".git").write_text(f"gitdir: {other / '.git'}\n")
    (lease.path / "docs" / "a.md").write_text("A\n")
    change = spaces.collect(lease, ["docs/**"])
    assert isinstance(change, Change) and change.paths == ("docs/a.md",)
    assert _git(other, "for-each-ref") == ""


def test_parallel_writers_are_put_together_and_overlapping_ones_conflict(
    repository: Path, tmp_path: Path
) -> None:
    spaces = _workspaces(repository, tmp_path)
    first = spaces.worktree("arun_1", spaces.base)
    second = spaces.worktree("arun_2", spaces.base)
    third = spaces.worktree("arun_3", spaces.base)
    (first.path / "docs" / "a.md").write_text("first\n")
    (second.path / "src" / "b.py").write_text("b = 2\n")
    (third.path / "docs" / "a.md").write_text("third\n")
    one = spaces.collect(first, ["docs/**"])
    two = spaces.collect(second, ["src/**"])
    three = spaces.collect(third, ["docs/**"])
    assert isinstance(one, Change) and isinstance(two, Change) and isinstance(three, Change)
    after_one = spaces.integrate(one, "one")
    after_two = spaces.integrate(two, "two")
    assert isinstance(after_two, str) and after_two != two.commit
    assert _private(spaces, "rev-parse", f"{after_two}^") == after_one
    assert spaces.changed(spaces.base, after_two) == ("docs/a.md", "src/b.py")
    clash = spaces.integrate(three, "three")
    assert clash == Conflict("arun_3", ("docs/a.md",))
    assert spaces.head() == after_two


def test_a_directory_and_a_file_of_its_name_conflict(repository: Path, tmp_path: Path) -> None:
    spaces = _workspaces(repository, tmp_path)
    first = spaces.worktree("arun_1", spaces.base)
    second = spaces.worktree("arun_2", spaces.base)
    (first.path / "docs" / "x").mkdir()
    (first.path / "docs" / "x" / "y.md").write_text("y\n")
    (second.path / "docs" / "x").write_text("a file\n")
    one = spaces.collect(first, ["docs/**"])
    two = spaces.collect(second, ["docs/**"])
    assert isinstance(one, Change) and isinstance(two, Change)
    spaces.integrate(one, "one")
    assert isinstance(spaces.integrate(two, "two"), Conflict)


def test_the_published_branch_is_never_moved_under_a_checkout(
    repository: Path, tmp_path: Path
) -> None:
    """The person checks the run branch out: later work of the run does not move it."""
    spaces = _workspaces(repository, tmp_path)
    first = spaces.worktree("arun_1", spaces.base)
    (first.path / "docs" / "a.md").write_text("edit 1\n")
    one = spaces.collect(first, ["docs/**"])
    assert isinstance(one, Change)
    head = spaces.integrate(one, "one")
    assert isinstance(head, str)
    branch = spaces.publish(head, _into(spaces))
    _git(repository, "checkout", "-q", branch.removeprefix("refs/heads/"))
    second = spaces.worktree("arun_2", head)
    (second.path / "docs" / "a.md").write_text("edit 2\n")
    two = spaces.collect(second, ["docs/**"])
    assert isinstance(two, Change)
    later = spaces.integrate(two, "two")
    assert isinstance(later, str) and later != head
    with pytest.raises(WorkspaceError):
        spaces.publish(later, _into(spaces))
    assert _git(repository, "rev-parse", "HEAD") == head
    assert _git(repository, "status", "--porcelain") == ""
    assert (repository / "docs" / "a.md").read_text() == "edit 1\n"


def test_a_snapshot_is_the_revision_and_cannot_be_changed(repository: Path, tmp_path: Path) -> None:
    # Packaging attributes change an archive, not the revision a reader is shown.
    (repository / ".gitattributes").write_text("docs/a.md export-ignore\nsrc/* export-subst\n")
    (repository / "src" / "b.py").write_text("b = '$Format:%H$'\n")
    (repository / "run.sh").write_text("#!/bin/sh\n")
    (repository / "run.sh").chmod(0o755)
    (repository / "link").symlink_to("docs/a.md")
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", "attributes")
    spaces = _workspaces(repository, tmp_path)
    snapshot = spaces.snapshot(spaces.base)
    assert (snapshot / "docs" / "a.md").read_text() == "a\n"
    assert (snapshot / "src" / "b.py").read_text() == "b = '$Format:%H$'\n"
    assert os.access(snapshot / "run.sh", os.X_OK)
    assert os.readlink(snapshot / "link") == "docs/a.md"
    listed = sorted(
        os.path.relpath(os.path.join(top, name), snapshot)
        for top, _, files in os.walk(snapshot)
        for name in files
    )
    assert listed == sorted(_git(repository, "ls-files").splitlines())
    assert not (snapshot / ".git").exists()
    if os.geteuid() != 0:
        with pytest.raises(PermissionError):
            (snapshot / "docs" / "a.md").write_text("changed")
        with pytest.raises(PermissionError):
            (snapshot / "docs" / "new.md").write_text("new")
    assert spaces.snapshot(spaces.base) == snapshot
    spaces.close()
    assert not snapshot.exists()


def test_readers_of_the_same_revision_get_the_same_snapshot(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spaces = _workspaces(repository, tmp_path)
    writing = spaces._write
    both = threading.Barrier(2)

    def slow(*arguments: object, **options: object) -> None:
        writing(*arguments, **options)  # type: ignore[arg-type]
        both.wait(timeout=10)

    monkeypatch.setattr(spaces, "_write", slow)
    found: list[Path | BaseException] = []

    def read() -> None:
        try:
            found.append(spaces.snapshot(spaces.base))
        except BaseException as error:  # noqa: BLE001 - reported below
            found.append(error)

    readers = [threading.Thread(target=read) for _ in range(2)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(timeout=30)
    assert len(found) == 2 and found[0] == found[1], found
    assert isinstance(found[0], Path) and (found[0] / "docs" / "a.md").read_text() == "a\n"
    assert [p.name for p in found[0].parent.iterdir()] == [found[0].name]


def test_what_a_run_leaves_is_swept(repository: Path, tmp_path: Path) -> None:
    spaces = _workspaces(repository, tmp_path)
    spaces.worktree("arun_1", spaces.base)
    spaces.snapshot(spaces.base)
    for name in ("private/arun_1", "questions/classify"):
        (spaces.directory / name).mkdir(parents=True)
    (spaces.directory / ".index.dead").write_bytes(b"")
    sweep(spaces.directory)
    assert sorted(p.name for p in spaces.directory.iterdir()) == ["git", "private", "questions"]
    sweep(spaces.directory, everything=True)
    assert sorted(p.name for p in spaces.directory.iterdir()) == ["git"]


def test_the_person_s_history_is_watched_not_changed(repository: Path, tmp_path: Path) -> None:
    spaces = _workspaces(repository, tmp_path)
    assert spaces.contains_base() and spaces.has(spaces.base)
    # The person rewrites their history: the run's base is no longer in it.
    _git(repository, "checkout", "-q", "--orphan", "fresh")
    _git(repository, "commit", "-q", "-m", "fresh", "--allow-empty")
    assert not spaces.contains_base()


def test_artifacts_are_kept_by_digest_and_read_back_checked(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    artifacts = Artifacts(state)
    name = artifacts.keep(b"patch")
    assert name == digest(b"patch")
    assert artifacts.keep(b"patch") == name
    assert artifacts.read(name) == b"patch"
    path = state / "artifacts" / name[7:9] / name[9:]
    assert oct(path.stat().st_mode & 0o777) == "0o400"
    path.chmod(0o600)
    path.write_bytes(b"other")
    with pytest.raises(ArtifactError):
        artifacts.read(name)
    with pytest.raises(ArtifactError):
        artifacts.read("../../etc/passwd")


# --- review round 2 ----------------------------------------------------------------------------


def _blob(repository: Path, data: bytes) -> str:
    done = subprocess.run(
        ["git", "-C", os.fspath(repository), "hash-object", "--stdin"],
        input=data,
        capture_output=True,
        check=True,
    )
    return done.stdout.decode().strip()


def test_a_directory_replaced_by_a_link_is_not_read_through(
    repository: Path, tmp_path: Path
) -> None:
    """Collection opens every directory on a path itself: a link on the way is not followed."""
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = b"the person's secret, outside the repository\n"
    (outside / "a.md").write_bytes(secret)
    spaces = _workspaces(repository, tmp_path)
    lease = spaces.worktree("arun_1", spaces.base)
    _remove_tree(lease.path / "docs")
    (lease.path / "docs").symlink_to(outside)
    got = spaces.collect(lease, ["docs/**", "docs"])
    if isinstance(got, Change):
        # The tracked file below the link is gone, never read through it.
        assert "docs/a.md" in got.paths
        assert _private(spaces, "ls-tree", "-r", got.commit, "docs/a.md") == ""
    blob = _blob(repository, secret)
    with pytest.raises(subprocess.CalledProcessError):
        _private(spaces, "cat-file", "-e", blob)


def _remove_tree(path: Path) -> None:
    for child in sorted(path.rglob("*"), reverse=True):
        child.unlink() if not child.is_dir() or child.is_symlink() else child.rmdir()
    path.rmdir()


def test_links_of_writers_put_together_are_checked_together(
    repository: Path, tmp_path: Path
) -> None:
    """Each link stays inside on its own; together one leads out. The branch does not move."""
    spaces = _workspaces(repository, tmp_path)
    first = spaces.worktree("arun_1", spaces.base)
    second = spaces.worktree("arun_2", spaces.base)
    (first.path / "docs" / "l").symlink_to("../src/deep/..")
    (second.path / "src" / "deep").symlink_to("..")
    one = spaces.collect(first, ["docs/**"])
    two = spaces.collect(second, ["src/**"])
    assert isinstance(one, Change) and isinstance(two, Change)
    head = spaces.integrate(one, "one")
    assert isinstance(head, str)
    assert spaces.integrate(two, "two") == Conflict("arun_2", ("docs/l",))
    assert spaces.head() == head


def test_published_objects_are_all_there_also_when_the_run_s_were_packed(
    repository: Path, tmp_path: Path
) -> None:
    spaces = _workspaces(repository, tmp_path)
    first = spaces.worktree("arun_1", spaces.base)
    (first.path / "docs" / "a.md").write_text("edit 1\n")
    one = spaces.collect(first, ["docs/**"])
    assert isinstance(one, Change)
    head = spaces.integrate(one, "one")
    assert isinstance(head, str)
    _private(spaces, "repack", "-a", "-d", "-q")
    second = spaces.worktree("arun_2", head)
    (second.path / "docs" / "a.md").write_text("edit 2\n")
    two = spaces.collect(second, ["docs/**"])
    assert isinstance(two, Change)
    later = spaces.integrate(two, "two")
    assert isinstance(later, str)
    branch = spaces.publish(later, _into(spaces))
    assert _git(repository, "rev-parse", branch) == later
    assert _git(repository, "fsck", "--no-progress", "--connectivity-only") == ""


def test_a_run_branch_name_that_is_a_symbolic_ref_is_not_written_through(
    repository: Path, tmp_path: Path
) -> None:
    spaces = _workspaces(repository, tmp_path)
    main = _git(repository, "rev-parse", "refs/heads/main")
    _git(repository, "symbolic-ref", f"refs/heads/{spaces.branch}", "refs/heads/main")
    lease = spaces.worktree("arun_1", spaces.base)
    (lease.path / "docs" / "a.md").write_text("A\n")
    change = spaces.collect(lease, ["docs/**"])
    assert isinstance(change, Change)
    head = spaces.integrate(change, "one")
    assert isinstance(head, str)
    with pytest.raises(WorkspaceError):
        spaces.publish(head, _into(spaces))
    assert _git(repository, "rev-parse", "refs/heads/main") == main


def test_collecting_holds_only_the_changed_bytes(repository: Path, tmp_path: Path) -> None:
    import tracemalloc

    for number in range(16):
        (repository / "docs" / f"big{number}.bin").write_bytes(os.urandom(1 << 20))
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", "big files")
    spaces = _workspaces(repository, tmp_path)
    lease = spaces.worktree("arun_1", spaces.base)
    tracemalloc.start()
    try:
        got = spaces.collect(lease, ["docs/**"])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert isinstance(got, Change) and got.empty
    assert peak < 4 * (1 << 20), peak


@pytest.mark.parametrize("change", ["removed", "a file", "something inside"])
def test_a_change_to_a_nested_repository_is_refused_not_dropped(
    repository: Path, tmp_path: Path, change: str
) -> None:
    pinned = _git(repository, "rev-parse", "HEAD")
    _git(repository, "update-index", "--add", "--cacheinfo", f"160000,{pinned},vendor/lib")
    _git(repository, "commit", "-q", "-m", "a submodule")
    spaces = _workspaces(repository, tmp_path)
    lease = spaces.worktree("arun_1", spaces.base)
    placeholder = lease.path / "vendor" / "lib"
    assert placeholder.is_dir() and not list(placeholder.iterdir())
    (lease.path / "vendor" / "notes.md").write_text("a sibling edit\n")
    if change == "removed":
        placeholder.rmdir()
    elif change == "a file":
        placeholder.rmdir()
        placeholder.write_text("release notes\n")
    else:
        (placeholder / "x.md").write_text("inside\n")
    got = spaces.collect(lease, ["vendor/**"])
    assert isinstance(got, Refused) and "nested repository" in got.reason, got


def test_an_untouched_nested_repository_lets_the_rest_be_work(
    repository: Path, tmp_path: Path
) -> None:
    pinned = _git(repository, "rev-parse", "HEAD")
    _git(repository, "update-index", "--add", "--cacheinfo", f"160000,{pinned},vendor/lib")
    _git(repository, "commit", "-q", "-m", "a submodule")
    spaces = _workspaces(repository, tmp_path)
    lease = spaces.worktree("arun_1", spaces.base)
    (lease.path / "vendor" / "notes.md").write_text("a sibling edit\n")
    got = spaces.collect(lease, ["vendor/**"])
    assert isinstance(got, Change) and got.paths == ("vendor/notes.md",)
