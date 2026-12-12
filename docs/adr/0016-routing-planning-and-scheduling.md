# ADR 0016: Routing, planning and the schedule of a run

Status: accepted (TCD-68). Amended by ADR 0025 (TCD-95): an executed plan of readers
is followed once by a second planner shown what they reported, and needs a dispatch for it.
Amended by ADR 0029 (TCD-106): a planner is told the capabilities each role may ask for; an
answer turned down is recorded by reason; a dispatch's size counts what its client is handed
for its tools.

## Context

After intake (ADR 0015) a run has a context, the models it may be shown to and
an effective risk. What is left is who does the work: whether a planner is
asked at all, which model takes each node of the plan, in what order the nodes
run, and what happens when one fails, runs out of quota or turns out riskier
than it looked. ADR 0005 makes every model's output a claim; ADR 0008 leaves
the routing cost function, the escalation ladder and the scheduler to this
ticket and fixes their bounds: only what `gate.dispatch_blocker` allows, at the
risk known at that moment, a model changed only as a fallback after a failed
attempt, along a registered edge, and a paid step only with the person's
budget. ADR 0010 holds every dispatch in the budget before it starts.

What has to hold:

* the same terms, plan and ends of dispatches give the same decisions, and
  each decision says why, in the router's words;
* nothing a model writes sets a model, a limit, a budget or the mode;
* a plan-mode run dispatches nothing, and a run at the policy's lineage depth
  starts no child;
* a failure, an exhausted quota or a missing reviewer never ends in work done
  by a model the policy would not have chosen, nor in work without the review
  the policy demands at the risk the run ends at;
* no dispatch is started twice, and no node that succeeded is done again
  unless a review asks for changes (ADR 0018);
* a schedule is made from what intake accepted, never from a caller's word on
  the risk, the models, the person's budget or the revision.

## Decision

### A route is a pure function of the terms and what the run observed

`routing.route.route(terms, need, signals)` considers every model of the
pinned registry in its order. Each is excluded with a stated reason or priced,
the exclusions asked in this order: the run's data-eligibility decision; the
dispatch rule (`DispatchTerms.refusal`, the rule the gate holds a run's
records to: the data, the role at the risk, the kind of work and, for a
fallback, a registered step the person agreed to pay for); the capabilities
the work needs, which the model must have and the project's policy must allow
the role's tool profile (`allowed`); the model's context window and output
limit (`route.sized`: a dispatch's token limits are the most it may read and
write, and on each model they are cut to its output limit and to what its
window leaves beside that. The cut limits are what the model is priced, held
and run by. A model whose window leaves nothing to read does not fit. What the
router hands the model is held to the cut input, every byte a token, before
anything is held for it: a classifier's or a planner's question before its
model is chosen, and again by its dispatch on the terms as they are then, so
that a model its question is too large for is passed over, is no try and has
no fallback taken from it (`Need.unfit`, `classify.UNFIT`); a worker's prompt
when its step is decided, as it is known once the step's dependencies
succeeded (`Schedule.reads`, `Need.reads`), so that no model it is too large
for is chosen, and a step whose prompt cannot be made from there (its
material, findings or change over the context's budget) is blocked before
anything is held for it. One decision sizes, routes, holds and starts a step on
one revision of the run branch. A worker runs by its held limits cut to what
the registries, as they are when it starts, let its model take, never more
than was held, and only while their price for that is within what was held.
One the router refuses then (its model can read nothing or less than its
prompt, its price rose, its workspace or its prompt cannot be made) is not
started: its end reports nothing read, written or charged, and its hold goes
back (`executor._unstarted`). A refusal for limits or price is retryable: the
step is decided and held again, within the run's ceiling. A model was once
excluded whenever its window was below the most, which left every 200 000-token
model, every Claude entry of the example registry among them, without work);
a manufacturer the work must
be independent of (a reviewer of a writer) or the one kept for its review (a
writer, below); what the run itself saw (a model out of quota or
rate-limited, a model whose registry concurrency its own dispatches fill,
`Signals`); and a price, since a model whose price per use is not known
cannot be held in the budget. What the registries say of a model's limits
(capabilities, concurrency, context window, output limit) is taken at the
stricter word of the pinned entry and the operator's entry of the moment
(`route.limits`), as its price is.

Of the rest the least expected cost wins; a tie goes to the higher qualified
tier (the lower of the pinned and the current entry's), then to the registry's
order. Amended by ADR 0021: every role but a reviewer chooses among the
models of the caller's manufacturer first, and among the rest only when none
of those is left. The expected cost is the upper estimate
of one attempt under the dispatch's token limits on that model
(`budget.account.estimate`),
priced by the worse word of the pinned registry and the operator's registry
of the moment, plus the cheapest independent review the attempt entails when
the policy demands one at the risk (of the manufacturer kept for it, when one
is, with what the review needs). A subscription costs nothing per use; its
quota is a question of availability, answered from what the run observed, not
from what a model says. Retries are not guessed into the price: each is routed
and held in the budget again before it runs. A `Routed` names the model or
says why there is none (`why_not`), lists every model considered with its
exclusion, and gives the router's reason codes (`RoutingReason`): the
cheapest or only qualified model, a stronger one for the risk, data
eligibility, an independent reviewer, a retry or a fallback and its cause.

**A side kept for the review.** Routing each writer to its cheapest model can
leave no reviewer of another manufacturer for all of them: an implementer on
one maker's model and an integrator on another's, and no third maker reviews.
`route.side` keeps one manufacturer free: it routes the writers still to come
away from it and the reviews of them to it, for each manufacturer not already
used by a write, and takes the cheapest (a tie goes to the writers on the
models the registry names first, then to the registry's order); since ADR
0021, of the sides that leave the most writers to the caller's manufacturer. Planning and
the schedule both route writers away from the side kept, so a reviewer
independent of every writer is always left; what the side's reviews cost is
an upper bound of what the review will cost on those terms. Amended by ADR
0021: each review is kept a manufacturer of its own, and a writer is routed
away only from those of the reviews that may read its work.

### A plan is the router's, or a qualified planner's claim held to the policy

`routing.planning.make_plan` makes the plan of a run from the assessment of
its request. One that does not stand under the policy in force
(`assess.current`: made under another version, or without a floor the
requirements meet now) gives no plan, now or when a second planner would be
asked: `stale_evidence`, and the request is assessed again first.

* **Direct.** A request assessed low and trivial or simple, for which the
  policy demands no review at that risk, and whose requirements (its own text
  and what the context assembled, a ticket's) ask for a change of the one
  file they name, gets one implementer node the router writes
  (`ExecutionPlan.direct`), routed like any other, with that file as its
  write scope. They must use a word that asks for a change (fix, update,
  add, ...) and none that makes what they name supporting material or the
  target another file (reference, using, from, create, new, ...). A file is
  one the run's commit has, named by its path, or a file at the root named by
  its name (`Makefile`), exactly or by the one name that differs only in
  case. Requirements that name no file, a second one, or something that may
  be meant as one and is not (a path the commit lacks, a version such as
  `2.4`, a root directory, `README` for `README.md`, `readme.md` where both
  `README.md` and `Readme.md` exist) are planned: a reference is not a write
  target, and what is changed is then a planner's to say. No planner is asked for a direct plan,
  but it is assessed as a plan like any other: one that is not low after all
  is planned instead.
* **Planned.** Anything else is planned by a model qualified as a planner at
  the risk that may see the context, the cheapest first; a second only as a
  registered fallback of the first after it gave no usable plan (the rule a
  classifier is asked by), decided on the run as it is refreshed then; without
  a refresh no second planner is asked. It is shown what the evaluation measured planners
  with (`evaluation.prompts`), as a classifier is shown its question, within
  the same bound (`classify.fits`).

A proposal is a claim. It becomes a plan only if it is a DAG within the
policy's limits (`ExecutionPlan.from_proposal`), every capability a node asks
for is one the policy gives the role, it has no more nodes than the budget
has dispatches, and one attempt of every node fits the lower of the policy's
and the person's money. A review the policy demands at the risk, which the
plan does not have after every writer, is added by the router as a node of
its own (`review`, or the first `review-N` no node has); every review of a
writer's work is asked what the router asks of it, the planner's words after
that, also while the policy demands no review at the risk known yet (a
reassessment may raise it, and the review then counts): a planner can neither
plan the review away nor narrow it. Nodes are routed in a stable order of
their dependencies (a tie goes to the order they are listed in), writers away
from the side kept for the review, and the plan is priced by those routes; a
node no model can take has no price, and the plan's cost is then not known.
One that no model can take blocks an execute run before anything starts
(`no_eligible_model`), saying why; when the reviews cannot each be kept a
manufacturer that does it with what it needs, independent of every writer it
may read, its reviews say so (`missing_independent_review`), as the schedule
would. Amended by ADR 0022: the router also adds the reviews a split plan
owes (one of each part's work and one of all of it) at any risk, and the
writers of a split plan are priced and routed with their reviews. A review
the planner put after the work of one step that the policy does not review
at the risk is taken out (a step after it follows what it followed): should
a reassessment raise the risk to one the policy reviews, the plan then lacks
the review and the run is blocked before its next round. A plan executed may
have no more nodes than the run has dispatches left once it was classified
and planned, less the one the assessment of its final diff takes
(`budget_exhausted` when that is why there is no plan).

The plan is then assessed as a plan (`assess.reassess` on `plan_content`:
its nodes as a planner would propose them), and at a higher risk it is made
again, until it is made at the risk its own assessment gives; that assessment
comes with it (`Planned.assessment`) and a schedule is made from it. A
planner's question that is larger than the dispatch may read (every byte may
be a token) is not asked. A proposal turned down is kept with the reason
(`Planned.rejected`).

*Amended by ADR 0029 (TCD-106), 2026-12-12.* A planner is shown, for each role a
node may have, the capabilities the policy in force gives it, and a node that
asks for another still turns the whole plan down, a planner's asked again after
its readers too: readers alone that ask for one are no answer "unchanged". Each answer turned down is
told to the caller by one of the router's reasons and counts
(`planning.Rejection`), which records it in the usage log (`answer_rejected`),
the run's progress and its result (`TaskResult.rejected`); `Planned.rejected`
and the blocker say the same words, never a node's ID or a capability's name.
What a dispatch's client is handed for the run's tools before it reads
anything (`tools.handed`) counts with its question or prompt, every byte a
token: in routing (`route.tools_handed`), in the choice of a planner, in the
router's own dispatch and at a worker's launch. Nothing a planner writes sets a model, a limit, a
budget or the mode: they are not fields of a proposal.

### The schedule decides, `drive` carries out

`routing.schedule.Schedule` is a state machine over the plan; `drive` only
carries its decisions out through the budget (ADR 0010) and a `Runner` (TCD-69
runs dispatches in workspaces; `Sequential` runs them in start order for
replays and tests). The identities of dispatches are derived from the run, the
node and the attempt number (`attempt_id`), so a replay or a restart names
them the same.

* **Made from what was accepted.** A schedule is made from `make_plan`'s
  result with the run's pin, identity, request and context: a plan with a
  blocker dispatches nothing (`dispatch_denied`), the assessment must be the
  plan's own and of the policy in force, and the risk, the models that may
  have the data, the person's consent to pay and the revision are taken from
  them, not from a caller. No task class is named (below).
* **Execute mode only, and not too deep.** A plan of a plan-mode run
  dispatches nothing (`mode_not_allowed`), whatever the plan or a model says;
  a run at the policy's lineage depth starts nothing (`recursion_denied`).
* **The policy the plan was assessed under** (`Planned.policy`, of the
  version its assessment names). A policy in force, when the schedule is made
  (`dispatch_denied`) or at a later round, that differs from it in anything
  but its budget (a floor, a delegation limit such as the
  lineage depth or the number of nodes, a profile, the review controls) stops
  the run before its next round (`stale_evidence`): the plan is made and
  assessed again on a new request. A lowered budget is not a new plan: it
  binds from the next dispatch on.
* **Order and bounds.** A node starts when every node it depends on has
  succeeded, at most `max_parallel` at once, within each model's registry
  concurrency, and one writer at a time; the bounds are the stricter of the
  plan's and the policy's of the moment. Independent read-only nodes run side
  by side. A node whose model is busy with the run's own work waits for an
  end, also when a dearer model is free: the run's own occupancy never makes
  it pay more than the reserve it was priced at, whatever the parallelism.
* **Every attempt is decided again**, on the terms of that moment (refreshed
  before every round) and at the risk known then; a run whose terms cannot be
  refreshed starts nothing more (`policy_denied`). A round starts all it
  decided or nothing: a node that blocks leaves the others of its round
  unstarted. The terms are asked again before every reservation after the
  first (gone, the run blocks; changed, the rest of the round is decided
  again), and once more for every attempt when it is held: gone or changed,
  its hold is given back and the run blocks (`policy_denied`).
* **After a failure.** A node has at most `max_retries + 1` attempts, retries
  and fallbacks together, as the gate counts them. A failure the error calls
  retryable is tried again on the same model while that leaves an attempt for
  a fallback, or when no fallback can be had (also where the side kept for the
  reviews and their reserves are decided); otherwise the node falls back
  along a registry edge, naming the attempt it replaces. A model that ran out of quota or was rate-limited is
  not used again by the run. A dispatch whose end is not known (`uncertain`)
  is not repeated: it may have done what it was for; it blocks the run
  (`uncertain_external_action`). A node with nowhere to go blocks the run,
  and nothing more is started.
* **Reviews.** While the policy demands a review at the risk known, the plan
  must have a review after every writer, asked in the router's words, or the
  run blocks before its next round for a new plan
  (`missing_independent_review`): the gate takes one approval independent of
  every manufacturer that wrote the revision, and reviews of a part each do
  not make one. Writers are routed away from the side kept
  for the review, so a reviewer of another manufacturer than every writer it
  reviews is left. Before every round the money for each review still to come
  is kept back at its side's price (`Budgets.keep`, again when the price or
  the policy changes, so a lowered ceiling that cannot hold it blocks before
  any other work). Every attempt, a review's retry too, is held only if a
  place is left after it for the first attempt of every other review owed,
  counted in the reservation's own transaction under the policy in force
  (`owed`). Before every round the money kept must still be there after what
  was charged since (a charge above its estimate may have taken it): if not,
  the run blocks (`budget_exhausted`) before any other work. A run completes
  only when one review of all the work succeeded by a manufacturer that wrote
  none of it, by a model the registries still name under its ID (an ID that
  names another model now vouches for nothing it did) and qualify as a
  reviewer at the risk the run ends at, on the terms of its last round. A
  missing, failed or no longer qualified reviewer blocks; it is never a
  reason to go without the review. Amended by ADR 0022: the reviews, their
  reserves and the places kept for them are owed when the plan is split as
  well as when the policy demands a review at the risk, and a split plan's
  reviews of each part's work must approve too.
* **New risk.** A reassessment can only raise the risk, and the new risk is
  kept at once, also when the run's terms cannot be had at that moment: the
  next round is on terms or blocks. Later routes are made at the new risk,
  and work done by a model not qualified at it on the terms of the moment
  blocks the run (`policy_denied`), also work that ends after the risk was
  raised: v1 changes a node's model only after a failed attempt (ADR 0008).
* **Budget.** Every attempt is held before it is launched (`Budgets.reserve`,
  with the route's reasons as the record of the decision), marked launched,
  and settled at its end. A refusal that waits (`parallel`) leaves the node to
  the next round; any other blocks the node with the budget's code. An
  attempt the budget holds already, under these terms or others, is not
  launched (`uncertain_external_action`); restarting a run is TCD-69's.
* **Cancellation and blockers.** Before each reservation, and again once it
  is held, the driver asks whether the run was cancelled or blocked; the rest
  of the round is given up (`Finished.unsent`), a hold not launched is given
  back, and what was launched is waited for. What runs is asked to stop; when
  the runner cannot be asked, what it runs is left unresolved.
* **A runner that fails.** A start the runner cannot report, or ends it cannot
  give (an empty answer included), leaves the attempt unresolved
  (`Finished.unresolved`): it may have run, its hold stays, the run is
  blocked (`uncertain_external_action`) and nothing of its round is started
  after it. Its end, if it comes later, is taken and settled; the run stays
  blocked. Every end is checked before the budget hears of it: an end of no
  attempt launched blocks the run (`router_error`), and the other ends it
  came with are taken; an answer with no end of what runs leaves it
  unresolved.
* **No duplicate side effects.** A node that succeeded is dispatched again
  only as a revision a review asked for (ADR 0018); an attempt is launched once and listed once (`Finished.attempts`,
  decisions not launched apart); an end is taken only of a launched attempt,
  as it was authorized, after it ended, once, and one refused changes
  nothing; an attempt the budget has seen before is not launched again.

## Consequences

* The cheapest qualified model does the work, and a stronger one only where
  the risk asks for it; a cheap model never takes work it may not see.
* A model that fails is not replaced by a better one unless the registry says
  it may be: an operator who wants an escalation ladder writes it as edges.
* A run can end blocked where a person would have improvised: a missing
  reviewer, a node no model may take, an end that is not known. The blocker
  says which.
* Writers run side by side only when their write scopes cannot meet, and
  their work is put together on the run branch (ADR 0017, TCD-69).
* A side kept for the review can route a writer to a dearer model than it
  would have had alone: that is the price of a review that can be done.
* A planner's write scope such as `docs/**` may reach any directory under it,
  and meets the path floors of such directories (`**/iam/**`): it is planned
  at that risk. A plan that names its files is assessed by them.
* An operator's change to anything but the budget stops the runs that were
  planned under the earlier policy; they are planned again rather than judged
  in the middle by rules their plan was not assessed under.
* Fewer requests take the direct path: only those whose requirements ask
  for a change of the one file they name, without naming anything as
  supporting material.
* One review of all the work: a plan with a review after each writer and
  none after all of them is planned again once a review is demanded.

## Left to later tickets

| What | Ticket | Until then |
| --- | --- | --- |
| A runner over the runtimes and workspaces, the ledger's records of every attempt | TCD-69 (ADR 0017) | Done: `ledger.executor`. `Sequential` runs replays and tests. |
| Parallel writers and their integration | TCD-69 (ADR 0017) | Done: writers whose scopes cannot meet run side by side. |
| A restart that resumes a schedule | follow-up (ADR 0017) | A run under way at a restart fails as interrupted; the attempt IDs are already stable across a restart. |
| The task class of a run or a node from its write scope | follow-up: no contract maps a class to paths yet | No task class is named: `qualified` is asked without one, so a qualification limited to classes qualifies nobody (ADR 0009). |
| Replay fixtures of whole runs (registry, policy, scripted ends, expected decisions) | follow-up | The scheduler's decisions are covered by `tests/test_routing.py`. |
