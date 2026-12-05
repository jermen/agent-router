# ADR 0006: A worktree isolates edits; four other controls isolate the agent

Status: accepted (TCD-62). Implemented by TCD-64, TCD-66, TCD-69.

## Context

Parallel workers must not overwrite each other or the user's uncommitted work, and an
agent steered by a hostile ticket must not reach credentials, other runs or the
network at large. A git worktree solves only the first problem.

## Decision

Five separate controls, each with its own owner and its own test:

| Boundary | Control | Owner |
| --- | --- | --- |
| Source edits | One git worktree per writing agent run, created from the run's pinned base revision on a run branch. The user's checkout is never reset, cleaned or force-pushed. Reviewers and investigators get a read-only snapshot of the exact revision. | TCD-69 |
| Process | Child runtime in its own process group and session, started from an argument vector (no shell), with a timeout and bounded output. Cancellation kills the group. | TCD-64 |
| Filesystem | The child sees its worktree or snapshot, a private per-run home with the projected runtime configuration, and nothing else of the user's: no bindings, no state directory, no other run's artifacts, no unrelated credentials. | TCD-69 |
| Network and tools | The child reaches only the MCP endpoints bound to its role's tool profile, each behind its own credential (ADR 0007). Tools are classified by side effect; reviewers and planners get read-only profiles, workers get repository-scoped write tools and no deployment tool, a classifier gets no tools, unclassified writes are denied. | TCD-66 |
| Credentials | The native login is provided through the supported account binding of that runtime. Its token is never read, copied to another endpoint or put in a prompt. No production or deployment credential is ever bound to a run. | TCD-63, TCD-64 |

Rules that follow:

* Native permission-bypass flags (`--dangerously-skip-permissions`,
  `--dangerously-bypass-approvals-and-sandbox`) are never used. Each runtime's own
  sandbox and permission mode is set to the narrowest one that fits the role.
* A plan's `write_scope` is repository-relative and checked again against the actual
  diff; a change outside the declared scope, a symlink that leaves the worktree or a
  path with traversal fails the agent run.
* Integration happens on a dedicated run branch. Any change after review, including
  conflict resolution, produces a new head revision and therefore invalidates
  evidence and review (ADR 0005).
* The run branch is pushed under a reserved prefix (`autoroute/`) when a required
  check runs in CI, before any review. What the pipeline may do for such a branch is
  the project's to restrict: no deployment job and no protected variable on it
  (ADR 0005, threat T26).
* Only immutable artifacts and declared dependencies pass between agent runs.

The mechanism for the filesystem boundary (the runtime's own sandbox, bubblewrap, a
container) is chosen in TCD-69 after testing what both native CLIs tolerate. The
requirement is fixed here: tests must show a child cannot read the bindings, another
run's artifacts or the parent's client configuration. TCD-69 chose bubblewrap around
Claude Code and Codex's own checked permission profile (ADR 0017);
`tests/test_sandbox.py` shows what a boxed child can and cannot see.

## Consequences

Starting a child costs more than `subprocess.run` in the user's home. That cost is
the difference between "edits are separated" and "the agent is contained".
