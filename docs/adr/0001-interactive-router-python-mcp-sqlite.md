# ADR 0001: An interactive, user-owned router: Python, MCP and a small CLI, SQLite state

Status: accepted (TCD-62)

## Context

A person working in Claude Code or Codex wants to hand a whole task to the cheapest
qualified agent runtime and get a patch and evidence back in the same session. The
router must work behind the existing GridCTL gateway, directly over MCP, and without
Herdr or the autonomous pool of TCD-22. It runs first on one gateway host for a few
users.

## Decision

**One supervisor per principal, not a service fleet.** The router is a single Python
process, the supervisor, that serves one authenticated principal (see ADR 0003). It
is the only process that opens that principal's database, and it supervises child
runtimes as subprocesses with bounded parallelism. There is no queue, broker or
distributed scheduler; several users mean several small supervisors with separate
state.

**Who owns a live run.** The supervisor does, never a client session:

* It holds an exclusive lock on the state directory from start to exit. A second
  router process for the same principal cannot take the lock and does not open the
  database.
* Behind the gateway, the supervisor is the HTTP server the gateway connects to.
* Over direct stdio, the process a client starts is a front end only. It forwards
  the four task tools to the supervisor through a Unix socket of its
  installation, and starts the supervisor in its own session when none answers. Two
  native sessions, a reconnect and a restarted client therefore reach the same
  supervisor, and closing a session does not end a run.
* The socket accepts only the owning user and lies in a directory of that user
  alone which no child runtime can reach (ADR 0006). Where that is: ADR 0011,
  which moved it out of the state directory.
* The supervisor exits after a configured idle period with no unfinished run.

**Who may recover.** Only a process that has just taken the lock, once, before it
serves anything (`LedgerStore.open`, then `Ledger.recover`). The lock is free only
when the previous supervisor is gone, so "interrupted" is a fact and not a guess.
The new supervisor first terminates the child process groups the old one recorded,
then reconciles (ADR 0004).

*Amended by TCD-107, 2026-12-12.* Still only the lock's holder recovers, run by
run (`Ledger.recover_run`). What a failing store does not let it end at its
start, or later, it ends while it serves, as it still holds the lock (ADR 0029).

**Language: Python 3.12 or newer.** The sibling project `tcd-agent` already wraps both
native CLIs in Python, Pydantic gives schemas and validation from one definition, and
the official MCP SDK is available. Nothing in the workload is CPU-bound in the router:
it waits for subprocesses and MCP calls.

**Interface: a standard MCP server plus a troubleshooting CLI.** Four tools
(`task_submit`, `task_status`, `task_result`, `task_cancel`, ADR 0004) served over
stdio and Streamable HTTP by the official MCP Python SDK (`mcp`, 2.x). The CLI
(`agent-router`) calls the same code paths for troubleshooting; it is not a second
way around policy.

**State: SQLite in WAL mode, one database per principal** under the bound state
directory, plus an artifact directory addressed by content digest. SQLite gives
atomic transitions for idempotency, budget reservation and cancellation races
without another moving part. A single writer process per database is exactly the
deployment model, and the lock above enforces it.

**Contracts are Pydantic models; JSON Schemas are generated and committed.** Other
components (the client bundle, GridCTL pin files, later non-Python consumers)
validate against `schemas/v1`. Fixtures and lifecycle scenarios are the executable
definition of behaviour (`agent-router contracts check`).

## Consequences

* No horizontal scaling. If the router is ever reused by `tcd-agent`, that project
  brings its own scheduler (Temporal) and uses the contracts and adapters as a
  library; this ADR does not have to change for that.
* A supervisor restart interrupts running child runtimes. Recovery marks them
  interrupted and never re-dispatches silently (ADR 0004).
* The stdio path has two processes where a naive server has one. Without that, the
  run would belong to whichever client session happened to start it.
* Blocking work must stay out of the event loop: subprocesses and git run through
  asyncio subprocess APIs.

## Rejected

* **Go or TypeScript.** A single static binary would simplify packaging, but both
  would duplicate the adapter knowledge already in Python and need a second schema
  toolchain.
* **PostgreSQL or Temporal.** Right for an unattended pool, wrong for a personal
  tool that must install on a clean host with no services.
* **A shared multi-tenant daemon.** It would need its own authentication of callers
  behind a gateway that does not forward caller identity (ADR 0003, ADR 0007).
