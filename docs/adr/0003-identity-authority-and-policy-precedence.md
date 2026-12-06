# ADR 0003: Identity is bound, authority is layered, models decide neither

Status: accepted (TCD-62); amended by [ADR 0024](0024-a-run-without-project-documents.md): a request may name no project, and a directory in no repository may be the default project's workspace

## Context

A request arrives from a language model acting for a person, usually through a
gateway. Everything in the request body is text a model wrote and may have been
influenced by a ticket or a file. The pinned GridCTL release does not forward the
caller's identity to a downstream server, and its client labels are self-declared
(ADR 0007).

## Decision

### Who the caller is

The router never reads identity from a request. A principal and tenant come from an
**identity binding** in the machine-local bindings:

* **stdio (direct MCP):** the process is started by the user; the binding without a
  credential names that principal (`auth: local_process`).
* **HTTP (gateway or direct):** the caller presents a credential; the binding that
  references that credential names the principal (`auth: credential_binding`). One
  credential maps to one principal. Behind GridCTL this is the static credential the
  gateway is configured with for the `agent-router` server, so one gateway stack and
  one router process serve one principal. Sharing a gateway between principals
  requires gateway OAuth with a verified identity claim and a router that validates
  the token itself (`auth: oauth`); until that is built and tested the router refuses
  that mode.

`TaskRequest` is a closed schema. A body that contains `principal`, `tenant`,
`parent_run_id`, `approved`, `risk`, `policy` or a model choice does not validate.

### What the caller may do

Three layers, strictest first:

1. **Trusted policy** (operator-owned, per tenant): which principals may select which
   projects, and for each such grant which Jira projects and OpenViking roots its
   context may come from; allowed modes, manufacturers, serving providers,
   capabilities, data sensitivity, budgets, delegation limits, risk floors, and from
   which risk level review and human approval are required. It is the ceiling.
2. **Project configuration and policy** (repository-owned): may only narrow the
   ceiling. Allow-lists intersect, budgets and sensitivity only go down, review
   thresholds only move earlier, risk floors are only added, and the context sources
   a project names must lie inside its grant. A project that asks for more is
   **rejected**, not clamped (`effective_policy`), so an unsafe configuration is
   noticed. An explicitly empty capability list is a valid narrowing (a text-only
   project); an empty list of modes, manufacturers or providers is an error, because
   nothing could run. Delegation limits are not a project setting.
3. **Request**: selects one authorized project and may lower the budget.

Manufacturer and provider are separate ceilings: who made a model decides review
independence (ADR 0005), who serves it decides where the data goes. Two projects
that share MCP credentials still read only their own Jira projects and OpenViking
roots, because the router checks every context source against the grant
(`source_allowed`), whatever the credential could reach.

The project named in a request selects one of the caller's bindings; an ungranted or
unknown project gives the same `project_not_authorized`. Amended by
[ADR 0024](0024-a-run-without-project-documents.md): a request that names none gets
the project that binds its workspace, or the trusted policy's default project; one
that names a project granted to nobody here gets the default project only in a
checkout whose own documents name that project.

### Which workspace

The request's working directory is a string. The router does not compare strings:
it asks a trusted resolver (the file system, through git) for the top level of the
repository that really contains that directory, with symbolic links resolved. That
top level must be exactly a workspace bound to the project, or lie below a
directory the project is bound by ([ADR 0019](0019-a-project-the-operator-holds.md),
which adds the conditions for that). A link that leads out of the workspace, a
different repository nested inside an exactly bound one and a directory in no
repository all answer `workspace_not_authorized`. Amended by
[ADR 0024](0024-a-run-without-project-documents.md): where the trusted policy
names a default project, a checkout no project binds and a directory in no
repository may be its workspace, under the conditions that ADR gives.

The resolved root and its base revision are pinned in the run identity. Every
worktree and snapshot of the run is created from that pinned revision; the path in
the request is never consulted again.

### Order of checks before any model sees content

1. Authenticate the caller (binding).
2. Authorize project, mode and workspace (trusted policy, bindings).
3. Compute the effective policy and record its versions with the run.
4. Decide data eligibility: which registry models may receive context of this
   sensitivity and tenant, given the allowed manufacturers and providers.
5. Only then assemble context and call a classifier chosen among eligible models.

Every text a model receives is a context item: the request's own text is one
(source `user`), with a sensitivity, a digest and a token count like a ticket or a
file. A context has no other place for text, so nothing reaches a model outside the
eligibility decision.

Classification can never authorize a disclosure after the fact. The same eligibility
check repeats on every dispatch, retry, fallback and escalation.

### What models may decide

Nothing authoritative. Model output is a claim: a risk claim, a proposed plan, a
review verdict. Authoritative fields carry `decided_by: policy`, the schemas accept no
other value. The effective risk is the highest of three things: the model's own
claim, every matching policy floor, and `high` when the classification is missing or
highly uncertain. Uncertainty raises the minimum; it never lowers a critical claim.

### Lineage and recursion

A child runtime never holds a submitter identity. Three independent controls:

* Its per-run MCP configuration has no router entry.
* It runs with a router-issued lineage token and without the submitter credential;
  the bindings, credentials and state directory are outside its filesystem boundary
  (ADR 0006). A router started by a child therefore cannot bind a principal and
  refuses to serve.
* The task interface refuses every caller that carries a lineage token (depth above
  zero) and every caller it cannot bind, whatever the prompt says.

Limits on agent runs and budget per root run bound the damage should one of these
fail.

### Configuration precedence

`trusted policy > project policy > request`, as above. For operational settings:
command-line flag over environment over the router configuration file. Bindings and
trusted policy are read only from operator-owned paths outside any repository, so a
repository cannot supply them.

## Consequences

One router process per principal is the price of not trusting a gateway label. It
matches ADR 0001 and keeps per-user state, credentials and native logins apart.
