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

See [ADR 0007](adr/0007-compatibility-pins.md). In short: a personal subscription
login is used only inside its vendor's CLI for delegation the user triggered; API keys
come from a secret store; nothing is enabled until its use mode was verified against
the provider's current terms and recorded with a dated source in the registry.
