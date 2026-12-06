# ADR 0021: The caller's manufacturer

Status: accepted (TCD-86)

## Context

ADR 0016 routes every dispatch to the cheapest model the rules leave. A person
who hands a task over from Claude Code expects it to be done by Anthropic's
models, and from Codex by OpenAI's, as the session itself would have done it;
the other manufacturer's models are there to review the work, and to take it
over when the caller's own cannot. The request already says which client it
came from (`TaskRequest.client.name`): the hook is installed per client and
says so (`agent-router-hook --client claude-code|codex`), and the request it
submits through the MCP front end carries it.

## Decision

### Every step but a review prefers the caller's manufacturer

`route.caller(request)` is the manufacturer of the client a request came from:
the one whose subscription the native client signs in to (`config.ADAPTERS`),
Anthropic for Claude Code and OpenAI for Codex. Any other client (`cli`,
`other`) has none, and its runs are routed by cost alone, as before.

Planning and the schedule hand it to routing as `Need.prefer`. Of the models
the rules leave (ADR 0016's exclusions, unchanged), a classifier, a planner,
an investigator and every writer go to the cheapest of the caller's
manufacturer's (`route.preferred`), dearer or not than another's, as long as
the budget allows it (below). Only when none of them is left, for any reason
routing states, a quota or rate limit the run saw run out among them, is the
cheapest of the rest chosen. A reviewer is chosen by cost alone among the
models independent of the work it reviews: it prefers nobody, so it stays
with another manufacturer than the writers'.

The classifier is not routed (ADR 0015): its candidates are ordered the
caller's manufacturer's first, then by the upper estimate of the question's
dispatch sized to each model (`route.sized`), at the worse price of the
pinned registry and the operator's of the moment (`route.expected`), as a
routed dispatch is priced (`classify.candidates`). They are ranked again
before every model, on the run as it is then: refreshed after a model
answered or was not sent, when the run can be refreshed. Only models the
question as handed fits are ranked; the reasons of the choice count among
them.

### The budget comes first

The preference never costs the run its work, and is given up only where it
would. Planning and the schedule decide the same way, with or without a
review in the plan. Every step prefers while one attempt of every node still
to come fits in what the run may still hold. Otherwise the steps are routed
by cost alone, and then, one by one in the order of the plan's dependencies,
each step but a review prefers again while all of it still fits. A step whose
preference costs nothing more, such as an investigation on a subscription,
keeps it (`planning._affordable`, `Schedule.afford`). What the run may still
hold is the lower of its account's ceiling and the ceiling of the policy in
force, less what counts against it now (`Schedule.left`): a ceiling the
operator lowered after admission is the one the choice must fit. Past it,
what is left is nothing, and what costs nothing still fits: a step on a
subscription keeps its preference, as a dispatch that holds nothing is never
refused. The schedule asks again before every round, so money given back is
counted. A plan is made against what is left after the router's own
questions were charged, not against the ceiling they were asked under.

The router's own questions come before the work, and must not take what it
needs. Before them, what the run's known mandatory work needs is one attempt
of the cheapest writer that may do any of it, at the lowest risk, by cost
alone (`Executor._purse`). A classifier or planner of the caller's
manufacturer whose question would cost more than the rest is not preferred:
the candidates are ranked by cost alone (`classify._dear`, `planning._dear`).
A plan without a writer is so held to a little less than it needs, never to
more.

The reserves of the reviews still to come are kept in one step
(`Budgets.keep_all`, `account.set_reserves`), measured against what they all
come to: one lowered makes room for one raised, whatever the order, and
refused, none changes. A reserve of nothing asks for no money and is not
refused, also when charges have gone past a lowered ceiling; one of anything
is.

When the budget still refuses an attempt on the caller's model for want of
money (`ceiling`, `required_reserve`), as something changed since, that step
is decided again once, by cost alone (`_Node.thrifty`). The budget's
reservation stays the last word. A route decided by cost alone gives no
caller code: cost chose it.

### What the run saw holds for every one of its steps

A model a dispatch of the run saw run out of quota or be rate-limited, one of
the router's own questions included, is chosen by no later step of the run:
not the classifier, the planner, the plan's routes, the schedule or the final
diff's classifier (`route.Signals.exhausted`, `Executor._seen`). The attempt
that took over from it was chosen as ADR 0016 has it: along a registered
fallback edge, with consent where it may bill.

A model paid by use through a client that cannot be held to the dispatch's
token limits (`dispatch.unheld`) is no candidate of any step
(`Signals.unlaunchable`): the cheapest model that may be launched is chosen
instead, and the check before a launch (`drive`'s `refuse`) stays for what
changed since. A question of the router that was not sent after all (its
model cannot be launched, or the budget has no place for it) gives
`classify.Unsent`: it is no try, nothing falls back from it, and the next
model is asked as a first choice. A model whose adapter, client or login the
machine's bindings do not have, subscription or not, is no candidate either
(`dispatch.seat`); the asker checks the seat again on the bindings it
refreshed, before anything is numbered or held. A question the budget had
no money for carries the budget's blocker: when no planner is left and one
was passed over so, the plan is blocked with it (`budget_exhausted`), not
as if no model could plan.

A limit of the whole run that no other model would pass (`agent_runs`,
`parallel`) is not a model's: the router's question is then sent to none
(`classify.Declined`). The plan is blocked with the budget's own blocker
(`budget_exhausted`), and a classification has no claim. A question the
budget refused is recorded under an identity of its own and takes no attempt
number: the first dispatch held is attempt 1, and its fallback attempt 2.

### The review is kept for another manufacturer

`route.side` keeps each review a manufacturer: of the ways that leave the most
writers to the manufacturer they prefer, the cheapest. A writer is routed away
only from the manufacturers of the reviews that may read its work, and a
review only from those of the writes done or running that it may read: a
writer between two reviews may be of the first review's manufacturer. Past
`route.SIDES` ways, only one manufacturer for every review is tried. It is
kept whenever the plan reviews its writers' work, demanded by the policy or
only planned, at planning and at dispatch: a writer on the caller's model
never takes the only reviewer a planned review has. Only the writers a
review still to come may read are bound by it: a writer that depends on
every such review, as an integrator after it does, adds nothing they read
(`planning.downstream`), and neither does its write fix the side. A run from Codex
therefore keeps its review for Anthropic and writes on OpenAI, and the other
way round. When only the caller's manufacturer has a reviewer with what the
review needs, the review is kept for it and the writers go to another; a
review the policy demands blocks the run only when no manufacturer is left.

### Waiting is for the caller's model too

A model busy with the run's own dispatches is waited for, not passed over,
when the route it would give is preferred to the one left (`route.better`: the
caller's manufacturer's first, then the cheaper). The run's own occupancy
never moves its work off the caller's manufacturer.

### The reasons say so

Every route of a role that prefers adds `caller_manufacturer` when it is of
the caller's manufacturer and `caller_manufacturer_unavailable` when none of
its models was left; `cheapest_qualified` and `only_qualified` then count
among the caller's models. The router's own questions (classifier, planner)
are held with the reasons of their choice (`classify.Ask`'s `reasons`), and
a fallback among them with the cause the run saw its predecessor end with
(`Executor._why`). Both codes are additions to `RoutingReason` in contract
version 1 (ADR 0008).

### A recovery is the same client's request

The command a hook prints to submit a request again
(`client.again.replay`) names the client it came from: `agent-router task
submit --client codex|claude-code`. A run first admitted by that command is
routed as the session that asked would have had it, and is the same run as
the request it repeats.

## Consequences

* Which client asked is the request's word, a label (ADR 0003, ADR 0007), not
  a boundary. It only orders the models the rules already leave: a caller that
  names another client moves the work among models it could have had anyway,
  within the same budget, and never past a rule.
* A run from Claude Code or Codex may cost more than before when the caller's
  model is metered and another's is a subscription, within the ceiling.
* The caller's manufacturer is compared with the registry's `manufacturer`
  slugs. A native subscription is declared with its client's issuer
  (`anthropic`, `openai`; any other is a configuration error,
  `config.snapshot`). A model reached otherwise under another slug is not the
  caller's: when no model of the caller's is left, a run says
  `caller_manufacturer_unavailable`.
* Reviews are unchanged: when they are demanded, and by whom, stays ADR 0016's
  and ADR 0018's. Amended by ADR 0022: when a review is owed (a split plan, or
  the policy's risk) is ADR 0022's; who reviews stays ADR 0018's.

## Tests

| What holds | Shown by |
| --- | --- |
| Claude Code's runs prefer Anthropic, Codex's OpenAI, any other client none | `tests/test_routing.py::test_the_caller_s_manufacturer_is_the_maker_of_its_client` |
| Every role but a reviewer goes to the cheapest of the caller's models while one is left, dearer or not; a reviewer by cost alone; nothing the rules exclude | `tests/test_routing.py::test_every_step_but_a_review_goes_to_the_caller_s_manufacturer_while_it_has_a_model` |
| The review is kept for another manufacturer than the caller's, unless only the caller's can do it; a planned review keeps its one reviewer | `tests/test_routing.py::test_the_review_is_kept_for_another_manufacturer_than_the_caller_s`, `tests/test_routing.py::test_a_writer_leaves_the_one_reviewer_of_a_review_its_plan_asks_for` |
| A run writes on its caller's manufacturer and is reviewed by another; a planner, the plan it makes and a direct plan are routed alike | `tests/test_routing.py::test_a_run_works_on_its_caller_s_manufacturer_and_is_reviewed_by_another`, `tests/test_routing.py::test_a_planner_is_of_the_caller_s_manufacturer_and_so_is_its_plan_s_work`, `tests/test_routing.py::test_a_direct_plan_goes_to_the_caller_s_manufacturer` |
| The budget comes first: a plan, the steps still to come and a refused step go by cost when the caller's would not fit, with or without a review, under the ceiling in force; a step whose preference costs nothing keeps it | `tests/test_routing.py::test_a_plan_the_caller_s_models_would_take_past_the_ceiling_is_routed_by_cost`, `tests/test_routing.py::test_the_caller_s_models_are_preferred_only_where_the_budget_allows_them`, `tests/test_routing.py::test_a_plan_with_no_review_keeps_the_caller_s_models_where_the_rest_still_fits`, `tests/test_routing.py::test_a_ceiling_lowered_after_admission_is_the_one_the_caller_s_models_must_fit`, `tests/test_routing.py::test_a_step_whose_preference_costs_nothing_keeps_it_when_others_cannot` |
| A writer after a review is not bound by it; two reviews with a writer between them are each kept their own manufacturer | `tests/test_routing.py::test_a_writer_after_a_review_is_not_counted_among_the_work_it_reviews`, `tests/test_routing.py::test_two_reviews_with_a_writer_between_them_are_each_kept_their_own_maker`, `tests/test_routing.py::test_a_plan_s_reviews_are_each_kept_a_maker_and_one_none_is_left_for_says_so` |
| Past a ceiling lowered below what was charged, what costs nothing keeps its preference; reserves are set together, and one of nothing is never refused | `tests/test_routing.py::test_past_a_ceiling_lowered_below_what_was_charged_what_costs_nothing_still_fits`, `tests/test_budget.py::test_reserves_are_set_together_against_what_they_all_come_to` |
| The router's questions do not take money the work needs; a plan is made against what is left | `tests/test_executor.py::test_the_caller_s_classifier_does_not_take_money_the_one_writer_needs`, `tests/test_routing.py::test_the_planner_and_the_plan_spend_only_what_the_run_has_left` |
| A seat gone when the question is sent is no try; planners passed over for want of money block on the budget | `tests/test_executor.py::test_a_model_found_unseated_when_it_is_asked_is_not_sent_the_question`, `tests/test_executor.py::test_planners_the_budget_has_no_money_for_block_the_run_on_the_budget`, `tests/test_routing.py::test_planners_all_passed_over_for_want_of_money_block_on_the_budget` |
| Out of quota, the work falls back as registered and the rest of the run, the router's own questions included, goes elsewhere; their reasons are held as chosen | `tests/test_routing.py::test_a_caller_s_model_out_of_quota_leaves_the_rest_of_the_run_to_another_maker`, `tests/test_executor.py::test_a_model_the_run_saw_run_out_is_not_chosen_again_by_any_of_its_steps` |
| A model that cannot be launched here is no candidate; a question not sent is no try, takes no attempt number, and the next is ranked on the run refreshed; one the run may not send at all is asked of nobody | `tests/test_executor.py::test_a_caller_s_model_that_cannot_be_launched_here_is_passed_over_by_every_step`, `tests/test_executor.py::test_a_model_whose_client_is_not_bound_here_is_passed_over_subscription_or_not`, `tests/test_executor.py::test_a_question_the_budget_refused_takes_no_attempt_number`, `tests/test_executor.py::test_a_run_with_no_dispatch_left_is_blocked_by_its_budget`, `tests/test_intake.py::test_a_classifier_the_run_cannot_ask_is_passed_over_and_is_no_try`, `tests/test_intake.py::test_the_classifier_after_one_not_sent_is_ranked_on_the_run_as_it_is_now`, `tests/test_intake.py::test_a_question_the_run_may_not_send_at_all_is_asked_of_no_other_model`, `tests/test_routing.py::test_a_planner_the_asker_did_not_send_the_question_to_is_no_try`, `tests/test_routing.py::test_the_planner_after_one_not_sent_is_routed_on_the_run_as_it_is_now`, `tests/test_routing.py::test_a_plan_question_the_run_may_not_send_at_all_blocks_with_its_reason` |
| A caller's model busy with the run's own work is waited for | `tests/test_routing.py::test_a_caller_s_model_busy_with_the_run_s_own_work_is_waited_for` |
| The classifier asks the caller's manufacturer's models first, each at what its question's dispatch may cost on the run's terms | `tests/test_intake.py::test_restricted_context_reaches_no_classifier_that_may_not_have_it`, `tests/test_intake.py::test_classifiers_are_ranked_by_what_a_question_s_dispatch_may_cost_on_the_run_s_terms` |
| The router's own questions give the reasons of their choice, counted among the models the question fits, and of their fallback | `tests/test_routing.py::test_the_router_s_own_question_gives_the_reasons_of_its_choice_and_of_its_fallback`, `tests/test_intake.py::test_a_classifier_s_reasons_count_only_the_models_the_question_fits` |
| A recovery command starts the run as the client it came from | `tests/test_hook.py::test_the_recovery_command_starts_the_run_as_the_client_it_came_from` |
