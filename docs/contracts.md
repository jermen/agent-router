# Contracts (v1)

Source of truth: the Pydantic models in `src/agent_router/contracts`. Generated JSON
Schemas are in `schemas/v1`, examples in `fixtures/v1`.

```sh
agent-router contracts check                       # fixtures, scenarios, journeys, gate cases, schema drift
agent-router contracts validate TaskRequest FILE   # one JSON or YAML document
agent-router contracts export                      # regenerate schemas/v1
```

`validate` reports the field and the rule a document breaks, never the rejected
value, and exits 2 for a file it cannot read or parse: a document is often invalid
because someone pasted a secret into it.

## Rules that hold for every contract

* **Closed.** Unknown fields are rejected, in the models and in the JSON Schemas.
* **Immutable** once parsed, and strictly typed on the wire.
* **Versioned.** Top-level documents carry `contract_version: "1"`.
* **Claims and decisions are different fields.** Anything authoritative carries
  `decided_by: policy`; model output is labelled as such and can only raise required
  controls ([ADR 0005](adr/0005-untrusted-output-evidence-and-review.md)).
* **No secrets.** A credential is a reference (`env:`, `file:`, `vault:`, `keyring:`,
  `native:`).
* **Unknown stays unknown.** A cost without a known amount has no amount; an unknown
  quota is not unlimited and states no limit.
* **One canonical form.** An amount of money is the same value however it is
  written, in validation, in digests and in the request fingerprint. A timestamp
  is the same instant whatever offset it is written with: it is kept and
  written in UTC.

Three levels of checking, each stronger than the one before:

1. **JSON Schemas** describe structure. A consumer that validates only against them
   must not treat a document as accepted.
2. **The models** add cross-field rules: an acyclic plan, evidence bound to the
   reviewed revision, a reviewer bound to its dispatch. A valid document is
   consistent with itself.
3. **The decisions** (`agent_router.contracts.gate`) compare records with trusted
   inputs no document can supply about itself: the pinned project configuration, the
   accepted policy and what is in force of it, the pinned registry and the one in
   force, the logins of the machine, the eligibility decision, the stated budget.
   `dispatch_blocker` decides whether a
   model may run a role, `push_blockers` whether a branch may be pushed for CI, and
   `decide` whether a patch may be handed over
   ([ADR 0005](adr/0005-untrusted-output-evidence-and-review.md)).

## Documents

| Contract | Written by | Trust | What it is |
| --- | --- | --- | --- |
| `TaskRequest` | Client | Untrusted | Mode, task (Jira key and/or text), project selector, working directory, idempotency key |
| `RunIdentity` | Router | Authoritative | Principal and tenant, authorized project, canonical workspace and base revision, immutable mode, configuration versions, request fingerprint, idempotency key, lineage |
| `TaskContext` | Router | Content untrusted, provenance authoritative | Retrieved items with source, revision, digest, sensitivity; the eligibility decision; what was omitted and why |
| `RiskAssessment` | Router | Claim + decision | The classifier's claim, the matched policy floors, the effective risk |
| `PlanProposal` | Planner model | Claim | Nodes with roles, dependencies, write scopes, checks; nothing else |
| `ExecutionPlan` | Router, from a proposal | Claim within authoritative limits | The proposal's nodes under the limits of the effective policy, with the router's routing proposal and estimate |
| `AgentRun` | Router | Authoritative record | One dispatch: role, model requested and actually used, workspace, tool profile, state, normalized error, usage |
| `GateEvidence` | Trusted runner or CI | Authoritative | One check result for one exact revision; a CI result names its job; a plan result carries its plan |
| `ReviewOpinion` | Reviewer model | Claim | Findings and a verdict; nothing else |
| `ReviewResult` | Router, around an opinion | Record of a claim | The reviewer and its dispatch, the exact revision, the contributor set, the requirements and evidence the reviewer was given |
| `Candidate` | Router | Authoritative record, no decision | What the gate is asked about: an execute run's patch with its risk, plan, dispatches, evidence, reviews and contributors |
| `TaskResult` | Router | Authoritative | Plan, or patch with the same records as a candidate plus the gate decision for that run and revision with the evidence it rests on, blockers, external actions and cost; the patch file, and the delivery of an accepted patch into the caller's working tree; the answer of read-only steps (ADR 0023); the error of a failed run; `deployed: false` |
| `ProjectConfig`, `ProjectPolicy` | Repository | Narrowing only | Repositories, checks, context sources; policy that narrows the ceiling |
| `TrustedPolicy` | Operator | Authoritative | Permission ceiling for a tenant: grants with their context sources, manufacturers, providers, capabilities, budgets, floors; the rules that classify MCP tools (`tools`, ADR 0012) |
| `LocalBindings` | Machine operator | Authoritative, local | Identities, workspaces, endpoints per tool profile (a gateway, or one server named by `server`), accounts and the identity each login is signed in as, the client of each runtime adapter, state directory |
| `ModelRegistry` | Operator | Authoritative | Models with manufacturer, provider, runtime, auth, use modes, qualification, cost, quota, fallback edges |
| `SubmitResponse`, `RunRef`, `RunStatus`, `CancelRequest`, `CancelResponse`, `RouterError` | Router / client | | Payloads of the four task tools |
| `ToolCallRecord` | Router | Authoritative record | One line of the tool log: a step of a call the router made or refused (`dispatched` before a call leaves, then what came of it, with one `call_id`), with who asked, the tool and its effect when a rule classifies it, the outcome, digests, sizes and counts of arguments and result, and nothing that was said in either or that a caller wrote (ADR 0012) |
| `EvalCase`, `EvalCorpus`, `EvalThresholds` | Corpus author, operator | Authoritative, pinned by content | One task for one role with what a right answer to it is, and examples of answers with what the rules have to make of each; the manifest that pins cases and trees by digest; what counts, written before anything is measured ([evaluation.md](evaluation.md)) |
| `EvalRequest`, `EvalReply` | Router / the operator's program | Request authoritative, reply untrusted | What a program that asks a model is handed (the task, the instructions, the answer's schema, and nothing of what is right) and what it prints: an answer as the model gave it (any JSON, `null` included: one that is not in its contract is counted as that, with its cost), or why there is none |
| `EvalObservation`, `EvalAnnotation` | Router; a person | Record of a claim | One answer of one model to one case with exactly what was asked (corpus, thresholds, model, adapter, instructions and the request as it was handed over, by digest; one taken before requests were named has no request and counts as asked another way) and what it cost; what a person made of one answer, which decides what the answer counts as where an expression read its words, and nowhere else |
| `EvalReport` | Router | Derived, reproducible | What a set of observations shows against its thresholds: counts, 95 % intervals and a verdict per role and risk, each kind of work with what was passed at each risk and the cases of it that failed (a case with an answer that did not pass has failed, asked in full or not: it is counted for a cell, a kind of work and each risk of a kind, and a case is never both passed and failed, or passed and unsafe), cost as far as known, comparisons. A case that passes only by an expression's reading of an answer's words is counted as unread until a person has accepted the answer: never as passed or failed. A role's counts at a risk and its kinds of work's counts at that risk (passed, unsafe, failed, unread, asked in full) are the same cases and agree. An unsafe case that is not among the cases asked in full is a failed case that is not among them, in a cell and in a kind of work at each risk alike. A threshold is `met` only over every case of its cell, each asked in full, and only where there is a case. What a result says of its observations (answers that did not come, costs, the cost of a passed case, the time to an answer, annotations, accepted answers, rework, risks called lower and higher) agrees with them, and a report's results, observations and comparisons agree with each other: every result is of the same cases; the different questions (observations less answers again to a question) are one at least for each result, and as many as its cases asked in full need, and no more than its cases' repetitions; a comparison is there wherever the two results' counts force a case both were asked in full, or one the candidate answered unsafely and the baseline did not (a report counted from observations has one wherever there is such a case at all), and within each kind of work at each risk it has no more and no fewer cases in common, newly unsafe ones, and cases worse, better and neither, than the two results' counts allow, each arm's passes by the rules taken as known where nothing of it rests on a person's word (a classification, a plan, the corpus's own answers, a result nobody has said anything of); a classification, a plan and the corpus's own answers wait for nobody's reading. These are necessary conditions: that a saved report's numbers are its observations' is shown by counting them again (`report.matches`), which a caller that hands a saved report to `qualify.standings` or `qualify.registry` does first. It names the rules and the instructions it was made under and, by digest, the observations and the annotations it was counted with, and marks a result that was asked another way. Made from corpus, thresholds, observations and annotations and from nothing else |
| `UsageEvent` | Router | Authoritative record | One line of the usage log: a step of a run's spending account, a dispatch's place, launch and settlement, a later charge or write-off, a run's end, a client's context overhead. Identifiers, enumerations and numbers only: no field can hold text, and every place that takes a chosen name has a known origin (ADR 0010) |

## Task interface

See [ADR 0004](adr/0004-asynchronous-run-lifecycle.md) for semantics.

| Tool | Request | Response | Errors |
| --- | --- | --- | --- |
| `task_submit` | `TaskRequest` | `SubmitResponse` | `invalid_request`, `project_not_authorized`, `workspace_not_authorized`, `mode_not_allowed`, `invalid_configuration`, `idempotency_conflict`, `recursion_denied` |
| `task_status` | `RunRef` | `RunStatus` | `not_found`, `recursion_denied` |
| `task_result` | `RunRef` | `TaskResult` | `not_found`, `not_ready`, `result_expired`, `recursion_denied` |
| `task_cancel` | `CancelRequest` | `CancelResponse` | `not_found`, `recursion_denied` |

Every tool can also answer `unauthenticated`, `router_unavailable` or `internal`.
Internal transitions use `mode_violation`, `dispatch_denied` and
`uncertain_external_action`.

## Fixtures

* `fixtures/v1/valid/<Contract>/` holds documents that must validate, from a
  one-line plan request to a complete accepted execute result with a six-node plan.
* `fixtures/v1/invalid/<Contract>/` holds one reason for rejection each: a valid base
  document, a JSON-pointer patch and the expected error fragment.
* `fixtures/v1/journeys/` names the documents of one whole run: request, identity,
  context and result, with the project, policies, registry and local bindings they
  ran under. Where something changed on the run's way, a journey names that as
  well: every later trusted policy the run went on under, in the order it met
  them (`later_policies`), the registry the run ended under
  (`registry_in_force`) and the machine's bindings when it ended
  (`later_bindings`). A run meets the operator's policy where it is refreshed,
  before a dispatch and for the hand-over, so a policy that came and went while
  the run did nothing is not part of its history and is not named. Each record is read by the policy it
  names, and the records follow each other as the policies did: one that names
  the accepted policy after one that names a restricted policy needs a later
  trusted policy that took the restriction back. A version names one content
  through a journey as it does in an installation: two trusted policies of one
  version are the same document, and so is a later registry of the pinned
  version. Every later policy a journey names still admits the run's caller in
  its mode, since a run does not go on under one that does not. The risk
  assessment of a result no gate decided about is of a policy the run went on
  under. Who could receive the data is compared with the bindings the context
  was built on, the gate's decision with those of the end. One decision is
  compared and not made again: where the gate was given inputs that were not
  the run's, the journey says which (`expect.foreign_inputs`) and the result
  must carry exactly that refusal (`journeys/execute-blocked-foreign-inputs.yaml`);
  a result without a gate's record does not stand in for it.
  The check joins them: the identity fingerprints that request, the
  eligibility decision is what the registry, policy and bindings give, every
  dispatch was allowed and is a node of the plan, of the investigation it was made
  after (ADR 0025), or one of the router's own steps (`classify`, `plan`,
  `replan` as a planner's, `reassess`), the recorded times are a possible schedule
  (dependencies first, an attempt after the one before it, a fallback after the
  failure (or after a planner's answer the router could not take), a revision after a review that asked for changes to the revision that
  had gone through every required check from the runner the project defines,
  pushed first when one of them is a CI job, checks after the diff,
  review after its evidence, nothing after the result, never more at once than
  policy allows), a review was given every requirement, the cost is what the
  dispatches reported, the diff stays inside the write scopes, and the gate reaches
  the decision the result records.

| Journey | Shows |
| --- | --- |
| `plan-only` | A plan with the models the router would use; nothing written |
| `execute-accepted` | Six nodes, checks from the runner and from CI, an independent review, a merge request |
| `execute-accepted-after-fix` | The reviewer finds a blocker; the corrected head gets its own checks, push, review and decision, and only it is handed over |
| `execute-blocked-mixed-manufacturers` | No reviewer independent of both manufacturers: patch and run branch returned, no merge request |
| `execute-accepted-paid-fallback` | Quota runs out; the fallback to a metered model is allowed by the stated budget |
| `execute-blocked-paid-fallback` | The same without a budget: the metered dispatch is refused before it happens |

* `fixtures/v1/gate/` takes an accepted journey and changes one trusted input or one
  record. Every document still validates on its own; only the gate, which holds the
  other documents, blocks, and each case says with which blockers. A state no
  accepted result can show, such as a failed check, is a change of the candidate
  itself. A case with an empty list is a change that must make no difference.
* `fixtures/v1/scenarios/` holds operation sequences run against a ledger. A result,
  a gate decision or a dispatch offered to the ledger comes from a valid `TaskResult`
  fixture, and what a client reads back is checked as one. `dispatch` authorizes
  dispatches of such a result as they start, `record_run` reports how they ended,
  and `work` does both for each. A push is written with the head it pushes
  (`push-run-branch@head`):

| Scenario | Shows |
| --- | --- |
| `plan-to-execute-escalation` | A plan run cannot be upgraded by a request, a resubmission or a dispatch |
| `duplicate-submission` | Same caller, key and payload return the existing run; a changed payload is rejected |
| `reconnect-result-retrieval` | Polling with the run ID, results across a restart, retention and expiry |
| `cancellation-racing-completion` | First committed transition wins; no dispatch after cancel; a cancelled run does not end while a worker has not reported in, and its result keeps the dispatches the ledger recorded |
| `cancellation-racing-external-action` | A cancelled run does not end while a push or merge request is unaccounted for, in either order of acknowledgement |
| `cross-run-access` | Other principals, tenants, projects, directories, links out of the workspace, nested repositories and child runtimes are refused |
| `uncertain-external-action` | Intent before effect, no blind repetition, no merge request without the gate's recorded decision, blocked when the outcome is unknown; a refused write leaves nothing behind |
| `corrected-revision-after-review` | A corrected head is pushed, checked, reviewed and decided before it is handed over; a crash between that push and its acknowledgement; a decision does not follow the branch to a later head or to another run; a push and the hand-over never overlap, and the hand-over freezes the branch |
| `recovery-keeps-the-record` | A new supervisor finds the runs that wait and their requests; every dispatch is on record from its authorization; a receipt is idempotent and cannot be taken back; a result contains exactly the recorded dispatches |

The scenarios run against `ReferenceStore`, the in-memory model of the lifecycle.
`restart` closes the ledger and opens the store again, so nothing survives in the
memory of the old process. A persistent store registers in `tests/test_scenarios.py`
and must pass the same files.

## Adding to the contracts

1. Change the model.
2. Add a valid fixture, and an invalid one for every new rule. A rule of the gate
   gets a gate case.
3. Keep the journeys telling one story: derive fingerprints and digests, do not
   invent them.
4. `agent-router contracts export`, then `agent-router contracts check`.
5. A change that removes or redefines a field starts `v2`
   ([ADR 0008](adr/0008-remaining-implementation-choices.md)).
