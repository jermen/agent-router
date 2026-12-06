# ADR 0004: Asynchronous runs: submit, status, result, cancel

Status: accepted (TCD-62). Amended by ADR 0023 (TCD-88): writing the caller's
working tree is an external action, begun only for an accepted patch, and a
cancellation after it has begun does not take effect; a run whose only action of
unknown outcome is that write ends with its own result, patch included, blocked
by `uncertain_external_action`. Executable definition:
`fixtures/v1/scenarios`, `agent_router.contracts.lifecycle`.

## Context

A routed task can take minutes to hours. One MCP request cannot stay open that long,
clients reconnect, users cancel, and the router can crash between an external side
effect and its record.

## Decision

### Four operations

| Tool | Input | Output | Notes |
| --- | --- | --- | --- |
| `task_submit` | `TaskRequest` | `SubmitResponse` | Returns a run ID at once; never waits for work |
| `task_status` | `RunRef` | `RunStatus` | State, progress events, whether a result is retained |
| `task_result` | `RunRef` | `TaskResult` | Only for a terminal run |
| `task_cancel` | `CancelRequest` | `CancelResponse` | Idempotent |

Errors are a `RouterError` with a code, a message and whether a retry can help. A
failed explicit routing request is reported as a blocker; the client integration must
not execute the task some other way.

### States

`accepted → running → completed | blocked | failed`, `running → cancelling →
cancelled | blocked`, `accepted → cancelled`. The four terminal states never change.

* `completed`: plan mode returned a plan; execute mode returned a patch the gate
  accepted.
* `blocked`: the router finished and a named blocker needs a human (missing
  independent review, failed check, exhausted budget, paid fallback without a
  stated budget, uncertain external action).
* `failed`: the run could not be carried out (interrupted, no eligible model, error).
  The result carries the normalized error.

### What the ledger records while a run is alive

A crash or a cancellation must not lose what already happened. Five things are
therefore written when they happen, not when the run ends:

| Record | Operation | Why it cannot wait for the result |
| --- | --- | --- |
| The request itself | `submit` | A run can be accepted by one process and started by the next, which finds it (`queued`) and reads it back (`request`). A fingerprint would not tell it what to do |
| Every dispatch, from the moment it is authorized | `authorize_dispatch` | A worker that is running when the router dies or the run is cancelled must be on record, or nobody knows that its effect and its cost are unaccounted for |
| The end of every dispatch, with its usage | `record_agent_run` | What ran and what it cost is owed to the person whether or not the run completes. Accepted while the run is running or being cancelled |
| The gate's decision for a head | `record_gate` | The merge request is authorized by it, and by nothing else |
| Every external action | `begin_action`, `resolve_action` | See "External actions" |

The ledger stores nothing it could not report later. A push names a full
revision, a dispatch is a valid `AgentRun` of this run, and a writer is refused for
a plan run before anything is written. A refused write leaves no trace that would
stop the run from ending or its result from being built.

### Dispatches and what they cost

A dispatch has two records: its authorization, and its end.

* `authorize_dispatch` takes the dispatch as it starts (`queued` or `running`) and
  refuses a second dispatch under the same ID or the same node and attempt number.
  A dispatch that is only starting has nothing to report: one that already carries
  usage, artifacts or the answering model is refused, so an open dispatch can never
  look as if it were accounted for.
* `record_agent_run` takes the same dispatch as it ended. The end reports the
  state, the error, the usage, the artifacts, the times and the model that actually
  answered. Everything else is as it was authorized: node, attempt, role, requested
  model, use mode, tool profile, workspace, lineage and the attempt it replaces.
  Delivered again unchanged, it changes nothing. A different record for a dispatch
  that already ended is refused, so a receipt with a charge cannot be replaced by
  one without.
* What the ledger accepted it can always report. A run has at most 1024 dispatches
  (`MAX_DISPATCHES`, far above what a policy allows), one dispatch reports an
  amount below a million (`Usage`), and an amount has room for the sum of all of
  them, whatever the budget was.
* A run does not end while a dispatch has no recorded end, cancelled or not. When a
  run is cancelled with two workers running, the supervisor stops or waits for both
  and records how each ended; `finish` answers `internal` until it has. A worker
  that was stopped and reported nothing is recorded as it is: ended, usage unknown.
* After a crash nobody can say how an open dispatch ended. Recovery records it as
  `uncertain` with no usage, and the result counts it in `unknown_usage_runs`.
* A receipt that arrives after the run ended is refused. The result already says
  that the cost of that dispatch is unknown; matching a later provider invoice to
  it is reconciliation (TCD-73), not a change to a terminal result.
* The cost in a stored result is computed by the ledger from the recorded
  dispatches (`CostSummary.of`). What the offered result says about cost is not
  copied.

### One result type, at both ends

What the orchestrator hands to the ledger (`finish`) and what a client reads
(`task_result`) is the same `TaskResult` document:

* `finish` is accepted only for a run that is `running` or `cancelling`. For a run
  that never started it answers `dispatch_denied`; for a terminal run it changes
  nothing.
* The offered result must be this run's (run, project, mode). Otherwise `internal`.
* The offered result must agree with the records above: its dispatches are exactly
  the recorded ones, none left out, none added, none changed, and the gate decision
  it carries is the recorded one for the patch it returns. Otherwise `internal`.
* `external_actions` and `cost` in the stored result are written by the ledger from
  its own records. An orchestrator cannot report a merge request the ledger did
  not record: the stored document would not validate, and nothing is stored.
* When the ledger ends a run itself (cancellation, recovery, an action in doubt) it
  builds the result from its records: the dispatches that were recorded, the cost
  they reported (`CostSummary.of`), and no plan, patch, review or gate decision.
  What a late result merely claims to have run is not copied.

### Ownership

Every operation is evaluated for the authenticated caller. A run of another
principal or tenant answers `not_found`, exactly like a run that does not exist, so
run IDs leak nothing. A child runtime has no task interface (`recursion_denied`).

### Idempotency

The key is scoped to (tenant, principal, idempotency key). The fingerprint is the
digest of the canonical request without the key and without the self-declared client
labels.

A client never computes the fingerprint; the router does, from the parsed request.
Two submissions are the same payload when they parse to the same values. Key order,
whitespace, an optional field left out or given its default, and the spelling of an
amount (`1`, `1.0` and `"1.00"` are one amount) make no difference. The canonical
form is the parsed request as JSON with sorted keys and no insignificant whitespace,
in UTF-8, every amount as the shortest plain decimal string (zero is `0`, whatever
its sign or exponent), hashed with SHA-256.

* Same scope, same fingerprint: the existing run is returned (`created: false`), in
  any state, including terminal and past result retention. Duplicate work is never
  launched.
* Same scope, different fingerprint: `idempotency_conflict`. This includes the same
  task with the mode flipped from plan to execute.

Authorization is checked before the key is looked up, so a revoked grant is not
bypassed by replaying an old key.

### Immutable mode

Mode is part of the run identity. `authorize_dispatch` runs before every dispatch,
retry, fallback and child run; in plan mode it refuses every writing role and every
writable workspace, `begin_action` refuses every external action and `record_gate`
refuses a decision. A report of a writer that was never authorized is refused as
well. Nothing upgrades a run: execution is a new request with a new idempotency
key.

### Cancellation racing completion

The ledger serializes transitions; whichever is committed first stands.

* Completion first: cancel returns the terminal state with `effective: false`.
* Cancel first: the run is `cancelling`, nothing more is dispatched or retried, child
  process groups are terminated, and a late completion from a worker ends the run as
  `cancelled`. Its output is not offered as a result.
* Cancel before start: `cancelled` immediately.

Spending recorded before cancellation stays recorded (TCD-73), and so do the agent
runs that happened: a worker that was still running reports in while the run is
`cancelling`, and the cancelled result lists every recorded dispatch with its cost,
and the reviews of the reviewer dispatches among them that ended (ADR 0018).
The run becomes `cancelled` only when every dispatch that was authorized has a
recorded end (see "Dispatches and what they cost").

### Cancellation racing an external action

A cancel request can arrive while a push or a merge request is in flight. Cancelling
closes dispatch and refuses every new action, but an action already begun is not
forgotten. A run does not end, as cancelled or as anything else, while one of its
actions has no known outcome (`finish` answers `uncertain_external_action`):

* The acknowledgement arrives: it is recorded (`resolve_action`), and the cancelled
  result says the branch or merge request exists.
* No acknowledgement: the router asks the external system. Absent is recorded as
  absent, and the run ends `cancelled`.
* The external system cannot answer: the run ends `blocked` with
  `uncertain_external_action`, not `cancelled`. Something may exist outside and the
  result has to say so.

### Reconnect and retention

Clients poll `task_status` with the run ID (`poll_after_s` is a hint) and fetch
`task_result` once. A terminal result and its artifacts are retained for a configured
period (default 7 days). After that `task_result` answers `result_expired`; status
and the idempotency mapping remain as a tombstone so a late duplicate still maps to
the old run. Logs are bounded per agent run.

### External actions

A run has exactly two effects outside the router, and no contract can name a third:

| Key | Identified by | When | Why then |
| --- | --- | --- | --- |
| `push-run-branch` | The run and the head revision it pushes | After the checks of the trusted runner passed, the write scope was verified and the patch does not redefine a required CI job (`gate.push_blockers`); before checks that run in CI | A pipeline cannot test a revision the git host has never received |
| `open-merge-request` | The run | Only when the recorded gate decision accepts the head the run branch holds | The merge request is the hand-over |

Each is recorded as an intent (`pending`) before the attempt and resolved after it
as `confirmed`, `absent` or `uncertain`. A plan run has neither action.

**A push names its head.** A reviewer's finding leads to a corrected revision, and
that revision has to reach CI too. Pushing it is a new action, not a repetition of
the first push; asking for a head that was already pushed answers `confirmed` and
nothing is sent again. Pushes only fast-forward, so the run branch holds the head
of the last confirmed push. After a crash the question to the git host is about
that head: is the run branch at it?

**One action at a time.** The pushes and the merge request of a run happen one
after another. While any of them is `pending` or `uncertain`, `begin_action`
answers `uncertain_external_action` for every other one. A merge request shows
whatever its source branch holds, and a push whose outcome is unknown may have
moved the branch; a push while a merge request is being opened would change what
the person is about to be handed.

**The merge request follows the gate's record.** `begin_action` refuses it until
`record_gate` holds a decision that accepts the head the run branch holds. A
decision for an earlier head, or for a head that was never pushed, opens nothing.
`record_gate` accepts a decision only for the run it names, under the policy
versions the run pinned; a decision that was made for another run answers
`internal`, same revision or not. A decision that accepts must also be about a
patch from the run's pinned base revision. A refusal is recorded as the refusal
it is, whatever it refuses: a patch from another base, or a run whose policy
changed under it.

**The hand-over freezes the branch.** From the intent to open the merge request
onwards, the run pushes nothing more and records no other decision, unless the
merge request turned out not to exist (`absent`). The order for a corrected
revision is therefore: push it, let CI and the reviewer see it, record the gate's
decision for it, then open the merge request. A correction after the hand-over is
a new run.

**Run IDs are 128 random bits**, and the run branch is `autoroute/<run id>`. Two
routers that share a git host, or one router reinstalled with an empty database,
never name the same branch.

A result returns the run branch only when the last confirmed push is the head it
returns, and a merge request only with a confirmed `open-merge-request` action and
an accepting gate decision for that head. Anything else does not validate.

A blocked execute run usually has a pushed run branch and no merge request: the
person can inspect the branch and open the merge request by hand.

### Restart reconciliation

A starting supervisor opens the store, which cuts off whatever an earlier process
still held, and recovers once before serving (ADR 0001). It reconciles every run
that was `running` or `cancelling`:

1. Each pending action is probed, a push for the head it was pushing: present →
   `confirmed`, absent → `absent`, no answer → `uncertain`.
2. A run with an uncertain action becomes `blocked` with
   `uncertain_external_action`. No response is not proof that nothing happened.
3. Every dispatch that was authorized and has no recorded end becomes `uncertain`:
   its process is gone, and what it changed or charged is not known.
4. Otherwise a `cancelling` run becomes `cancelled` and a `running` run becomes
   `failed` with `interrupted`. Interrupted work is never re-dispatched on its own;
   the user decides with a new request.
5. Terminal runs are untouched. So are `accepted` runs: the new supervisor finds
   them in the store (`queued`), reads their requests and starts them. It needs no
   client to ask again and no run ID from the memory of the process before it.

A second attempt of an action whose first attempt has no known outcome is refused.
The result of a recovered run lists every push with its head and outcome, so the
person can tell what the branch holds and remove it, and every dispatch that was
recorded with what it cost.

## Consequences

The persistent store (TCD-69) implements `LedgerStore` and `Ledger` and must pass the
same scenarios as the reference model, including those that close the store and open
it again. Each ledger operation is one transaction: a refusal writes nothing. Atomic
budget reservation (TCD-73) joins the same transaction as `authorize_dispatch`, and
its settlement the one of `record_agent_run`.
