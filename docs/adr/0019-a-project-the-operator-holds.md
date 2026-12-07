# ADR 0019: A project the operator holds, for every repository below a directory

Status: accepted (TCD-75); amended by [ADR 0024](0024-a-run-without-project-documents.md): with a default project in the trusted policy, `under` and the operator's project are not needed and are deprecated; they keep working; amended by TCD-96 (2026-12-06): a directory on the way to the operator's that only the router's user's own group may write to is taken

## Context

[ADR 0009](0009-configuration-loading-versions-and-reload.md) reads a project's
documents from the commit a run is pinned to, and a repository that says nothing
has not opted in. On a person's own machine that means committing
`.agent-router/` to every repository before `autoroute` works there, including
repositories that are mirrored to customers or are not the person's to change.
TCD-75 asks for "a minimal project configuration with explicit machine-local
bindings", and its pilot needs `autoroute` in every repository of one person's
machine.

## Decision

### A workspace is one repository or every one below a directory

A workspace binding (`LocalBindings.projects[].workspaces[]`) names either:

* `path`: the top level of one repository. The project's documents are that
  repository's, read from its commits as before (ADR 0009); or
* `under`: a directory of the operator's. Every repository whose top level
  lies below it is a workspace of the project, bound as the binding's
  `repository`. The project's documents are the operator's files
  `<under>/.agent-router/project.yaml` and `<under>/.agent-router/policy.yaml`.

`under` is the directory's real path, never the root directory. A project bound by a directory has that one
workspace binding and no other: documents from two sources would give the same
versions to different content. Within a project, a binding of a repository's own
path would win over a directory that contains it.

### The operator's documents are read like the operator's configuration

A directory is bound by its real path: a name with a link on the way binds
nothing, and a pin there says which directory is named through a link. Who
controls a link and the directories above it is not what the walk to the
directory it leads to shows. `config.repository.read_operator_definition`
opens the directory by that same name, from the root one name at a time,
never through a link, and judges
every directory on the way as opened: owned by the router's user or root, and
writable by nobody else unless sticky (as `/tmp` is, where nobody else can
replace a name that is not theirs). Amended by TCD-96 (2026-12-06): a
directory of the router's user above the operator's directory that its group
may write to is taken when the group is the router's user's alone
([ADR 0024](0024-a-run-without-project-documents.md#a-group-of-the-persons-own));
the operator's directory itself and its `.agent-router/` keep the strict rule. It also shows that none of them is in a
repository: git finds a repository by a `.git` in a directory or one above it,
so the walk looks for one in each, and for a git directory itself. The check is
conservative: a `.git` of any kind counts, and so does a `HEAD` file or link
beside `objects` and `refs` that are directories or links (git follows a link
to its object or ref storage), whether git would take them or not. A
work tree attached from elsewhere (`GIT_DIR`, `core.worktree`, as a bare
"dotfiles" repository is) is not found, as git's own discovery does not find it:
the operator's directory must not lie in one. A question it cannot answer
refuses like a `.git` that is there. `.agent-router` is opened inside the
directory and judged the same way, as is each file inside it: a regular file,
no link, of the same owners. A refusal is `invalid_configuration`. It names the
first problem on the way to the documents, and the problems of both documents
together.

What a repository below the directory commits under `.agent-router/` is not
read. The operator's documents are the project's, so a repository can neither
narrow nor widen them.

### A release of the documents is both files under one version

The operator releases the documents by writing both files with one `version`
that neither had before, each replaced whole (written beside it and renamed
over it), and goes back to an earlier release by writing both of its files
again. The router takes a pair only when both files name the same version, and
only when each read the same twice, in the same order. A pair of two versions
is half a release: it is read again, and refused when it does not settle, to be
asked again. A version names one content: the version log refuses another
content under a version it has recorded (ADR 0009). Under this protocol the
pair a run is accepted under is one release, whole: half of one is never
accepted, and a document changed under the version it had is refused once that
version is recorded. The protocol is what gives this. The router cannot tell
two releases that share a version apart before either is recorded, nor a file
written in place and stopped halfway from a whole one; the double read only
keeps it from taking a file while it is still changing.

### The documents a run was accepted under are kept

When a run is accepted, the pair it was accepted under is kept in the router's
state directory (`project-documents/`, named by both digests, before the
versions are recorded). It is kept as the bytes that were read, behind a header
with both sizes, so every pair that was read can be read back, whatever the
documents leave to their defaults. The bytes kept are those of the first
submission under the pair's digests: a later one under the same versions may
have read other bytes of the same documents (a comment changed, say), and is
restored from the first one's, which parse to the same documents. A pair
already kept, and still what its digests say, is not written again, but it and
its name are flushed before a run is accepted on it: it may be the copy of a
write whose flush failed. A new or damaged copy is written in full and flushed
under a name of its own beside it (a name already taken is somebody else's
file, and left alone), then put in its place, and the directory flushed. A copy
that cannot be written leaves the one there as it was and refuses the run. When
only the last flush fails, the new copy is already in place: the run is
refused all the same, and the next one is accepted on that copy only once the
flush succeeds. A run taken from the queue is
restored from that copy, found by the digests the version log recorded for its
versions, and held to them; never from the files as they are then. A version the
log does not hold is no evidence of what a run was accepted under, and refuses,
for a repository's documents too. An edit of the operator's files therefore
changes the documents of the runs accepted after it and of none before.

### What is a workspace, by one rule

`config.resolve._bound` decides it for the pin, the restore, every refresh and
the hand-over alike:

* The checkout's path must still be the top level of a checkout. One that moved
  is not the checkout that was bound.
* Neither the checkout nor the repository its commits are handed to (its common
  git directory: a linked worktree's or a submodule's lies elsewhere) is in the
  router's state directory, links resolved, whatever binds it. The state
  directory may not be made yet: the part of its path that is there is
  resolved, and only names missing at its end may follow. A link that leads
  nowhere yet is not a missing name: where it leads is unknown until its
  target is made, so nothing is bound.
* A checkout bound by its path is the workspace of that project. The binding
  names the checkout, and with it the repository that keeps its commits,
  wherever that is.
* A checkout below a bound directory is a workspace of that directory's project
  when its repository is kept below the directory too, no project binds the
  checkout by its path, and it does not commit project documents of its own at
  the run's revision. A repository that commits its own documents, or that the
  operator binds by its path, speaks for itself: an overlapping directory never
  replaces its checks, whichever project a request names. The hook selects such
  a project, because the nearest `.agent-router/project.yaml` at or above the
  working directory's real path names it ([clients.md](../clients.md)).
* What cannot be told (a link that does not resolve, a name that cannot be
  searched, a git that does not answer) is no binding, never the path as it
  was written.

A restored run must be bound by the same rule, and its documents must come from
the same kind of source as when it was accepted: a run accepted on the
operator's documents is not continued on a repository's, nor the other way
round. A run whose checkout is no longer bound is refused before any document is
read, and stops before its next dispatch (ADR 0009).

The repository that receives a run's commits is recorded when the run is
accepted: its real path and which directory it is, by device and inode
(`config.repository.GitDirectory`, `RunConfiguration.repository`). The ledger
keeps it with the run (`REPOSITORY_NOTE`) in the transaction that makes the run;
a request asked again under the same key keeps what its run was made with. A
run taken from the queue, by this process or a later one, is restored only when
the checkout still keeps its commits in that very directory; a run kept without
one (accepted by an earlier router) is refused. Every refresh requires the
same. Right before the commits are handed over, the checkout is bound again,
and the recorded directory is opened by its name and must be that directory; it
stays open until the branch is there, and every git that reads or writes it is
given the open directory (`/proc/self/fd/<n>`), never its name. A directory put
under the name meanwhile is not written to: before the opening the run is
blocked, after it the objects and the branch go to the directory that was
opened, wherever it is by then. This needs Linux's `/proc`; without it nothing
is handed over. Git names the repository on a line of its own, and both the
resolver and the writer read it through `config.repository.git_path`: only
git's newline is taken off (a name may end in a space), and the path must
resolve strictly.

### Versions are what they were

A version names one content, the operator's documents included, so a changed
document needs a new `version`.

## Consequences

* For the repositories below the directory that commit nothing of the router,
  the opt-in moves from their maintainers to the operator of the machine. A
  person can route in any of them without anybody else's consent, and the
  trusted policy's ceiling and risk floors hold as for any project. A
  repository that commits its own documents keeps them: it is not routed under
  the operator's project.
* The operator's project lists the checks of every repository below it.
  Checks differ per repository, so the minimal project lists none. A
  repository whose checks must gate its runs commits its own project.
* Runs of all those repositories share one repository id in records and
  usage; the run's workspace root tells them apart.
* The hook looks for the nearest project file from the working directory's
  real path, so a checkout named through a link finds the operator's project
  too. The operator's `<under>/.agent-router/project.yaml` is the nearest
  project file for every directory below it, unless a repository has its own.
* The operator's documents of every accepted release stay in
  `project-documents/`: at most the two documents' size each. Nothing removes
  them yet.
* A run is restored only when the directory its commits go to is the one it
  was accepted for. A repository moved, or put back from a copy, while runs
  wait in the queue ends them: they are submitted again. Runs queued by a
  router before this one kept no such record and end the same way.

## Tests

In `tests/test_config.py` unless named otherwise.

| What | Where |
| --- | --- |
| Two repositories below the directory are workspaces of the project, each pinned at its own `HEAD` under the operator's documents | `test_a_directory_of_the_operators_binds_every_repository_below_it` |
| A repository that commits its own project is not a workspace of the directory's | `test_a_repository_below_the_directory_that_commits_its_own_project_is_not_its_workspace` |
| The commit judged to commit no documents of its own is the commit the run starts from | `test_a_commit_that_adds_the_repository_s_own_project_while_it_is_pinned_is_not_pinned` |
| A checkout another project binds by its path is that project's, whatever project a request names | `test_a_checkout_another_project_binds_by_its_path_is_that_project_s` |
| A group-writable file or directory, a link in place of a file or of `.agent-router`, a missing document, a repository above the directory, documents in a repository: refused | `test_the_documents_of_an_operators_project_are_the_operators_own` |
| A `.git` that cannot be asked about is no answer, for root too | `test_a_repository_that_cannot_be_asked_about_is_no_answer` |
| Files that only share git's names are no repository; `HEAD` beside directories `objects` and `refs` is one | `test_files_that_only_share_git_s_names_are_no_repository` |
| A git directory whose object or ref storage is a link, which git finds, is one | `test_a_git_directory_whose_storage_is_a_link_is_one` |
| Both missing documents are named | `test_both_missing_documents_are_named` |
| A link on the way to the documents is not followed | `test_a_link_on_the_way_to_the_documents_is_not_followed` |
| A pair updated between its reads is taken whole; one that keeps changing is refused | `test_a_pin_takes_a_pair_of_documents_that_held_together`, `test_documents_that_keep_changing_are_refused_to_be_asked_again` |
| Half a release is refused; a whole one and going back to an earlier one are taken | `test_half_a_release_is_no_release` |
| A repository outside the directory, one in the router's state directory (also named through a link) and the directory itself: not a workspace | `test_only_a_repository_below_the_directory_is_a_workspace_of_it` |
| A checkout in the state directory by its path, or whose repository is kept there: nobody's | `test_a_checkout_in_the_state_directory_is_nobody_s_by_its_path_either`, `test_a_checkout_whose_repository_is_kept_in_the_state_directory_is_nobody_s` |
| A linked worktree is a workspace only with its repository below the directory | `test_a_linked_worktree_is_a_workspace_only_with_its_repository_below_the_directory` |
| A directory named through a link binds nothing, says why, and a run accepted before is not refreshed; one that resolves to the root binds nothing | `test_a_directory_named_through_a_link_binds_nothing_and_says_why`, `test_a_directory_that_resolves_to_the_root_binds_nothing` |
| A state directory that cannot be resolved is unknown, not its spelling; a missing one is resolved up to where it is missing | `test_a_state_directory_that_cannot_be_resolved_is_not_its_spelling` |
| A link to a directory not made yet leaves the state directory unknown | `test_a_link_to_a_directory_not_made_yet_leaves_the_state_directory_unknown` |
| A queued run is restored under the documents it was accepted under after the operator raised the version; a kept copy that was changed is refused | `test_a_run_of_an_operators_project_keeps_the_documents_it_was_accepted_under` |
| Versions this router never recorded restore nothing | `test_a_run_whose_versions_this_router_never_recorded_is_not_restored` |
| Two documents within their limits, kept together over one, are read back after a restart | `test_every_pair_that_was_read_is_read_back_after_a_restart` |
| A pair kept and intact is not written again; a short write is finished; every run restores | `test_a_pair_already_kept_is_not_written_again_and_a_short_write_is_finished` |
| A kept directory that cannot be made refuses the pin with a problem, not an exception | `test_a_kept_directory_that_cannot_be_made_is_a_refusal` |
| A copy whose directory cannot be flushed refuses the pin, also when it is already in place; once the flush succeeds it is taken and restores | `test_a_pair_left_by_a_write_whose_flush_failed_is_taken_only_once_it_is_flushed` |
| A temporary name that is taken is left to whoever took it, and another is used | `test_a_temporary_name_that_is_taken_is_left_to_whoever_took_it` |
| Git's answer is a path only when it is one that is there; a name ending in a space is one directory to the resolver and the writer | `test_git_s_answer_is_a_path_only_when_it_is_one_that_is_there`, `test_a_git_directory_whose_name_ends_in_a_space_is_one_directory_to_both` |
| A checkout whose repository moved since it was bound is not refreshed | `test_a_run_s_commits_go_where_they_went_when_it_was_bound` |
| Another directory under the repository's name: refresh refuses before the hand-over, or the opening refuses at it; nothing is written to it and the run is blocked | `tests/test_executor.py::test_commits_go_only_to_the_repository_the_run_was_accepted_for`, `tests/test_executor.py::test_a_directory_put_under_the_name_right_before_the_hand_over_is_not_written_to` |
| Swapped between the objects' import and the branch, both go to the directory that was opened | `tests/test_executor.py::test_objects_and_branch_go_to_the_directory_that_was_opened_whatever_its_name_becomes` |
| A queued run whose repository git keeps elsewhere since is refused by a restarted router; the same key asked again keeps the record; a run kept without one is refused | `tests/test_executor.py::test_a_queued_run_goes_only_to_the_repository_it_was_accepted_for`, `tests/test_executor.py::test_a_queued_run_without_its_repository_kept_is_not_run` |
| An unbound, moved or differently bound checkout is refused on restore and not refreshed, the unbound one before any reader is asked | `test_a_workspace_no_longer_bound_is_refused_before_anything_is_read`, `test_a_checkout_that_moved_after_it_was_accepted_is_not_the_one_bound`, `test_a_run_does_not_change_where_its_documents_come_from` |
| Commits go to no repository that is no longer bound when they would | `tests/test_executor.py::test_commits_go_to_no_repository_that_is_no_longer_bound_when_they_would` |
| The hook finds a checkout's project through a link to it | `test_the_hook_finds_the_project_of_a_checkout_named_through_a_link` |
| A binding with both or neither of `path` and `under`, the root directory, and an operator's project with a second workspace do not validate, in the model and in the exported schema | `fixtures/v1/invalid/LocalBindings/`, `test_a_workspace_binding_the_router_refuses_fails_the_schema_too` |
