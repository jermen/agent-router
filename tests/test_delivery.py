"""An accepted patch written into the caller's working tree (ADR 0023, TCD-88).

The delivery on its own: the versions of each path the patch changes (the
base's and the patch's), the working tree as a directory on disk, and the
router's three-way merge (``Workspaces.merge``, ``git merge-file`` on copies).
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agent_router.config.repository import GitDirectory, git_directory
from agent_router.contracts.base import is_repository_path
from agent_router.contracts.evidence import RevisionSubject
from agent_router.contracts.result import Delivery
from agent_router.ledger import delivery
from agent_router.ledger.delivery import EXECUTABLE, FILE, LINK, Side, deliver, look, side_digest
from agent_router.ledger.workspaces import WorkspaceError, Workspaces

SUBJECT = RevisionSubject(
    base_revision="1" * 40, head_revision="2" * 40, diff_digest="sha256:" + "3" * 64
)


def _file(text: str, mode: str = FILE) -> Side:
    return Side(mode, text.encode())


@pytest.fixture
def merge(tmp_path: Path) -> delivery.Merge:
    """The router's merge, on a run's repository of its own."""
    person = tmp_path / "person"
    person.mkdir()
    subprocess.run(["git", "init", "-q", str(person)], check=True)
    run = tmp_path / "run"
    run.mkdir()
    return Workspaces(person, run, "run_" + "0" * 32, "4" * 40).merge


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "a.md").write_text("one\ntwo\nthree\nfour\nfive\nsix\nseven\n")
    (root / "docs" / "b.md").write_text("Beta\n")
    return root


def _given(
    tree: Path,
    versions: dict[str, tuple[Side | None, Side | None]],
    merge: delivery.Merge,
    *,
    journal: Callable[[dict[str, object]], None] | None = None,
    directory: GitDirectory | None = None,
    converted: dict[str, str] | None = None,
) -> Delivery:
    kept: list[dict[str, object]] = []
    return deliver(
        subject=SUBJECT,
        directory=directory if directory is not None else git_directory(str(tree)),
        root=str(tree),
        versions=versions,
        merge=merge,
        journal=journal or kept.append,
        converted=converted,
    )


def _snapshot(root: Path) -> dict[str, tuple[int, bytes]]:
    found = {}
    for top, _, files in os.walk(root):
        for name in files:
            path = Path(top) / name
            found[str(path.relative_to(root))] = (
                stat.S_IMODE(path.lstat().st_mode),
                os.readlink(path).encode() if path.is_symlink() else path.read_bytes(),
            )
    return found


A = "one\ntwo\nthree\nfour\nfive\nsix\nseven\n"


def test_a_patch_on_an_unchanged_tree_is_written_as_plain_files(
    tree: Path, merge: delivery.Merge
) -> None:
    (tree / "docs" / "b.md").chmod(0o600)
    done = _given(
        tree,
        {
            "docs/a.md": (_file(A), _file(A.replace("two", "TWO"))),
            "docs/b.md": (_file("Beta\n"), _file("Beta\n", EXECUTABLE)),
            "new/deep/c.md": (None, _file("Gamma\n")),
            "docs/link": (None, Side(LINK, b"a.md")),
        },
        merge,
    )
    assert done.state == "applied", done.explanation
    assert done.paths == ("docs/a.md", "docs/b.md", "docs/link", "new/deep/c.md")
    assert done.merged == ()
    assert (tree / "docs" / "a.md").read_text() == A.replace("two", "TWO")
    # The tree's own permission bits, with the patch's executable bit.
    assert stat.S_IMODE((tree / "docs" / "b.md").stat().st_mode) == 0o700
    assert (tree / "new" / "deep" / "c.md").read_text() == "Gamma\n"
    assert os.readlink(tree / "docs" / "link") == "a.md"
    # Nothing of the router's is left beside the files.
    assert not [one for one in tree.rglob(".*autoroute-*")]


def test_a_removed_file_is_removed_and_a_file_already_as_the_patch_leaves_it_stays(
    tree: Path, merge: delivery.Merge
) -> None:
    before = (tree / "docs" / "a.md").stat().st_ino
    done = _given(
        tree,
        {"docs/a.md": (_file("old\n"), _file(A)), "docs/b.md": (_file("Beta\n"), None)},
        merge,
    )
    assert done.state == "applied" and done.paths == ("docs/a.md", "docs/b.md")
    assert not (tree / "docs" / "b.md").exists()
    # Already there: not written again.
    assert (tree / "docs" / "a.md").stat().st_ino == before


def test_the_tree_s_own_change_of_a_file_is_merged_with_the_patch(
    tree: Path, merge: delivery.Merge
) -> None:
    (tree / "docs" / "a.md").write_text(A.replace("seven", "SEVEN"))
    done = _given(tree, {"docs/a.md": (_file(A), _file(A.replace("one", "ONE")))}, merge)
    assert done.state == "applied" and done.merged == ("docs/a.md",)
    assert (tree / "docs" / "a.md").read_text() == A.replace("one", "ONE").replace("seven", "SEVEN")


@pytest.mark.parametrize(
    ("base", "head", "there", "said"),
    [
        (A, A.replace("two", "2"), A.replace("two", "zwei"), "do not merge"),
        (None, "new\n", "the person's own\n", "has another file there"),
        (A, None, A.replace("two", "zwei"), "the patch removes it"),
        (A, A.replace("two", "2"), None, "the working tree removed it"),
        ("\0binary", "\0binary2", "\0binary3", "do not merge"),
    ],
)
def test_one_path_that_does_not_merge_writes_nothing(
    tree: Path,
    merge: delivery.Merge,
    base: str | None,
    head: str | None,
    there: str | None,
    said: str,
) -> None:
    target = tree / "docs" / "a.md"
    if there is None:
        target.unlink()
    else:
        target.write_text(there)
    before = _snapshot(tree)
    done = _given(
        tree,
        {
            "docs/a.md": (
                None if base is None else _file(base),
                None if head is None else _file(head),
            ),
            "docs/b.md": (_file("Beta\n"), _file("Beta, changed\n")),
        },
        merge,
    )
    assert done.state == "conflicted" and done.conflicts == ("docs/a.md",)
    assert done.paths == () and said in done.explanation
    assert _snapshot(tree) == before


def test_a_mode_either_side_changed_is_kept_and_links_both_changed_do_not_merge(
    tree: Path, merge: delivery.Merge
) -> None:
    (tree / "docs" / "a.md").write_text(A.replace("seven", "7"))
    (tree / "docs" / "a.md").chmod(0o750)
    done = _given(tree, {"docs/a.md": (_file(A), _file(A.replace("one", "1")))}, merge)
    assert done.state == "applied" and done.merged == ("docs/a.md",)
    assert stat.S_IMODE((tree / "docs" / "a.md").stat().st_mode) == 0o750
    os.symlink("b.md", tree / "docs" / "link")
    done = _given(tree, {"docs/link": (Side(LINK, b"a.md"), Side(LINK, b"x.md"))}, merge)
    assert done.state == "conflicted" and done.conflicts == ("docs/link",)
    assert "a link" in done.explanation


def test_a_link_on_the_way_is_not_followed(
    tmp_path: Path, tree: Path, merge: delivery.Merge
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.md").write_text(A)
    (tree / "docs" / "a.md").unlink()
    (tree / "docs" / "b.md").unlink()
    (tree / "docs").rmdir()
    (tree / "docs").symlink_to(outside)
    done = _given(tree, {"docs/a.md": (_file(A), _file("written outside?\n"))}, merge)
    assert done.state == "conflicted" and done.conflicts == ("docs/a.md",)
    assert "not a directory" in done.explanation
    assert (outside / "a.md").read_text() == A


def test_another_directory_under_the_root_s_name_is_not_written(
    tmp_path: Path, tree: Path, merge: delivery.Merge
) -> None:
    recorded = git_directory(str(tree))
    tree.rename(tmp_path / "moved")
    (tree / "docs").mkdir(parents=True)
    (tree / "docs" / "a.md").write_text(A)
    done = _given(tree, {"docs/a.md": (_file(A), _file("changed\n"))}, merge, directory=recorded)
    assert done.state == "failed" and done.paths == ()
    assert "not the directory the run was accepted for" in done.explanation
    assert (tree / "docs" / "a.md").read_text() == A
    assert (tmp_path / "moved" / "docs" / "a.md").read_text() == A


def test_a_tree_recorded_for_another_path_or_not_at_all_is_not_written(
    tree: Path, merge: delivery.Merge
) -> None:
    versions = {"docs/a.md": (_file(A), _file("changed\n"))}
    elsewhere = GitDirectory("/elsewhere", 1, 2)
    for recorded in (elsewhere, None):
        done = deliver(
            subject=SUBJECT,
            directory=recorded,
            root=str(tree),
            versions=versions,
            merge=merge,
            journal=lambda _: None,
        )
        assert done.state == "failed" and "not recorded" in done.explanation
    assert (tree / "docs" / "a.md").read_text() == A


def test_a_file_changed_while_the_patch_is_written_puts_back_what_was_written(
    tree: Path, merge: delivery.Merge
) -> None:
    before = _snapshot(tree)

    def meanwhile(_: dict[str, object]) -> None:
        # The person saves docs/b.md after the comparison and before its turn.
        (tree / "docs" / "b.md").write_text("Beta, the person's\n")
        before["docs/b.md"] = (before["docs/b.md"][0], b"Beta, the person's\n")

    done = _given(
        tree,
        {
            "docs/a.md": (_file(A), _file(A.replace("one", "1"))),
            "deeper/new.md": (None, _file("new\n")),
            "docs/b.md": (_file("Beta\n"), _file("Beta, the run's\n")),
        },
        merge,
        journal=meanwhile,
    )
    assert done.state == "failed" and done.paths == ()
    assert "docs/b.md changed in the working tree" in done.explanation
    assert "everything written was put back" in done.explanation
    assert _snapshot(tree) == before
    # The directory the delivery made is gone again.
    assert not (tree / "deeper").exists()


def test_a_write_that_fails_puts_back_what_was_written_with_its_own_bits(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tree / "docs" / "a.md").chmod(0o640)
    inode = (tree / "docs" / "a.md").stat().st_ino
    before = _snapshot(tree)
    stage = delivery._stage

    def failing(directory: int, name: str, was: Any, now: Any) -> Side:
        if ".b.md." in name:
            raise OSError(28, "No space left on device")
        return stage(directory, name, was, now)

    monkeypatch.setattr(delivery, "_stage", failing)
    old = os.umask(0o022)
    try:
        done = _given(
            tree,
            {
                "docs/a.md": (_file(A), _file(A.replace("one", "1"))),
                "docs/b.md": (_file("Beta\n"), _file("Beta2\n")),
            },
            merge,
        )
    finally:
        os.umask(old)
    assert done.state == "failed" and "No space left" in done.explanation
    assert done.paths == () and "everything written was put back" in done.explanation
    # The tree's very file is back, its bits as they were: not a copy made under the umask.
    assert _snapshot(tree) == before
    assert (tree / "docs" / "a.md").stat().st_ino == inode


def test_a_written_file_changed_again_is_not_put_back_and_is_named(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = delivery._stage

    def failing(directory: int, name: str, was: Any, now: Any) -> Side:
        if ".b.md." in name:
            # The person changes the file written a moment ago, then the next write fails.
            (tree / "docs" / "a.md").write_text("the person's, after the run's\n")
            raise OSError(5, "Input/output error")
        return stage(directory, name, was, now)

    monkeypatch.setattr(delivery, "_stage", failing)
    done = _given(
        tree,
        {
            "docs/a.md": (_file(A), _file(A.replace("one", "1"))),
            "docs/b.md": (_file("Beta\n"), _file("Beta2\n")),
        },
        merge,
    )
    assert done.state == "failed"
    assert "changed since and were left as they are: docs/a.md" in done.explanation
    assert (tree / "docs" / "a.md").read_text() == "the person's, after the run's\n"
    # The tree's former file is not lost: it is beside it, and named.
    [former] = done.left
    assert done.paths == ("docs/a.md",) and "left beside it" in done.explanation
    assert (tree / former).read_text() == A


@pytest.mark.parametrize("meanwhile", ["saved", "chmod"])
def test_a_change_between_the_comparison_and_the_swap_is_put_back(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    """An editor's save (or a chmod) right before the file is swapped: it is what comes back."""
    rename = delivery._rename
    target = tree / "docs" / "a.md"

    def saving(directory: int, old: str, new: str, flags: int) -> None:
        if new == "a.md" and flags == delivery._RENAME_EXCHANGE and target.read_text() == A:
            if meanwhile == "saved":
                target.write_text("the editor's save\n")
            else:
                target.chmod(0o600)
        rename(directory, old, new, flags)

    monkeypatch.setattr(delivery, "_rename", saving)
    done = _given(tree, {"docs/a.md": (_file(A), _file(A.replace("one", "1")))}, merge)
    assert done.state == "failed" and done.paths == ()
    assert "docs/a.md changed in the working tree" in done.explanation
    if meanwhile == "saved":
        assert target.read_text() == "the editor's save\n"
    else:
        assert target.read_text() == A and stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not [one for one in tree.rglob(".*autoroute-*")]


def test_a_new_file_is_never_put_over_one_that_appeared_meanwhile(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch
) -> None:
    rename = delivery._rename

    def appearing(directory: int, old: str, new: str, flags: int) -> None:
        if new == "c.md":
            (tree / "docs" / "c.md").write_text("the person's new file\n")
        rename(directory, old, new, flags)

    monkeypatch.setattr(delivery, "_rename", appearing)
    done = _given(
        tree,
        {
            "docs/a.md": (_file(A), _file(A.replace("one", "1"))),
            "docs/c.md": (None, _file("the run's\n")),
        },
        merge,
    )
    assert done.state == "failed" and "docs/c.md changed" in done.explanation
    assert (tree / "docs" / "c.md").read_text() == "the person's new file\n"
    assert (tree / "docs" / "a.md").read_text() == A
    assert not [one for one in tree.rglob(".*autoroute-*")]


def test_a_content_change_keeps_the_tree_s_permission_bits_exactly(
    tree: Path, merge: delivery.Merge
) -> None:
    (tree / "docs" / "a.md").chmod(0o641)
    done = _given(tree, {"docs/a.md": (_file(A), _file(A.replace("one", "1")))}, merge)
    assert done.state == "applied"
    assert stat.S_IMODE((tree / "docs" / "a.md").stat().st_mode) == 0o641


def test_a_path_git_keeps_is_written_whatever_its_characters(
    tree: Path, merge: delivery.Merge
) -> None:
    done = _given(
        tree,
        {"docs/design\\notes.md": (None, _file("notes\n")), "~draft.md": (None, _file("d\n"))},
        merge,
    )
    assert done.state == "applied", done.explanation
    assert (tree / "docs" / "design\\notes.md").read_text() == "notes\n"
    assert (tree / "~draft.md").read_text() == "d\n"


@pytest.mark.parametrize("path", [".git/config", "docs/../../outside.md", "/etc/x", "docs//a.md"])
def test_a_path_that_is_not_a_file_of_the_repository_writes_nothing(
    tree: Path, merge: delivery.Merge, path: str
) -> None:
    before = _snapshot(tree)
    kept: list[dict[str, object]] = []
    done = _given(
        tree,
        {"docs/a.md": (_file(A), _file("x\n")), path: (None, _file("y\n"))},
        merge,
        journal=kept.append,
    )
    assert done.state == "failed" and "not a file of the repository" in done.explanation
    assert kept == [] and _snapshot(tree) == before


def test_a_path_that_needed_no_write_and_changed_meanwhile_puts_back_the_rest(
    tree: Path, merge: delivery.Merge
) -> None:
    before = _snapshot(tree)

    def meanwhile(_: dict[str, object]) -> None:
        (tree / "docs" / "b.md").write_text("Beta, saved meanwhile\n")
        before["docs/b.md"] = (before["docs/b.md"][0], b"Beta, saved meanwhile\n")

    done = _given(
        tree,
        {
            "docs/a.md": (_file(A), _file(A.replace("one", "1"))),
            "docs/b.md": (_file("old\n"), _file("Beta\n")),
        },
        merge,
        journal=meanwhile,
    )
    assert done.state == "failed" and "docs/b.md changed" in done.explanation
    assert _snapshot(tree) == before


def test_a_path_a_checkout_converts_is_returned_with_the_patch(
    tree: Path, merge: delivery.Merge
) -> None:
    before = _snapshot(tree)
    done = _given(
        tree,
        {
            "docs/a.md": (_file(A), _file(A.replace("one", "1"))),
            "docs/new.txt": (None, _file("hello\n")),
        },
        merge,
        converted={"docs/new.txt": "working-tree-encoding=UTF-16"},
    )
    assert done.state == "conflicted" and done.conflicts == ("docs/new.txt",)
    assert "working-tree-encoding=UTF-16" in done.explanation
    assert _snapshot(tree) == before


def test_a_merge_that_cannot_run_is_no_conflict_and_writes_nothing(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tree / "docs" / "a.md").write_text(A.replace("seven", "7"))
    before = _snapshot(tree)
    monkeypatch.setenv("PATH", "/nonexistent")
    done = _given(tree, {"docs/a.md": (_file(A), _file(A.replace("one", "1")))}, merge)
    assert done.state == "failed" and "git merge-file did not run" in done.explanation
    assert _snapshot(tree) == before


def test_the_merge_reads_no_repository_the_state_directory_is_in(tmp_path: Path) -> None:
    around = tmp_path / "around"
    subprocess.run(["git", "init", "-q", str(around)], check=True)
    subprocess.run(
        ["git", "-C", str(around), "config", "merge.conflictStyle", "nonsense"], check=True
    )
    person = tmp_path / "person"
    subprocess.run(["git", "init", "-q", str(person)], check=True)
    run = around / "state" / "runs" / "run"
    run.mkdir(parents=True)
    merged = Workspaces(person, run, "run_" + "0" * 32, "4" * 40).merge(
        A.encode(), A.replace("seven", "7").encode(), A.replace("one", "1").encode()
    )
    assert merged == A.replace("seven", "7").replace("one", "1").encode()


def test_a_directory_made_on_the_way_is_removed_when_the_next_cannot_be(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _snapshot(tree)
    mkdir = os.mkdir

    def failing(path: Any, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        if path == "deep":
            raise OSError(28, "No space left on device")
        mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(delivery.os, "mkdir", failing)
    done = _given(
        tree,
        {"docs/a.md": (_file(A), _file("x\n")), "new/deep/c.md": (None, _file("c\n"))},
        merge,
    )
    assert done.state == "failed" and "everything written was put back" in done.explanation
    assert _snapshot(tree) == before and not (tree / "new").exists()


class _Stopped(BaseException):
    """The supervisor's process ends."""


def test_a_stop_while_written_leaves_a_stage_name_the_journal_has_and_look_names(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept: list[dict[str, Any]] = []

    def stopped(*_: Any) -> None:
        raise _Stopped

    monkeypatch.setattr(delivery, "_rename", stopped)
    with pytest.raises(_Stopped):
        _given(tree, {"docs/a.md": (_file(A), _file("x\n"))}, merge, journal=kept.append)
    [journal] = kept
    stage = journal["paths"]["docs/a.md"]["stage"]
    assert (tree / stage).read_text() == "x\n"
    found, left, unverified = look(git_directory(str(tree)), str(tree), journal["paths"])
    assert found == {"docs/a.md": "not written"} and left == [stage] and unverified == []


def test_nothing_is_written_when_what_would_be_cannot_be_recorded(
    tree: Path, merge: delivery.Merge
) -> None:
    before = _snapshot(tree)

    def unkept(_: dict[str, object]) -> None:
        raise OSError(30, "Read-only file system")

    done = _given(tree, {"docs/a.md": (_file(A), _file("x\n"))}, merge, journal=unkept)
    assert done.state == "failed" and "could not be recorded" in done.explanation
    assert _snapshot(tree) == before


def test_the_journal_names_each_path_before_and_after(tree: Path, merge: delivery.Merge) -> None:
    kept: list[dict[str, Any]] = []
    head = _file(A.replace("one", "1"))
    _given(tree, {"docs/a.md": (_file(A), head)}, merge, journal=kept.append)
    [journal] = kept
    assert journal["directory"] == str(tree)
    [stage] = [entry["stage"] for entry in journal["paths"].values()]
    assert stage.startswith("docs/.a.md.autoroute-")
    assert journal["paths"] == {
        "docs/a.md": {
            "before": side_digest(_file(A)),
            "after": side_digest(head),
            "stage": stage,
            "merged": False,
        }
    }
    json.dumps(journal)


def test_look_says_what_each_path_of_a_journal_holds(tree: Path) -> None:
    (tree / "docs" / "c.md").write_text("the person's\n")
    kept = {
        "docs/a.md": {"before": side_digest(_file("x\n")), "after": side_digest(_file(A))},
        "docs/b.md": {"before": side_digest(_file("Beta\n")), "after": side_digest(_file("y\n"))},
        "docs/c.md": {"before": None, "after": side_digest(_file("z\n"))},
        "docs/gone.md": {"before": None, "after": side_digest(_file("z\n"))},
    }
    (tree / "docs" / ".a.md.autoroute-x-0").write_text("x\n")
    kept["docs/a.md"]["stage"] = "docs/.a.md.autoroute-x-0"
    found, left, unverified = look(git_directory(str(tree)), str(tree), kept)
    assert unverified == []
    assert found == {
        "docs/a.md": "written",
        "docs/b.md": "not written",
        "docs/c.md": "changed since",
        "docs/gone.md": "not written",
    }
    # The tree's former file, left beside it when the supervisor stopped, is named.
    assert left == ["docs/.a.md.autoroute-x-0"]
    # A tree not looked at: every stage name is one to look at, none is claimed.
    assert look(GitDirectory("/elsewhere", 1, 2), str(tree), kept) == (
        dict.fromkeys(kept, "unknown"),
        [],
        ["docs/.a.md.autoroute-x-0"],
    )


def test_a_file_at_a_stage_name_that_is_none_of_the_router_s_versions_is_not_claimed(
    tree: Path,
) -> None:
    """The name is journaled before the file is made: one found there may be the person's."""
    stage = "docs/.a.md.autoroute-x-0"
    (tree / stage).write_text("the person's own backup\n")
    kept = {"docs/a.md": {"before": side_digest(_file(A)), "after": side_digest(_file("y\n"))}}
    kept["docs/a.md"]["stage"] = stage
    found, left, unverified = look(git_directory(str(tree)), str(tree), kept)
    assert found == {"docs/a.md": "not written"} and left == [] and unverified == [stage]
    assert (tree / stage).read_text() == "the person's own backup\n"


@pytest.mark.parametrize("unreadable", ["path", "stage"])
def test_a_path_and_its_stage_are_looked_at_apart(tree: Path, unreadable: str) -> None:
    stage = "docs/.a.md.autoroute-x-0"
    (tree / stage).write_text(A)  # the tree's former file, swapped out
    (tree / "docs" / "a.md").write_text("y\n")
    kept = {"docs/a.md": {"before": side_digest(_file(A)), "after": side_digest(_file("y\n"))}}
    kept["docs/a.md"]["stage"] = stage
    if unreadable == "path":
        # The person put a directory where the new file was: what is beside it still counts.
        (tree / "docs" / "a.md").unlink()
        (tree / "docs" / "a.md").mkdir()
        found, left, unverified = look(git_directory(str(tree)), str(tree), kept)
        assert found == {"docs/a.md": "unknown"} and left == [stage] and unverified == []
    else:
        (tree / stage).unlink()
        (tree / stage).mkdir()
        found, left, unverified = look(git_directory(str(tree)), str(tree), kept)
        assert found == {"docs/a.md": "written"} and left == [] and unverified == [stage]


def test_the_paths_a_checkout_converts_are_read_from_the_patch_s_own_attributes(
    tmp_path: Path,
) -> None:
    person = tmp_path / "person"
    person.mkdir()

    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(person), *arguments], capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "person@example.com")
    git("config", "user.name", "Person")
    (person / ".gitattributes").write_text(
        "*.bin filter=lfs\n*.c ident\n*.bat eol=crlf\n*.utf16 working-tree-encoding=UTF-16LE\n"
        "*.md text eol=lf\n"
    )
    (person / "a.md").write_text("a\n")
    git("add", "-A")
    git("commit", "-q", "-m", "attributes")
    head = git("rev-parse", "HEAD")
    run = tmp_path / "state" / "runs" / "run"
    run.mkdir(parents=True)
    spaces = Workspaces(person, run, "run_" + "0" * 32, head)
    spaces.open()
    found = spaces.converted(head, ["a.md", "x.bin", "y.c", "z.bat", "w.utf16", "plain.txt"])
    assert found == {
        "x.bin": "filter=lfs",
        "y.c": "ident",
        "z.bat": "eol=crlf",
        "w.utf16": "working-tree-encoding=UTF-16LE",
    }
    assert spaces.converted(head, []) == {}
    assert not list(run.glob(".attributes.*"))


def test_a_file_s_new_version_is_never_more_readable_than_the_tree_s_file(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tree / "docs" / "a.md").chmod(0o600)
    seen: list[int] = []
    fchmod = os.fchmod

    def watched(handle: int, mode: int) -> None:
        # The stage as it is made, before it is given the tree's bits.
        seen.append(stat.S_IMODE(os.fstat(handle).st_mode))
        fchmod(handle, mode)

    monkeypatch.setattr(delivery.os, "fchmod", watched)
    old = os.umask(0o022)
    try:
        done = _given(tree, {"docs/a.md": (_file(A), _file("secret, changed\n"))}, merge)
    finally:
        os.umask(old)
    assert done.state == "applied" and seen == [0o600]
    assert stat.S_IMODE((tree / "docs" / "a.md").stat().st_mode) == 0o600


@pytest.mark.parametrize("base", [None, A])
def test_a_directory_put_where_a_file_was_written_stays_at_its_name_on_rollback(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch, base: str | None
) -> None:
    """The person turns a file the delivery wrote into a directory; then a write fails."""
    if base is None:
        (tree / "docs" / "a.md").unlink()
    stage = delivery._stage

    def failing(directory: int, name: str, was: Any, now: Any) -> Side:
        if ".b.md." in name:
            (tree / "docs" / "a.md").unlink()
            (tree / "docs" / "a.md").mkdir()
            (tree / "docs" / "a.md" / "note").write_text("the person's\n")
            raise OSError(28, "No space left on device")
        return stage(directory, name, was, now)

    monkeypatch.setattr(delivery, "_stage", failing)
    done = _given(
        tree,
        {
            "docs/a.md": (None if base is None else _file(base), _file("the run's\n")),
            "docs/b.md": (_file("Beta\n"), _file("Beta2\n")),
        },
        merge,
    )
    assert done.state == "failed" and done.paths == ("docs/a.md",)
    assert (tree / "docs" / "a.md" / "note").read_text() == "the person's\n"
    if base is None:
        assert done.left == ()
    else:
        # The tree's former file could not go back over the directory: it is beside it.
        [former] = done.left
        assert (tree / former).read_text() == A
    assert (tree / "docs" / "b.md").read_text() == "Beta\n"


def test_a_former_file_written_after_its_swap_is_kept_and_named(
    tree: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save through a descriptor opened before the swap goes to the tree's former file."""
    held = os.open(tree / "docs" / "a.md", os.O_WRONLY)
    drop = delivery._drop

    def saved(root: int, done: Any) -> list[str]:
        os.pwrite(held, b"ONE", 0)
        return drop(root, done)

    monkeypatch.setattr(delivery, "_drop", saved)
    try:
        done = _given(tree, {"docs/a.md": (_file(A), _file("the run's\n"))}, merge)
    finally:
        os.close(held)
    assert done.state == "applied" and (tree / "docs" / "a.md").read_text() == "the run's\n"
    [former] = done.left
    assert (tree / former).read_text().startswith("ONE\ntwo")


def test_a_path_that_is_not_text_is_not_a_path_of_the_repository(
    tree: Path, merge: delivery.Merge
) -> None:
    named = "docs/caf\udce9.md"
    assert not is_repository_path(named)
    done = _given(tree, {named: (None, _file("x\n"))}, merge)
    assert done.state == "failed" and "not a file of the repository" in done.explanation
    Delivery.model_validate_json(done.model_dump_json())


def test_the_paths_a_checkout_converts_are_read_as_the_person_s_checkout_has_them(
    tmp_path: Path,
) -> None:
    """Uncommitted attributes, the person's settings, and attributes the patch adds."""
    person = tmp_path / "person"
    person.mkdir()

    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(person), *arguments], capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "person@example.com")
    git("config", "user.name", "Person")
    (person / ".gitattributes").write_text("*.bin binary eol=crlf\n*.lf text eol=lf\n")
    (person / "a.md").write_text("a\n")
    git("add", "-A")
    git("commit", "-q", "-m", "attributes")
    base = git("rev-parse", "HEAD")
    # The patch adds a rule of its own, deeper down.
    (person / "deep").mkdir()
    (person / "deep" / ".gitattributes").write_text("*.cmd eol=crlf\n")
    git("add", "-A")
    git("commit", "-q", "-m", "the patch's attributes")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", base)
    # The person's own, not committed: an encoding.
    (person / ".gitattributes").write_text(
        "*.bin binary eol=crlf\n*.lf text eol=lf\n*.txt working-tree-encoding=UTF-16LE\n"
    )
    run = tmp_path / "state" / "runs" / "run"
    run.mkdir(parents=True)
    spaces = Workspaces(person, run, "run_" + "0" * 32, base)
    spaces.open()
    paths = ["a.md", "x.bin", "y.lf", "n.txt", "deep/r.cmd"]
    assert spaces.converted(head, paths) == {
        "n.txt": "working-tree-encoding=UTF-16LE",
        "deep/r.cmd": "eol=crlf",
    }
    # With the person's core.autocrlf, every file git takes for text is converted.
    git("config", "core.autocrlf", "true")
    found = spaces.converted(head, paths)
    assert found["a.md"] == "core.autocrlf=true"
    assert "x.bin" not in found and "y.lf" not in found


def test_a_merge_git_fails_is_no_conflict(
    tmp_path: Path, merge: delivery.Merge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git merge-file that dies (status 128 or more) is a failure, not a clash."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "git"
    fake.write_text("#!/bin/sh\necho 'fatal: out of memory' >&2\nexit 128\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    with pytest.raises(delivery.MergeFailed, match="status 128: fatal: out of memory"):
        merge(A.encode(), A.replace("seven", "7").encode(), A.replace("one", "1").encode())


_LINE_ENDINGS = [
    # (attributes, settings): each decision is compared with git's own checkout.
    ("text -eol", ["core.autocrlf=true"]),
    ("", ["core.autocrlf"]),
    ("", ["core.autocrlf=2"]),
    ("text", ["core.autocrlf=input", "core.eol=crlf"]),
    ("text=auto eol=lf", ["core.autocrlf=true"]),
    ("crlf=input", ["core.autocrlf=true"]),
    ("text", ["core.autocrlf=true"]),
    ("text", ["core.eol=crlf"]),
    ("text=auto", ["core.eol=crlf"]),
    ("", ["core.eol=crlf"]),
    ("", ["core.autocrlf=input"]),
    ("eol=crlf", []),
    ("binary eol=crlf", ["core.autocrlf=true"]),
    ("-text", ["core.autocrlf=true"]),
    ("crlf", ["core.eol=crlf"]),
    ("text=auto eol=crlf", ["core.autocrlf=input"]),
]


@pytest.mark.parametrize(("attributes", "settings"), _LINE_ENDINGS)
def test_line_endings_are_converted_exactly_when_git_s_checkout_converts_them(
    tmp_path: Path, attributes: str, settings: list[str]
) -> None:
    person = tmp_path / "person"
    person.mkdir()

    def git(*arguments: str) -> bytes:
        return subprocess.run(
            ["git", "-C", str(person), *arguments], capture_output=True, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "person@example.com")
    git("config", "user.name", "Person")
    (person / "a.txt").write_text("hello\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "first")
    base = git("rev-parse", "HEAD").decode()
    if attributes:
        (person / ".gitattributes").write_text(f"a.txt {attributes}\n")
    with (person / ".git" / "config").open("a") as config:
        for setting in settings:
            key, _, value = setting.partition("=")
            section, name = key.split(".")
            config.write(f"[{section}]\n\t{name}" + (f" = {value}\n" if value else "\n"))
    out = tmp_path / "out"
    git("checkout-index", "-f", f"--prefix={out}/", "a.txt")
    native = (out / "a.txt").read_bytes() != b"hello\n"
    run = tmp_path / "state" / "runs" / "run"
    run.mkdir(parents=True)
    spaces = Workspaces(person, run, "run_" + "0" * 32, base)
    spaces.open()
    assert ("a.txt" in spaces.converted(base, ["a.txt"])) is native


def test_a_linked_worktree_s_own_settings_decide_its_conversions(tmp_path: Path) -> None:
    person = tmp_path / "person"
    person.mkdir()

    def git(where: Path, *arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(where), *arguments], capture_output=True, text=True, check=True
        ).stdout.strip()

    git(person, "init", "-q")
    git(person, "config", "user.email", "person@example.com")
    git(person, "config", "user.name", "Person")
    (person / "a.txt").write_text("hello\n")
    git(person, "add", "a.txt")
    git(person, "commit", "-q", "-m", "first")
    base = git(person, "rev-parse", "HEAD")
    linked = tmp_path / "linked"
    git(person, "worktree", "add", "-q", "--detach", str(linked))
    git(person, "config", "extensions.worktreeConfig", "true")
    git(linked, "config", "--worktree", "core.autocrlf", "true")
    for root, expected in ((linked, True), (person, False)):
        run = tmp_path / "state" / root.name
        run.mkdir(parents=True)
        spaces = Workspaces(root, run, "run_" + "0" * 32, base)
        spaces.open()
        assert ("a.txt" in spaces.converted(base, ["a.txt"])) is expected


#: Ways to make a file the router cannot read: one root cannot read either, and one only
#: a user cannot (root reads any file whatever its bits).
_UNREADABLE = [
    "link",
    pytest.param(
        "permissions",
        marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file"),
    ),
]


@pytest.mark.parametrize("unreadable", _UNREADABLE)
def test_attributes_git_cannot_read_write_nothing(tmp_path: Path, unreadable: str) -> None:
    person = tmp_path / "person"
    person.mkdir()
    subprocess.run(["git", "-C", str(person), "init", "-q"], check=True)
    for setting in ("user.email=person@example.com", "user.name=Person"):
        subprocess.run(["git", "-C", str(person), "config", *setting.split("=")], check=True)
    (person / "a.txt").write_text("hello\n")
    subprocess.run(["git", "-C", str(person), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(person), "commit", "-q", "-m", "first"], check=True)
    base = subprocess.run(
        ["git", "-C", str(person), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    attributes = person / ".gitattributes"
    attributes.write_text("*.txt working-tree-encoding=UTF-16LE\n")
    run = tmp_path / "state" / "runs" / "run"
    run.mkdir(parents=True)
    spaces = Workspaces(person, run, "run_" + "0" * 32, base)
    spaces.open()
    assert "a.txt" in spaces.converted(base, ["a.txt"])
    if unreadable == "link":
        # Git does not follow a link in the working tree's place of an attributes file.
        attributes.rename(person / "rules")
        attributes.symlink_to("rules")
    else:
        attributes.chmod(0)
    try:
        with pytest.raises(WorkspaceError, match="could not read everything"):
            spaces.converted(base, ["a.txt"])
    finally:
        if unreadable == "permissions":
            attributes.chmod(0o644)
