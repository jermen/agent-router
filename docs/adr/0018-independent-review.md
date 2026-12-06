# ADR 0018: Independent review of a run's work

Status: accepted (TCD-71)

## Context

ADR 0005 made a reviewer's answer a claim (`ReviewOpinion`) that the router
wraps in its own record (`ReviewResult`), and gave the gate two blockers for
it: `missing_independent_review` and `unresolved_findings`. ADR 0016 adds the
review the policy demands to every plan, after all the writers, and keeps a
manufacturer free of writing so that a reviewer independent of every writer
is left. ADR 0008 left the review prompt, the loop of fixes and reviews, its
bound and human approval inside a run to this ticket.

What has to hold:

* the reviewer is a model of another manufacturer than every contributor of
  the work it reviews, the integrator included; a gateway or a reseller is
  not a manufacturer;
* it reads the exact revision under review and changes nothing, in a context
  of its own, with no deployment and no write permission;
* it is given the task's requirements, the change and the evidence of that
  revision, and in no round the implementer's account of the work;
* text in the change, the ticket or a tool's answer cannot tell it how to
  answer, and what it says about itself, the revision or the checks is not
  believed;
* a fix goes back to the writers, and the new revision is reviewed again,
  whole, a bounded number of times; what stays unresolved goes to a person;
* no review approves another revision than the one handed over, approvals do
  not outvote a request for changes, and nobody approves their own work.

## Decision

### Who reviews

The review is a node of the run's plan (`review`, ADR 0016), routed like any
other: the cheapest model qualified as `reviewer` at the risk known whose
manufacturer wrote none of the work on the run branch, which is what it reads,
whether the review follows that work or not. A writer that ends after the
reviewer was decided and puts work of the reviewer's manufacturer on the
revision keeps the reviewer from starting. The qualification is
the registry's and the risk from which a review is demanded is the policy's
(`review_from`): the operator configures both, no model and no request does.
Amended by ADR 0022: a plan split among several writers is reviewed whatever
its risk, each part's work and all of it; the review of all of it is the one
the gate takes for the final diff, and the reviews of each part must approve
too.
The registry's `provider` (a gateway, a reseller) never counts as a
manufacturer.

When no qualified model of another manufacturer is left, no writer is started
and the run ends blocked with `missing_independent_review`. Work of two
manufacturers, OpenAI and Anthropic say, with no qualified third one is
blocked the same way, with the patch for a person
(`fixtures/v1/journeys/execute-blocked-mixed-manufacturers.yaml`). A reviewer
that fails is retried on its model; a fallback goes only along a registered
edge and never to a manufacturer that wrote the work.

### What the reviewer is given

The review is a dispatch of its own: a new client process on a read-only
snapshot of the revision under review, in the reviewer role with the
`reviewer` tool profile. It shares no session with the writers and can change
nothing in the run's repository.

Its step is said in the router's words (`review.STEP`). What the plan says
of it besides, the planner's title and instructions, is given as data. Its
task (`review.prompt`) holds, in this order: every requirement of the task
with its digest (`TaskContext.requirements`), the rest of the task's
material, what the readers it follows found, the evidence the trusted checks
recorded for that revision, the whole change from the pinned base to the
revision with the digest of the diff, and from the second round on the
findings of its own last request for changes. The writers' answers are never
given to it (`implementer_rationale_included` is false in every round).

Everything somebody else wrote is put between two lines that carry a boundary
drawn at random for that one dispatch (`review.fence`). Nothing written before
can close it, and the reviewer is told that what is inside is data. A request
in the change to approve it, or to answer in another form, is text under
review.

What the reviewer approves is the digest of every byte of the change. A
change that holds text no model is shown (text that looks like a credential,
which is redacted, or bytes that are not text) is not reviewed by a model: the
run ends blocked with `missing_independent_review` and the patch, for a person.

The reviewer starts only once every check the project requires has evidence
of this run for that revision from the producer the project defines for it
(`gate.review_evidence`): the trusted runner for an argument vector, the
named CI job for a CI check. A check without it starts no reviewer, and the
run ends blocked with `missing_evidence`. A required infrastructure plan is
given to the reviewer itself (ADR 0005), not its counts, whole and by digest
(ADR 0020); one that cannot be handed over that way gets no review. A
writer's statement, a file in the change or the reviewer's own answer is
never evidence.

### What the reviewer answers and what the router records

The whole answer is one `ReviewOpinion` and nothing else (`review.read`),
as it is or inside one code fence whose lines are its own: findings with a severity, a file and line
where they have one, the evidence in the change, the reviewer's uncertainty
and whether a finding is resolved, then a verdict. Text around it (a draft, a
second thought), a name given twice, a field the contract does not have (a
reviewer, a revision, evidence, a person's name), or an answer that is not an
opinion, is no review: the dispatch fails as `malformed_output` and may be
retried. An approval with an unresolved blocker is not an opinion. After a
request for changes, every finding the writers acted on must be answered again
by its id, about the same file, resolved or not, and a blocker not resolved
stays a blocker (`contracts.review.unanswered`): one left out, or an id kept
for something else, was not judged on the new revision. A reviewer that
abstains need not settle anything; it approves nothing.

The free text of the findings is made safe (`review.redacted`) before it is
kept, returned or shown to a writer; an id or a file that holds text no one
is shown makes the answer no review. Why an answer is none is said in the
contract's names, never in a name or value the model wrote; the one exception
is the id of a finding of the earlier request that was left unanswered, which
the router accepted in that earlier answer.

The router writes the `ReviewResult` around it (`review.recorded`): the
reviewer's model, manufacturer and dispatch, the revision and the digest of
its diff, the manufacturers of every writer whose work is on that revision
(the integrator's included), the
requirements and the evidence the reviewer was given, and the round. A
reviewer of a contributor's manufacturer that approves is refused
(`policy_denied`). Every review is kept in the run's record
(`review/<dispatch>`) and returned with the result, a blocked one included.
The steps after a review are told that record (`review.reported`), not the
reviewer's answer.

### The rounds

* **Approve.** The review node is done.
* **Abstain.** The run ends blocked with `missing_independent_review`.
* **Request changes.** The request goes to the writers whose work the
  review covers, through other steps too (`review.fixers`): to each the
  unresolved blockers and warnings about the files it may change, or every
  unresolved finding when there are only suggestions; a finding about no file,
  and a request that names none, go to all of them. A finding about a file
  that none of them may change ends the run blocked with
  `unresolved_findings` for a person.

Each of those writers gets a revision: a new attempt on the model of its last
success (dispatch kind `revision`), from the head the run has reached, told
the findings as data. A writer that holds a finding wrong changes nothing for
it and says why. Every step that takes their work further, readers, writers
and other reviews, on the way to this review or on another branch, is done
again in order on the new work, told that the work before it changed. Then
the review runs again on its model (also a `revision`), of the new revision
whole, with its earlier findings.

Requests of several reviews add up: a writer is given the findings of every
review that sent it back, and one that comes while the writer runs sends it
back again once it ends. An opinion on a revision that was sent back while
the reviewer read it still counts: its request for changes goes to the
writers with the rest. Every round counts against `ROUNDS`, whichever review
sent the work back: a review that would read the work a fourth time ends the
run for a person (`unresolved_findings`). A round stays on the model it began on: an attempt
that fails and may pass is retried on it (`retry`), and one that cannot, or a
model that is out of quota, ends the run for a person (`no_eligible_model`
for a writer, `missing_independent_review` for a reviewer), never a fallback.
Each round has the policy's `max_retries`; the attempts of a node are numbered
across its rounds, so the contracts allow up to 30 (`MAX_ATTEMPTS`: six in
each of five rounds). A node that would need more, sent back by many reviews,
ends the run for a person before its attempt is made. A review already in a
round is priced and held on its own model, not on the manufacturer kept for
the reviews still to come, and so is a review sent back while it reads: the
money and the place of its next reading are kept before the repair starts.
No writer is given to the manufacturer of a review that will read the work
again on its model.

A reviewer never changes the work. A fix it proposes is a finding, made by a
writer and reviewed again, so no reviewer approves a change of its own.

At most three rounds are run (`review.ROUNDS`; the contract allows five, ADR
0008). A request for changes in the third ends the run blocked with
`unresolved_findings`, the patch and every review of it.

### What the gate makes of reviews

* Only reviews of the revision handed over count. An approval of an earlier
  one is stale and approves nothing.
* An approval settles every blocker its own review node asked to change
  (`contracts.review.left_open`). The opinions of the node are read in the
  order of its dispatches, whatever round they are labelled with; a blocker
  stays open until a later one lists it as resolved, by id and file. One left
  open blocks (`unresolved_findings`), and a `TaskResult` accepted with it is
  invalid.
* A review of that revision that asks for changes blocks
  (`unresolved_findings`), whatever any other review of it says. Approvals
  are not counted against it: there is no majority, and a `TaskResult` that is
  accepted with such a review is invalid.
* Reviews of parts, each by the other part's manufacturer, do not approve the
  integrated diff: an approval must be independent of every contributor
  (ADR 0005).
* The policy's floors are applied to every revision a writer puts on the run
  branch, before the next dispatch, a review included. The classifier is
  asked about the final diff once, after the review. A risk it raises is held
  at the gate: a review the new risk needs, or a reviewer not qualified for
  it, blocks the run for a person; it does not start another round.

### No human approval inside a run

As ADR 0005 and ADR 0008 say, a person's approval is not part of a run in v1.
A risk whose policy requires one is reported (`requires_human_approval`) and
given on the merge request under the git host's rules. Disagreement between
the reviewer and the writers, and what three rounds did not resolve, end the
run blocked with the patch for a person. A result the ledger writes itself,
after a cancellation or as a run interrupted by a restart, keeps the reviews
on record (`review/<dispatch>`) of reviewer dispatches it recorded as done, in
dispatch order: never a copy the executor offered. A cancelled result still
offers no plan, patch or gate decision.

## Consequences

* Every round costs at least one dispatch of another manufacturer, and the
  money for every review's first attempt is held before the work it follows
  (ADR 0016).
* Three rounds bound what a run spends on one disagreement; past them a
  person decides.
* The classifier sees the final diff after the review, so a risk it raises
  ends the run for a person instead of starting a review at the new risk.
  This changes ADR 0008's order (reassessed risk, then review) for v1, as
  decided on 2026-12-05; the reassessment before each review is TCD-84.
* A project with a required CI job ends blocked with `missing_evidence` and
  the patch, unreviewed, until the run branch is pushed (ADR 0020).
* A change that holds credential-like text is reviewed by a person only.

## Left to later tickets

All of them are in TCD-84 unless the row names another ticket.

| What | Until then |
| --- | --- |
| Asking the classifier about each integrated head before its review, and adding a review to a plan made without one when the risk rises | The policy's floors are applied after every writer; the classifier's judgment of the final diff is held at the gate, and a review it makes necessary blocks the run for a person |
| Restoring a run's patch after a restart before the hand-over | The run fails as interrupted (ADR 0017) with its reviews and no patch; the work stays on the run branch |
| Counting the rounds of each node in the journey check from what was sent back, also for a round that produced no opinion | Writers and readers get one round of attempts per request of any review |
| Returning the reviews of a restored run in dispatch order | The ledger's own results are in dispatch order; a hand-over restored after a restart is in note order |
| A policy for binary files: git's binary patch is text, shown and reviewed as such | A binary file's change is reviewed as git's patch of it |

## How it is shown

| What | Test |
| --- | --- |
| Codex reviews Claude, Claude reviews Codex; what the reviewer is given and what is recorded | `tests/test_review.py::test_codex_reviews_the_work_of_claude_and_the_router_records_its_approval`, `test_claude_reviews_the_work_of_codex` |
| A request for changes goes back to the writer; the new revision is reviewed and approved | `test_a_request_for_changes_goes_back_to_the_writer_and_its_new_revision_is_reviewed` |
| An unresolved request after three rounds is for a person | `test_a_review_that_still_asks_for_changes_in_its_last_round_is_for_a_person` |
| No qualified reviewer of another manufacturer; a failed reviewer is not replaced by a writer's manufacturer; mixed work | `test_without_a_reviewer_of_another_manufacturer_no_work_is_started`, `test_a_review_whose_reviewer_fails_is_not_given_to_the_writer_s_manufacturer`, `test_mixed_work_without_a_third_manufacturer_is_held_for_a_person` |
| An instruction in the change to the reviewer | `test_a_change_that_tells_its_reviewer_how_to_answer_gets_no_review` |
| A claim that checks passed is no evidence; the runner's is | `test_a_writer_s_word_that_checks_passed_is_no_evidence_the_runner_s_is` |
| A stale approval; no majority | `test_an_approval_of_an_earlier_revision_does_not_count_for_the_patch`, `test_an_approval_does_not_outvote_a_review_of_the_same_diff_that_asks_for_changes` |
| A risk raised on the final diff | `test_a_final_diff_the_classifier_judges_riskier_is_held_for_the_review_it_now_needs` |
| An answer with words around it, a name given twice, a finding of the last request left out | `test_an_answer_is_one_opinion_whole_or_none`, `test_an_answer_with_words_around_its_opinion_is_no_review`, `test_a_finding_of_the_last_request_left_out_is_no_review_of_the_new_revision` |
| Two reviews asking together, a request while the writer revises, the steps between done again, a round on its model, attempts across rounds | `test_two_reviews_that_ask_for_changes_together_are_both_given_to_the_writer`, `test_a_request_that_comes_while_the_writer_revises_sends_it_back_again`, `test_what_came_between_the_writer_and_the_review_is_done_again_on_its_new_work`, `test_a_round_stays_on_its_model_and_its_end_on_another_is_for_a_person`, `test_attempts_are_numbered_across_the_rounds_and_each_round_has_its_retries` |
| An id kept for something else; an abstention; the gate and an approval that forgets a blocker; diagnostics; the fence; an opinion on a revision sent back meanwhile; a branch made from revised work; the most attempts; attempts per node in a journey; reviews kept on a cancellation through the service | `test_an_id_kept_for_something_else_settles_nothing`, `test_a_reviewer_may_decline_to_judge_a_revision_without_settling_its_findings`, `test_the_gate_holds_an_approval_to_the_blockers_its_review_named_before`, `test_what_a_reviewer_made_up_is_not_echoed_where_its_answer_fails`, `test_a_fence_closes_on_a_line_of_its_own`, `test_an_opinion_on_a_revision_sent_back_meanwhile_still_reaches_the_writer`, `test_a_branch_made_from_revised_work_is_done_again_before_the_last_review`, `test_a_node_past_the_most_attempts_a_run_records_is_for_a_person`, `test_a_journey_gives_a_round_of_attempts_only_to_the_nodes_that_entered_it`, `test_a_run_cancelled_through_the_service_keeps_the_reviews_made_before` |
| Round 3: an approval checked against the node's opinions in dispatch order; a writer kept off a re-reading reviewer's manufacturer; the next reading of a review sent back while it reads; the recorded reviews in a cancelled or interrupted result; what the steps after a review are told | `test_an_approval_settles_every_blocker_of_its_review_in_the_order_it_was_dispatched`, `test_a_writer_is_not_given_to_the_manufacturer_of_a_review_that_reads_again`, `test_a_review_sent_back_while_it_reads_keeps_a_place_for_its_next_reading`, `test_a_cancelled_result_holds_the_reviews_on_record_not_the_hand_over_s_copies`, `test_a_run_stopped_before_its_hand_over_ends_with_the_reviews_it_recorded`, `test_the_steps_after_a_review_are_told_its_recorded_opinion` |
| The plan's words as data; text no model is shown; findings made safe; a plan that is not its digest any more; another run's evidence; contributors of the revision | `test_what_the_plan_says_of_a_review_is_data_and_the_step_is_the_router_s`, `test_a_change_with_text_no_model_is_shown_is_for_a_person`, `test_findings_are_kept_and_returned_made_safe`, `test_a_plan_that_is_not_its_digest_any_more_is_given_to_no_reviewer`, `test_evidence_of_another_run_is_no_evidence_of_this_one`, `test_a_review_s_contributors_are_the_writers_on_its_revision` |
