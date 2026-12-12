# ADR 0014: Native runtime adapters

Status: accepted (TCD-64). Amended by ADR 0026 (TCD-97): a dispatch given
tools gets one MCP server, the relay to the run's broker, which a subscription
run is given beside its login too; a Claude Code run with it starts without
`--safe-mode`, which starts no MCP server, and its first event must list no
skill or command. Amended by ADR 0029 (TCD-106): a Claude Code run given the
run's tools has `ToolSearch` and `ENABLE_TOOL_SEARCH=true`, and its first
event must name `ToolSearch`.

## Context

A dispatch is one model doing one step of a run: a review, a plan, a change.
ADR 0006 put each child in a process of its own with a timeout, bounded output
and no inherited credentials; ADR 0007 pinned the clients and said that their
flags are checked per installed version; ADR 0009 bound each native login to a
home of its own; ADR 0012 decided which tools a child gets and that a client
that cannot be read back gets no credentialed endpoint. This record is how a
dispatch reaches Claude Code and Codex, the two clients the router starts.

Six facts decide most of it. Each was seen with the installed clients, offline
against a stand-in for their API (see "What was checked, and against what").

* **Left alone, both clients load what they find.** Claude Code reads hooks,
  memory files, skills, agents, MCP servers and permission settings from the
  login's home and from the project; a home that sets `bypassPermissions` gives
  a run that mode. Codex reads its user configuration, the project's rules and
  `AGENTS.md`.
* **Neither client ends what its tools started.** A tool's shell runs in a
  session of its own, Codex's sandbox in another, and anything started with
  `setsid` in yet another. A signal to the client (`SIGINT`, `SIGTERM`,
  `SIGHUP`) or a kill of its process group ends the client and leaves those
  running, reparented to PID 1.
* **Codex's sandbox on Linux is bubblewrap and nothing else, and one that
  cannot start fails no run.** The model is told that its command failed, the
  stream has no item for the command, and the run ends `turn.completed` with
  exit status 0. On the reference host bubblewrap cannot start as installed
  (no `/usr/bin/bwrap`, unprivileged user namespaces restricted by AppArmor).
* **A Codex command inherits the client's environment**: the key variable and
  `CODEX_HOME` were in the environment of a model's command.
* **What a Codex model is shown depends on the client's catalog of models.**
  The bundled entry of `gpt-6.2-astra` gives the model sub-agents
  (`spawn_agent`, which may name another model), a clock and messages to a
  user, and `--disable multi_agent`, `multi_agent_v2` or their settings do not
  take them away. Other models' entries give plain tools.
* **Which model answered is said differently.** Claude Code names it in each
  `assistant` event (`result.modelUsage` is keyed by the model asked for, not
  by the one that answered). Codex names a model only when the service put
  another in its place (an item `model rerouted: A -> B`).
* **A home says how it is signed in, not always as whom.** `claude auth status
  --json` names the method, the provider, the address and the organization.
  `codex login status` names only the method; the account is said by the
  client's app server (`account/read`), which for a ChatGPT login asks the
  service which workspace it routes to, and without the network fails after
  16 seconds ("workspace routing discovery timed out"). The workspace
  (`workspaceRouting`) is a field of the protocol's experimental part: in
  the schema the client gives with `app-server generate-json-schema
  --experimental` and not in the stable one, and promised only to a client
  that asks for that part when it starts (`capabilities.experimentalApi`).
  0.173.0 sends it either way (as `null` for a key).
* **A signed-out answer ends with status 1.** `claude auth status --json`
  prints `"loggedIn": false` and `codex login status` prints "Not logged in",
  each ending with status 1; the app server ends with status 0 at the end of
  its input.
* **Claude Code says what it runs with only once it has the task.** Its first
  event (`system/init`) comes after it read its standard input; 2.1.336 has no
  way to ask for it first.

## Decision

### One adapter per client, one interface

`agent_router.runtime` has an adapter for each client (`claude_code`, `codex`)
behind one interface (`runtime.base.Adapter`): `capabilities()`,
`ready(seat, scratch)` and `execute(seat, task, progress=, cancel=)`. A
dispatch is run whole: the task goes in, an `Outcome` comes out with the
`AgentRun` ended (state, normalized error, usage, the model that answered,
times), the client's last message, the files it said it changed, the calls it
refused, its version and a bounded transcript. `progress` is told what the
client says while it works and decides nothing; `cancel` is an event.

A **seat** is a registry entry on this machine: the client's program and either
the bound login (`AccountBinding`, whose `home` is named to the client) or a
key resolved for this one process. The program is the one
`LocalBindings.runtimes` names for the adapter, by its whole path, and is
never looked up on a `PATH`.

### What a dispatch may reach

`runtime.dispatch.dispatch` is the way to an adapter. Immediately before
anything is started it asks the rule the router and the gate ask
(`DispatchTerms.refusal`, ADR 0009): may the model have data of the task's
sensitivity in the run's use mode, is it qualified for the role at this risk,
and is a takeover from another model a registered step with the person's
consent. A refusal starts nothing and is a run that failed with
`policy_denied`; a model without a bound client or login is `runtime_missing`.

What was authorized is what runs. Each of these is the caller's mistake
(`ValueError`) and starts nothing: a seat of another model, login or route
than the run pinned; a run whose recorded model (manufacturer, adapter, model)
is not the one the registry pins under its ID; a run that names an attempt it
takes over from without the model it replaces, or the other way round (the
check of a takeover is never skipped); tools projected for another client or
another profile than the run's, even with no server in them.

A model's seat goes only where its entry says: a key is given to the client of
the provider the entry names (`anthropic` for Claude Code, `openai` for
Codex), and an entry of another provider is `runtime_missing`, whatever the
policy allows.

### How a client is started

* **An argument vector, never a shell.** The task is written to a file of the
  run's private directory and given on standard input; it is never on the
  command line.
* **An environment built from nothing**: a fixed `PATH`, a `HOME` inside the
  run's private directory, the variable that names the login's home
  (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`) or, for a key, a directory of the run's
  own and the key in one variable, and `AGENT_ROUTER_CHILD=1`, so that the
  router's hook and tools refuse to start a run from inside one (ADR 0011).
  Of the router's process only the proxy and certificate variables are passed
  on, and a proxy that names a user or password is not: a seat under one is
  `runtime_missing` (its password would be in the client's environment and in
  what it says of its connections, and is no secret of the run).
* **Whom the login is signed in as is asked before the task is written.** An
  `AccountBinding` names the account it admits (`identity`: an address and,
  optionally, an organization or workspace); a binding without one is used by
  no dispatch. An answer counts only from a question that ended by itself and
  left nothing running: with status 0, or for a signed-out answer with the
  status the client ends that answer with (1), and with its supervisor saying
  so too (see "Ending a run"). Claude Code: `auth status --json` must say
  `loggedIn`, `authMethod` `claude.ai`, `apiProvider` `firstParty`, that
  address and, if named, that `orgId`. Codex: `login status` must say "Logged
  in using ChatGPT"; another way it says a login is signed in ("Logged in
  using" a key, a token or a cloud's own, "API key configured": 0.173.0,
  `cli/src/login.rs`) is another method. Its app server, started in the
  login's home with no server of the home's configuration and no analytics,
  is asked **one question after the other** on an input that stays open:
  `initialize` alone; once that is answered in the release's form
  (`InitializeResponse`: `userAgent`, `platformFamily`, `platformOs` as text,
  `codexHome` as an absolute path, no error), `initialized` and
  `account/read` (`refreshToken: false`); then the input ends. A notice or a
  question of the server's own (a message with a `method`) is let be; a line
  that is no message, an answer to a question that was not asked or was
  answered already (another ID, an ID of another type, a second answer), or
  one with both or neither of `result` and `error` ends the exchange with
  nothing known. The account's answer must hold `requiresOpenaiAuth` and an
  account of type `chatgpt` with that address. When the binding names a
  workspace, `initialize` asks for the experimental part
  (`capabilities.experimentalApi`) and the answer must name that workspace
  (`workspaceRouting.chatgptAccountId`); otherwise neither is asked for. An
  address is compared with ASCII letters' case aside and every other
  character exactly (`AccountIdentity.admits`): no provider is known to take
  two spellings of another character for one account. A binding that names no
  organization or workspace admits the address in any of them. Not signed in
  is `auth_failed`. A login the client says is of another method, account,
  organization or workspace is `policy_denied`. What the client does not say
  is `runtime_missing`, not a login the policy refuses: no answer, no method,
  address, organization or workspace where one is asked for, an answer in
  another form, or one of a question that ended otherwise. The first is a
  policy to change, the second a runtime to repair. In each case the client
  was given no task.
* **Claude Code**: `--print --output-format stream-json --restricted
  --safe-mode --setting-sources "" --strict-mcp-config
  --disable-slash-commands --no-session-persistence --permission-prompts
  none`, an MCP configuration file of the run (empty, or the projection of
  ADR 0012, or the relay of ADR 0026), `--tools Read,Glob,Grep` in mode
  `dontAsk` for a reader and with
  `Edit,Write` in mode `acceptEdits` for a writer, which the client keeps to
  the working directory. *Amended by ADR 0029 (TCD-106), 2026-12-12.* A run
  given the run's tools has `ToolSearch` as well, and every run
  `ENABLE_TOOL_SEARCH=true`: without `ToolSearch` the client sends every
  tool's definition with every request (2.1.346). A run given them whose
  first event does not name `ToolSearch` is ended (`policy_denied`). **No child has a shell**: the client does not keep a
  shell to a directory, and that is a sandbox's to do (TCD-69). The first
  event (`system/init`) says which tools, servers and mode the client really
  has, and which key signs its requests (`apiKeySource`: `none` for a login,
  the key's variable for a key); a run whose client has more, or signs
  otherwise, is ended there with `policy_denied`. **That check comes after the
  start**: by then the client has the task (see "Context"). What holds before
  it are the command line, an MCP file that holds no credential, and the
  login's identity. A run whose client never says what it runs with fails
  (`malformed_output`).
  `CLAUDE_CODE_MAX_RETRIES=2`: left alone the client asks a refusing API again
  for minutes, and the run would end as a timeout that says nothing.
  *Amended by ADR 0026.* `--safe-mode` starts no MCP server, not even one of
  the run's own file (`2.1.337`). A run given the run's tools starts without
  it: with the other options and without it, nothing of the login's home or
  the project reached the model, and the first event is held to that (no
  skill and no command listed, or the run is ended with `policy_denied`). The
  relay is the one stdio server a subscription run is given: it is the
  router's own program, reads nothing beside the login and holds nothing, and
  a projection that names it holds no other server.
* **Codex**: `exec --json --skip-git-repo-check --ignore-user-config
  --ignore-rules --ephemeral --strict-config`, settings that give no project
  instructions, no search of the web, nobody to ask (`approval_policy="never"`)
  and no skills, and a **permission profile of the run**: `:minimal` (the
  system's programs) and the client's own release directory to read, the
  working directory to read, or to write for a writer, and nothing else. The
  login's home is not in the sandbox, so its login file is not there to be
  read, and neither is the network. A model's command gets the core of the
  environment and the child marker (`shell_environment_policy.inherit="core"`,
  `set={AGENT_ROUTER_CHILD="1"}`), not the key and not `CODEX_HOME`. A login's
  home that holds instructions (`AGENTS.md`) is refused: it would instruct
  every run.
* **A Codex run has a catalog of models of its own**: the client's bundled one
  (`codex debug models --bundled`), with the run's model's entry stripped of
  sub-agents and of its experimental tools (`model_catalog_json`). Then the
  client is asked, with the run's very settings and in a home of the run's
  own, what the model would be shown (`codex debug prompt-input`). A run is
  started only when that is the shell (as a tool or inside code mode), what
  waits on it, a patch, a question nobody answers and the tools of the run's
  own servers, without instructions for sub-agents; otherwise it fails with
  `policy_denied`. An answer that names no shell, or names no tools, is no
  answer of this release (`runtime_missing`).
* **The sandbox is asked before every Codex run.** One command is run under the
  run's own profile (`codex sandbox`); it must find the working directory
  itself (its device and inode, as the router sees them) and list it, and
  find neither a file beside the run nor the login file. Nothing is written in
  the working directory, which may be a snapshot nobody may change. Otherwise
  the run is not started and fails with `runtime_missing`. There is no
  fallback: the only other way is the flag that turns the sandbox off, which
  the router never uses.
* **An answer is read only of a question that ended well.** Each question to a
  client (its login, its sandbox, its catalog, what a model is shown, which
  servers it starts) is held to an exit status of 0, nothing left running and
  at most 30 seconds, and all of them to the run's own time and cancellation:
  a run whose questions took its time is a `timeout`, one cancelled while they
  are asked is `cancelled`, and neither starts the run.

### Ending a run

Every client is started under a **supervisor** (`runtime/supervisor.py`), a
small program of the standard library alone that makes itself a child
subreaper (`PR_SET_CHILD_SUBREAPER`), starts the client in a session of its
own and, when the client ends, when it is told to (timeout, cancel) or when
the adapter is gone, ends every process whose chain of parents in `/proc`
leads to it, until none is left. Zombies stay in the map of parents: the
leader of a process with threads reads as a zombie while its threads still
hold children. A look at `/proc` finds what to kill and is not taken for the
answer: nothing is left only when the kernel says the supervisor has no child
(`waitpid` gives `ECHILD`), since every process of the run leads to it
through one. Only then does it report the end, and a run is ended only when
that report came (`Outcome.all_ended`). Timeout and cancellation are
`timeout` and `cancelled`; a client that ignores `SIGTERM` is killed after a
grace period. The report says why the client ended as well as how: a client
ended by itself only when the adapter did not ask for an end and the
supervisor reports none either. One the supervisor ended by its own deadline
is a `timeout`, and one it ended for a signal it was sent, or for any other
reason, is `interrupted`, whatever status the client ended with; neither is
an answer to a question.

Output is bounded (bytes in all, bytes per line) and taken in as it comes. A
run's secrets (its key, the credentials of its tools) are taken out of every
line before it is kept or shown. Whatever reads the lines, the adapter or
whoever watches the run's progress, may fail, and so may watching the run at
all once it was started (no descriptor left for a selector, say): the run is
then ended through its supervisor and waited for like any other, its end is
what the supervisor reports, and it fails with `internal`, naming the kind of
error and not its words. A client that cannot be started where it is to work
(no working directory, a run's directory that is not its user's alone) is a
run that failed with `internal`, and nothing was started. **A run's directory
is one invocation's**: it must be empty when the adapter takes it. One that
holds anything is another invocation's, perhaps one whose end was not known
and that kept its files for that reason; it is neither used nor cleared, and
the dispatch fails with `internal`.

What the adapter made for the client (the prompt, the MCP file, the catalog,
the run's homes and temporary files) is removed once everything of the run
has ended; what cannot be removed then stays in the run's private directory,
which is its caller's. What the client keeps of a run is bounded in bytes
(each line counted at no less than 64), and a cut is marked.

### Readiness

`ready` asks the client, without asking a model: its version; whether its help
lists every option a run is started with (a version that lacks one is not
used); for a login, whether the client is signed in in that home as the
account its binding admits (as above); for Codex, the sandbox probe and what
a model would be shown, each as a reader and as a writer. The questions leave
nothing behind in the directory they were asked from. `agent-router
runtime check` asks this of every model the configuration can use here and
exits 1 if any is not ready. A key is
resolved for the check and not given to the client: no question of a check
needs it.

### Reading the result

| What | Claude Code | Codex |
| --- | --- | --- |
| Failed or not | `is_error` of the `result` event, a boolean (its `subtype` reads `success` for a failed API call) | `turn.failed`; an `error` event is said of every retry and is no failure by itself |
| The model that answered | `message.model` of the `assistant` events (`<synthetic>` is the client's own error text) | the one asked for, unless an item says it was rerouted |
| Usage | `result.usage`; the cost the client states for a key, as the number it wrote, rounded up to six places | `turn.completed.usage`; no cost |
| Files changed | a `Write`/`Edit` call answered without an error | `file_change` items whose status is `completed` |
| Refused calls | `result.permission_denials` | not said as such |

A success is believed of a whole stream only: the client ended with status 0
and by itself, it began by saying what it runs with (Claude Code), and every
line was an event. A signal after the last event, a line that is not one, or
an `is_error` that is not a boolean is a failure (`internal` for the signal,
`malformed_output` otherwise). The files changed are handed on of a run that
succeeded; `Outcome.attempted` says what any run set out to write. A count the
client did not state is not known rather than 0, and so is the input when any
of its parts is not known; a cost that is not a finite amount between 0 and
the contract's bound is not known either. A number of an event is read as the
decimal it is written as, never through a binary float: the sign, the bound
and the rounding apply to the amount the client said, however many digits it
has.

A run answered by another model than the one asked for **fails** with
`model_mismatch` and names the model that answered; its answer is not handed
on. Errors are normalized:

| Seen | Claude Code | Codex | Code |
| --- | --- | --- | --- |
| The key or login is refused | `api_error_status` 401/403, "Not logged in" | "401", "unauthorized", "not logged in" | `auth_failed` |
| A subscription's limit | 429 with "usage limit", "quota", "credit balance" or "billing" | "usage limit" | `quota_exhausted` |
| Too many requests | 429 otherwise | "429", "rate limit" | `rate_limited` |
| The service is overloaded or the stream broke, or the client stopped its tools | 5xx; `terminal_reason` `aborted_tools` | "at capacity", "overloaded", "stream disconnected", 5xx | `interrupted` |
| No end said, or events that cannot be read | | | `malformed_output` |
| The program is missing, or not ready | | | `runtime_missing` |
| Anything else | the client's words | the client's words | `internal` |

### Credentials

The router never reads a login: it names the login's home to the client, which
reads its own files. A key is put in the environment of the one process that
needs it, never on a command line, and taken out of everything kept. The
tools of a Codex run are given their credentials only after the client said,
with the run's own settings and in a home of the run's own, which servers it
would start and how (`codex mcp list`/`get`, ADR 0012). A Claude Code run is
given no server that needs a credential: the client cannot be read back that
way.

What this protects is the router's own secrets: the key it resolved and the
tools' credentials it gives a run. A subscription client reads its login's
credentials from the login's home, as it must to work, and may say what it
likes of them; some of a client's own words are handed on as they are (the
message of an error, the answer). The router keeps its own values out of
those words; it does not vouch that a client never prints its login's. The
login's home is trusted to the client of its binding, and to nothing else
the router starts.

What a client writes is searched for each secret as it is and as JSON spells
it (escapes, `\/`), and each line of JSON is decoded and every value of it,
keys and numbers too, searched: an answer, progress and an error message are
clean whatever the spelling. Of a run that holds a secret, a line of JSON is
kept in the transcript as its clean value written again, never as the client
wrote it, and text that is not JSON (a damaged line, the client's standard
error) is not kept at all: no search knows every way it may spell a secret.
A run that holds none keeps them as they came. A credential shorter than 8
characters is in any text by chance and could not be taken out: it is never
given (a key is `runtime_missing`, a tool's credential `policy_denied`).
The servers a Codex client says it would start are read in the form of the
release; a listing in another form says nothing (`runtime_missing`), and one
that is read and names a server more than the run's, or one in another form
than the run gave it, is `policy_denied`.

What a run reports is believed of well-formed events only: each says what
it is (`type`), and what is read of it has the type the client writes
(a tool result's `is_error` a boolean, a changed path a string, a model's
name one a run's record takes, Claude Code's answer text). An event of a kind
not known yet is no damage; one in another form is, and a run that has it is
`malformed_output`. So is a line that is not UTF-8, or whose JSON holds what
is no character (half of a surrogate pair): it is kept in the transcript as
a note that it was not kept, and nothing of it is read. **Events come in the
run's order**: Claude Code's `system/init` first and once, its `result` last
and once; nothing of Codex's after `turn.completed` or `turn.failed`. An
event out of that order is not taken in, and a run that has one is
`malformed_output`: nothing that comes after the end changes what is handed
on.
An answer of the client before a run that is in another form than the
release writes is no answer (`runtime_missing`).

What an adapter makes in a run's directory is removed however the dispatch
ends, by a return or an exception, once every process it started is known
to have ended, and kept while that is not known: the prompt, the catalog and
the marker of a sandbox question stay as long as something that may read
them may still be there.

**The launch boundary.** A run is not started once its caller asked to end
it or its time is up. The adapter looks before each question and before the
run, and the start looks once more after the client's input was opened, right
before the supervisor is started; the supervisor looks at its control pipe
before it starts the client and starts nothing once that is closed. Between
the parent's last look and the supervisor's own there is no lock: an end
asked in that moment reaches a client that may have begun. It is ended like
any run, through its supervisor, and reported as `cancelled` or `timeout`;
what can be said is that nothing starts after an end was seen, not that a
client never sees its task once an end was asked.

## What was checked, and against what

Claude Code 2.1.335 and 2.1.336, Codex 0.172.0 and 0.173.0, each run from its
installed release with a scratch home, a key made up for the lab and a
stand-in for its API on loopback, with the network off. No model was asked and
no login was read. The facts of "Context", the flags of each client and the
errors of the table were observed that way. A prototype of the supervisor
left no helper behind in 12 runs out of 12 with the client killed and the
supervisor told at once; a first version whose walk left zombies out left them
in 9 of 12. Codex was run in an image with the distribution's bubblewrap,
seccomp and AppArmor unconfined, and in one without bubblewrap.

For the account of a login: Claude Code 2.1.336 `auth status --json` with a
made-up subscription login, a key and no login; Codex 0.173.0's app server with
no login, a key login and a made-up ChatGPT login, offline. The ChatGPT login
was not answered offline (see "Context"): the answer of a signed-in account is
the client's own schema (`codex app-server generate-json-schema`, with
`--experimental` for the workspace), not an observation; the stand-in of the
tests answers in that form (`codexHome` included), after `initialize` and
`initialized` only, and leaves the workspace out unless it was asked for. The
pinned release answered the offline exchange in order, one answer per
question. The question writes the
app server's state files into the login's home.

The suite holds the adapters to what the clients were seen to print
(`tests/clients.py`, `tests/test_runtime.py`). `tests/test_runtime_live.py`
runs the real programs against the stand-ins and is skipped without them
(`AGENT_ROUTER_LIVE_CLAUDE`, `AGENT_ROUTER_LIVE_CODEX`): on 2026-12-04, 7
passed with Claude Code 2.1.336 and Codex 0.173.0 where the sandbox starts,
and the refusal test passed where it does not. *Amended by TCD-107,
2026-12-12.* Its Codex tests (`-k codex`) pass with Codex 0.174.0 too: 5
passed, and the refusal test skipped where the sandbox starts.

## Consequences

* Linux only: the supervisor needs `prctl` and `/proc`.
* Every `AccountBinding` a dispatch uses names the account it admits
  (`identity`). A binding written before this has none and is used by no
  dispatch until the operator adds it.
* A Codex login is asked for its account with the network: a ChatGPT login is
  not answered without it, and its run is then `runtime_missing`. The app
  server keeps state files in the login's home, which is the router's alone.
* A proxy that signs in with a password is not supported: the operator gives
  the router a proxy that needs none from it, or none.
* A Claude Code client that runs with more than it was given has the task's
  text by the time that shows; it is ended at its first event.
* A Codex model runs only where bubblewrap can start for the router's user.
  On the reference host that needs the distribution's `bubblewrap` (whose
  AppArmor profile allows the namespaces) or another change of the host:
  the operator's decision. Until then `runtime check` says so and Codex runs
  fail with `runtime_missing`.
* A Claude Code child reads and edits files and runs nothing. Commands, and a
  shell for a writer, come with the sandbox of TCD-69.
* A Codex login for children has a home of its own, without `AGENTS.md`: the
  person's everyday home has their instructions in it.
* A Codex run's model is described by the catalog the installed release
  carries, not by one the service would send a signed-in client. A model the
  bundled catalog does not know is run with the client's defaults, and the
  check of what it is shown still holds.
* A client update is a new program: `runtime check` is run against it before
  the binding names it. A changed option, event or message shows there or in
  the live tests, not in a run.
* The answer and the files a client says it changed are its word. What
  changed is read from the working directory by whoever holds it (TCD-69).

## Left to other tickets

| What | Ticket |
| --- | --- |
| The supervisor of runs that dispatches, the worktree or snapshot a child works in, and the sandbox for commands of a Claude Code child | TCD-69 |
| Verifying at a child's start that its servers list the tools its task needs, and ending a child whose tools no longer stand | TCD-69 |
| The adapter for OpenAI-compatible APIs (Kimi) | TCD-65 |
| Smoke tests on real subscription logins (including the Codex account question with the network) and a real model | The operator, on their word |
