# ADR 0020: Validation gates and the rollout contract

Status: accepted (TCD-72)

## Context

The gate (ADR 0005) accepts a revision only with evidence of every required
check, bound to that revision, from the runner the pinned configuration names.
Until now nothing produced that evidence: a project with required checks ended
`blocked` with `missing_evidence`, and its review was not started (ADR 0017,
ADR 0018). Nothing is pushed, so no CI job sees a run's revision.

A check is a program the project defines. If the change it judges can change
that program, or the files it reads to decide, the change sets its own bar. A
Terraform plan is the one check whose output a reviewer must read, and whose
content (what it destroys) raises the risk. A canary is how a later version
would deploy, and the MVP must not deploy: the contract has to be decided and
tested without a production to test it on.

## Decision

### Local checks run in the router's sandbox, from the pinned configuration

`validation.runner.Runner` runs one check of the pinned base's configuration
(`gate_inputs`) on one revision. The revision's own `.agent-router/` does not
choose which checks run or what they run.

* The program is the argument vector's first word: a name looked up on the
  router's fixed `PATH`, a whole path, or a path inside the revision. A
  program found on the `PATH` or named by its whole path must be an
  installation of the operator's: the name is walked as the system walks it,
  entry by entry and through every link as it leads, and each directory on
  the way is owned by root or the router's user and writable by nobody else
  (unless sticky), each link is theirs, an entry followed by another (also
  `.`, `..` or a trailing `/`) is a directory, and the walk ends at a regular
  file of theirs outside the revision that nobody else may write. It is run
  by the path it resolved to. A script or configuration a check is given by
  its whole path is held to the same before the check runs. A program of the revision must be named by the check's
  `definition`, and is not run when it is reached through a link: either way
  the change could rewrite the check without touching what the definition
  names.
* A local check names the files that decide how it judges (`definition`): a
  script, a linter's configuration, a test helper. For a tool the router
  knows, run in a form it follows, what the tool reads is added: the names it
  looks for, wherever a patch puts them (`TOOL_DEFINITIONS`), and the file of
  the repository its invocation gives it. The forms are `<tool> ...` and
  `python[3] [options] -m <tool> ...` for `pytest` (`conftest.py`,
  `pytest.toml`, `.pytest.toml`, `pytest.ini`, `.pytest.ini`,
  `pyproject.toml`, `tox.ini`, `setup.cfg`; `-c`, `--config-file`), `ruff`
  (`pyproject.toml`, `ruff.toml`, `.ruff.toml`, and every `*.toml`, since a
  configuration may `extend` another of any name; `--config`), `mypy`
  (`mypy.ini`, `.mypy.ini`, `pyproject.toml`, `setup.cfg`; `--config-file`)
  and `terraform` (`.terraform/`, `.terraformrc`, `terraform.rc`), and
  `python[3] [options] <script>`, where the script may be a directory Python
  runs (all of it counts). Python adds what it reads itself
  (`sitecustomize.py`, `usercustomize.py`, `*.pth`). A word elsewhere in the
  argument vector names no tool. Not followed: a wrapper (`make`, `sh`,
  `env`), another module, `python -c`, an option whose effect is not known
  (`pytest -p`), a pytest argument file (`@<file>`: the file counts, what it
  lists is not read), a file above the repository's root or named by a
  pattern. A local check in a form not followed that names no definition is
  not valid: nothing would tell a patch that changes how it judges from one
  it judges. Its definition is what it names together with what the router
  knows of the tool. What a definition holds is what can be named from the
  invocation: a module a `conftest.py` imports, or a plugin a configuration
  loads, is the check's only when its `definition` names it.
* It runs in a fresh worktree of the revision, inside bubblewrap without
  network (`--unshare-net`), with an environment built from nothing and a
  private home of its own. No credential of the person, the router or a
  client is given to it; it does read the host's whole `/etc`, read-only,
  until its mounts are narrowed (a follow-up below).
* Exit 0 passed, any other exit failed. A program that is not there or cannot
  start, a sandbox the router cannot set up, a check that runs out of its
  `timeout_s`, is cancelled or leaves processes behind, and output that is no
  plan where a plan is required, are errors, never a pass. A sandbox that
  bubblewrap itself fails to start exits otherwise and is, for now, recorded
  as the check's failure (a follow-up below): never a pass either.
* Its output is taken as exactly the bytes it wrote. The log is capped,
  redacted and kept as a `log` artifact; a check that wrote nothing keeps no
  log, and one whose log could not be kept is an error, never a silent pass.
  Evidence names the router as producer (`trusted_runner`,
  `agent-router/<version>`) and has an id derived from the run, the check and
  the revision.
* A check whose own files (`CheckDef.definition`) the change touches is not
  run: its result would count for nothing (`redefined_checks`), and the gate
  blocks on it as on a redefined CI job. A CI job cannot have `definition`;
  its files are its `ci_definition`.

The executor runs the required local checks of each integrated head once,
before that head's review, and keeps each result with the run (an evidence
note and its artifacts, in one transaction: a try that runs again never finds
its names bound to output it did not record) before it counts. A store that
cannot write at that moment (SQLite busy, full or read-only) leaves the check
to run again like one that could not run; a refusal of the ledger is told
apart in the log. The gate then joins the checks and
the reviews of the same revision. Only a check whose evidence is kept is done
for the revision. One that could not be run or kept (no room for its copy,
its note not written) is tried again when the revision is asked for again:
before its review would wait for it, and at the hand-over. A note an earlier
try kept is taken as it is. A check still without evidence is missing
evidence.

### An infrastructure plan is counted by the router and read by the reviewer

`validation.terraform.count` reads the plan as `terraform show -json <plan
file>` wrote it, of format 1.x (HashiCorp's JSON output format). It is a plan
only when:

* the document is JSON without a constant JSON does not have (`NaN`,
  `Infinity`);
* `format_version` is a string `1.<minor>`, and `planned_values` an object.
  The same command on a state writes no `planned_values`: a state is no plan,
  however empty it is;
* it holds what every plan holds: `terraform_version` as text,
  `configuration` as an object, and the `root_module` of the planned values;
* `errored`, `applyable` and `complete` are there, true or false (Terraform
  1.9.8 writes them into every plan); the plan did not err, is complete, and
  defers no change and no action (`deferred_changes`,
  `deferred_action_invocations`);
* the configuration has a root module, and every module of the planned values
  and of the prior state is an object whose resources (each naming its
  address) and child modules are lists;
* `resource_changes`, `resource_drift` and `action_invocations` are lists,
  `output_changes` an object; every resource change an object naming its
  `address`, whose `change` names a non-empty list of actions; every drift
  and every output change names its actions too, and every action invocation
  is an object;
* no key is named twice in any object.

Anything else is unreadable, and the check an error. A change's actions are
read as the sequence Terraform writes: `no-op`, `create`, `read` and `update`
alone keep the resource; `delete` then `create`, `create` then `delete`, and
`create` then `forget` replace it. Every other sequence is destructive, also
one of known actions Terraform does not write. Every provider action the plan invokes counts as destructive
too: what it does is the provider's, outside any resource's state. Drift the
plan reports is no change of the patch. A summary the plan's producer writes is
not read. `tests/data/terraform/` holds Terraform 1.9.8's own output of states
and plans, kept byte for byte, and the rules are tested on it.

A plan that marks any value sensitive (`sensitive`, `sensitive_values` or any
`<something>_sensitive`, such as `after_sensitive` or a provider action's
`config_sensitive`, with a true at any depth, anywhere in the document) is
shown to no model: Terraform writes the value in clear text
beside its mark. Its review goes to a person (`missing_independent_review`).

The plan is the exact bytes the check wrote: counted, kept as an `iac_plan`
artifact bound to the revisions, and named by the digest of those bytes. A
plan job's plan from CI is kept the same way, and a kept record of other
bytes, size, run or revisions is an error. Before the review, the executor
reads the plan back by that digest, holds it to its marks, to redaction and to
the run's context admission, and gives it to the reviewer fenced as data. A
plan that cannot be read back, is marked, holds text no model is shown, or is
not admitted, is given to no reviewer, and its review waits.

Any destructive change raises the risk of the revision to at least high
(`assess`, `destructive=`), whatever the review says. High risk needs a person
(ADR 0018).

### CI is an interface; nothing is pushed

`validation.ci` maps a job, as a `CiSource` reports it, to evidence. It counts
only the job the check names, of exactly the run's head, on the run's own
branch (`autoroute/<run>`), with an https link, by its final status: `success`
passed, `failed` failed, `canceled` an error. Pending, manual, skipped,
missing, or unknown is no evidence. A plan job is counted like a local plan,
and one that succeeded without a countable plan is an error.

No source is connected in this version, and the run branch is not pushed. A
required CI job is therefore missing evidence, said so in the run's progress.

### The host enforces what the router's gate cannot

`contracts.ci.HostSettings` is what a git host reports about a repository:
a protected default branch, a pipeline that must succeed, at least one
approval by a person, no approval by the author, approvals reset by a push,
code owners for `.agent-router/**` and every `ci_definition`, no protected
secret or deployment for `autoroute/*` pipelines, a person's approval of
every deployment, and a router identity that cannot deploy. `host_blockers`
blocks a push for CI on every setting that does not hold or was not reported.

A path that needs a code owner is covered only when an owned path is shown to
contain every path it names: the same glob, `**`, a glob that matches a
literal path, or `<dir>/**` for paths below a literal `<dir>`. `ci/*` does not
cover `ci/**`, nor do several parts of a directory together.
Reading them from a host belongs to the push (TCD-75).

### The rollout contract exists, in simulation only

`contracts.rollout.CanaryPlan` describes a progressive rollout of one accepted
change: its binding (run, revision, policy version, every infrastructure plan
the gate accepted, the deployable artifact, and the revision the thresholds
were read from), the deploy identity, the steps (growing to all traffic), the
resources it touches, the signals with their abort values (finite numbers) and
their monitoring source (`monitoring-read`), how long a step is watched, how
old a reading may be, how long a step may hold, the rollback with the signals
that verify it and how soon it must be acknowledged (`acknowledge_within_s`),
and a runbook. `activation` can only be `simulation`: production cannot be
written in this contract version.

What a rollout may be of is fixed when the change is accepted, not by the plan:
`accept` makes a `RolloutAcceptance` from the gate's decision, the evidence it
cites, the final risk assessment, the deployable artifact the build made, and
the plan as it is authorized. Every cited id must resolve to exactly one kept
record of the run and revision, every check the gate requires must have passed
in them (`unproven_checks`, as an accepted result needs), and the assessment
must be of the gate's diff under the gate's policy.
The acceptance holds the run, revision, policy version, evidence, the digests
of every accepted infrastructure plan, the artifact, the risk, whether the
policy asks for a person, and the digest of the whole authorized plan
(`rollout_digest`).

`next_step` is a pure function of the plan, the acceptance, the moment, the
rollout's state (`RolloutState`: the steps taken, since when, the live
artifact, a rollback under way, how it ended), and the readings, approvals and
rollback reports. It answers `refuse`, `hold`, `promote`, `complete`,
`rollback`, `rolled_back` or `halt_and_escalate`, each with reasons; `advance`
is the only way the state changes. `complete`, `rolled_back` and
`halt_and_escalate` end the rollout in its state: asked again, with whatever
came after, it gives its ending (`rollout_ended`), and nothing promotes it.

* A plan that is not exactly the authorized one (its digest is not the
  acceptance's), or whose binding names another run, revision, policy, set of
  infrastructure plans or artifact, a gate that did not accept, or thresholds
  not from the pinned base: refused. An artifact live that is not the accepted
  one is rolled back.
* A `shared`, `global` or `irreversible_data` resource no runbook covers:
  refused, whatever share of traffic the steps name.
* A reading of another source or rollout, from the future, or without a value
  (no data) is no reading. A signal without a fresh reading holds the step;
  past `hold_limit_s` it is rolled back and a person is told. A step is
  promoted only after `observe_for_s` with no gap longer than
  `max_staleness_s` in any signal.
* Any reading past its abort value rolls back.
* A rollback is a state, entered once, with an attempt id; nothing is
  promoted while it lasts. A report of that attempt says when the rollback
  finished and when the router received it. The first one received within
  `acknowledge_within_s` of the request acknowledges it; without one it
  halts for a person, whatever the readings say, and a report received later
  acknowledges nothing. A failed report halts once it is received. The
  rollback ends at the first moment readings after the report show the
  verifying signals back for `verify_for_s`, by `verify_for_s` plus
  `hold_limit_s` after it; a reading out of bounds before then, or nothing
  shown by then, halts. The answer is replayed: it is the first ending a
  router asking at every moment would have reached, each moment with only
  the reports received and readings observed by then. For the same reports
  and readings it does not depend on when, or how often, the rollout is
  asked. A report without a rollback in the state halts.
* High or critical risk, or a policy that asks for a person, promotes only
  with a person's approval, authenticated outside the router, of exactly this
  plan's digest and revision, given by somebody other than the deploy
  identity.

`rollout.simulate` replays timelines from `fixtures/v1/rollout/` with the
timeline's clock, and `contracts check` replays them all.

## Consequences

* A project with local checks gets evidence, reviews and a gate decision. A
  project with a required CI job still ends blocked with `missing_evidence`
  until the run branch is pushed (TCD-75).
* Checks cost time on the router's machine and run without network: a check
  that needs a provider registry or a module source needs a local mirror.
* Without bubblewrap a check cannot be run: its evidence is an error, and the
  gate blocks.
* A large plan can exceed what a reviewer is given; it then goes to a person.
* A failed check is still reviewed (ADR 0018), which spends a review on a
  revision the gate will block.
* Evidence is bound to the revision, not to a moment: a plan of the same
  revision is not run again because live state drifted.

## Left to later tickets

| What | Ticket | Until then |
| --- | --- | --- |
| Pushing the run branch, reading CI jobs and host settings from the host | TCD-75 | A required CI job is missing evidence; nothing is pushed |
| Read-only paths an operator binds for checks (a provider mirror, modules) | follow-up | A check sees its worktree, the system and its own home |
| A maximum age of plan evidence | follow-up | Bound to the revision only |
| Activating a rollout of production | a later contract version, with its own approval and a service runbook | `activation: simulation` only |
| A sandbox that cannot start reported as an error of the router, not a failed check | follow-up | Recorded as the check's failure |
| Submodule contents in a check's copy of the revision | follow-up | A submodule is an empty directory to a check |
| The log limit counted in bytes, not characters | follow-up | A log of multi-byte text can exceed the limit |
| A CI result bound to the repository and host it came from | follow-up, before CI is connected | No source is connected |
| A check's system mounts narrowed from the whole `/etc` | follow-up | A check reads the host's `/etc`, read-only |
| Reviewer text that tells provider actions from resources it deletes or replaces | follow-up | A provider action is counted with the destructive changes; the risk floor holds |
| Stored rollout state and readings bound to one rollout instance (canary id and authorized plan) | follow-up, before an adapter stores them | The fixture driver keeps state per timeline |
| A plan admitted by bytes and refused whole when it exceeds the context item's limit in characters | follow-up | A plan over 400,000 characters fails item construction at review |
| An ended rollout that answers only for the plan and acceptance it ended with | follow-up, with the rollout instance binding | An ended state gives its ending for any plan it is asked with |
| A rollout acceptance from separate records holding the destructive-plan rule an accepted result holds | follow-up, before an adapter supplies separate records | `accept` relies on the gate having refused a destructive plan for automatic acceptance |
| Readings a monitoring source delivers after their moment | follow-up, with the telemetry adapter | A reading counts from when it was observed; a source that fills in readings late changes what a later question sees |

## How it is shown

In `tests/test_validation.py` unless named otherwise.

| What | Where |
| --- | --- |
| A plan is counted by what its changes remove; an unknown action is destructive; what is not a whole plan of format 1 counts as nothing | `test_a_plan_is_counted_by_what_its_changes_remove`, `test_an_action_not_known_to_keep_a_resource_is_destructive`, `test_what_is_not_a_whole_plan_is_counted_as_nothing` |
| Terraform's own plans are counted; its output of a state is no plan | `test_terraform_s_own_plans_are_counted`, `test_what_terraform_shows_of_a_state_is_no_plan`, `tests/data/terraform/` |
| A provider action goes to a person; a sensitive mark anywhere marks the plan, a provider action's configuration mark too | `test_a_provider_action_the_plan_invokes_goes_to_a_person`, `test_a_value_marked_sensitive_anywhere_marks_the_plan` |
| A plan marked sensitive, by an output or only by a provider action's configuration, is shown to no model | `tests/test_review.py::test_a_plan_that_marks_a_value_sensitive_is_shown_to_no_model` |
| A plan is the exact bytes written, locally and from CI; a CI plan kept as other bytes or for another run is an error | `test_a_plan_is_counted_kept_and_digested_as_exactly_the_bytes_written`, `test_a_ci_plan_kept_as_anything_but_the_bytes_counted_is_an_error` |
| Output that cannot be kept is an error; a check that could not be copied, or whose evidence could not be kept, is run and kept when asked again | `test_output_that_cannot_be_kept_is_an_error_not_silence`, `tests/test_review.py::test_a_check_whose_copy_could_not_be_made_is_run_when_asked_again`, `tests/test_review.py::test_a_check_whose_evidence_could_not_be_kept_is_kept_when_it_runs_again` (a ledger refusal and SQLite's own failure) |
| A program by its whole path or on the `PATH` is the operator's installation, along the name as the system walks it and every link; so is a file a check is given by its whole path; a local check names its definition, a known tool in a followed form brings what it reads and the files its invocation names, and keeps them beside a declared definition | `test_a_program_by_its_whole_path_is_an_installation_of_the_operator_s`, `test_a_program_is_the_operator_s_along_the_name_the_check_gives`, `test_a_name_the_system_would_not_resolve_to_a_file_is_no_program`, `test_a_file_given_by_its_whole_path_is_the_operator_s_installation`, `test_a_program_on_the_path_is_the_operator_s_too`, `test_a_program_of_another_user_s_is_not_the_operator_s`, `test_a_local_check_names_what_decides_how_it_judges`, `test_a_check_in_a_form_the_router_does_not_follow_names_its_definition`, `tests/test_gate.py::test_a_file_a_known_tool_is_given_to_judge_by_redefines_the_check`, `tests/test_gate.py::test_a_declared_definition_keeps_what_the_router_knows_the_tool_reads` |
| A code owner covers a required path only when it is shown to | `test_a_code_owner_covers_a_required_path_only_when_it_is_shown_to` |
| Exit 0 passes, any other exit fails; a program that cannot start or runs out of time is an error | `test_a_check_that_exits_with_0_passed_and_its_evidence_is_the_routers`, `test_a_check_that_exits_otherwise_failed`, `test_a_check_that_cannot_start_is_an_error_not_a_pass`, `test_a_check_that_runs_out_of_time_is_an_error` |
| A check sees no secret and has a home of its own; its log is redacted; it runs in the sandbox without network | `test_a_check_sees_no_secret_and_has_a_home_of_its_own`, `test_a_log_is_kept_without_what_looks_like_a_credential`, `test_a_check_runs_in_the_sandbox_without_network` |
| A plan check binds its evidence to the plan the router counted | `test_a_plan_check_binds_its_evidence_to_the_plan_the_router_counted`, `test_a_plan_check_without_a_plan_reports_none` |
| A CI job counts only as exactly the run's job, by its final status; a plan job without a countable plan is an error | `test_a_plan_job_of_the_run_s_head_and_branch_is_evidence_counted_by_the_router`, `test_a_job_that_did_not_succeed_is_no_pass`, `test_a_job_that_is_not_exactly_the_run_s_is_no_evidence`, `test_a_plan_job_that_succeeded_without_a_countable_plan_is_an_error` |
| A host setting that does not hold or was not reported blocks a push | `test_a_host_setting_that_does_not_hold_or_is_not_known_blocks`, `test_a_host_that_reported_nothing_blocks_on_everything`, `valid/HostSettings/gitlab-protected.yaml` |
| A writer's word is no evidence, the runner's is; checks run before the review and the gate joins both for one revision | `tests/test_review.py::test_a_writer_s_word_that_checks_passed_is_no_evidence_the_runner_s_is`, `tests/test_review.py::test_checks_run_before_the_review_and_the_gate_joins_both_for_one_revision` |
| A check whose files the patch changes is not run; a patch that drops a check is checked as pinned; a program of the revision is part of the definition and is not run through a link | `tests/test_review.py::test_a_check_whose_files_the_patch_changes_is_not_run_and_its_review_waits`, `tests/test_review.py::test_a_patch_that_drops_a_check_from_its_project_is_checked_as_pinned`, `test_a_program_of_the_revision_is_part_of_the_check_s_definition`, `test_a_program_of_the_revision_reached_through_a_link_is_not_run`, `gate/patch-redefines-its-local-check.json`, `invalid/ProjectConfig/ci-job-with-local-definition.json`, `invalid/ProjectConfig/local-check-program-outside-its-definition.json` |
| A destructive plan raises the risk and blocks; a plan that is not its digest any more reaches no reviewer | `tests/test_review.py::test_a_plan_that_destroys_raises_the_risk_and_blocks_whatever_the_review_says`, `tests/test_review.py::test_a_plan_that_is_not_its_digest_any_more_is_given_to_no_reviewer` |
| A required CI job has no evidence while nothing is pushed | `tests/test_review.py::test_a_required_ci_job_has_no_evidence_in_a_version_that_pushes_nothing` |
| Telemetry outage, no data, regression, unverified, failed or unacknowledged rollback, a report of another attempt or without a rollback, missing approval, unbounded shared resource, an edited or substituted plan, a rebuilt artifact, a plan named of two, threshold bypass, and a healthy rollout | `fixtures/v1/rollout/`, `tests/test_rollout.py::test_a_rollout_timeline_replays_as_it_says`, `tests/test_rollout.py::test_the_timelines_cover_every_way_a_rollout_ends` |
| What a change was accepted with is fixed from the gate, every accepted plan is named, cited evidence resolves to one record | `tests/test_rollout.py::test_what_a_change_was_accepted_with_is_fixed_from_the_gate_not_the_plan`, `tests/test_rollout.py::test_every_plan_the_gate_accepted_is_named_by_the_rollout`, `tests/test_rollout.py::test_evidence_the_gate_cites_resolves_to_one_record_or_to_nothing`, `tests/test_rollout.py::test_evidence_the_gate_cites_must_show_every_required_check_passed`, `tests/test_rollout.py::test_a_change_accepted_with_evidence_or_risk_of_something_else_is_no_acceptance`, `invalid/RolloutAcceptance/` |
| A rollback is a state: entered once, acknowledged only by its own attempt's report finished in time, verified by its deadline however late it is asked, never promoted through; an ending is kept | `tests/test_rollout.py::test_a_rollback_is_entered_once_and_only_an_ending_leaves_it`, `tests/test_rollout.py::test_a_rollback_never_acknowledged_halts_also_when_the_readings_come_back`, `tests/test_rollout.py::test_a_report_of_another_attempt_or_moment_acknowledges_nothing`, `tests/test_rollout.py::test_a_rollback_reported_after_its_deadline_acknowledges_nothing`, `tests/test_rollout.py::test_a_rollback_is_verified_by_its_deadline_however_late_it_is_asked`, `tests/test_rollout.py::test_a_rollback_is_shown_at_the_first_moment_its_window_fills_however_it_is_asked`, `tests/test_rollout.py::test_a_report_counts_from_when_it_was_received_and_its_ending_does_not_move`, `tests/test_rollout.py::test_an_ending_is_kept_and_nothing_after_it_changes_it` |
| A value that is no number is no reading and no threshold | `tests/test_rollout.py::test_a_value_that_is_no_number_is_no_reading_and_no_threshold`, `invalid/CanaryPlan/threshold-without-a-number.json` |
| Production cannot be written; a gate that blocked, another run, revision or policy, an uncited plan; a runbook for a shared resource; readings of another source, from the future, with a gap; approvals that are not a person's for this plan | `invalid/CanaryPlan/production-activation.json`, `tests/test_rollout.py` |
