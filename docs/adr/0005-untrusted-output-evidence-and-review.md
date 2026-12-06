# ADR 0005: Model output is a claim; evidence and review are bound to a revision

Status: accepted (TCD-62). Consumed by TCD-67, TCD-69, TCD-71 (ADR 0018), TCD-72.

## Context

The router asks models to classify risk, plan work, write patches and review them.
Each of those outputs can be wrong, and each can be steered by text in a ticket, a
repository or a tool result. A patch also keeps changing: a fix after review or an
integration step makes earlier approvals and test results describe something else.

## Decision

### Two kinds of fields, two kinds of documents

* **Claims** come from a model: `RiskAssessment.claim`, a `PlanProposal`, a
  `ReviewOpinion`. They are stored and shown, and they feed deterministic rules.
* **Decisions** come from router code: `EffectiveRisk`, `PlanLimits`,
  `DataEligibility`, `GateDecision`. Each carries `decided_by: policy` and the
  policy version it was made under, written as the trusted and the project version
  apart (`3/1`), so two different pairs never read the same. A run that the
  operator's later policy has restricted goes on under another policy, named with
  the restricting version as a third part (`3/1/4`, ADR 0009): one name is one
  policy, and a decision can be made again from the name it carries.

Where a model's output becomes part of a record, the model writes one document and
the router writes another around it, so there is no field a model fills in about
itself:

| A model writes | It contains | The router makes | Adding |
| --- | --- | --- | --- |
| `PlanProposal` | Nodes, their order, a rationale | `ExecutionPlan` (`ExecutionPlan.from_proposal`) | Limits of the effective policy with its version, identifiers, the routing proposal, the estimate |
| `ReviewOpinion` | Findings and a verdict | `ReviewResult` | Who the reviewer is and which dispatch it was, the exact revision, the contributor set, which requirements and evidence the reviewer was given |

A planner that names a model, a limit or an approval, and a reviewer that names
itself or the revision it looked at, produce a document that does not validate.
The same planner output is a plan under one policy and not under another; that
depends on policy alone.

A claim can raise required controls and never lower them. Retrieved content is marked
`trust: untrusted` with its source, revision, digest and sensitivity; a skill fetched
from OpenViking is context, never something to execute.

The routing a plan shows (`NodeRouting`, `proposed_by: router`) is the router's own
proposal for plan mode: which registry model it would use for a node and why, or why
no model is available for it. A completed plan has one for every node. It authorizes
nothing. Every dispatch is decided again when it happens.

Not every plan comes from a planner. The single-worker path has one node, written by
router code (`ExecutionPlan.direct`), with `origin.source: direct`.

### Evidence

`GateEvidence` is the result of one deterministic check for one `RevisionSubject`
(base revision, head revision, diff digest), produced by the trusted runner or by a
CI job. A model cannot be a producer, so "tests passed" written by an implementer has
no representation.

* Evidence from CI names the job and links its pipeline. The router reads the result
  from the CI system for the exact head revision; it is never a file in the patch.
* Infrastructure plan evidence carries exactly one plan artifact, with the digest
  the evidence reports and the same revisions. `destructive_changes` counts resources
  the plan deletes or replaces; `replacements` is the part of that count that is
  replaced, and can never exceed it.
* A plan job that failed before it produced a plan is reported as it is: status
  `failed` or `error`, no plan artifact, no digest and no counts. Zero changes is
  a statement about a plan, and there is none.
* Every artifact is bound to its run, its revisions and its content digest. Evidence
  and reviews have identifiers that are unique within their run.

### Review

`ReviewResult` binds an opinion to facts the router recorded:

* The reviewer is a registry model and names the dispatch (`agent_run_id`) that
  produced the opinion. That dispatch must exist in the run, have succeeded in the
  reviewer role as that model, on a read-only snapshot of the reviewed head revision.
* The contributors are the manufacturers whose writable runs succeeded, no more and
  no fewer.
* The first round gets requirements, evidence and the immutable diff, not the
  implementer's rationale. Both are listed. When an infrastructure plan is a
  required check, the reviewer was given that plan.
* The requirements are digests, and which ones a review must have been given is
  decided by where an item comes from and what it says, not by how it is labelled
  (`TaskContext.requirements`): every item the context marks as a requirement, and
  in any case the request's own text and the issue the request names. An item's
  digest is the digest of its text, what the person wrote in the request is never
  filed as less than a requirement, and a request text that is missing from the
  context is still required. An approval that was given only some of them is not
  an approval of the task.
* A reviewer of the same manufacturer as any contributor cannot approve. Approval
  with an unresolved blocker finding is invalid.
* Manufacturer means who made the model. A reseller or gateway is the `provider`
  in the registry and never counts as a different manufacturer.
* A review of the diff handed over that asks for changes is not outvoted by an
  approval of the same diff. How the router asks for a review, what it gives the
  reviewer and how fixes are reviewed again is ADR 0018.

**There is no human reviewer inside a run in v1.** A name in a document is not an
authenticated person, and the MCP interface the router has is driven by a model. A
person reviews where their identity is established: on the pushed branch and the
merge request, under the git host's own approval rules. If in-router human approval
is ever needed, it is a separate authenticated operation outside the model-driven
interface (ADR 0008).

### Three decisions, one place

`agent_router.contracts.gate` holds the decisions of the router as functions of
records and trusted inputs. A record cannot vouch for what its project requires, so
every one of them takes `GateInputs`, which the router holds and no model or patch
supplies: the run identity, the project configuration at the pinned base revision,
the policy the run was accepted under and what is in force of it, the pinned
registry and the operator's registry of the moment, which logins the machine
has, the eligibility decision and the sensitivity it was taken for, the budget
the caller stated, the digests of the task's requirements, and the paths the
final diff changes. `GateInputs.for_run` derives them in one place from the
request, the identity, the context and the bindings, and refuses documents that
are not of one run: another request, another run, another tenant, another mode
or project. What changed between a run's acceptance and its hand-over, how a
decision names it and how it is made again is ADR 0009, "What a gate decision
is made on".

The gate decides about the candidate of the run its inputs are for and raises
for any other (`decide`): a decision names one run.

Every decision starts by checking the inputs themselves (`pin_blockers`). The
registry, the policies and the project configuration at hand must be the versions
the run pinned, the project configuration must be the one the effective policy
was derived from, all of them must be about the run's project and tenant, and the
run's repository must be part of the configuration. A valid configuration of a
later version, with other required checks, does not get to decide for this run.
Where this check finds something, the decision ends there, for each of the
three decisions below. The dispatch is refused and the branch is not pushed for
that reason alone: which CI job a patch redefines is not asked of a
configuration that is not the run's. The gate names the inputs that were not
the run's (`GateDecision.foreign_inputs`) and does not examine the candidate
under them: such a refusal holds the one blocker of each input it names
(`FOREIGN_INPUT_BLOCKERS`), cites no evidence and states no required checks
(ADR 0009, "What a gate decision is made on").

| Decision | Function | Asked |
| --- | --- | --- |
| May this model run this role? | `dispatch_blocker` | Before every dispatch, retry, fallback and escalation |
| May this branch be pushed for CI? | `push_blockers` | Before `push-run-branch` |
| May this patch be handed over? | `decide` | When the patch has its evidence and reviews |

**Before a dispatch.** The model is in the pinned registry, eligible for the run's
data, enabled, verified for the use mode, allowed by policy, qualified for the role
up to the risk known at that moment, and, when it runs on a subscription, bound to
an account on this machine under the same credential reference. The first
classification runs before there is a risk and is asked without one.

What kind of dispatch an attempt is follows from the attempts of its node, which
the router numbers, and not from a link a record may or may not carry:

| Attempt | What it is | Decided with |
| --- | --- | --- |
| The first of a node | The initial choice | The checks above |
| A later one on the same model | A retry after a failure, or a revision of finished work that a review asked for | The same |
| A later one on another model | A fallback. It names the attempt it replaces (`fallback_of`), and that attempt failed | Also `replaces`: an edge the registry names and, from a model that is not metered to one that is, the caller's budget (see "Money") |

v1 has no other way for a node to change its model. The gate replays the decision
over every recorded dispatch, for the writers at the final risk: a patch whose
final risk is above what its writers are qualified for is not handed over on their
work. Every dispatch is an attempt of a node of the run's plan or one of the
router's own steps, so a change of model cannot be recorded as the first attempt
of a node nobody planned. The journeys replay the decision for plan runs and for
runs that ended before any gate as well.

**The gate decides about a candidate, not about a result.** `Candidate` is an
execute run's patch with everything recorded about it: risk, plan, dispatches,
evidence, reviews, contributors. It has no status, no blockers, no verdict and no
merge request; a document that carries one is not a candidate. `decide(candidate,
inputs)` returns a `GateDecision` for the candidate's exact revision: `accepted`
with no blockers, or `blocked` with every reason. The decision names the run it was
made for, the policy versions that run pinned and the evidence it rests on. When
the policy at hand is not the pinned one, that is a blocker (`stale_evidence`,
naming the input that differs) of a decision that is still this run's and is
recorded and returned like any other refusal; it lists the input in
`foreign_inputs` and says nothing else about the candidate. The ledger records it for that run only
(`record_gate`, ADR 0004), the merge request is opened on the strength of that
record, and the `TaskResult` written afterwards carries the same decision.
`TaskResult` validation only makes a result consistent with itself: a decision is
this run's, is about the patch it returns and comes with the plan and the risk it
was made with, and an accepted one with an approval for that revision and passing
evidence.

One rule says which evidence counts, and the gate and the result both follow it.
A required check is judged on the evidence from the runner the project defines for
it. A result of the same name from anywhere else is not looked at, for or against:
a failed advisory job cannot block a patch, and it cannot make an accepted decision
impossible to return either, because the result is validated against the evidence
the decision cites and no other. The rule is the same for every kind of check. The
infrastructure plan a reviewer must have been given is the plan the decision rests
on, not every plan job that carries the name.

The gate blocks, with a named blocker, when:

| Blocker | Reason |
| --- | --- |
| `missing_evidence` | A check the pinned project configuration requires has no evidence from the runner that configuration defines for it: the trusted runner for an argument vector, the named CI job for a CI check, the same kind of check. Or the patch changes a file that defines that CI job, so the job judged itself |
| `stale_evidence` | The patch does not start from the pinned base revision, risk was not reassessed on the final diff or was decided under another policy version, the evidence is for another revision, or the registry, policy or project configuration at hand is not the version the run was pinned to |
| `failed_check` | A required check did not pass, including a CI job that failed before it produced anything |
| `destructive_change` | The infrastructure plan deletes or replaces resources |
| `policy_denied` | A dispatch that `dispatch_blocker` would have refused, by the run's pins or by what the operator and the machine have taken since (the message says which), including a writer that is not qualified for the final risk; a node that changed its model without naming a failed attempt it replaces; a dispatch that is not an attempt of a plan node; contributors that differ from the writers; a repository that is not part of the project; a policy, project configuration and run that do not belong together; a risk assessment that does not follow from the policy: other review or approval requirements than the policy gives for that level, a floor that is not the policy's or not at its level, or a path floor that matches the diff and was not applied |
| `paid_fallback_consent` | A fallback moved from a model that is not metered to one that may bill (metered, or of unknown price), and the request stated no budget |
| `missing_independent_review` | Policy requires review at the final risk level, and no approval as described above comes from a reviewer qualified for that level that was given every requirement of the task. Any such approval counts; the order of the reviews changes nothing |
| `unresolved_findings` | A review of this diff has an unresolved blocker or asks for changes |

Whether review is required is taken from the policy for the final risk level
(`EffectivePolicy.controls`), never from the flag the assessment carries. One blocker
is not the gate's: `uncertain_external_action` is set by the ledger, which is the
only component that knows what was attempted outside.

Change the head revision and evidence, review and decision no longer count until
they exist for the new revision. Mixed-manufacturer work with no qualified third
manufacturer is `blocked` with `missing_independent_review`: the patch and the
pushed run branch are returned for a person to review.

`accepted` means the patch may be handed over as a merge request with its evidence.
It is not approval to merge or deploy: `deployed` is the constant `false`, and
`requires_human_approval` is reported for external branch protection and deployment
approval to enforce. The router holds no deployment credential.

### Money: a ceiling, a consent and a reservation

Three things are called "budget" and they are kept apart:

* **The ceiling** is what a run may spend at most: the budget of the effective
  policy, lowered by the request when it states one. A request without a budget is
  bound by the policy's ceiling, not by zero and not by nothing.
* **The consent** is the person's word that metered spending is wanted. A run starts
  on subscriptions where it can. Moving a node from a model that is not metered to
  one that may bill (a metered model, or one whose price is unknown: an unknown
  price is not a price of zero) needs `TaskRequest.budget` with an amount above
  zero; without it the
  dispatch is refused before it happens and the run ends `blocked` with
  `paid_fallback_consent`. The amount is the person's: stated with the command, in
  a form the client bundle defines (TCD-70), passed on unchanged and never added by
  the bundle. The router cannot tell a typed amount from one the calling session made
  up, which is why the policy's ceiling applies either way.
* **The reservation** takes an estimated amount out of the remaining ceiling before
  a paid dispatch and settles it with the reported usage (TCD-73). It is not part of
  these contracts. What is fixed here: usage that was not reported is counted as
  unknown and never as zero, and the cost of a result is what its recorded
  dispatches reported (`CostSummary.of`), computed by the ledger. Measured and
  estimated amounts are summed apart. Neither sum is the full cost while a
  dispatch with unknown usage is counted beside it.

### Checks that run in CI

A pipeline can only test a revision it has received, so the run branch is pushed
before review when a required check is a CI job (ADR 0004). Three consequences are
accepted and controlled:

* **CI executes a patch nobody has reviewed.** The push happens only after the
  trusted runner's checks passed and the diff stayed inside its write scope. Those
  two facts come from the trusted runner (TCD-72); `push_blockers` is the part of
  the decision that follows from the pinned configuration and the changed paths. Run
  branches carry the reserved `autoroute/` prefix. A project enables a CI check only
  where pipelines for that prefix have no deployment job and no protected variable;
  that is a precondition of the project, which `host_blockers` holds a push to
  (ADR 0020) and TCD-75 reads from the host.
* **The patch could rewrite the job that judges it.** A CI check names the files
  that define it (`ci_definition`), read from the pinned base revision. A patch that
  changes one is not pushed for CI at all (`push_blockers`): the pipeline would
  execute the rewritten job before anyone saw it, and refusing its result afterwards
  protects nothing. The run ends `blocked` with `missing_evidence` and the patch goes
  to a person, who can push it themselves. The gate refuses such evidence a second
  time should it ever be offered, and the reference trusted policy floors a change
  of pipeline files at high risk (`ci-and-policy`).
* **A pushed branch may stay behind** when the run is blocked, fails or is
  cancelled. The result always says whether the branch exists.

## Consequences

Review and validation can develop in parallel against the fixtures (TCD-71, TCD-72)
and meet in this gate: `fixtures/v1/journeys` are runs the gate accepts or blocks as
a whole, `fixtures/v1/gate` changes one trusted input or record at a time. Routing
(TCD-68) calls `dispatch_blocker` and adds only the choice among the models it
allows. Majority voting between models is not expressible.
