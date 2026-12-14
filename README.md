# agent-router

Risk-aware multi-provider agent router for interactive Claude Code and Codex sessions.

From a normal session, `autoroute <task>` hands a whole task to the cheapest qualified
agent runtime of the session's own manufacturer (another's only when it has none left),
has the result checked, has it reviewed by a model of another manufacturer when the task
was split among several writers or its risk asks for it, and returns a patch or merge
request with its evidence.
`autoroute plan <task>` returns classification, a proposed plan and a cost estimate
without changing anything. Ordinary prompts are not routed. The router never deploys.

## Status

Contracts and architecture (TCD-62), configuration (TCD-63), the runtime adapters
(TCD-64), tools and the gateway (TCD-66), context and risk (TCD-67), routing
(TCD-68), the supervisor and the run's workspaces (TCD-69), the client side with
the task interface (TCD-70), budgets and usage (TCD-73) and the evaluation (TCD-74).

A run returns what the calling session would have produced (ADR 0023): a patch the
gate accepted lands in the caller's working tree as uncommitted changes, and text its
read-only steps found is returned as the answer. A task the planner splits among several
writers gets each part's work and all of it reviewed by a model of another manufacturer,
and a task done in one step gets a review only from the risk the policy names
(`review_from`; `high` in the example, which a project may lower) (ADR 0022). Fixes a
review asks for are reviewed again (ADR 0018). Required local checks run in
the router's sandbox before each review, and the gate joins both (ADR 0020). A
required CI job has no evidence yet: such a project ends `blocked` with the patch
file and the missing evidence named. Nothing is pushed, and nothing deploys. The context is the request's
own words: a request that names a Jira issue is refused for now (ADR 0017). Models are
run by subscription: a model paid by use is refused until a client can be held to a
dispatch's token limits.

## Installing

On Linux, ask Claude Code or Codex on the machine to follow [install.md](install.md).
It installs the router for your user, sets up its configuration, the logins, the
`autoroute` command and the MCP entry, and covers upgrade, rollback and removal.

## Documentation

* [Architecture](docs/architecture.md), with diagrams
* [Decision records](docs/adr/README.md)
* [Threat model](docs/threat-model.md)
* [Configuration, bindings and data flows](docs/configuration.md)
* [Claude Code and Codex: the command, what is installed, what was proven](docs/clients.md)
* [Tools and MCP endpoints: rules, bindings, GridCTL stacks, the checks](docs/tools.md)
* [Evaluation: the corpus, asking a model, reports, qualification, regressions](docs/evaluation.md)
* [Auth and use modes by provider, with sources](docs/use-modes.md)
* [Contracts](docs/contracts.md)

## Layout

```
src/agent_router/contracts/   models, lifecycle and gate reference, harness
src/agent_router/config/      loading, reload, version log, pinning a run, credentials
src/agent_router/budget/      a run's account, the usage store
src/agent_router/telemetry/   metrics and reports from the usage log
src/agent_router/interface/   submit, status, result, cancel: the socket and the MCP front end
src/agent_router/client/      the activation hook, the client entries, the autoroute-client bundle
src/agent_router/intake/      context, redaction, classification, risk
src/agent_router/routing/     routes, plans, the schedule
src/agent_router/runtime/     Claude Code and Codex for one dispatch, the process supervisor, bubblewrap
src/agent_router/tools/       tool rules, endpoints, the broker, GridCTL
src/agent_router/ledger/      the supervisor, the run executor, workspaces, artifacts, the SQLite ledger
src/agent_router/evaluation/  the corpus, asking a model, reports, qualification
examples/                     a configuration directory and a project to start from
schemas/v1/                   generated JSON Schemas (committed)
fixtures/v1/valid|invalid/    example documents per contract
fixtures/v1/journeys/         whole runs: documents that must agree with each other
fixtures/v1/gate/             one trusted input or record changed, and the blocker it causes
fixtures/v1/scenarios/        lifecycle scenarios run against a ledger
docs/                         architecture, ADRs, threat model
```

## Trying the configuration

```sh
mkdir -m 700 -p ~/.config/agent-router ~/.local/state
install -m 600 examples/config/registry.yaml examples/config/trusted-policy.yaml ~/.config/agent-router/
install -m 600 examples/config/bindings.local.example.yaml ~/.config/agent-router/bindings.local.yaml
agent-router config check              # after setting the paths in bindings.local.yaml
agent-router config project example --workspace ~/src/example
agent-router usage report              # what the runs of this installation used (ADR 0010)
```

The directory and its files must be yours alone to write; a symbolic link in place
of a file is refused. The router makes its state directory (`state_dir` in the
bindings) and nothing above it. `examples/project/.agent-router/` is what a
repository commits to opt in, and `examples/project/.ai-rulez/` what it adds for
the `autoroute` command in Claude Code and Codex ([docs/clients.md](docs/clients.md)).
A machine can instead route anywhere by naming a default project in the trusted
policy: a directory or checkout with no project documents and no binding then
runs under the trusted policy as it is
([ADR 0024](docs/adr/0024-a-run-without-project-documents.md)). Binding every
repository below a directory to an operator's project
([ADR 0019](docs/adr/0019-a-project-the-operator-holds.md)) is deprecated.

## Running a task

```sh
agent-router task submit --cwd ~/src/example -- 'autoroute fix the typo in docs/README.md'
agent-router task status <run>
agent-router task result <run>
```

The first request starts the installation's supervisor (`agent-router supervise`),
which ends after 15 minutes with nothing to do. Its log is `supervisor.log` beside
its socket. Claude Code children run inside bubblewrap (`/usr/bin/bwrap`), and
where it cannot make a box they are not run. No program the repository configures
runs: git works for a run in a repository of its own in the state directory
([ADR 0017](docs/adr/0017-supervisor-workspaces-and-the-run-boundary.md)). Once the
gate accepts, the patch is written into the checkout's files, merged three ways with
the person's own changes, or not written at all; the index, `HEAD` and branches are
not touched, and no branch is made. Every patch is also kept as
`<state>/runs/<run>/<run>.patch`, also when the run is blocked after some of its work
was done or the patch does not merge
([ADR 0023](docs/adr/0023-what-a-run-returns.md)).

## Development

Python 3.12 or newer.

```sh
pip install -e ".[dev]"
ruff check . && ruff format --check . && mypy src && pytest -q
agent-router contracts check
```

Without a local Python environment:

```sh
docker run --rm -v "$PWD:/work" -w /work python:3.12-slim-bookworm \
  sh -c 'apt-get update -qq && apt-get install -y -qq --no-install-recommends git >/dev/null \
    && pip install -q -e ".[dev]" && pytest -q && agent-router contracts check'
```

The router reads project configuration through `git`, and the tests create
repositories, so `git` must be installed.

After changing a model, regenerate the schemas with `agent-router contracts export`;
CI fails when they are out of date.

## License

MIT, see [LICENSE](LICENSE).
