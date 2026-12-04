# Configuration, bindings and data flows

## Four documents, three owners

| Document | Contract | Owner | Lives in | Portable |
| --- | --- | --- | --- | --- |
| Model registry | `ModelRegistry` | Operator | Router configuration directory | Yes, apart from account names |
| Trusted policy | `TrustedPolicy` | Operator, per tenant | Router configuration directory | Yes |
| Project configuration and policy | `ProjectConfig`, `ProjectPolicy` | Repository maintainers | `.agent-router/` in the repository | Yes: no paths, endpoints or secrets |
| Local bindings | `LocalBindings` | Operator of the machine | Router configuration directory, never committed | No, by design |

The same project definition runs on two machines with two different bindings
(`fixtures/v1/valid/LocalBindings/gateway.yaml` and `laptop-direct-mcp.yaml`).

## Precedence

1. **Trusted policy** is the ceiling for a tenant.
2. **Project configuration and policy** can only narrow it. A project that asks for
   more is rejected with every violation listed; it is not clamped.
3. **A request** selects an authorized project and may lower the budget. Stating a
   budget is also the caller's consent to a paid fallback up to that amount.

| Setting | Trusted policy | The project may |
| --- | --- | --- |
| Projects and principals (`grants`) | defines | nothing |
| Jira projects and OpenViking roots per grant | defines | name sources inside them (`ProjectConfig.context`) |
| `allowed_modes`, `allowed_manufacturers`, `allowed_providers` | defines | choose a non-empty subset |
| `allowed_capabilities` | defines | choose any subset, including none (a text-only project) |
| `profiles` (capabilities per tool profile) | defines each profile's part of the capabilities | narrow a profile; never add to it |
| `max_sensitivity` | defines | lower |
| `budget` | defines | lower each value |
| `limits` (plan size, depth, fan-out, retries, lineage depth) | defines | nothing |
| `review_from`, `human_approval_from` | defines | move to a lower risk level |
| `risk_floors` | defines | add floors with new ids |

Project configuration and policy are read from the run's pinned **base revision**,
not from a worker's worktree, so a patch cannot change the rules it is judged by.
Trusted policy, registry and bindings are read only from operator-owned paths.

A check is either an argument vector the trusted runner executes, or a job of the
project's CI. The command of a local check is part of the pinned configuration. A CI
job runs what the pushed revision defines, so the check names the files that define
it (`ci_definition`); a patch that changes one of them is not accepted on that job's
result.

The versions of registry, trusted policy, project configuration, project policy,
router and client bundle are recorded in every run identity (`ConfigVersions`).

## Loading

`agent_router.config` reads what the contracts describe. An example of every
document is under `examples/`.

| Document | File | Read from |
| --- | --- | --- |
| Model registry | `registry.yaml` | The router configuration directory: `$AGENT_ROUTER_CONFIG_DIR`, by default `~/.config/agent-router` |
| Trusted policy | `trusted-policy.yaml` | The same directory |
| Local bindings | `bindings.local.yaml` | The same directory |
| Project configuration | `.agent-router/project.yaml` | The commit a run is pinned to |
| Project policy | `.agent-router/policy.yaml` | The commit a run is pinned to |

* **A document is plain YAML.** Mappings, lists and scalars; no anchors, aliases
  or explicit tags, no merge keys, no key written twice, at most one megabyte. A
  date stays the text that was written.
* **The operator's files are the operator's.** The configuration directory and
  each file in it belong to the user the router runs as or to root, and nobody
  else can write to either. The directory is opened once and judged as opened;
  each file is opened inside it without following a link, and it is the opened
  file that is judged and read. Policy that another account can edit is not a
  ceiling, so such a configuration is refused, and so is a symbolic link, a
  directory or a pipe in place of a file. The same holds for the state
  directory, the version log and its lock.
* **A refusal lists everything and repeats nothing.** Every problem of every
  document is reported at once, each with the document, the place and the rule.
  Neither the rejected value nor an unknown key is printed, and the YAML
  parser's own words are not passed on: a file can be wrong because someone
  pasted a secret into it. Nothing of a project's documents is repeated at all,
  identifiers included: a refusal says where and which rule (`repositories: item
  1 requires undefined checks (required_checks: item 4)`, `allowed_providers:
  item 2 is outside the ceiling`), because a repository's documents are written
  by whoever can push and a refusal is read by the caller's agent. A message
  about the operator's own documents may name an identifier of theirs that
  passed its pattern, such as a model ID.
* **Three valid documents must describe one installation.** An enabled model
  names a runtime adapter the router has, with an auth mode that adapter
  supports; a native login's manufacturer is the one whose client the adapter
  runs. Identities and accounts are of the tenant the trusted policy is for.
  Bindings that bind a native login serve one principal: a subscription is one
  person's. A bound project is granted to somebody on the machine.
* **Nothing is defaulted.** A missing document is a refusal. A repository
  without both project documents at the pinned commit has not opted in.

A shared registry may list models this machine cannot run: another tenant's, a
manufacturer or provider the policy does not allow, a subscription whose account
is not bound here. That is not an error. `agent-router config check` shows each
model as usable or not, with the reason.

### Versions and reload

A run records versions. The record means something only while a version names one
content, so the router keeps a log (`config-versions.json` in the state
directory) of every version it has used, of the operator's documents and of each
project's, with a digest of the content. The digest is taken over what the
document says, not how it is spelled: comments, key order and quoting can change
freely.

* The same version with other content is refused: *raise the version*. This holds
  across restarts, and for a repository whose policy changes between two commits.
* Comparing and recording is one step under a lock, for all documents of a
  configuration together: both of the operator's versions or neither, both of a
  project's or neither. A project's versions are recorded when its request is
  accepted, after every other check; a refused request and a look
  (`config check`, `config project`) record nothing. A log that cannot be read,
  locked or written is a refusal.
* If the record was written and the disk did not confirm it, the reload is
  refused and says so: *the version log was written and is not confirmed on
  disk; nothing is applied, and the versions in it are taken*. Reload again once
  the storage is healthy: the same content is admitted, and other content needs
  a new version. Until then nothing is admitted.
* A document that only gains a default by an upgrade of the router keeps its
  version: the digest leaves out every field that has its default value.
* A reload reads the directory again. A candidate that does not load, or reuses a
  version, changes nothing and reports why; the router keeps running on what it
  had. A candidate that loads applies to runs accepted from then on.
* A run that was accepted earlier keeps the registry and trusted policy of its
  pinned versions for as long as the process lives (`ConfigStore.pinned`). After a
  restart those versions may no longer be at hand; the gate then refuses to
  decide on other versions than the pinned ones (`stale_evidence`).
* Pins say what a run may do at most. `Configuration.refresh` is asked
  immediately before every dispatch, the first one of a queued run included, and
  applies what the operator has restricted since. From the trusted policy: a
  capability, what a tool profile may be given, a Jira project or OpenViking
  root (a grant narrowed to a subtree leaves that subtree), a lower sensitivity
  ceiling, budget or limit, an earlier start of review or human approval, a
  manufacturer or provider. A risk floor that was added or changed applies
  beside the accepted ones, as a rule of its own.
* The gate decides the hand-over by the same rule and at its own moment
  (`RunConfiguration.gate_inputs`): work of a model you have disabled, taken
  the manufacturer of or lowered below the data since is not handed over, and
  neither is work of a model whose login the machine no longer has. The
  refusal says *within the run's pins and not allowed now* with the reason, and
  the decision names the registry version it was made under.
  From the registry: a model that was disabled or whose ID now names something
  else, a use mode that is no longer verified, a qualification, a fallback step,
  a step that has started to cost. What was added since is not given to the run.
  A run whose caller, mode or workspace today's documents no longer admit does
  not go on.
* A run that lost something goes on under another policy than the one it was
  accepted under, and that policy has its own name: the accepted versions and
  the trusted version that restricted it (`3/1/4`). Its records carry that name.
  A risk assessment made under the earlier name is stale and is made again, and
  a decision can be made again later from the name it carries (ADR 0009).
* Local bindings are not versioned and not pinned: they describe the machine as
  it is now. The state directory cannot change by a reload; moving it is moving
  its contents, with the router stopped. The router makes the state directory
  itself and nothing above it: the directory above must exist, and it is
  flushed to disk before anything is recorded in the state directory.

### Pinning a run

`Configuration.pin(principal, request)` is the only way from a request to a run's
configuration, and its order is the order of trust:

1. **The caller**, from the operator's documents alone: a bound identity of the
   policy's tenant, granted the project, on a machine that binds it. Every way of
   failing here gets the same answer (`project_not_authorized`), so the answer
   does not say which projects exist.
2. **The workspace**: the repository that really contains the request's
   directory, links resolved, must be a bound workspace of that project. A
   repository nested in a workspace, a linked worktree and a repository that
   declares the workspace as its work tree are not that workspace.
3. **The commit**: the workspace's `HEAD` becomes the run's base revision.
4. **The project's own documents at that commit**, read from git objects and
   never from the worktree; a symbolic link is not a document, replacement refs
   are off, and nothing is fetched: no transport is allowed for these calls,
   whatever the repository's configuration says (a partial clone that lacks the
   file is a refusal). They can only narrow the ceiling. A document that does not
   validate, asks for more, names another project, does not define the
   repository the workspace is bound as, or reuses a version is
   `invalid_configuration`, with every violation listed.

The result (`RunConfiguration`) carries the caller, the mode, the workspace with
its commit, the effective policy and the versions. A ledger records a run from
that one object, so what it records was read together, and in the one mode that
was authorized: a pin for a plan admits no execution.

Nothing of the task has been read at that point: no context is loaded and no
model is chosen. Which models may receive the run's data is then
`RunConfiguration.eligibility(sensitivity, use_mode)`, decided by policy alone;
price, quota and quality are for routing, which chooses among the eligible models
and nowhere else. `RunConfiguration.exclusion(model, ...)` asks the same question
about one model and is asked again before every fallback.

### Credentials

A credential reference is resolved when it is used, by
`config.credentials.resolve`, and its value is not stored, logged or put in a
message. `env:` and `file:` are built in. A credential file is its owner's alone:
a regular file of the router's user or root, without access for group or others.
Its path may lead through symbolic links, as mounted secrets do; the file it
ends at is opened once, and that is what is judged and read.
`vault:` and `keyring:` need a store the installation provides. `native:` cannot
be resolved by design. `agent-router config check --readiness` reports what the
machine lacks: a reference that does not resolve, a login's home that is missing
or somebody else's. Whether the vendor's client is signed in there is the
adapter's question (TCD-64).

### Commands

```sh
agent-router config check [--dir DIR] [--readiness]
agent-router config project PROJECT [--workspace PATH] [--mode plan|execute] \
    [--sensitivity internal] [--use-mode personal_interactive]
```

`check` loads the directory as the router would and records nothing. `project`
shows what a run in a workspace would be pinned to: the commit, the versions, the
effective policy and who may receive data of the given sensitivity.

## Local bindings

| Binding | Purpose | Notes |
| --- | --- | --- |
| `identities` | Maps a presented credential, or the local process, to a principal and tenant | One credential, one principal |
| `projects[].workspaces` | Canonical absolute path of each repository of a project | The repository that really contains a request's working directory, links resolved, must be one of them |
| `endpoints` | MCP servers the router and its child runtimes may reach: stdio command or HTTP URL, and the tool profiles that get each one (`router`, `planner`, `reviewer`, `worker`) | One credential per endpoint, never an identity credential; behind GridCTL one gateway instance per tool surface (ADR 0007) |
| `accounts` | Native runtime logins (`native:<name>`) and their home | The login stays inside the runtime. A subscription model of the registry is eligible only where its account is bound here for the same runtime and tenant |
| `state_dir` | Ledger database and artifacts | Private to the principal |

Secrets never appear in any of these documents. A credential is a reference:
`env:NAME`, `file:/path`, `vault:path#key`, `keyring:name` or `native:account`. A
value that is not a reference does not validate.

## Data flows

```mermaid
flowchart TB
  REQ["Request<br/>(untrusted text)"] --> AUTH["1 Bind principal<br/>2 Authorize project, mode, workspace"]
  AUTH --> POL["3 Effective policy<br/>(trusted ∩ project)"]
  POL --> ELIG["4 Data eligibility<br/>which models may see what"]
  ELIG --> CTX["5 Context assembly<br/>authorized reads, provenance, redaction, token budget"]
  CTX --> CLS["6 Classifier<br/>eligible model only"]
  CLS --> RISK["7 Effective risk<br/>floors, never below the claim"]
  RISK --> PLAN["8 Plan + routing<br/>validated DAG, budget reserved"]
  PLAN --> EXE["9 Workers<br/>worktree, role tools, native login"]
  EXE --> DIFF["10 Final diff<br/>base, head, digest"]
  DIFF --> RERISK["11 Risk reassessed on the diff"]
  RERISK --> EV["12 Local checks, then run branch pushed for CI checks<br/>GateEvidence"]
  EV --> RV["13 Independent review<br/>ReviewOpinion in a ReviewResult"]
  RV --> GATE["14 Gate (policy, pinned configuration, registry)"]
  GATE --> OUT["15 Merge request + evidence<br/>or named blockers with the patch"]
```

What crosses which boundary:

| Data | Goes to | Condition |
| --- | --- | --- |
| Request text, Jira issue, OpenViking resources, repository excerpts | A model provider | Only models that eligibility lists for this sensitivity and tenant |
| The working tree | A child runtime on the same host | As a worktree or read-only snapshot of the pinned revision |
| The unreviewed patch | The project's git host and CI, as a run branch | Only when a required check is a CI job, after the local checks passed; no deployment job and no protected variable for that branch |
| Credentials | Nobody | Children use their native login; MCP tokens stay in the gateway or the binding |
| Implementer rationale | The reviewer | Not in the first round |
| Trusted policy, bindings, other runs' artifacts | No model, no child | Never |
| Run identity, usage, routing reasons | Telemetry | Without prompts, secrets or customer content (TCD-73) |

## Artifact provenance and retention

* Every artifact reference carries its run ID, kind, SHA-256 digest, size, and for
  diffs and infrastructure plans the base and head revisions.
* Artifacts are stored by digest under the state directory and are readable only by
  the owning principal's router.
* Terminal results and artifacts are retained for a configured period (default 7
  days). Afterwards the result is gone (`result_expired`); the run record and its
  idempotency key remain as a tombstone so a late duplicate cannot start new work.
* Logs are bounded per agent run and redacted before storage.

## Supported auth and use modes

See [ADR 0007](adr/0007-compatibility-pins.md) for the rules and
[use-modes.md](use-modes.md) for what was read from each provider, with dated
sources. In short: a personal subscription login is used only inside its vendor's
CLI for delegation the user triggered; API keys come from a secret store; nothing
is enabled until its use mode was verified against the provider's current terms
and recorded with a dated source in the registry.

## Role profiles

A tool profile (`planner`, `reviewer`, `worker`) says what the child runtimes of
a role may be given. It has three layers, like the rest of the policy:

* the trusted policy sets each profile's ceiling as a part of
  `allowed_capabilities` (`profiles`); a profile it does not list may be given
  all of them;
* a project policy narrows a profile for its own project and adds nothing, so two
  projects on one machine can give their reviewers different reach;
* local bindings say which endpoints serve a profile on this machine
  (`endpoints[].profiles`), with their credentials.

`EffectivePolicy.profiles` states all three profiles for a run;
`capabilities_of(profile)` is what an adapter or the tool layer asks (TCD-64,
TCD-66), of the run as it was refreshed for the dispatch: a capability the
operator has taken from a profile since is gone for running runs too. Which
profile a role runs under is fixed by the contracts (`PROFILE_FOR_ROLE`); a
classifier has none and is given no tools. How a capability becomes the tools of
an endpoint is TCD-66's.

## Qualification

A registry entry states, per role, up to which risk the model is qualified
(`max_risk`), for which kinds of work (`task_classes`, none meaning all) and on
what evidence. That is the definition of strength the router uses:

* a dispatch needs a model qualified for the role up to the risk known at that
  moment (`gate.dispatch_blocker`);
* the review that counts comes from a model qualified as a reviewer up to the
  run's final risk, so the weakest acceptable reviewer of each risk level is what
  the operator wrote into `qualifications`;
* a qualification limited to task classes counts only for work whose class is
  known and listed (`ModelEntry.qualified(role, risk, task_class)`). Nothing
  names the class of a run yet (ADR 0009), so a limited qualification qualifies
  nobody until router code does: write an unlimited one for a model that may
  take any work of its role.

`tier` orders the qualified models of a role for routing (TCD-68). It decides
nothing by itself.
