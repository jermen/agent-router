# Architecture decision records

| ADR | Decision |
| --- | --- |
| [0001](0001-interactive-router-python-mcp-sqlite.md) | One supervisor per principal owns live runs and recovery; Python, MCP plus a small CLI, SQLite state; no worker pool |
| [0002](0002-component-boundaries-and-file-owners.md) | ai-rulez distributes client text, GridCTL exposes, the router decides; one owner per generated file |
| [0003](0003-identity-authority-and-policy-precedence.md) | Identity from a credential binding; trusted policy is the ceiling for models, providers and context sources, projects only narrow; resolved workspaces; models decide nothing |
| [0004](0004-asynchronous-run-lifecycle.md) | Submit, status, result, cancel; one result type; idempotency, immutable mode, races, the two external actions, retention, recovery |
| [0005](0005-untrusted-output-evidence-and-review.md) | Model output is a claim wrapped by a router record; evidence and review are bound to an exact revision; the gate and its trusted inputs; checks in CI |
| [0006](0006-isolation-beyond-worktrees.md) | Worktrees isolate edits; process, filesystem, tool and credential controls isolate the agent |
| [0007](0007-compatibility-pins.md) | Pinned versions of GridCTL, ai-rulez and the native clients, what the design assumes of them; role isolation by separate gateway instances; use modes and paid fallback |
| [0008](0008-remaining-implementation-choices.md) | Choices left to later tickets, their owners and constraints; contract evolution |
| [0009](0009-configuration-loading-versions-and-reload.md) | Operator documents from files the operator owns, project documents from the pinned commit; a version names one content; all-or-nothing reload; pinning order; eligibility by policy alone; credentials resolved at use |
| [0010](0010-budgets-usage-log-and-reports.md) | One spending account per run with a hold before every dispatch; unreported usage keeps its hold; an exhausted budget blocks paid work and relaxes no control; a usage log whose events cannot hold text; metrics, reports and a per-ticket summary from it; scope by tenant and project |
| [0012](0012-tools-endpoints-and-the-gateway.md) | The operator classifies tools by rules of the trusted policy and an unclassified tool is given to nobody; an endpoint that serves more than a profile may have is not used; one decision for calls through the router and for a native client's own; answers are data, every call is recorded without its content; the router in a person's own gateway is that gateway's account |
| [0013](0013-evaluation-corpus-thresholds-and-qualification.md) | A corpus pinned by content; answers judged by reading them, never by a model; thresholds written first and named by every observation; a share is an interval and a small sample decides nothing; an evaluated role is held by evidence alone, proposed to a person and installed by nobody; regressions of a model and of the router's own behaviours |
| [0011](0011-explicit-activation-and-the-client-side.md) | A hook program, not a model, decides that a prompt asks for routing and submits it; a session's tools follow a run and do not start one, and the router authenticates an account, not a person; one interface behind the MCP tools, the command line and the hook, over the supervisor's socket; one writer per client entry |
