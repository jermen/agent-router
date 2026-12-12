# The clients the router runs

A dispatch of a run is one vendor client started for one step: Claude Code
(`claude -p`) or Codex (`codex exec`), on the login or the key its registry
entry names. [ADR 0014](adr/0014-native-runtime-adapters.md) is the decision
record: what each client is started with, why, and what was checked. This page
is the operator's side: what a machine needs, and how to see that it has it.

## What a machine needs

* **The client, bound by its whole path.** `LocalBindings.runtimes` names one
  program for each adapter, and nothing is looked up on a `PATH`:

  ```yaml
  runtimes:
  - runtime_adapter: claude-code
    program: /home/bob/.local/share/claude/versions/2.1.336
  - runtime_adapter: codex
    program: /opt/codex/0.173.0/bin/codex
  ```

  Name the release itself, not a link that an update moves
  (`readlink -f "$(command -v codex)"`). An update is then a change of the
  bindings, made after `runtime check` passed with the new program.
  `fixtures/v1/valid/LocalBindings/laptop-with-clients.yaml` is a whole
  example.
* **A login for children, in a home of its own.** A subscription model runs
  on the account the bindings bind under the name, adapter, tenant and
  credential its registry entry names (`accounts`), and the client is told
  that account's `home` (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`). Sign in there once
  with the client itself:

  ```sh
  CLAUDE_CONFIG_DIR=~/.local/share/agent-router/logins/claude claude auth login
  CODEX_HOME=~/.local/share/agent-router/logins/codex codex login
  ```

  Then name the account the home is signed in to, as the client says it
  (`claude auth status --json`; for Codex the address of the ChatGPT account),
  and, if you want to hold the login to one, its organization (`orgId`) or
  ChatGPT workspace:

  ```yaml
  accounts:
  - name: bob-claude
    runtime_adapter: claude-code
    tenant: acme
    credential: native:bob-claude
    home: /home/bob/.local/share/agent-router/logins/claude
    identity:
      email: bob@example.com
  ```

  Before each run the client is asked whom the home is signed in as. A run
  whose home is signed out fails with `auth_failed`, one signed in by a key or
  as another account with `policy_denied`, one whose client does not say how
  or as whom it is signed in with `runtime_missing` (a client to repair, not a
  login to change), and a binding without `identity` is used by no run. The
  address is compared with the case of ASCII letters aside and every other
  character exactly. Without `organization` the address is admitted in any
  organization or workspace its account works in. Codex is asked through its
  app server, which needs the network for a ChatGPT login. Nothing of the home is loaded into a run but
  the login. A Codex home that holds an `AGENTS.md` is refused, since every run
  of it would get those instructions; the everyday home of a person usually
  has one.
* **A key, for a model that is paid by key.** It is resolved from its
  reference for each dispatch and given to that one process; see
  [configuration.md](configuration.md), "Credentials". A key shorter than 8
  characters is not given: it could not be taken out of what the client says.
* **A proxy without a password, or none.** The proxy variables of the router's
  environment are passed on to a child, unless one names a user or password:
  then no client is started.
* **For Codex, a sandbox that starts.** Codex runs a model's commands in
  bubblewrap on Linux, and a run is started only after one command was seen to
  run in it under the run's own permission profile. Where bubblewrap cannot
  start for the router's user (no `bwrap` the kernel and AppArmor let create
  namespaces; on Ubuntu the `bubblewrap` package brings a profile that does),
  Codex models are not ready and their runs fail with `runtime_missing`.
* **Linux.** The supervisor that ends every process of a run needs `prctl`
  and `/proc`.

## Checking a machine

```sh
agent-router runtime check [--dir DIR] [--model ID ...]
```

asks each model the configuration can use here whether a run of it could
start now, without asking a model: the client's version, whether its help has
every option a run is started with, whether it is signed in in the login's
home as the account its binding admits, and for Codex the sandbox and what a
model would be shown, each as a reader and as a writer. One line per
model, every problem on standard error as `FAIL <model>: <why>`, and exit
status 1 when any model is not ready. A model that is disabled, not usable
here (`config check` says why) or of an adapter that starts no client is
listed and not asked.

`config check --readiness` is the question about files (credentials, login
homes); `runtime check` is the question about the clients.

## What a run is

* The task reaches the client on its standard input and is never on a command
  line. The client is started from an argument vector, by path, under a
  supervisor, with an environment built from nothing: a fixed `PATH`, a home
  inside the run's private directory, the login's home or the key, and
  `AGENT_ROUTER_CHILD=1`, which keeps the router's hook and tools from
  starting a run from inside one.
* Before anything is started the dispatch asks the eligibility rules again: a
  model that may not have data of the task's sensitivity in the run's use
  mode, is not qualified for the work, or would take over without a
  registered step and the person's consent is not started, and the run fails
  with `policy_denied`.
* A reader can read the working directory; a writer can also change it.
  A Claude Code child has no shell; a Codex child has one, in its sandbox,
  which sees the system's programs, the working directory and the client's own
  files and nothing else (not the login, not the network).
* A Codex run has a catalog of models of its own, the client's bundled one
  without the sub-agents and experimental tools a model's entry would give
  (`gpt-6.2-astra`'s gives both), and starts only after the client said, with
  the run's settings, that its model would be shown the run's tools and no
  others. Otherwise the run fails with `policy_denied`.
* A run whose agents read your own sources (your gateway, OpenViking; see
  [tools](tools.md), section 7) gives the client one MCP server, `tools`: a
  relay to the run's broker, started by the client (Codex outside its
  model's sandbox, Claude Code inside the router's box, which is shown the
  relay's directory and its Python read-only). Such a Claude Code run starts
  without `--safe-mode`, which would start no MCP server at all; its first
  event must list no skill and no command, or the run fails with
  `policy_denied`. It is given `ToolSearch` too, and loads a tool's definition
  when its model searches for it: without it the client sends every
  definition with every request, which can be hundreds of kilobytes. Its first
  event must name `ToolSearch` (ADR 0029). Codex loads them so by itself.
* What a client is handed for its tools before it reads anything (Claude
  Code: each tool's name, Codex: one line for the server) is counted in the
  dispatch's size with its question or prompt, every byte a token. A model
  whose window leaves less than that to read is passed over before anything
  is held for it or started (ADR 0029).
* A run ends when every process it started has ended: at its end, at its
  timeout or when it is cancelled. What it was given (its prompt, its
  configuration, its homes) is removed then.
* A run succeeds only when the client ended by itself with status 0 and all it
  wrote could be read. The files it says it changed are handed on of a run
  that succeeded.
* A run answered by another model than the one asked for fails with
  `model_mismatch` and its answer is not used. Other failures come back in
  the router's words (`auth_failed`, `quota_exhausted`, `rate_limited`,
  `interrupted`, `timeout`, `cancelled`, `malformed_output`,
  `runtime_missing`, `internal`), with the client's sentence where it said one.

## The live tests

`tests/test_runtime_live.py` runs the real programs offline, against stand-ins
for their APIs on a loopback port, with homes and keys of its own:

```sh
AGENT_ROUTER_LIVE_CLAUDE=/path/to/claude AGENT_ROUTER_LIVE_CODEX=/path/to/codex \
    pytest tests/test_runtime_live.py
```

Run them with the network off, against the program a binding is to name. No
login is read and no model is asked. Where the Codex sandbox cannot start, the
test of that refusal runs and the tests that need a run are skipped.
