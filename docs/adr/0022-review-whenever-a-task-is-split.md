# ADR 0022: Review whenever a task is split

Status: accepted (TCD-87). Amended by ADR 0025 (TCD-95): `planning.closing` also counts
the second planner after an executed plan of readers.

## Context

Until now a run's work was reviewed when the policy demanded it at the run's
risk (`review_from`, ADR 0016, ADR 0018), whatever the plan looked like. The
router is to be a transparent delegator: a task handed over from a session
should come back as the session would have made it (ADR 0021). A session that
does a task in one step does not have its own work reviewed by another
manufacturer; a task cut into parts that several models do separately is
where the parts may not fit together, or one of them is wrong in a way its
author cannot see. The rule asked for is:

> A task the planner splits into several parts gets each part's output, and
> the combined output, reviewed by a model of another manufacturer. A task
> done in one step gets no review, unless the optional project config asks
> for one by risk (`review_from`).

ADR 0021 keeps a manufacturer free for each review and prefers the caller's
for every other step. ADR 0023 (TCD-88) returns text as an answer and leaves a
review of text, a fact check, to a later ticket: until then the gate demands
reviews of diffs only. ADR 0024 (TCD-89) admits a run without project
documents under a default project whose review rule is
`config.resolve.DEFAULT_REVIEW_FROM`.

## Decision

### A part is a writer

A plan is **split** when more than one of its nodes is a part. A **part** is a
node that writes: an implementer or an integrator
(`contracts.plan.PART_ROLES`, `split`). Investigators and reviewers are not
parts. An investigator's findings are material: they are given to each step
that depends on the investigator itself (ADR 0018), and what is wrong in them
shows in the change they led to. A review after a writer that followed an
investigator reads that change, not the investigator's report: the report
reaches a reviewer only when the review depends on the investigator directly. Its report may also be part of
the answer (ADR 0023), but nothing yet reviews text; when a review of text
exists, a read-only step whose report is part of the answer becomes a part as
well (left to a later ticket, below).

So `investigate -> implement` is one step, `implement -> review` too, and a
plan of readers alone is not split; `implement-a, implement-b -> integrate`
and `implement -> integrate` are split.

A part's **work** is what a review of it reads: the part and every writer it
builds on, that is, every writer it depends on, directly or through any other
step (`contracts.plan.parts`). A reviewer reads the run's head from the pinned
base (ADR 0018), so a review after a writer that builds on another reads both.

### What a split plan owes

A split plan owes (`contracts.plan.owed`):

* a review of each part's work: a review whose covered writers (the writers it
  depends on, transitively, `contracts.plan.covered`) are exactly that work;
* a review of all the work: one whose covered writers are every writer, the
  review the gate takes for the final diff (ADR 0018).

A part whose work is all the work (the last writer of a chain, an integrator
after every writer) is reviewed by the review of all of it: one review, not
two. `implement -> integrate` so owes two reviews, `implement-a, implement-b ->
integrate` three, and `implement-a, implement-b` with no integrator three.

A plan of one part owes one review of its work while the policy demands one
at the risk, and none otherwise. A plan with no part owes none.

### The router adds what the plan owes

`routing.planning._with_review` adds every review the proposal owes and does
not have:

* a review of one part's work depends on that part. Its ID is
  `review-<part>` when that is a free node ID, otherwise the first free
  `review-N`, never the bare `review`, even when the planner named the review
  of all the work otherwise; its title is `planning.PART_TITLE`;
* the review of all the work depends on the review of each part that has one
  of its own, and on each writer whose work is all of it, so it reads parts
  that were each approved. Its ID is `review` when the plan has no node of
  that name, otherwise the first free `review-N`. The name is taken before
  the reviews of the parts are named, so a part review never takes it.

A review the planner put after exactly the same work counts instead: nothing
is added twice. Every review of all the work, each of the planner's as much as
the router's, comes after every review of a part's work: it keeps its ID and
its words, and reads parts that were each approved. Where the plan orders
them already, directly or through other steps, nothing is added; otherwise
the missing dependencies are, to the reviews of all the work that come first
before the others, so one after another needs none of its own
(`planning._ordered`). Of the missing ones only the latest of each chain is
added, and the router's review of all the work depends on the latest of the
writers and their reviews alone (`planning._latest`): an earlier one is
before it already, and an edge to it raises only the fan-out. A valid plan
that put a part review before the review of all the work under a fan-out of
one so keeps it; a plan is turned down only when the order itself is over the
policy's limits. Every review of a writer's work is asked
in the router's words first (`REVIEW_INSTRUCTIONS`). The plan's routing says
why a review was added (`planning.ADDED`).

A plan of one part that the policy does not have reviewed at the risk gets no
review: a review the planner put after its work is taken out, and a step
after that review follows what the review followed (`planning._without`). A
review the planner put after an investigator alone is kept: it reviews no
writer's work. Should the risk rise during the run to one the policy reviews,
the plan lacks the review it now owes, and the run is blocked before its next
round (`Schedule._uncovered`), as before for a plan made without one.

A writer's fan-out grows by one as before (its own review, or the review of
all the work). The plan's depth grows by two at most: a review of a part, and
the review of all the work after it; by one when a writer builds on every
other (an integrator), as before. The added reviews count
against the policy's limits of nodes, depth and fan-out and the budget's
number of dispatches like any node, and against the dispatches the run still
has once it was classified and planned (`make_plan(places=...)`, from the
run's budget account): a proposal they push over a limit is turned down, and
the next planner is asked (ADR 0016). An executed plan needs one dispatch for
each node and, when it has a writer, one more for the classifier's
assessment of its final diff (`planning.closing`, the `reassess` dispatch,
without which the gate decides at a risk nobody judged); a plan of readers
alone makes no diff (ADR 0023). A plan with more than the run has left, or than
the budget allows a run at all, never starts a step, and when no other plan
is left for either reason the run ends `budget_exhausted` (`planning._Short`). A
plan that is only returned (`mode: plan`) is not held to the dispatches left:
a run that executes it later has its own.

### What a review of one part reads

A review of all the work reads the run branch as it is when it starts (ADR
0018). A review of one part reads the revision its part's writer put on the
run branch (`Schedule.put`, from the executor's runner), not the head when it
starts, and its prompt is sized on that revision too (`Schedule._prompt`): a writer of another part that ends in between may change or undo the
part's work, and the review would judge work that is no longer the part's.
Its contributors are the manufacturers of the work on that revision. That
revision may still hold the work of a writer of another part that ended
before the part's writer did; the gate so asks that the contributors include
the part's writers, not that they equal them (below). It is routed, as every
review, independent of every writer that may end before it starts (the side
kept for it, below), and so of every writer of the revision it reads.

### What a review of one part is told

The prompt of a review of all the work is unchanged. A reviewer of one part's
work is told, in the router's words, that its step is to review one part of
the run's work (`review.PART_STEP`); which steps did the part (their titles,
instructions and paths, as data, `review.part`, after `review.PART`); every
requirement of the task, as the whole the part is a part of, to judge the
part's changes against those the part does (`review.PART_REQUIREMENTS`); and
that it approves when the part's changes do their share of the task
(`review.PART_ANSWER`). Read again, it is asked to review the part's changes
again, not the whole change. It is told that work of other steps on the
revision, and work the plan gives to other steps that is not there yet, is
reviewed with all of the work after them and is not its to judge. Without
that a reviewer judging a part against the whole task asks for work outside
the part's paths, and a finding about a file no writer of it may change ends
the run for a person (ADR 0018). How a review judges a kind of output stays
ADR 0023's.

### Where the reviews are owed

A run's reviews are owed when its plan is split, or when the policy demands
one at the risk known (`Schedule.demanded`). Everything that asked the
policy's demand before asks this:

* the writers of a split plan are priced with a review of their work, and a
  writer no independent reviewer is left for is no candidate
  (`route.review_needed`, `Need.reviewed`), at planning and at dispatch. Each
  review of a writer's work is routed with the capabilities it needs
  (`Need.review_capabilities`): two reviews may need two manufacturers, and
  the writer is priced with the dearer;
* at planning, the reviews are routed after every other step, and each is
  kept independent of every writer that may end before it starts, not only of
  its part's: as the schedule keeps the side and holds the reviews
  (`planning._routes`, `Schedule._side`), so the price quoted is the price
  held;
* a manufacturer is kept free for each review (`route.side`), and a writer of
  a split plan for which none can be kept is blocked
  (`missing_independent_review`) before it starts. Each review is offered
  only the manufacturers that can do it before the ways are counted, so a
  plan of many reviews keeps the mixed ways that can be had within `SIDES`.
  Past `SIDES` it tries one manufacturer for every review, and a depth-first
  search of the mixed ways within `SIDES` steps: the review with the fewest
  manufacturers first, a manufacturer another review is kept first, and a way
  not gone on with once a writer each review of which is kept a manufacturer
  cannot be routed away from them (a writer with a review still to keep is not
  judged: the manufacturer kept for it may be the one it needs). It finds a
  way, not the cheapest of them. A search that stops at its bound with none
  says so (`side(bounded=...)`): the blocker does not say that no way exists;
* the money for each review still to come is kept before every round
  (`Schedule.reserves`), and every attempt leaves a place for the first
  attempt of every other step still to have one, the work as well as the
  reviews after it, and for the assessment of the final diff
  (`Schedule.owed`, `Schedule.closing`): work that would leave a review no
  dispatch is not started. The final diff's place is kept whether a review is
  owed or not: a writer's fallback that would take it at a low risk is not
  started, and the run ends `budget_exhausted` rather than at a risk nobody
  judged;
* a plan that lacks a review it owes blocks the run before its next round
  (`Schedule._uncovered`), and a run completes only when each owed review has
  an approval by a manufacturer that wrote none of the work it covers, by a
  model the registries still name and qualify as a reviewer at the last risk
  (`Schedule._unreviewed`). Only the review's last dispatch counts: when it
  gave no opinion, an approval of an earlier one does not stand for it.

The gate demands the same (`contracts.gate`), from the plan and the records
alone. For a split plan:

* an approval of the final diff independent of every contributor, at any
  risk, as for a review the policy demands, by the latest dispatch of a
  review of all the work (a node whose covered writers are every writer): a
  review of one part that read the same revision judged only that part, and
  an earlier dispatch of a node read again gave the node's opinion of then
  (`approvals(of_all=True)`);
* a review node for each piece of work the plan owes a review of
  (`_RunRecords.unreviewed_work`): a plan without one is blocked whatever
  else was approved;
* for each review of one part's work the plan has
  (`contracts.plan.part_reviews`), that the node's last dispatch, in the
  order of its attempts, gave an opinion, and that it approves (when the last
  dispatch gave none, an earlier approval does not count); comes from a
  recorded read-only reviewer dispatch of that node; names among its
  contributors every manufacturer whose dispatches wrote that part's work (it
  may name more: the revision it read may hold another part's work), and is
  independent of all it names; was given evidence of the revision it read
  only, and of every required check of it; settles every blocker that node
  asked to change before; was given
  every requirement of the task; and is by a reviewer qualified at the final
  risk (`_RunRecords.part_approvals`).

Otherwise the patch is blocked with `missing_independent_review`. A blocker
names at most four nodes and counts the rest (`contracts.plan.listed`). A
`TaskResult` accepted without them is invalid; it does not hold the task's
requirements, so it asks that the part reviews and the approval of all the
work were given the same ones. The usage log's `run_finished` counts a split
run as one whose review was required (`review_required`).

These rules are asked of a decision when it is made. A result the ledger kept
is read by the rules it was decided under (`TaskResult.recorded`, used by
`ledger.store` and by the client that reads a result over the socket,
`interface.wire`): a split run an earlier version completed without reviews
of its parts stays readable, by `status` and `result`, and its record is not
rewritten. So is a gate decision an earlier version recorded before it was
stopped: a run taken over after a restart (`Executor._salvaged`, and the
ledger's `finish(recorded=True)`) keeps the patch it accepted, its gate
decision and its delivery, and ends `blocked` for a person as before, rather
than `failed` without them. A decision the new version makes is held to these
rules.

The shipped fixtures follow: the plan of `valid/ExecutionPlan/dag-complex.json`
and of every `execute-*` result splits its task among `add-rule`,
`update-docs` and `integrate`, and now has `review-add-rule` and
`review-update-docs`, each run on its part's revision and approving, before
the review of all of it. Each is given evidence of every required check of
its part's revision, as the executor gives a reviewer (`review_evidence`):
the journey check asks it of every review (`harness.unshown_evidence`). A
required check run by a CI job gets no evidence from the executor in this
version (as before this ADR); the fixtures model the CI pipeline's evidence
for each part's revision as for the final one, and the run's confirmed push
of each part's revision before it. A pipeline tests what it was sent: the
journey check asks, of every review given a required CI job's result, that
the run pushed that head (`harness.schedule_problems`). The results of ADR
0023's delivery (`execute-delivered`, `execute-blocked-delivery-*`) have the
part reviews and their evidence too; they are results, not journeys, and
record no push, as their final revision's does not. The fix journey then has 14
dispatches; the example project policy of the fixtures
(`valid/ProjectPolicy/infra-narrowing.yaml`) allows 14 instead of 12.

The schedule reads a review of one part again when the part's work is
changed after it (ADR 0018: every step that takes the changed work further is
done again), so its last opinion is of the part's last work. The gate checks
the last opinion; that it read the part's last revision is the schedule's
guarantee, not a check of the gate's (below).

### One step: the policy's risk, the operator's floor

A plan of one part is reviewed only from the risk the policy names
(`review_from`). The operator's trusted policy keeps its `review_from`, and a
project's policy can only start review at a lower risk (ADR 0003, ADR 0009):
the operator's level is a floor of review the project cannot lift. This was
put to the owner, who decided it on 2026-12-06:

* the trusted policy is the operator's ceiling for every run, a run with no
  project documents included (ADR 0024's default project);
* the contracts tie review to human approval: `human_approval_from` is high or
  lower and `review_from` no later than it, so high and critical work is
  always reviewed. A rule under which only the project may ask for review
  would give high-risk work a person's approval and no review by another
  manufacturer;
* "one step: no review" is the operator's choice of `review_from: high`, the
  latest the contract allows.

The example trusted policy (`examples/config/trusted-policy.yaml`) now says
`review_from: high` (version 3): out of the box a low or medium task done in
one step is not reviewed, a split task is, and so is high and critical work.
The example project (`examples/project/.agent-router/policy.yaml`) starts
review at low, as a project may.

The direct path (ADR 0016) is one step. It is taken only when the policy
demands no review at the risk, as before, since a direct plan has one node
and no room for a review (`planning.direct_path`).

### How it connects to the default project (ADR 0024)

ADR 0024 names one place for the default project's review rule,
`config.resolve.DEFAULT_REVIEW_FROM`, and leaves it `None`: the trusted
policy's `review_from` holds. That stays: the review of a split is not a risk
level and needs no setting. It is decided from the plan where the plan and the
policy are both at hand (`planning._validated`, `_with_review`, `_routes`)
and again by the schedule and the gate from the plan they hold. When both
tickets are in, a run in the default project is reviewed when its plan is
split, and in one step from the operator's `review_from`. A directory run's
edits happen in one step (`planning._split_edits`, ADR 0024), so its edits are
reviewed by the policy's risk alone; a plan of readers alone may be split
there as anywhere, and is not split in this ADR's sense.

### How it connects to the delivery (ADR 0023)

An accepted patch is written into the caller's working tree (ADR 0023), and
only a patch the gate accepted is: the executor begins the delivery
(`write-working-tree`) after the gate's decision, and `TaskResult` refuses a
delivery of a patch the gate did not accept. For a split plan the gate accepts
only with an approval of each part's work and of all of it (above), so a split
run's patch reaches the person's tree only once each of its reviews approved:
a run blocked for a missing approval writes nothing and begins nothing. The
assessment of the final diff comes before the gate, and so before the
delivery. A text answer is the report of the plan's last read-only steps, never
a review of a writer's work, which the plan says whether its opinion is on
record or not (`TaskResult._answered`): the reviews of a split are records of
reviews, not part of the answer. A split run that completes with an answer and
no patch (its writers changed nothing) holds, for each piece of work its plan
owes a review of, an approval by the last dispatch of a review of exactly that
work (`TaskResult._reviewed_without_patch`): no gate decided, so the result
says it. Parts are writers, so a plan of readers alone owes no review of its
text (ADR 0023 leaves that to a later ticket).

### When the run cannot afford its reviews

A review a split owes is a required step like one the policy demands:

* at planning, one attempt of every node, the added reviews included, must fit
  the lower of the policy's and the person's money, and an executed plan must
  have no more nodes than the run has dispatches left, less the assessment of
  its final diff: a plan whose reviews do not fit is turned down, and the next
  planner is asked or the run ends blocked (`budget_exhausted` when the
  dispatches were why);
* the caller's manufacturer is preferred only where the reviews still fit
  (ADR 0021): the writers go to another manufacturer, by cost alone, before a
  review goes without its money;
* at run time the reviews' reserves are kept before the work: when they
  cannot be, the run ends `budget_exhausted` before anything starts; when no
  independent reviewer is left for a review, `missing_independent_review`;
  when a step would leave another step still owed no dispatch,
  `budget_exhausted` before that step starts.

A review is never skipped for want of money or of a reviewer: the run is
blocked, with what it did, for a person.

### Earlier decisions this amends

* ADR 0016: the review added to a plan and the reserves kept for it were the
  policy's; they are now also the split's. The direct path is unchanged and
  now says why.
* ADR 0018: who reviews is unchanged, but a review is owed by the split as
  well as by the policy's risk, and a split plan has a review of each part
  besides the review of all of it, which is the one the gate takes for the
  final diff.
* ADR 0021: "reviews are unchanged" (Consequences) now reads: when they are
  owed is this ADR's.

## Consequences

* A split plan costs at least one review more than it has writers' parts that
  are not the whole, each of another manufacturer, also at low risk; a plan
  of one writer costs none below the operator's `review_from`.
* A planner that splits a task the budget can afford in one step may have its
  plan turned down for the reviews; the planner is not told yet that a split
  costs reviews (below).
* Each review of a part runs the project's required checks on the revision it
  reads (ADR 0020), as every review does.
* With two manufacturers only, work split between both is blocked as before
  (ADR 0018); work all of one manufacturer is reviewed by the other.
* An installation that copied the example trusted policy at version 2 keeps
  its `medium` until the operator changes it; the new example is version 3, as
  a version names one content (ADR 0009).

## Left to later tickets

| What | Until then |
| --- | --- |
| A review of text as a fact check (ADR 0023), and a read-only step whose report is part of the answer as a part of a split | Parts are writers; a plan of readers alone is not split |
| Telling the planner that a split costs reviews (a change of the planner's prompt is a change of what the evaluation measured, ADR 0013) | A split plan whose reviews do not fit is turned down like any plan over the budget |
| A gate check that a review of a part read the part's last revision | The schedule reads it again when the part changes; the gate checks its last opinion |
| Passing an investigator's report to the reviews of the work it led to | A reviewer gets the reports of the investigators it depends on directly |
| The usage log's `unresolved_blockers` per review of a split run | Counted from the review of the latest round and time, as before: in a split run, the review of all the work unless a part review was read again after it |
| Keeping a review of one part independent only of the manufacturers that can be on its revision (not of a writer that depends on the part) | The side keeps it independent of every writer that may end before it starts: a plan can be turned down that a narrower side would allow |
| A journey replay that matches the correction of a part to the review that asked for it and the part's revision | The correction rule compares with the newest writer's revision |
| Showing a planner's review of one part the planner's own words alone | Its instructions start with the router's words, which name the whole task |
| A prompt for a review of an investigator alone built from its inputs only | It is shown the run branch's change, which may hold a writer's work |
| Delivery results (`execute-delivered`, `execute-blocked-delivery-conflict`, `execute-blocked-delivery-unknown`) whose part reviews cite a CI job's result of a head they record no push of | They are results, not journeys: the journey check that asks for the push is not run on them; model local checks with matching evidence, or the pushes, and check them |
| A journey check that the confirmed pushes are in an order the writers' and CI jobs' times allow | It checks that each head whose CI job's result a review was given was pushed, not when |
| The cheapest way of keeping manufacturers for more reviews than `SIDES` ways | The search finds a way within `SIDES` steps; below `SIDES` every way is tried |

## Tests

| What holds | Shown by |
| --- | --- |
| Which plans are split, what each part's work is, what a plan owes, which reviews are of one part | `tests/test_routing.py::test_a_plan_is_split_when_more_than_one_of_its_steps_writes` |
| The router adds a review of each part and one of all the work after them, named `review`; a part review never takes the bare name; a planner's review of the same work counts, and each of its reviews of all the work is put after the part reviews unless the plan orders them already, after the latest of each chain only; a one-step plan gets one only when the policy demands it | `tests/test_routing.py::test_the_router_adds_a_review_of_each_part_and_of_all_the_work` |
| A planner's review of one step the policy does not review is taken out, and what followed it follows the step, once through reviews that join | `tests/test_routing.py::test_a_planner_s_review_of_one_step_is_taken_out_while_the_policy_demands_none`, `test_the_router_adds_a_review_of_each_part_and_of_all_the_work` |
| An executed plan with more nodes than the run has dispatches left, less the assessment of its final diff when it has a writer, or than the budget allows at all, is turned down `budget_exhausted` and never starts a step; a plan only returned is not held to them | `tests/test_routing.py::test_a_plan_of_more_nodes_than_the_run_has_dispatches_left_is_turned_down`, `tests/test_executor.py::test_a_plan_with_more_steps_than_the_dispatches_left_never_starts` |
| A split plan's reviews are routed and priced independent of every writer that may end before them | `tests/test_routing.py::test_a_split_plan_s_reviews_are_priced_as_the_schedule_holds_them` |
| Each review of a writer's work is routed with what it needs; a side keeps the mixed ways of many reviews, and past `SIDES` a search finds one, also for a writer whose reviews need what two manufacturers have, and says when it stopped at its bound | `tests/test_routing.py::test_each_review_of_a_writer_s_work_is_routed_with_what_it_needs`, `test_the_side_of_many_reviews_keeps_the_mixed_ways_that_can_do_each`, `test_the_side_of_more_reviews_than_can_each_be_tried_is_searched_for_a_mixed_way` |
| A review of one part is sized on the revision its part left | `tests/test_routing.py::test_a_review_of_one_part_is_held_on_the_revision_its_part_left` |
| A blocker names four nodes and counts the rest | `tests/test_routing.py::test_a_blocker_names_a_few_nodes_and_how_many_more` |
| A split plan made at low risk is reviewed, and says why | `tests/test_routing.py::test_a_split_plan_is_reviewed_at_a_risk_the_policy_demands_no_review_at` |
| A split run's reviews are required, held and priced at low risk; a one-step run's are not; only a review's last dispatch counts | `tests/test_routing.py::test_a_split_run_owes_its_reviews_whatever_the_risk` |
| A split plan without a review of a part blocks; with one it completes; reviews each kept a manufacturer | `tests/test_routing.py::test_the_review_that_counts_is_one_of_all_the_work_by_a_maker_that_wrote_none_of_it`, `test_writers_are_routed_so_that_a_review_of_all_their_work_is_left` |
| A split the run cannot afford starts nothing; with a reviewer that costs nothing it is done | `tests/test_routing.py::test_the_caller_s_models_are_preferred_only_where_the_budget_allows_them` |
| A review of one part is told which part it reads, judges it against what the part does, and is asked to read the part again, not the whole | `tests/test_review.py::test_a_review_of_one_part_is_told_which_part_it_reads`, `test_a_review_of_one_part_reads_its_part_again_as_a_part` |
| A review of one part reads the revision its part left, not work put on the run branch after it | `tests/test_review.py::test_a_review_of_one_part_reads_the_revision_its_part_left` |
| The gate demands each review a split owes, an approval of each part's work by a qualified reviewer independent of its writers and given evidence of every required check, the opinion of the last dispatch, and an approval of all the work by the latest dispatch of a review of all of it at a risk the policy reviews no step at | `tests/test_gate.py::test_the_gate_demands_the_reviews_of_a_split_plan` |
| A result accepted without a review a split owes, without an approval of a part's work, on the approvals of its parts alone, with a part's or the whole review's last dispatch giving no opinion, with other requirements for a part, or with a part review citing evidence of another revision or not of every required check, is invalid | `invalid/TaskResult/split-plan-without-a-part-review.json`, `split-part-unreviewed.json`, `split-accepted-on-the-reviews-of-its-parts.json`, `split-part-read-again-without-an-opinion.json`, `split-review-of-all-read-again-without-an-opinion.json`, `split-part-given-other-requirements.json`, `split-part-given-evidence-of-another-revision.json`, `split-part-without-evidence-of-a-required-check.json` |
| Every review of a journey is given evidence of the revision it reads, and a required CI job's result only of a head the run pushed | `tests/test_gate.py::test_a_review_without_the_evidence_of_the_revision_it_reads_is_noticed`, `test_a_part_review_is_given_a_ci_job_s_result_of_a_pushed_head` |
| A split result an earlier version kept without part reviews is still read, and not rewritten, in the ledger and over the socket | `tests/test_scenarios.py::test_a_split_result_kept_before_its_parts_were_owed_reviews_is_still_read`, `tests/test_interface.py::test_a_result_kept_before_a_rule_comes_over_the_socket_as_it_was_kept` |
| A review of one part's work is read again when its part is done again | `tests/test_review.py::test_what_came_between_the_writer_and_the_review_is_done_again_on_its_new_work` |
| A split run's patch reaches the person's working tree only once each of its reviews approved; a part not approved writes nothing | `tests/test_executor.py::test_a_split_run_reaches_the_working_tree_only_once_each_of_its_reviews_approved` |
| A patch an earlier version accepted and delivered before a restart is kept, with its gate decision and delivery, by the version that takes the run over | `tests/test_executor.py::test_a_split_an_earlier_version_accepted_keeps_its_delivery_after_the_upgrade` |
| A split run that changed nothing answers with a reader's report, never a review's, and holds an approval of each piece of work it owes a review of | `tests/test_executor.py::test_a_split_run_that_changed_nothing_answers_only_with_its_reviews_on_record` |
| A writer's next attempt that would take the final diff's place is not started, at a risk that owes no review | `tests/test_routing.py::test_a_writer_s_next_attempt_leaves_the_place_of_the_final_assessment` |
| The usage log counts a split run's review as required | `tests/test_budget.py::test_a_run_is_reconciled_across_workers_retries_and_review` |
| The example trusted policy reviews one step from high; the example project starts at low | `tests/test_config.py::test_the_example_configuration_loads`, `test_the_example_project_narrows_the_example_policy` |
