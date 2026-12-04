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
* [Contracts](docs/contracts.md)

## Layout

```
src/agent_router/contracts/   models, lifecycle and gate reference, harness
schemas/v1/                   generated JSON Schemas (committed)
fixtures/v1/valid|invalid/    example documents per contract
fixtures/v1/journeys/         whole runs: documents that must agree with each other
fixtures/v1/gate/             one trusted input or record changed, and the blocker it causes
fixtures/v1/scenarios/        lifecycle scenarios run against a ledger
docs/                         architecture, ADRs, threat model
```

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
  sh -c 'pip install -q -e ".[dev]" && pytest -q && agent-router contracts check'
```

After changing a model, regenerate the schemas with `agent-router contracts export`;
CI fails when they are out of date.
