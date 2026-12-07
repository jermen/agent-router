# ADR 0023: What a run returns: changes in the caller's working tree, and an answer

Status: accepted (TCD-88). Amended by ADR 0025 (TCD-95): a run that planned again after
its readers answers from its second plan; their reports are the answer only when that plan
has no writer or none was made.

## Context

The router is to be a transparent delegator: what `autoroute <anything>`
returns is what the calling session would have produced itself, edits in its
working tree, a code review, an answer or an analysis (TCD-86 to TCD-89).

Until now an execute run returned a patch and nothing else (ADR 0017). Its
commits were given to the person's repository as a new branch
`autoroute/<run>`, and the person's checkout was never touched. A run whose
plan only read and reported ended blocked as `no_change`: what its readers
found went to the steps after them and to nobody else.

What has to hold:

* only a patch the gate accepted, and whose acceptance is recorded, reaches
  the caller's working tree; the gate's and the ledger's guarantees stay as
  ADR 0005 and ADR 0017 give them;
* the patch is written as the session would have written it: files changed,
  nothing committed, staged, checked out or branched, and no program the
  person's repository configures (a hook, a filter, a merge driver) runs;
* the tree's own uncommitted changes are never lost or overwritten: the
  patch is merged into them, or nothing is written;
* a tree that changes while it is written, or is not the directory the run
  was accepted for, is not left written in part;
* a restart during the writing says what is in the tree and writes nothing
  again;
* text is a result in its own right, returned as the session's answer.

## Decision

### What a run returns

A plan-mode run returns its plan, as before. An execute run returns what its
work produced:

* **changes**: the patch of its run branch, written into the caller's working
  tree once the gate accepted it (`TaskResult.delivery`);
* **an answer**: the text its last read-only steps reported
  (`TaskResult.answer`);
* or both, when its plan ends with a reader after writers.

A run whose work changed nothing is `completed` with its answer when it has
one. With neither a change nor an answer it is blocked as `no_change`, as
before. A completed run with a patch still needs the gate's acceptance (ADR
0005); a completed run with an answer and no patch has no gate decision,
because nothing of it reaches a file.

### The answer

The answer is what the plan's last read-only steps reported: the investigator
and reviewer nodes that no other node depends on, without a review the gate
demands, whose record is a `ReviewResult` and not text (ADR 0018). Each
report is the one the router kept for the steps after it (`_keep_found`): made
safe (`redact`) and bounded (`FOUND_TOKENS`). A step that reported nothing (an
empty or blank report) is no part of the answer, and when none of them said
anything there is no answer: such a run is `no_change`. One step's report is
the answer as it is; several are put together in the plan's order, each under
the title the planner gave it. The whole, titles included, is made safe again
and then bounded at `MAX_ANSWER` (64 000 characters), the cut marked.

`Answer` carries the text, its digest and the nodes it comes from. Like every
model's output it is a claim: the router vouches for the steps it comes from
and that it is their reports as kept, nothing more. The result checks the
steps by the same rule: each is a read-only node of the plan that no node
depends on and that is not a review the gate demanded, with a dispatch that
succeeded, named in the plan's order. A blocked run carries its answer only
when every last step reported; a failed or cancelled run carries none. The
answer is kept with the hand-over (`HANDOVER`), so a run ended after a restart
carries it too.

### The patch is a file, and no branch

The run's commits stay in the run's own repository in the router's state
(ADR 0017). Nothing is written to the person's repository: no object, no ref,
no branch. The ADR 0017 hand-over (`Workspaces.publish`) is not used any more;
a branch, a push or a merge request is made only when the task asks for one,
which no command can say yet (below, left to a later ticket).

The diff is kept as an artifact, as before, and also written whole, or not at
all, to `<state>/runs/<run>/<run>.patch` (mode 0600), where the caller can read
it: `PatchResult.file`. It has full object names, so `git apply --3way <file>`
in the caller's checkout finds the base's blobs there. Every result that
carries a patch names the file: an accepted and delivered one, a conflict, a
patch the gate blocked and the work of a run blocked half way. A file that
cannot be written is a blocker naming the commit in the run's repository; a
diff that cannot be kept leaves the file, and the other way round.

### The delivery into the working tree

Once the gate's decision is recorded as accepted (`Ledger.record_gate`), the
executor delivers the patch (`ledger.delivery.deliver`) into the root of the
checkout the run was accepted for (`RunIdentity.workspace.root`).

Writing the working tree is the run's third kind of external action (ADR
0004), `write-working-tree`, beside a push and a merge request. The ledger
begins it only for a running run whose recorded gate decision accepts the
patch (`begin_action`), and its outcome is recorded before the run ends:
`confirmed` when the tree holds something of the patch through the write
(for a delivery whose every path the tree already held as the patch leaves
it, `applied` with nothing physically written, `confirmed` too: the tree
holds the patch), `absent` when nothing was written, `uncertain` only after a
restart, when what the tree holds cannot be told (below). What came of the delivery is kept with the run
(`handover/delivered`), when it can be, before its outcome is recorded. A cancellation
committed before the write begins takes effect and nothing is written. One
that comes after it has begun does not take effect (`effective: false`, the
run stays `running`), whatever its outcome, a conflict's `absent` included:
the run ends with what the write did, so the person is never told
"cancelled" about a tree that was changed. The result reports the action
(`external_actions`), and the two agree both ways: a result has a delivery
exactly when it has the action, except the ledger's own end of a run (an
interrupted run, `failed`, or one ended `blocked` by an outcome it cannot
take from the offered result), which returns no work, neither a patch nor an
answer, and names the write so the person knows the tree may have been
written. The ledger refuses that shape from the executor: an offered result
of a run whose write began carries its delivery (`finish`). An applied
delivery is `confirmed`, a
conflicted one `absent`, and a failed one `confirmed` when it names paths that
may hold changes of the run's or files the router left beside them (`paths`,
`left`), `absent` when it names none, or `uncertain`.

1. The run is refreshed (`Configuration.refresh`): the project must still bind
   the checkout and the repository it was accepted for. Otherwise nothing is
   written (`failed`).
2. The root is opened and must be the very directory recorded when the run
   was accepted: its device and inode, kept with the run (`WORKTREE_NOTE`, in
   the same transaction as the run). Every path is reached from that open
   directory, component by component, with no link followed (`O_NOFOLLOW`,
   `dir_fd`).
3. For every path the patch changes, the router compares three versions: the
   base's and the patch's, from the run's repository (`Workspaces.versions`),
   and the tree's, as it is on disk:
   * the tree has the patch's version: nothing to write;
   * the tree has the base's: the patch's version is written;
   * the tree changed it too: the three are merged as text with
     `git merge-file`, which the router runs on copies in the run's
     directory, without the person's attributes, drivers or configuration
     (`Workspaces.merge`), and with no repository found above the state
     directory (`GIT_CEILING_DIRECTORIES`). A file mode either side changed
     is kept; both changing it apart is a conflict. A `git merge-file` that
     cannot run or ends with an error is a `failed` delivery, not a
     conflict;
   * a link either side changed, a file added on both sides with different
     content, a file one side removed and the other changed, a directory, a
     link or a file where the patch needs the other, a file larger than
     64 MiB, binary content (a NUL in its first 8000 bytes, git's own test)
     and text that clashes do not merge;
   * a path that a checkout converts (`Workspaces.converted`: a `filter`, a
     `working-tree-encoding`, `ident`, or line endings made CRLF) is not
     written: the router writes the committed bytes and runs no filter, so
     it is a conflict, returned with the patch. The attributes are read twice
     and either reading counts: as the patch's own tree gives them (its
     `.gitattributes` files, those the patch adds included), and as the
     person's checkout gives them now (its `.gitattributes` files as they are
     in the working tree, `info/attributes`, the person's global and system
     attributes, macros resolved by git), through the checkout's own git
     directory, so a linked worktree's own settings (`config.worktree`)
     count. The patch's attributes count where they decide something; where
     they say nothing of line endings, the checkout's reading decides. Line
     endings follow git's own decision (`convert_attrs`, `output_eol`): `text`,
     then its older name `crlf`, then `eol`, then the person's
     `core.autocrlf` (`input` kept, any other value read by git as a boolean)
     and `core.eol`; a path is converted when its checkout writes CRLF, a file
     git would find binary by its content under `text=auto` included. Git
     only reads these, with hooks and the file system monitor off; no filter
     runs. Attributes or settings that cannot be read, git exiting with an
     error or saying anything on its error stream (an attributes file it
     cannot open, say), write nothing (`failed`).
4. **All or nothing.** One path that does not merge means nothing is written:
   the delivery is `conflicted`, names every such path, and the run ends
   `blocked` with `delivery_conflict`, the patch file and how to apply it:
   `git add` the files it changes that are there, then `git apply --3way` in
   the checkout, which leaves the conflicts marked for the person to resolve.
   (`git apply --3way` takes a file's version from the index and refuses one
   whose working copy differs from it, so the person's own changes of those
   files are added first.) A file the working tree removed is not in the
   index: a conflict's path that the base had and the tree no longer has is
   named with `--exclude`, which keeps the removal and applies the rest; a
   file the patch adds is never excluded. `--exclude` takes a pattern, so the
   path's `*`, `?`, `[` and `\` are escaped with `\`, and the whole argument
   is quoted for the shell. The command is given whole or not at all: when it
   does not fit the blocker's 500 characters, the advice names the fields
   that hold it (`delivery.directory`, `patch.file`) instead.
5. Every path is checked to be a path of the repository, as git keeps it
   (`is_repository_path`: relative, no empty, `.` or `..` component, no
   `.git`), before anything else; one that is not writes nothing (`failed`).
   Before anything is written, what is about to be written is kept with the
   run (`handover/delivery`: each path's version before and after, by digest,
   and the stage name its new or former version is kept under). A journal
   that cannot be kept writes nothing.
6. Each new version is written whole under its stage name beside its place
   (`.<name>.autoroute-<token>-<n>`), then swapped in with one rename through
   the opened directory (`renameat2`): `RENAME_EXCHANGE` for a file that is
   replaced, so the tree's file is kept under the stage name;
   `RENAME_NOREPLACE` for a new file, never over one that appeared meanwhile;
   a removed file is moved to its stage name the same way. The file the swap
   displaced is then compared with what the tree had, exactly, its permission
   bits included: anything else is a change made after the comparison, an
   editor's save for one, and it is put back. The written file has the
   tree's permission bits exactly when the patch keeps the mode, the patch's
   executable bit set or cleared when it changes it; a new file gets what the
   person's umask gives, and missing directories are made. A replacement's
   stage is created readable by its owner only and given the tree's bits
   once written; a new file's stage is created with the umask's bits from
   the start. The paths that
   needed no write are compared again once the rest is in. Whatever fails
   puts back everything swapped so far, last first, the tree's very files
   with their bits, and removes the directories the delivery made; a file
   changed again since it was written, or a directory the person put at its
   name, is left as it is and named (`paths`), and the tree's former file
   stays under its stage name (`left`). The delivery is `failed`, and the run
   ends `blocked` with `delivery_failed` and the patch file. Only when the
   whole patch is in are the former versions dropped, each only if it is
   still exactly the file the tree had. A program that writes in place,
   through a descriptor it opened before the swap, writes into the former
   file, not the one now at the path. What it wrote before that last
   comparison keeps the former file, named (`left`), and the delivery stays
   `applied`. What it writes after the comparison, in the moment before the
   removal or once the file is removed, is lost: the descriptor still writes
   to the file, but no name reaches it. A rollback compares and removes the
   delivery's own new versions the same way, with the same window. A save
   that replaces the file by its name, as editors do, is never lost.
7. Written whole, the delivery is `applied`: it names every path of the patch
   and the ones merged with the tree's own changes, and any former file kept
   (`left`). The run is `completed`.

The checkout's index, `HEAD`, refs, branches and configuration are not
touched: the person sees uncommitted changes, unstaged, and new files as
untracked. Nothing is committed for them.

### When the gate blocks

Nothing is written into the working tree. The result is `blocked` with the
gate's blockers and the patch with its file, as for any blocked run. A run
blocked before its hand-over (a failed node, a refused model) returns the
work already on its run branch in the run's repository the same way: a patch
and its file, never a delivery.

### When the caller's tree is dirty or moved

* **Uncommitted changes of the person's** in paths the patch does not change
  are not looked at. In paths it changes they are merged three ways, or the
  delivery is a conflict and nothing is written.
* **A commit made since, a branch checked out, a rebase**: the delivery
  compares files, not commits, so the checkout's `HEAD` does not matter. A
  path the new `HEAD` changed is merged as a change of the tree's.
* **Files converted on checkout** (line endings, `smudge` filters, Git LFS,
  another encoding) differ from the committed bytes, and the router does not
  run the person's filters. A path the patch's attributes or the checkout's
  mark for conversion, or that the person's `core.autocrlf` converts, is a
  conflict (above), and the patch is returned for the person to apply.
* **The directory moved, removed or replaced** under its name: it is not the
  directory recorded, and nothing is written (`failed`). A directory the
  project no longer binds is not written either.
* **A file that changes while the patch is written**: everything written is
  put back (above).

### A restart during the delivery

`Executor.salvage` ends a run whose `write-working-tree` action was begun but
whose end is not recorded. A delivery that ended is the one kept with the
run (`handover/delivered`), with its outcome; the tree is not looked at again,
so a change the person made since is not taken for the run's. An outcome
recorded without that account is not looked into either: the delivery is
`failed`, naming every path of the journal when the write is `confirmed`.
Begun and stopped before the journal was kept, nothing was written: a
`failed` delivery, `absent`. Otherwise the tree is looked at (`delivery.look`): each
path of the journal, the ones that needed no write included, is `written`,
`not written`, `changed since`, or `unknown` when it cannot be read; and each
stage name of the journal is looked at apart from its path, so one that
cannot be read leaves what the other shows. A stage name is journaled before
its file is made, so a file found there is the router's (`left`) only when it
holds the path's version before or after; anything else there, or a name
that cannot be read, is `unverified`: the person's own file, perhaps, or one
of the router's not written whole, named for the person to look at and not
the router's to remove. All written is an `applied` delivery, with any
former file in `left`; anything else is `failed`, naming the paths the patch
changes that hold anything but the tree's former version (`paths`), the
router's files beside them (`left`) and the `unverified` ones. The outcome
follows the evidence of the paths the patch changes: a path as the patch
leaves it, or a file of the router's in the tree, is `confirmed`; otherwise a
path that cannot be read or holds neither version, or an `unverified` name,
leaves it `uncertain`; otherwise it is `absent`. A path the patch leaves as it
was is no evidence. What the tree showed is kept with the run
(`handover/delivered`) before the outcome is recorded, so a second restart
says the same and looks no more. An outcome recorded without its account
names the journal's stage names as `unverified`. The run is `blocked` either way, with the restart's
`router_error` first, the patch, its file and the answer kept with the
hand-over, and, for an `uncertain` write, the `uncertain_external_action`
blocker: the person keeps the patch and is told to look at the paths named
before applying it. Nothing is written again.

A run whose executor fails once its write has begun (an error in the
router after the delivery, before the run's end is recorded) ends the same
way, through the hand-over recorded for it, its `router_error` saying that
the router failed.

### What the session is told

The hook's block (`routing.routed`), the bundle's command text and the MCP
server's instructions tell the session that a result's answer is the answer
to the prompt, to be given as it is; that an applied delivery's files are
changed in the working tree, uncommitted, as if the session had changed them;
that a conflicted one wrote nothing, to be said with the blockers and the
patch file; and that a failed one may have left changes in the paths it
names, to be said with its explanation, those paths, the blockers and the
patch file. The hook's block and the MCP server's instructions also say that a
patch without a delivery is not in the working tree; the block asks for its
file.
The tools and their contracts are the same four (ADR 0004, ADR 0011).

### Required checks run only when the project defines them

A required check is one the project configuration's repository entry names
(`RepositoryDef.required_checks`); no policy and no default adds one (ADR
0020). A run whose configuration names none runs no check and the gate asks
for no evidence. A text answer runs none in any case, since checks run on a
revision a writer made. Admitting a run without any project configuration
is TCD-89's (ADR 0024): it must give the gate inputs a configuration that
requires nothing, and then no check runs.

### A directory that is not a git repository (TCD-89, TCD-93)

TCD-89 admits a run in a directory in no repository (ADR 0024): its base is a
snapshot of the directory in the router's store, which stands for the
person's repository (`Workspaces(person=...)`, `Executor._kept_in`), and
`RunConfiguration.directory` says that a run is one. Text answers are
returned there as anywhere. Edits are allowed there only in a single
unsplit step.

Until TCD-93 writes into such a directory, an accepted patch of such a run is
not written: nothing is begun (`write-working-tree`), the run completes with
the patch and its file, and the directory stays as it was. The session is
told that a patch with no delivery is not in the working tree. TCD-93 must
connect:

* `WORKTREE_NOTE` with the directory's device and inode from the descriptor
  the pin opened (`config.directory.pin`), as ADR 0024 asks;
* `Workspaces.converted`, whose first reading (the patch's own attributes)
  reads the run's repository only, but whose second runs git in the person's
  checkout (`Workspaces._own_git_dir`, which fails for a directory in no
  repository): for such a run it must read the person's global and system
  attributes and settings with no repository, or treat every path as
  converted;
* the advice. With no index, `git apply --3way` is not available. Plain
  `git apply` works outside a repository but applies all or nothing, so a
  patch that does not apply leaves no trace; `git apply --reject` applies the
  hunks that fit and leaves the others in `.rej` files beside them, and
  `patch -p1` does the same. The advice there names `git apply --reject`.

`Workspaces.versions` reads the run's repository only and works unchanged,
and so do the delivery itself, the patch file and the answer.

### Review by the kind of output

A diff keeps its code review (ADR 0018). The ticket also asks that text be
fact-checked against the sources its steps used. That is left to a later
ticket (below): until then a reviewer node that a planner puts after readers
only is a reader like any other, and when it is a last step its report is
part of the answer. When the rule for adding reviews changes (TCD-87), a
review of text must not be taken for a code review: the gate demands reviews
of diffs only.

## Consequences

* A completed execute run leaves the person's working tree changed and
  uncommitted, and makes no branch. The person reviews, stages and commits as
  after their own session; the router's commits stay in its state.
* A person who goes on editing while a run works gets a three-way merge of
  the files both changed, or the patch to apply themselves; their own changes
  are never overwritten.
* A run that only reads now completes with an answer instead of `no_change`.
* `TaskResult` gains `answer`, `delivery` (with `left`, the router's files
  a stopped or failed delivery left beside the paths, and `unverified`, the
  names a restart cannot tell for the router's) and `patch.file`, two blocker
  codes, `delivery_conflict` and `delivery_failed`, and the external action
  `write-working-tree`; the usage log's `run_finished` gains `answered`, so a
  completed execute run without a gate decision is told from a broken record.
  The contract stays version 1 (ADR 0008): every field is optional, and the
  documents of the release before this change (TCD-72's), and any older,
  stay valid. Builds between this change's first commits and its merge
  wrote no lasting state, and their results are not kept valid.
* A run's result is kept by its digest in its budget account (`Ended.result`),
  and a run that ends again must end with the same result. The added fields
  are left out of the canonical form while they hold their default
  (`Contract.added_fields`), so a result that does not use them has the
  digest it had before, and the usage store's format stays 4.
* The workers still see the pinned commit, not the caller's uncommitted
  changes: the delivery merges their work onto them, and a conflict returns
  it as a patch.

## Amends

* ADR 0017: the person's checkout is written, once, with an accepted patch;
  the person's repository gets no objects and no branch (`publish` is not
  called); a run that only reads completes with its answer.
* ADR 0011: what the session does with a result.
* ADR 0004: writing the working tree is an external action of the run, begun
  only for an accepted patch; a cancellation after it has begun does not take
  effect. A run whose only action of unknown outcome is that write ends with
  its own result, which carries the patch and says what is unknown, not with
  the ledger's own `blocked` result.

## Left to later tickets

| What | Ticket | Until then |
| --- | --- | --- |
| A review of text as a fact check against the context items and the files the steps read, recorded as a review of the answer's digest; rounds for readers | follow-up (with TCD-87) | A planner's reviewer after readers is a reader; its report, as a last step, is part of the answer |
| A branch, a push or a merge request when the task asks for one (a command that says so) | follow-up | No branch is made; the patch file and the run's repository hold the work |
| Workers that see the caller's uncommitted changes (a base made from the working tree at submission) | follow-up, with TCD-89's snapshot | Workers see the pinned commit; the delivery merges onto the tree |
| Writing an accepted patch into a directory in no repository | TCD-93 | The run completes with the patch and its file; the directory is not written |
| Running the person's filters and line-ending conversion, so that a converted file is compared and written as the checkout has it | follow-up | A file a checkout converts is a conflict, returned as a patch |
| Non-UTF-8 path names end to end | follow-up | A path that is not text is not a path of the repository: nothing is written |
| Removing patch files and the run's repository after their retention | follow-up | They stay in the state directory |

## How it is shown

| What | Test |
| --- | --- |
| An accepted patch is in the working tree, uncommitted, the index, `HEAD` and branches untouched, the person's other files as they were, no object or branch of the run's in the person's repository; the patch file is the diff and applies | `tests/test_executor.py::test_a_run_is_carried_out_to_a_patch_the_gate_accepts` |
| Checks the project defines but does not require are not run | the same test (`result.evidence == ()`) |
| Writers apart: both works are in the tree | `tests/test_executor.py::test_writers_of_files_apart_work_side_by_side_and_both_works_are_on_the_run_branch` |
| A commit the person made since stays, and the patch lands on top | `tests/test_executor.py::test_a_commit_the_person_makes_after_the_submission_is_not_in_the_patch_and_stays` |
| The person's own change in the same file is merged three ways | `tests/test_delivery.py::test_the_tree_s_own_change_of_a_file_is_merged_with_the_patch` |
| A conflict writes nothing, returns the patch, and the advice given works | `tests/test_executor.py::test_a_change_of_the_person_s_that_clashes_leaves_the_tree_as_it_was_and_returns_the_patch`, `tests/test_delivery.py::test_one_path_that_does_not_merge_writes_nothing` |
| A file that changes while the patch is written, or a write that fails, puts everything back, the tree's very files with their bits | `tests/test_delivery.py::test_a_file_changed_while_the_patch_is_written_puts_back_what_was_written`, `test_a_write_that_fails_puts_back_what_was_written_with_its_own_bits`, `test_a_written_file_changed_again_is_not_put_back_and_is_named`, `test_a_directory_made_on_the_way_is_removed_when_the_next_cannot_be` |
| A save or a chmod between the comparison and the swap is what comes back; a new file never goes over one that appeared; a path that needed no write and changed meanwhile puts back the rest | `tests/test_delivery.py::test_a_change_between_the_comparison_and_the_swap_is_put_back`, `test_a_new_file_is_never_put_over_one_that_appeared_meanwhile`, `test_a_path_that_needed_no_write_and_changed_meanwhile_puts_back_the_rest` |
| A content change keeps the tree's permission bits exactly | `tests/test_delivery.py::test_a_content_change_keeps_the_tree_s_permission_bits_exactly` |
| Any path git keeps is written; one that is not a file of the repository writes nothing | `tests/test_delivery.py::test_a_path_git_keeps_is_written_whatever_its_characters`, `test_a_path_that_is_not_a_file_of_the_repository_writes_nothing` |
| A path a checkout converts is a conflict, by the patch's attributes, the checkout's own and `core.autocrlf`; line endings decided as git's own checkout decides them; a linked worktree's own settings count; attributes git cannot read write nothing; a new such file is not left out of the advice | `tests/test_delivery.py::test_a_path_a_checkout_converts_is_returned_with_the_patch`, `test_the_paths_a_checkout_converts_are_read_from_the_patch_s_own_attributes`, `test_the_paths_a_checkout_converts_are_read_as_the_person_s_checkout_has_them`, `test_line_endings_are_converted_exactly_when_git_s_checkout_converts_them`, `test_a_linked_worktree_s_own_settings_decide_its_conversions`, `test_attributes_git_cannot_read_write_nothing`, `tests/test_executor.py::test_checkout_attributes_git_cannot_read_leave_the_tree_unwritten`, `tests/test_executor.py::test_a_new_file_a_checkout_converts_is_not_left_out_of_the_advice` |
| A merge that cannot run or that git fails is a failure, not a conflict, and reads no repository around the state | `tests/test_delivery.py::test_a_merge_that_cannot_run_is_no_conflict_and_writes_nothing`, `test_a_merge_git_fails_is_no_conflict`, `test_the_merge_reads_no_repository_the_state_directory_is_in` |
| A new version is never more readable than the tree's file while it is written; a directory the person put at a written path stays on rollback; a former file saved to after its swap is kept and named | `tests/test_delivery.py::test_a_file_s_new_version_is_never_more_readable_than_the_tree_s_file`, `test_a_directory_put_where_a_file_was_written_stays_at_its_name_on_rollback`, `test_a_former_file_written_after_its_swap_is_kept_and_named` |
| A stop while written leaves a stage name that the journal has and a restart names; a path and its stage are looked at apart; a file at a stage name that holds none of the router's versions is not claimed, nor taken for a write | `tests/test_delivery.py::test_a_stop_while_written_leaves_a_stage_name_the_journal_has_and_look_names`, `test_look_says_what_each_path_of_a_journal_holds`, `test_a_path_and_its_stage_are_looked_at_apart`, `test_a_file_at_a_stage_name_that_is_none_of_the_router_s_versions_is_not_claimed`, `tests/test_executor.py::test_a_file_found_at_a_name_the_router_chose_is_neither_its_own_nor_a_write` |
| A cancellation before the write leaves the tree alone; one after it began, a conflict included, does not take effect; only an accepted patch is written | `tests/test_executor.py::test_a_run_cancelled_once_its_patch_is_accepted_leaves_the_working_tree_alone`, `test_a_cancellation_after_the_delivery_began_does_not_take_effect`, `tests/test_scenarios.py::test_the_working_tree_is_written_for_an_accepted_patch_and_a_later_cancel_waits` |
| The advice for a file the person removed applies the rest and keeps the removal, whatever the file's name; advice that does not fit cuts no command | `tests/test_executor.py::test_a_file_the_person_removed_is_left_out_of_the_advice_that_applies_the_rest`, `test_the_advice_leaves_out_exactly_the_files_removed_whatever_their_names`, `test_advice_that_does_not_fit_names_the_fields_and_cuts_no_command` |
| A patch file is written when the diff cannot be kept as an artifact | `tests/test_executor.py::test_a_patch_file_is_written_when_the_diff_cannot_be_kept_as_an_artifact` |
| A result that does not use the added fields keeps its digest | `tests/test_budget.py::test_a_field_added_to_a_result_leaves_the_digest_of_one_that_does_not_use_it`, `test_the_format_covers_what_the_receipts_are_digests_of` |
| A directory put under the root's name, or a link on the way, is not written to; the directory opened is written whatever its name becomes | `tests/test_delivery.py::test_another_directory_under_the_root_s_name_is_not_written`, `test_a_link_on_the_way_is_not_followed`, `tests/test_executor.py::test_only_the_working_tree_the_run_was_accepted_for_is_written`, `test_the_patch_is_written_through_the_directory_that_was_opened_whatever_its_name_becomes` |
| A checkout no longer bound, or a run without its recorded directory, is not written | `tests/test_executor.py::test_a_working_tree_no_longer_bound_when_it_would_be_written_is_not`, `test_a_run_accepted_without_its_working_tree_recorded_writes_nothing`, `test_the_working_tree_is_recorded_when_the_run_is_accepted` |
| The journal is kept before anything is written | `tests/test_delivery.py::test_nothing_is_written_when_what_would_be_cannot_be_recorded`, `test_the_journal_names_each_path_before_and_after` |
| The gate does not accept: nothing is written | `tests/test_executor.py::test_a_patch_the_gate_does_not_accept_is_never_written_into_the_working_tree` |
| A run blocked half way: a patch file, no delivery | `tests/test_executor.py::test_work_on_the_run_branch_is_handed_over_when_a_later_step_fails` |
| A run in a directory in no repository: the patch and its file, no branch, nothing begun to write, the directory as it was | `tests/test_default.py::test_a_run_in_a_directory_is_carried_out_on_the_router_s_snapshot` |
| A restart during the delivery, after it, after its outcome was recorded, with the directory gone or a path unreadable; a restart keeps the answer and, with the write unknown, the patch | `tests/test_executor.py::test_a_restart_during_the_delivery_says_what_is_in_the_tree`, `test_a_restart_after_the_whole_delivery_says_it_was_applied`, `test_a_restart_after_the_write_s_outcome_is_recorded_ends_with_it_and_looks_no_more`, `test_a_restart_after_a_write_whose_account_could_not_be_kept_names_its_paths`, `test_a_second_restart_says_what_the_first_saw`, `test_a_failure_after_the_write_ends_the_run_with_its_patch_and_delivery`, `test_an_account_of_the_delivery_that_cannot_be_kept_loses_nothing_of_the_run`, `test_a_restart_that_cannot_find_the_working_tree_leaves_the_write_unknown_and_writes_nothing`, `test_a_restart_that_cannot_read_one_path_does_not_take_the_write_for_done`, `test_a_restart_ends_a_run_with_the_answer_its_readers_gave` |
| A run that only reads completes with its answer, made safe, titles included; a reader that reported nothing is no answer | `tests/test_executor.py::test_a_run_that_only_reads_answers_with_what_its_last_steps_found`, `test_the_titles_an_answer_is_put_under_are_made_safe_too`, `test_a_reader_that_reports_nothing_is_no_answer` |
| A run that writes and reads returns both; a writer's account is never the answer | `tests/test_executor.py::test_a_run_that_writes_and_reads_returns_its_patch_and_its_reader_s_answer` |
| The contracts, the delivery and its action agreeing both ways | `fixtures/v1/valid/TaskResult/execute-answered.json`, `execute-delivered.json`, `execute-blocked-delivery-conflict.json`, `execute-blocked-delivery-unknown.json`, `fixtures/v1/valid/UsageEvent/run-finished-answered.json` and the invalid ones beside them |
