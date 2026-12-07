# ADR 0025: Plan again after an investigation

Status: accepted (TCD-95). Amends ADR 0016, ADR 0017, ADR 0022 and ADR 0023.

## Context

A planner is shown the request and its context, never the repository
([ADR 0016](0016-routing-planning-and-scheduling.md)). Asked to "add a --name
option to greet.py" at medium risk, the pilot's planner could not see
`greet.py`. It planned one investigator to find the file, with the words "Do not
modify anything". The investigator found the file and described the change
exactly. A plan of readers ends with their report as the answer
([ADR 0023](0023-what-a-run-returns.md)), and nothing planned the change
afterwards: the run completed with nothing changed. Only the direct path (low
risk, simple, no review demanded) changes a file without a planner's writer.

The calling session would have read the file and changed it. This ADR makes
the router do the same: after the investigation, a planner plans again with
the investigators' reports.

The ticket offered three ways:

1. Plan again after the investigators, with their reports as context, when
   the plan has no writer and the request asks for a change.
2. Show the planner a read-only view of the run's snapshot.
3. Turn down a readers-only plan for a request that asks for a change.

Ways 2 and 3 change what the planner is shown or asked, and so what the
evaluation measured ([ADR 0013](0013-evaluation-corpus-thresholds-and-qualification.md)).
Way 1 was chosen on 2026-12-06: the planner's question stays the one the
evaluation measured, and the reports reach it as material, as a ticket's text
does.

## Decision

### When a run plans again

An execute run plans again once, after a plan a planner made, when:

* the plan has no writer: none of its nodes is an implementer or an
  integrator;
* every node succeeded, so the run would complete;
* the plan has an answer: its last read-only steps reported something
  (ADR 0023).

The planner asked again is a router node of its own, `replan`
(`contracts.run.REPLAN`), beside `classify`, `plan` and `reassess`. Its
attempts are its own: the gate, the journey check and the usage account read
the attempts of each node, and never take the first attempt of `replan` for a
retry, a revision or a fallback of `plan`, whichever model each stage chose.

`replan` is the router's node only as a planner's dispatch
(`contracts.run.router_role`); it is not in `ROUTER_NODES`. A plan made
before this ADR may have a node of that name, an investigator say, and such a
run, finished or still running, reads as it was recorded
(`tests/data/ledger-run-before-adr-0025.json`). From now on a node a planner
proposes under that name is renamed (`replan-2`, `planning._apart`), in the
first plan as in the second, and a result whose run asked a planner again has
no plan node of that name.

Each planning stage asks a planner, and another when the first gives no plan
it can take (a failure, or an answer that is no plan the policy allows), as
ADR 0016 has it: at most two (`contracts.run.PLANNER_TRIES`), and never more
than the policy's retries allow (`limits.max_retries`, read again before each
is chosen and once more before it is held). A planner that answered
something the router could not take is replaced as a failed one is: the gate
and the journey check accept such a fallback for a planner node, and the plan
is the last planner's. A planner dispatch that was never launched, or whose
end nobody knows (`uncertain`), is replaced by none, as the gate would turn
the fallback down: planning ends there, and the run ends blocked
(`router_error`) with what it has, the readers' answer in the second stage.

The router does not decide from the request's words whether it asks for a
change. The direct path has such a rule (`planning._EDITS`, `_SUPPORTING`), and
it is fragile: "make greet.py take a name" asks for a change in none of its
words. Instead, the second planner decides. Shown the reports, it may plan
writers, or it may plan none. A second plan without a writer means the reports
answer the request: the run completes with them as its answer, as it did
before this ADR. A request that only asks a question so costs one more planner
dispatch.

The second stage is never entered:

* after a direct plan, which always has a writer;
* in a plan-only run (`mode: plan`): nothing is run, so there is no report.
  The plan it returns is the plan of readers. A run that executes it later
  plans again by this rule;
* after a first stage that is blocked, failed or cancelled: the run ends as
  before, with what it has;
* when the plan has no answer: the run ends `no_change`, as before, even when
  an earlier step reported something. The trigger and the answer are the same
  rule, so a run never plans again and then ends without the answer it had.

### How often

Once. A second plan is never followed by a third, whatever it holds, so the
stages cannot loop. Each plan is held to the policy's limits of nodes, depth
and fan-out on its own. The run's budget bounds the dispatches of both
together: the second plan is held to the dispatches and the money left after
the first.

### What the second planner is shown

The same question as any planner (`planning.question`, `classify.shown`): the
evaluation's instructions and answer schema, the request as the request, and
the context as data. The investigators' reports are added to the run's
context, one item per node that reported something, in the plan's order
(`intake.context.reported`). A reviewer in a plan of readers is no review the
gate demands: it reads and reports like them, and its report is one of them.

* the text is the node's title and its report, as the router kept it for the
  steps after it (`_keep_found`): made safe, and bounded at `FOUND_TOKENS`;
* its purpose is `observation`, and its source is the run's repository
  (`found:<run>:<dispatch>`), read at the run's base revision. A question
  shows it as `tool_output`, the kind of material a model's output reaches
  another model as: a quotation, never an instruction;
* it is labelled with the project's ceiling, as everything the run reads is,
  and counted against the context's token budget.

The planner is not shown the first plan's instructions as orders, or as
anything else. The first planner's "Do not modify anything" was meant for its
investigators, not for the work.

The reports are shown whole or not at all, as a subject is
(`context.admit`). When they do not fit the context's budget, no second
planner is asked. The run ends `blocked` with the reports as its answer and
`context_unavailable`.

From then on the reports are part of the run's context for every later step:
the second plan's writers are given them as material, its reviewers as other
material besides the requirements, and the classifier as context when it
assesses the final diff (`reassess`). They are never requirements: a review's
inputs, and the gate's, still hold only what the person and their sources
asked (`TaskContext.requirements`).

### Risk

The second plan is made and assessed like any plan (`make_plan`), from the
request's assessment, and never below the risk the run reached with the first
plan (`make_plan(reached=...)`). Its assessment as a plan is the policy's,
without a classifier dispatch (`assess.reassess` on `plan_content`, its floors
and rules): it may raise the risk, and then the plan is made again at that
risk, as in ADR 0016. A classifier assesses the work only once, its final diff
(`reassess`). The second plan is always a
planner's: the direct path is for a request no one has investigated.

The order of ADR 0018 is unchanged. The second plan's reviews are decided at
its risk before any writer starts. The classifier judges the final diff after
the reviews (the `reassess` dispatch), and a risk it raises blocks at the gate
for a person. The reassessment of each head before its review is still
TCD-84.

### Budget

The second planning dispatch is a required step of a plan of readers that is
executed, as the assessment of the final diff is of a plan with a writer
(ADR 0022):

* `planning.closing` counts one more dispatch after an executed plan without
  a writer. `make_plan(places=...)` turns down such a plan when it and its
  second planner do not fit the dispatches left. The schedule leaves that
  place too (`Schedule.closing`), so no investigator's retry takes it, and
  says so when it refuses one. The second plan itself is followed by no
  planner: a plan made with `make_plan(investigation=...)` always has a
  writer, and its one closing dispatch is the assessment of its final diff.
* A second proposal without a writer is not carried out: nothing of it is
  routed, priced or held to the run's places (`Planned.unchanged`). The run
  then makes exactly the dispatches it needs, its planner asked again
  included.
* Its money is not held in advance: the size of its question is not known
  until the reports are. When the budget has no money for it when it is asked,
  or no planner is left for want of it, the second planning gives no plan and
  says `budget_exhausted`.

Whenever the second planning gives no plan (no money, no place, no eligible or
qualified planner, a stale assessment, or every proposal turned down), the run
ends `blocked` with the plan of readers, the reports as its answer, and the
second planning's blockers. A second plan that cannot be carried out as it is
(a node no model can take, a review no manufacturer is left for) ends the run
the same way, its blockers naming its nodes.

### The second plan is a plan

Everything that holds for a plan holds for the second one, because it is made
by `make_plan`, run by a new schedule and handed over by the same code:

* the caller's manufacturer is preferred for its steps (ADR 0021);
* a split owes its reviews (ADR 0022). The investigators are not writers, so
  they are no part of a split;
* an accepted patch is written into the caller's checkout (ADR 0023);
* in a directory that is not a git repository, edits are made in one unsplit
  step (`planning._split_edits`, ADR 0024).

The second plan's node IDs never repeat one of the first plan's: a dispatch is
named by its node. A proposed node with the ID of a node that already ran is
renamed to the first free `<id>-N`, and its dependents follow it
(`planning._apart`). The planner's words are unchanged. No review the router
adds is named as a node of the investigation either: the names it takes for
the review of all the work and of each part skip them (`_with_review`).

### The result

`TaskResult` and the gate's `Candidate` gain an optional field,
`investigation`: the plan of readers the run carried out before its plan was
made. It is recorded only when the second plan ran, and then `plan` is the
second plan. A result that has an investigation:

* is of an execute run, and the investigation is of the same run and mode;
* its investigation has no writer, and its plan has one;
* no node of the investigation has an ID of a node of the plan;
* the investigation was made by the last dispatch of `plan`, which
  succeeded, and the plan by the last one of `replan`: each names its planner
  (`origin`), so neither is credited to a planner whose answer was not taken.

A dispatch of `replan` is read only in an execute run, after a plan of readers
each of whose nodes ended with a dispatch that succeeded in its role, once all
their dispatches ended. Without an investigation (a second proposal without a
writer, or no second plan), the result's plan is the plan of readers, made by
the last dispatch of `plan` (`_RunRecords._replanned`).

Each planning stage of any run, `plan` and `replan`, is held to its dispatches
(`_RunRecords._planners`): at most `PLANNER_TRIES`, each after the first a
fallback of the one before on another model; every one that ran ended before
any dispatch of the work it planned began (the investigation and `replan` for
`plan` in a run that planned again; the plan's nodes and `reassess`
otherwise), a finish time standing in for a missing start; and the plan comes
from the stage's last dispatch, which succeeded and records when it started
and finished. A plan recorded with no planner dispatch, as some older records
are, is bound to none.

Every dispatch of the run is in `agent_runs`: the classifier, the first
planner (`plan`), the investigators, the planner asked again (`replan`), the
second plan's nodes and the final assessment. The journey check orders them:
the investigation's nodes after the first planner, `replan` after all of them,
and the second plan's nodes after `replan`. The gate and the journey check
accept a dispatch of a node of the investigation as a node of the run
(`_RunRecords.roles`): without the investigation in the candidate, the gate
would block the patch as the work of a node of no plan (`policy_denied`).

The answer is still the report of the last read-only steps of `plan`. When the
second plan ran, the investigators are not its steps: the person gets the
patch, and the answer of the second plan's own last readers if it has any.
When the second plan has no writer, or the second planning gives no plan,
`plan` is the plan of readers and the reports are the answer.

The contract stays at `contract_version` "1": the field is optional, and a
result without it reads as before.

### Restarts

A restart between the stages is a restart before the hand-over (ADR 0017): the
run fails `interrupted` and may be submitted again. Every dispatch is on record
in the ledger, and each report is kept as a note (`found/<dispatch>`). Nothing
is resumed or dispatched again. A restart after the hand-over restores the
result from the hand-over note, which records the investigation with the plan
(`HANDOVER`).

### Evaluation

The planner's question is unchanged: the same instructions, answer schema and
input form. The second planner's question has `tool_output` pieces in its
context, which the form allows. But no planner case in the corpus gives a
planner an investigator's report and asks it to plan the change. A planner's
qualification therefore says nothing about how it plans from a report. The
evaluation cases for that are left to a later ticket (below). Until then, the
second plan is held to the policy like any plan, and its work is reviewed as
the policy and ADR 0022 require.

### Earlier decisions this amends

* ADR 0016: a plan of readers in an execute run is followed by a second
  planner once, shown the reports. An executed plan without a writer needs a
  dispatch for that planner, as one with a writer needs one for the
  assessment of its final diff.
* ADR 0022: `planning.closing` counts the second planner of a plan of readers,
  and not only the `reassess` dispatch of a plan with a writer.
* ADR 0023: the answer of a run that planned again is the second plan's, and
  the reports are the answer only when the second plan has no writer or none
  was made.
* ADR 0017: the router's own nodes are `classify`, `plan`, `replan` and
  `reassess`.

## Consequences

* A request whose planner first has to look gets its change made, reviewed
  and written into the checkout, as the session would have done.
* A run that only asks a question costs one planning dispatch more, and needs
  one more dispatch left at planning.
* A run whose second planning cannot be afforded ends blocked with what the
  investigators found, rather than completed as if it answered a question.
* The second planner may plan a change for a request that asked none. Its plan
  is assessed, reviewed and gated like any other, and only an accepted patch
  reaches the checkout.

## Left to later tickets

| What | Until then |
| --- | --- |
| Evaluation cases in which a planner is given an investigator's report and plans the change (ADR 0013) | A planner's qualification is from cases without such reports; the second plan is held to the policy and reviewed like any |
| Holding the second planner's money in advance | It is asked when the reports are in; when there is no money then, the run ends `budget_exhausted` with the reports |
| Resuming a run after a restart between the stages | It fails `interrupted`, with every dispatch and report on record, and is submitted again |
| Recording a second plan that was not run (no writer, or blocked) | The second planner's dispatch is on record; the result's plan is the plan of readers, and the blockers name the second plan's nodes |
| A shipped journey (`fixtures/v1/journeys`) of a run that planned again | The journey check accepts the investigation's dispatches, orders the stages and counts each planner node's attempts on its own; tests check a two-stage result and a misordered copy |
| The journey check of an investigation's own policy version and routes | The journey check holds the result's plan to the policy and qualifications; the investigation's dispatches are held to them by the gate's dispatch rule and the contract's history rules |
| A review's requirements chosen by their purpose and source rather than by their digest | An observation whose text is exactly a requirement's is listed among the review's requirements; its bytes are the requirement's, so nothing is added to what was asked |

## Tests

| What holds | Shown by |
| --- | --- |
| The pilot replayed: a first planner's investigator finds the file, a second planner plans an implementer, the change is reviewed by another manufacturer as the policy requires, and the delivery writes it into the checkout uncommitted | `tests/test_executor.py::test_a_change_the_planner_first_has_to_investigate_is_made` |
| A second plan without a writer leaves the reports as the answer | `tests/test_executor.py::test_a_second_plan_without_a_writer_answers_with_the_reports` |
| A plan of readers is turned down when it and its second planner do not fit the dispatches left; a second plan that does not fit what is left ends the run blocked with the reports and `budget_exhausted` | `tests/test_executor.py::test_a_run_that_cannot_afford_to_plan_again_ends_with_the_reports` |
| A plan of readers executed needs a dispatch for its second planner; a second plan needs none; a node of the second plan named as one the investigation ran is renamed | `tests/test_routing.py::test_a_plan_of_more_nodes_than_the_run_has_dispatches_left_is_turned_down` |
| The second plan is never below the risk the run reached, and never the direct path | `tests/test_routing.py::test_a_plan_made_after_an_investigation_is_never_below_the_risk_reached` |
| The reports join the context as observations of the repository, made safe, labelled and counted, shown as `tool_output` and never as requirements, whole or not at all | `tests/test_intake.py::test_what_an_investigation_reported_joins_the_context_as_material` |
| Reports that do not fit the context end the run blocked with them as its answer (`context_unavailable`) | `tests/test_executor.py::test_reports_that_do_not_fit_the_context_are_not_shown_in_part` |
| A plan of readers without an answer is not planned again, whatever an earlier step reported | `tests/test_executor.py::test_a_plan_of_readers_without_an_answer_is_not_planned_again` |
| The planner asked again is a node of its own (`replan`): on another model it is no fallback, the gate accepts the work, and the usage account counts no retry, revision or fallback | `tests/test_executor.py::test_a_planner_asked_again_on_another_model_is_no_fallback`, `test_a_change_the_planner_first_has_to_investigate_is_made`, `test_a_second_plan_without_a_writer_answers_with_the_reports` |
| A writerless second proposal needs no place: four dispatches are enough for a run that answers | `tests/test_executor.py::test_a_second_plan_without_a_writer_answers_with_the_reports`, `tests/test_routing.py::test_a_plan_of_more_nodes_than_the_run_has_dispatches_left_is_turned_down` |
| No review the router adds is named as a node of the investigation, of all the work or of a part | `tests/test_executor.py::test_a_review_is_never_named_as_a_node_of_the_investigation`, `tests/test_routing.py::test_no_review_the_router_adds_is_named_as_a_node_of_the_investigation` |
| A run recorded before ADR 0025 with a plan node named `replan` reads as recorded, finished or running, with its digest | `tests/test_executor.py::test_a_run_recorded_before_adr_0025_with_a_node_named_replan_still_reads` |
| A planner's node named `replan` is renamed | `tests/test_routing.py::test_a_node_a_planner_names_as_the_planner_asked_again_is_renamed` |
| The planner asked again falls back from an answer it could not take; the gate accepts it and the plan is the last planner's | `tests/test_executor.py::test_a_planner_asked_again_falls_back_from_an_answer_it_could_not_take` |
| The planner asked again is held to the policy's retries | `tests/test_executor.py::test_a_planner_asked_again_is_held_to_the_policy_s_retries` |
| A dispatch of `replan` only in an execute run, after the readers ended and before the work it planned, never after a plan that writes; each plan credited to the last dispatch of its planner node | `tests/test_executor.py::test_a_planner_is_asked_again_only_where_the_contract_says`, `test_a_second_plan_without_a_writer_answers_with_the_reports` |
| A planner dispatch never launched, or of unknown end, is replaced by none; the run ends blocked with the readers' answer | `tests/test_executor.py::test_a_planner_whose_end_is_not_known_is_not_replaced` |
| The policy's retries as they are when the planner is held | `tests/test_executor.py::test_a_planner_is_held_to_the_policy_as_it_is_when_it_is_asked` |
| Each planning stage: two planners at most, a fallback on another model, ended before its work began (with or without a start time), the plan the last one's; each reader's last dispatch succeeded before planning again | `tests/test_executor.py::test_each_planning_stage_is_held_to_its_dispatches` |
| A retry refused for the place kept for the planner asked again says so | `tests/test_executor.py::test_a_retry_that_would_take_the_second_planner_s_place_is_refused_as_such` |
| A restart between the stages fails the run `interrupted`, its dispatches and reports on record, nothing dispatched again; one after the hand-over keeps the investigation | `tests/test_executor.py::test_a_restart_between_the_stages_ends_the_run_and_dispatches_nothing_again`, `test_a_run_stopped_after_its_second_plan_s_hand_over_keeps_its_investigation` |
| A result's investigation is of the run, of readers, recorded with a plan that writes, shares no node ID with it, was carried out, and each plan comes from its planner dispatch; the journey check orders the stages | `tests/test_executor.py::test_a_change_the_planner_first_has_to_investigate_is_made` |
| A reviewer in the plan of readers reports to the second planner like them; the result's reviews are the second plan's | `tests/test_executor.py::test_a_planner_s_reviewer_of_its_readers_reports_to_the_second_planner` |
| A result without an investigation keeps the digest it had before ADR 0025 | `tests/test_budget.py::test_the_format_covers_what_the_receipts_are_digests_of`, `test_a_field_added_to_a_result_leaves_the_digest_of_one_that_does_not_use_it` |
