# agent-router

Risk-aware multi-provider agent router for interactive Claude Code and Codex sessions.

From a normal session, `autoroute <task>` hands a whole task to the cheapest qualified
agent runtime, has the result checked and independently reviewed by a model of another
manufacturer, and returns a patch or merge request with its evidence.
`autoroute plan <task>` returns classification, a proposed plan and a cost estimate
without changing anything. Ordinary prompts are not routed. The router never deploys.

## Status

Contracts and architecture (TCD-62). No runtime yet: this repository currently holds
the versioned contracts, their fixtures, and the reference models of the run
lifecycle and of the gate that the following tickets implement against.

## Documentation

* [Architecture](docs/architecture.md), with diagrams
* [Decision records](docs/adr/README.md)
* [Threat model](docs/threat-model.md)
* [Configuration, bindings and data flows](docs/configuration.md)
* [Auth and use modes by provider, with sources](docs/use-modes.md)
* [Contracts](docs/contracts.md)

## Layout

```
src/agent_router/contracts/   models, lifecycle and gate reference, harness
src/agent_router/config/      loading, reload, version log, pinning a run, credentials
examples/                     a configuration directory and a project definition to start from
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
repository commits to opt in.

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
