# Threat model

Scope: the router MVP that returns a plan, or a patch and merge request with
evidence. Deployment is out of scope because the router has no authority to deploy.

## Assets

| Asset | Why it matters |
| --- | --- |
| Source repositories and the user's working copy | A wrong or malicious change, or lost uncommitted work |
| Credentials: native logins, API keys, MCP tokens | Reuse outside their owner, account or tenant |
| Customer and company data in tickets, repositories, OpenViking, monitoring | Disclosure to a provider or tenant that must not see it |
| Production systems | Reached only through merge and deployment, which the router cannot do |
| Money and quota | Runaway or duplicated paid work |
| The evidence trail | A patch accepted on evidence that does not describe it |

## Actors and trust

| Actor | Trust |
| --- | --- |
| The user | Trusted to ask; their session's model output is not |
| The operator of an installation | Trusted: owns trusted policy, registry, bindings |
| Repository maintainers | Trusted to narrow policy for their project, not to widen it |
| Models (classifier, planner, worker, reviewer) | Untrusted: fallible and steerable by content |
| Content from Jira, repositories, OpenViking, MCP tools | Untrusted data, possibly written by an attacker |
| Model providers | Receive only data that policy allows for that manufacturer |
| Other principals and tenants on the same host | Mutually untrusted |

## Threats and controls

Each row names the control, where it is enforced and what demonstrates it. Fixture
paths are under `fixtures/v1`; `tests/test_docs.py` fails when one of them is gone.

| # | Threat | Control | Enforced by | Demonstrated by |
| --- | --- | --- | --- | --- |
| T1 | **Prompt injection** in a ticket, file or tool result makes a model declare a task low risk | Model output is a claim; the effective risk is the highest of the claim, every matching floor, and high when the classification is missing or highly uncertain | `RiskAssessment`, TCD-67 | `invalid/RiskAssessment/*`, `valid/RiskAssessment/critical-and-uncertain.json` |
| T2 | Injected text asks for execution in a plan run, or for a mode upgrade | Mode is immutable run identity; dispatch and external actions are refused in router code; an execute result cannot be stored for a plan run | Ledger, TCD-68 | `scenarios/plan-to-execute-escalation.yaml` |
| T3 | Injected text or a model adds authority to a request (`principal`, `tenant`, `approved`, `policy`) | Closed schemas; identity from the credential binding only | `TaskRequest`, ADR 0003 | `invalid/TaskRequest/caller-supplied-*` |
| T4 | A retrieved OpenViking skill or tool output is followed as an instruction or grants a permission | Context items are `trust: untrusted` with provenance; tool permissions come from the role profile, not from content | `TaskContext`, TCD-66 | `invalid/TaskContext/trusted-content.json` |
| T5 | **Cross-tenant or cross-user access** to a run, its result or artifacts | Ownership check on every operation; foreign equals not found; one supervisor and database per principal | Ledger, ADR 0001/0003 | `scenarios/cross-run-access.yaml` |
| T6 | A caller names another project or directory to reach its code or credentials, directly or through a symbolic link or a nested repository | The project selects an authorized binding; the repository that really contains the directory, as the file system resolves it, must be a bound workspace; the run is pinned to that root and revision | Ledger with a trusted resolver, TCD-63/69 | `scenarios/cross-run-access.yaml` |
| T7 | A client changes its label or uses a gateway's default endpoint to see more tools | One gateway instance and credential per tool surface; labels and group names are not boundaries; an endpoint credential is never shared or a caller's credential | ADR 0007, `LocalBindings`, TCD-66 | `invalid/LocalBindings/roles-share-a-credential.json`, `worker-holds-the-submit-credential.json`, TCD-66 conformance check |
| T8 | Context of another tenant, from another project's Jira or OpenViking tree, or more sensitive than allowed, reaches a cheap or foreign provider | Trusted policy sets the ceiling for manufacturers, providers and context sources per grant; eligibility is decided by policy before the classifier, and again on every fallback; all text for a model is a context item | `effective_policy`, `TaskContext`, the gate, TCD-63/67 | `invalid/TaskContext/cross-tenant-item.json`, `item-above-eligibility.json`, `text-outside-the-items.json`, `gate/model-not-eligible-for-the-data.json`, `gate/provider-not-allowed.json`, `tests/test_policy.py` |
| T9 | **Credential leakage** into prompts, logs, artifacts or the repository | Configuration holds references to secrets only; children get no bindings and no parent environment; logs and artifacts are redacted and bounded; the validator reports where a document is wrong, never the rejected value | `CredentialRef`, CLI, ADR 0006, TCD-64/73 | `invalid/LocalBindings/inline-secret.json`, `invalid/ModelRegistry/inline-api-key.json`, `tests/test_cli.py` |
| T10 | A subscription login is exported and replayed against another endpoint, used unattended, or silently replaced by a paid API | `native_subscription` accepts only `native:<account>` and is never verified for unattended use; a subscription model is eligible only where its account is bound on the machine under the same credential reference; metered cost requires API-key auth; a fallback to a metered model is refused before the dispatch unless the caller stated a budget, and a change of model is decided as a fallback whether or not its record says so | `ModelRegistry`, `dispatch_blocker`, TCD-63/68 | `invalid/ModelRegistry/subscription-token-relay.json`, `subscription-used-unattended.json`, `metered-price-on-subscription-login.json`, `enabled-unverified.json`, `journeys/execute-blocked-paid-fallback.yaml`, `gate/paid-fallback-without-budget.json`, `gate/model-switch-without-the-failed-attempt.json`, `gate/account-not-bound-on-this-machine.json`, `gate/account-bound-to-another-login.json` |
| T11 | **Malicious or mistaken patch**: writes outside its scope, follows a symlink, edits policy to pass its own gate | Repository-relative write scope checked against the real diff; integration on a run branch; which checks are required, and the command of every local check, come from the pinned base revision, not from the patch | `ExecutionPlan`, the gate, TCD-69/72 | `invalid/ExecutionPlan/write-scope-*.json`, `gate/project-requires-another-check.json`, `journeys/execute-accepted.yaml` |
| T12 | The implementer claims the tests passed, or a check is reported by a runner the project did not choose | Evidence has a trusted producer only, and counts only from the runner the pinned configuration defines for that check | `GateEvidence`, the gate, TCD-72 | `invalid/GateEvidence/produced-by-model.json`, `gate/ci-check-run-locally.json`, `gate/ci-check-from-another-job.json`, `gate/local-check-reported-by-ci.json` |
| T13 | A patch changes after review or after the checks ran; a plan artifact is swapped | Evidence, review and the gate's decision are bound to base, head and digest; plan evidence carries exactly the plan it counted; a corrected head gets its own checks, push, review and decision, and the merge request follows only the decision for the head the branch holds | `GateEvidence`, `GateDecision`, `TaskResult`, the gate, Ledger, TCD-69/71/72 | `invalid/TaskResult/stale-review.json`, `stale-evidence.json`, `patch-substituted.json`, `gate-about-another-revision.json`, `invalid/GateEvidence/plan-artifact-substituted.json`, `gate/patch-from-another-base.json`, `journeys/execute-accepted-after-fix.yaml`, `scenarios/corrected-revision-after-review.yaml` |
| T14 | A model reviews work of its own manufacturer, two models approve each other's halves of a mixed diff, or an approval is attributed to a reviewer that never ran | Approval needs independence from all contributors, coverage of the full contributor set, a recorded read-only reviewer dispatch on the reviewed revision, every requirement of the task among its inputs, and a reviewer qualified for the risk; a human name is not a reviewer | `ReviewResult`, `TaskResult`, the gate, TCD-71 | `invalid/ReviewResult/self-approval.json`, `human-by-name.json`, `invalid/TaskResult/mixed-work-accepted.json`, `review-from-unrecorded-dispatch.json`, `reviewer-saw-another-revision.json`, `gate/reviewer-not-qualified-for-the-risk.json`, `gate/review-saw-only-the-ticket.json` |
| T15 | **Tool misuse**: a worker calls a deployment or destructive tool; a reviewer writes | Role profiles on separate tool surfaces; side-effect classification with default deny for unclassified writes; no deployment tool in any profile; reviewers get a read-only snapshot | TCD-66, ADR 0006 | `invalid/AgentRun/reviewer-in-worktree.json`, TCD-66 acceptance |
| T16 | A destructive infrastructure change hides in a small diff | Deterministic floors for destructive IaC, IAM, network, secrets; plan evidence counts deletions and replacements; the gate never accepts a destructive plan, and the reviewer is given the plan | TCD-67/72, `GateEvidence`, `TaskResult` | `valid/RiskAssessment/floor-raises-one-line-change.json`, `invalid/TaskResult/destructive-plan-accepted.json`, `review-without-the-plan.json`, `invalid/GateEvidence/replacements-not-counted.json`, `gate/plan-destroys-a-resource.json`, `gate/plan-job-failed.json` |
| T17 | **Provider outage**, quota exhaustion or a missing reviewer leads to a silent downgrade | Normalized errors; a fallback follows a registered edge and rechecks eligibility, policy and qualification; a missing reviewer or check blocks | TCD-64/68, the gate | `valid/AgentRun/failed-quota-exhausted.json`, `invalid/TaskResult/no-review.json`, `gate/fallback-not-registered.json`, `gate/fallback-model-not-allowed-by-the-project.json` |
| T18 | The runtime answers with another model than the one that was qualified, or the run records a model the registry does not pin | Actual model is recorded; a mismatch fails the agent run; the gate compares every dispatch with the pinned registry | `AgentRun`, the gate, TCD-64 | `invalid/AgentRun/mismatch-succeeded.json`, `gate/registry-pins-another-model.json`, `gate/not-qualified-for-the-role.json` |
| T19 | **Recursion**: a child submits router tasks and multiplies work | No router tool on any child tool surface; child cannot bind a principal; task interface refuses lineage depth above zero; authoritative depth, fan-out and agent-run limits | ADR 0003/0006/0007, `PlanLimits` | `scenarios/cross-run-access.yaml`, `invalid/ExecutionPlan/too-deep.json` |
| T20 | **Duplicate side effects** from a retried request or a crash between an action and its record | Idempotency by caller, key and fingerprint; intent recorded before every external action, a push for the head it pushes; one action at a time, so a merge request is never opened while a push is in flight or in doubt, and no push follows the hand-over; reconcile by asking the external system about that head; uncertain means blocked | Ledger, TCD-69 | `scenarios/duplicate-submission.yaml`, `scenarios/uncertain-external-action.yaml`, `scenarios/corrected-revision-after-review.yaml` |
| T21 | Cancellation is ignored and work or spending continues, or it hides a push that was in flight | No dispatch after cancel; process groups are killed; a late completion cannot revive the run; every dispatch is on record from its authorization and recorded with its usage when it ends, so spending survives cancellation and a crash; a receipt cannot be replaced by one without its charge; a run does not end while an external action or a dispatch is unaccounted for, and the ledger computes the cost of a result itself | Ledger, TCD-64/73 | `scenarios/cancellation-racing-completion.yaml`, `scenarios/cancellation-racing-external-action.yaml`, `scenarios/recovery-keeps-the-record.yaml` |
| T22 | **Bypass**: when the router is down or refuses, the client just does the task itself | The skill reports the blocker; the router never falls back to "direct" execution. Instruction-only matching is not an authorization boundary, so nothing sensitive depends on it | TCD-70 | TCD-70 acceptance |
| T23 | Bypass of review or checks by declaring the result approved, or by reporting a merge request that was never recorded | No free-form approval exists; `decided_by` is a constant; planner and reviewer output have no field for authority; the gate is asked about a candidate that carries no verdict; the ledger opens a merge request only on its own record of an accepting decision, accepts a decision only for the run it was made for, and writes the external actions of a result; the router has no deployment credential and `deployed` is constant false | `TaskResult`, `Candidate`, `PlanProposal`, `ReviewOpinion`, Ledger | `invalid/TaskResult/self-approved-flag.json`, `deployed.json`, `gate-by-model.json`, `merge-request-unrecorded.json`, `invalid/Candidate/with-a-decision.json`, `invalid/PlanProposal/planner-waives-review.json`, `invalid/ReviewOpinion/approved-for-merge.json`, `scenarios/uncertain-external-action.yaml` |
| T24 | A repository lowers its own safeguards or widens its own reach through project policy or configuration | Project policy and context sources can only narrow; widening is rejected | `effective_policy` | `tests/test_policy.py` |
| T25 | Budget exhaustion is used as a reason to skip review | Budgets block further paid work; they never relax a required control | TCD-73 | TCD-73 acceptance |
| T26 | **CI runs a patch nobody reviewed**, because the run branch is pushed before review; the patch rewrites the CI job that judges it | The push follows the trusted runner's checks and the write-scope check; run branches carry a reserved prefix that gets no deployment job and no protected variable; a patch that changes a file defining a required CI job is not pushed for CI, its evidence would not count if it were, and the reference trusted policy floors it at high risk | `push_blockers`, the gate, project CI settings, TCD-72/75 | `gate/patch-redefines-its-ci-job.json`, `gate/patch-redefines-an-included-ci-file.json`, `invalid/ProjectConfig/ci-job-without-definition.json`, `tests/test_gate.py` |
| T27 | Two router processes for one principal both think they own a run; a new one declares live work interrupted | One supervisor holds the state lock; stdio front ends are proxies; recovery runs once, after taking the lock and reopening the store | ADR 0001, `LedgerStore`, TCD-69/70 | `scenarios/reconnect-result-retrieval.yaml`, `tests/test_scenarios.py` |
| T28 | A risk assessment records less than policy demands: review switched off, a floor at a lower level, a floor that matches the diff left out | The gate takes the required controls from the policy for the final risk level and compares every recorded floor, and every path floor that matches the diff, with the policy | The gate, TCD-67 | `gate/review-requirement-switched-off.json`, `gate/floor-applied-below-its-level.json`, `gate/floor-not-applied-to-a-matching-path.json` |
| T29 | Two routers on one git host, or a reinstalled one, name the same run branch and push over each other's work | Run IDs are 128 random bits and the run branch is derived from the run ID; pushes only fast-forward | Ledger, TCD-69 | `tests/test_scenarios.py` |
| T30 | The run was pinned to one registry, policy or project configuration and is judged by another | Every decision (dispatch, push, gate) first compares the versions at hand with the run identity and checks that the policy, the project configuration and the run belong together | The gate | `gate/registry-changed-since-the-run-was-pinned.json`, `gate/risk-decided-under-another-policy.json`, `gate/project-configuration-of-another-version.json`, `tests/test_gate.py` |
| T31 | Part of the task drops out of what the reviewer must be given, because the person's instruction or the issue is filed as reference material | The requirement set follows from where an item comes from and what it says: the request's text and its issue are always in it; a context that files the request text as less does not validate | `TaskContext`, the gate | `invalid/TaskContext/request-text-as-a-reference.json`, `gate/issue-labelled-as-a-reference.json`, `gate/review-saw-only-the-ticket.json` |
| T32 | The work is done by a model that is not qualified for the risk the change turned out to have | A dispatch is decided with the risk known at that moment, and the gate replays the decision for the writers at the final risk | `dispatch_blocker`, the gate, TCD-68 | `gate/writer-not-qualified-for-the-final-risk.json`, `tests/test_gate.py` |

## Residual risks, stated plainly

* **A subtly wrong patch can pass every gate.** Checks and a second model reduce that
  risk; they do not remove it. This is why the MVP stops at a merge request and why
  high and critical risk require a human.
* **Instruction-only activation is not a security boundary.** A model can fail to
  invoke routing or invoke it unasked. Server-side checks make an unasked invocation
  safe (plan mode cannot write; execute needs an authorized caller), and an ordinary
  prompt that the model mistakenly routes costs money, not safety. Reliable matching
  needs a hook or entry point, verified per client version.
* **Provider-side handling of data** is outside the router's control. Eligibility
  decides which provider receives what; it cannot make a provider trustworthy.
* **Same-user processes.** Until the sandbox of ADR 0006 is in place and tested, a
  child runs as the user and filesystem controls are only as good as the runtime's own
  sandbox. Execute mode is not enabled for a project before TCD-69 passes its
  isolation tests.
* **Gateway without verified identity.** With the pinned GridCTL, sharing one gateway
  between principals would rely on labels. That deployment is not supported.
* **CI on a run branch executes unreviewed code.** The controls of T26 limit what
  that pipeline can reach; they depend on the project's CI settings, which the router
  cannot enforce. A project whose pipelines give every branch a deployment
  credential must not enable a CI check until that is fixed.
* **A budget is whatever the calling session sent.** The router cannot tell an
  amount the person typed from one their session's model added. The policy's ceiling
  bounds the damage either way, and the bundle is written never to add one.
* **A pushed run branch can outlive its run.** The result always says whether it
  exists; removing it is the person's decision.
* **Role isolation is verified on paper.** The separate-gateway configuration follows
  the pinned reference; live denial paths are tested in TCD-66.
