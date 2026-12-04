# ADR 0002: Three components, and one owner for every generated file

Status: accepted (TCD-62)

## Context

Three tools can write into the same client configuration: ai-rulez generates
instructions and skills, GridCTL links clients to its gateway, and a bootstrap could
add MCP entries. If two of them own the same file or key, an update of one silently
undoes the other.

## Decision

Responsibilities do not overlap:

| Component | Owns | Does not do |
| --- | --- | --- |
| **ai-rulez** `autoroute-client` bundle | Distribution of the opt-in command/skill text for Claude Code and Codex | Per-prompt routing, plan/execute decisions, tenant authorization, MCP server entries |
| **GridCTL** (existing gateway) | Exposing the router as a downstream MCP server; one separately authenticated tool surface per child role (ADR 0007) | Classification, planning, budgets, run ownership |
| **Agent Router** | Identity binding, context, classification, planning, scheduling, budgets, execution, review, evidence | Deployment; installing client instructions |

### Owner of every configuration artifact

Exactly one writer per file or key. A writer never edits keys it does not own and
preserves every other key and value of a shared document. It does not promise to
preserve bytes: the pinned `gridctl link` keeps unrelated values and rewrites the
file's formatting, and a guarantee the installers cannot keep is worth nothing.
Install, update and remove tests compare parsed values, not bytes.

| Artifact | Location (user scope; project scope mirrors it) | Single owner | Ticket |
| --- | --- | --- | --- |
| `autoroute` skill for Claude Code | `~/.claude/skills/autoroute/` | ai-rulez (bundle) | TCD-70 |
| `autoroute` skill for Codex | `~/.agents/skills/autoroute/` | ai-rulez (bundle) | TCD-70 |
| Prefix-activation hook entry | `hooks.UserPromptSubmit` element in `~/.claude/settings.json`, `~/.codex/hooks.json` | ai-rulez, from `[[hooks]]` of the project's or the person's own ai-rulez configuration (an include brings content only, ADR 0011); other hooks in those files belong to their installers | TCD-70 |
| Gateway entry in Claude Code | `gridctl` server in `~/.claude.json` | `gridctl link`, recorded in `~/.gridctl/project.lock.yaml` | TCD-66 |
| Gateway entry in Codex | `[mcp_servers.gridctl]` in `~/.codex/config.toml` | Operator, by hand: the pinned `gridctl link` has no Codex target (ADR 0007) | TCD-66 |
| Direct-MCP entry in the clients (alternative to the gateway) | `agent-router` server in a project's `.mcp.json`, `[mcp_servers.agent-router]` in its `.codex/config.toml` | `agent-router client install` | TCD-70 |
| The same entry for a person | `agent-router` server in `~/.claude.json`, `[mcp_servers.agent-router]` in `~/.codex/config.toml` | The client's own command; each client rewrites that file while it runs (ADR 0011) | TCD-70 |
| The copy of the bundle a project includes | `vendor/autoroute-client/` or another directory of its own | `agent-router client bundle` | TCD-70 |
| Router as a downstream server of the user's gateway | `mcp-servers[name=agent-router]` in the user's GridCTL stack file | Operator, from `agent-router gateway fragment`; checked with `agent-router gateway check --inbound` (ADR 0012) | TCD-66 |
| Tool surfaces for the router's own reads and for child roles | One GridCTL stack file per surface (`autoroute-context`, `autoroute-reviewer`, `autoroute-worker`), each with its own port and credential | Operator, from the skeleton `agent-router gateway stack` writes for the surface's profiles; checked with `agent-router gateway check` and, running, with `agent-router tools check` (ADR 0012) | TCD-66 |
| Per-run MCP and settings for a child runtime | Files inside the run's private directory under the state directory | Router, created per run and deleted with it | TCD-64, TCD-66 |
| Model registry, trusted policy | `registry.yaml`, `trusted-policy.yaml` in the router configuration directory | Operator (configuration management) | TCD-63 |
| Local bindings | `bindings.local.yaml` in the router configuration directory | Operator of that machine | TCD-63, TCD-75 |
| Project configuration and policy | `.agent-router/project.yaml`, `.agent-router/policy.yaml` in the repository | Repository maintainers | TCD-63 |
| Run state and artifacts | State directory from the bindings | Router | TCD-69 |

Consequences of the table:

* ai-rulez never writes an MCP server entry. At user scope it cannot, and at
  project scope the bundle does not declare one. This is why the direct-MCP entry
  has its own installer, and why a person's own client file gets it from the
  client's command.
* `agent-router client install` writes only its own named entry and never
  touches a `gridctl` entry, whoever wrote it. Install, update and remove are idempotent,
  detect drift of the owned entry and leave everything else unchanged.
* The gateway path needs no client entry at all beyond the existing `gridctl`
  one: the router is reached through it.
* A child runtime never receives the parent's home directory configuration. Its
  MCP surface is the per-run file the router wrote, which contains no router tool.

ai-rulez profiles select which generated content is installed. They are not a
runtime switch between plan and execute and not an authorization mechanism.

## Consequences

The bundle is useless without one of the two MCP paths. The skill therefore tells
the model to report a blocker when no router tool is reachable, and never to carry
out the task itself as a substitute.
