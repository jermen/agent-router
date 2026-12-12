# Claude Code and Codex

How a normal session hands a task to the router and follows it. The decisions
are in [ADR 0011](adr/0011-explicit-activation-and-the-client-side.md); this
page is what to type, what gets installed, who writes each file, and what was
proven with which version.

## What a person types

```
autoroute <task>                  classify, and carry out what policy permits
autoroute plan <task>             read only: classify, decompose, propose, estimate
autoroute --budget 5 <task>       the same, with consent to spend up to 5 USD on metered models
```

`<task>` is a Jira key, free text, or a key followed by text.

| | Claude Code | Codex |
| --- | --- | --- |
| The common form | `autoroute OPS-1240 staging only` | the same |
| The client's own command | `/autoroute OPS-1240 staging only` | `$autoroute OPS-1240 staging only` |
| Plan only | `autoroute plan <task>`, `/autoroute plan <task>` | `autoroute plan <task>`, `$autoroute plan <task>` |

The rules, the same for both clients (`agent_router.client.activation`,
`tests/test_activation.py`):

* The phrase counts only at the very beginning of a submitted prompt, without
  regard to case, and ends at a word boundary. `Autoroute x` asks for routing;
  `autorouter x`, `please autoroute x`, `"autoroute x"`, a phrase on a later
  line or inside pasted tool output do not.
* The beginning is the first character of the first line that is not a space
  or a tab. `  autoroute x` asks for routing. A prompt whose first line is
  empty does not, whatever its second line says. The client's own spelling of
  the command follows the same rule.
* The longest phrase wins: `autoroute plan x` is a plan of `x`, never the
  task "plan x".
* The phrase alone, or with an option that is not `--budget <amount>`, is
  answered with usage. Nothing is guessed into a task.
* Nothing in the task's text can name a mode, a project, a person or a
  budget. The mode is the phrase, the budget is the typed option, the project
  is the nearest `.agent-router/project.yaml` at or above the working
  directory, within its checkout or, above the checkout, in a directory in no
  repository (where there is none, the request names no project and the router
  chooses: [ADR 0024](adr/0024-a-run-without-project-documents.md)), and the
  caller is whoever the system says runs the client.
* An alias is one more prefix for the hook, the same for both clients:
  `agent-router-hook --client codex --prefix autoroute --prefix autoroutuj`.

Matching is not authorization. It keeps ordinary prompts away from the router.
Whether the caller may have what the request asks for is decided by the
router. Matching is not proof that a person typed the command either: see
[What activation proves](#what-activation-proves).

## What happens to a prompt

The client runs `agent-router-hook` for every submitted prompt
(`UserPromptSubmit`). It is a program, so the same prompt always gets the
same answer.

| The prompt | What the hook does | Router calls |
| --- | --- | --- |
| Anything that does not begin with the phrase | Prints nothing. The session goes on as if nothing were installed | None, and the hook loads nothing of the router |
| The prompt of a sub-agent (the event has an `agent_id`), or any prompt in a session the router started | The same | None |
| The phrase with nothing to route | Stops the prompt and shows the usage | None |
| A task | Hands it to the router and tells the session the run id and how to follow it | One `task_submit` |
| A task the router refuses, or no router to ask | Stops the prompt and shows the blocker and its code | At most the one that was refused |
| A task that was sent and has no answer that settles it: none in time, or the router's word that it failed while it served the request | Stops the prompt, says that it is not known whether the router took it, and gives the command that asks the same router again with the same key | The one that was not settled, and the hook's own repeats of it under the same key |

From the moment a prompt matched, nothing the hook does lets it through as an
ordinary prompt. A refusal is never followed by doing the task another way.

The main session under an agent a person chose (`claude --agent reviewer`) is
a main session. Its event has an `agent_type` and no `agent_id`, and its
prompts are read like any other.

A client lets a hook add to a prompt or stop it. It cannot take the prompt
away from the session's model or change the model. A routed prompt therefore
still reaches the session, with a block that begins `[agent-router]`: the
router has the task, do not do it, follow run so-and-so. That the session's
model obeys is an instruction, and the run does not depend on it. An
installation that wants more than an instruction adds `--routed stop` to the
hook: the routed prompt is stopped as well, the person is shown the run id,
and the session's model never sees the task.

The same prompt is one run however often its hook runs. The idempotency key
is made from the client, the session, the prompt's id as the client gives it
(`prompt_id` in Claude Code, `turn_id` in Codex) and the prompt's text. The
text is part of it because Codex names a turn, and a turn takes more input
while it runs: two different commands in one turn are two tasks. The same text
twice under one id is one prompt delivered twice, and one run. To run the same
task a second time within one Codex turn, change a word of it or wait for the
next turn. An event that names no session or no prompt gets a key of its own
every time, so a hook repeated for such an event would start a second run.

### When the answer does not come

The hook has ten seconds from the moment it recognized the command, for
everything: loading the router's code, finding the project, finding the
supervisor and the exchange with it. What the person reads afterwards is one
of seven things, because they ask for different things:

| What happened | The message | What to do |
| --- | --- | --- |
| This run of the hook was refused for now, and nothing sent before is open: no supervisor, no socket of this user, another router there than the one that was meant, no greeting in the transport's time, or a router that answered with a code to retry (`router_unavailable`, `not_ready`) | `not routed by this run of the hook (<code>)`, the message, `This run of the hook started nothing`, and a command line with the prompt's key | Run that command line when what the message names is over. It hands the task over once, or answers with the run that another delivery of the same prompt was given in the meantime. Where that delivery went to another router than the command names (a second hook entry for another installation), the command sends nothing and names both routers; when the note of the request holds that router's receipt, it also names the run and gives the command that shows it. Do not type the task again: typed again it is a second request |
| The request is refused in a way that holds for whoever asks the same installation, until somebody changes something there (every other code: that router's answer under its policy, or the hook's own when the prompt can be no request), and nothing sent before is still open. The message speaks for the installation that was asked: a second hook entry that selects another installation asks another router, whose policy can accept what this one refused | `not routed (<code>)`, its message, `This prompt started no run`, `Typing it again as it is will be refused again` | What the message says |
| The request was sent and nothing settles it: no usable answer came back, or the router answered that it failed while it served the request. By this run of the hook, or by an earlier one for the same prompt | `it is not known whether the router took this task`, and a command line | Run that command line. Do not type the task again |
| The prompt is a run already: an earlier asking of this same request got the router's receipt, and this run of the hook got no answer or a refusal, or was stopped before it asked | `this prompt is run <id> already`, what this run did (`It was asked for with the same key` when a router answered it, `or was just about to be` when the run ended at sending, `This run of the hook sent nothing` when it ended before a router greeted), and the command that shows the run | Follow that run |
| The key of this prompt was used before for a request that differs from this one: the same text under the same prompt id, asked from another directory or read by another version of the hook | `nothing was sent. The key of this prompt was used before for a request that differs from this one`, where that request went, and its run when it has one | Follow that run if it is the task that is meant. Typed again, the command is a new request with a key of its own |
| The key of this prompt was used before and this run could not tell whether for this request: the prompt can be no request where it was asked (no project there, no working directory), or the hook was stopped before it had made the request or had held it against the note's to the end | `nothing was sent by this run of the hook`, why, `The key of this prompt was used before, for a request that went to the router of ...`, and that request's run or a command line with the key. The installation named is the one the note names, whatever is selected now | Follow that run if it is the task that is meant. The command line makes the request itself, holds it against the note and sends nothing when it is another request |
| This run of the hook sent nothing and could not find out about an earlier one: it could not look for its note or could not read it as one, another run of the hook was handing the same prompt over and had written nothing yet, the hook failed before it had looked (also when it could not load the router's code at all), or it failed or ran out of time before a router greeted | `not routed by this run of the hook (internal)`, `This run sent nothing`, and a command line with the prompt's key | Run that command line. It looks for the note itself before it sends anything, and sends nothing while the note cannot be read. Do not type the task again: another run for the same prompt may have handed it over, or may do so the moment this one lets go of the note. Where another run of the hook is still at it, its answer is the one to go by |

Only a receipt ends the third case. A router that failed while it served a
request says so itself, as an answer of its own kind and not as an error: a
run can be recorded before the failure. And a refusal does not settle an
asking that went before it. The router judges each asking by what holds when
it arrives, so when the hook asked twice and only the second was refused, it
shows that refusal and still says that the outcome is not known.

**A prompt can reach the hook more than once.** A client delivers an event
again, or a client has two hook entries and runs both. Every run of the hook
makes the same key from the event, and each would otherwise start from
nothing: a run that found no router would say that nothing was started of
a prompt whose earlier run had handed it over. So the hook keeps a note of
each request, under its key (`client/notes.py`):

* The note is written when the router has greeted and before the first byte
  of the request is sent to it. It says `asked`, which request it is of (its
  fingerprint, the digest a router compares a repeated asking by), the
  installation and the router's name; after a receipt it says the run. So
  whenever a router can
  have the request, the note already says which one, also when the hook is
  killed in the next instant. A note that cannot be written at that point
  stops the request: nothing is sent. It holds nothing of the task. A request
  that was never sent, or whose first asking the router refused, leaves none.
* A run of the hook that finds `asked` starts from "not known" and asks only
  the installation and the router that are named, whichever installation its
  own environment selects by then. A run that finds a run still asks that
  router, and says what the router says; when the router cannot be reached or
  refuses, it says that the prompt is that run. An answer that comes from
  another installation than the selected one is shown to the person and not
  given to the session, whose tools ask the selected one.
* A note is only ever added to. A line that could not be written, with the
  disk full or the hook killed, leaves the lines before it whole, and the
  last whole line is what the note says, however many cut lines lie after
  it: a receipt that could not be noted leaves `asked`, never nothing. A
  note is not made longer than it is read either (a megabyte): a line that
  would is not written, which is an error like any other line that could not
  be. A receipt that is confirmed, the same line again, sets the note's time;
  when the time cannot be set the line is written once more, and when that
  fails too the confirmation failed and is not reported as kept.
* A note is of one request. A key that was used for one request is not used
  for another: a request with another fingerprint is not written into the
  note and so is not sent, by the hook or by the command below. Sent under
  the old key it would go where the first request went, and be started there
  if the first one never arrived, wherever the person meant it to go. And
  what a note says is said of a prompt only once the prompt's request was
  held against it. The hook makes the request in every run, also in one that
  could only read a note another run held. A run that has no request to
  compare (the prompt can be none where it was asked, or the run was stopped
  first), or that was stopped before the comparison came to its end, names
  the note's request as the earlier use of the key, and not as this prompt.
* A run of the hook can be stopped between any two steps, by its own
  deadline. What it then says of an earlier request, its run and the
  installation that run is followed in, is read from one line of the note,
  and never from the installation selected now. What it says of itself is
  what it did, and that is decided at one place: a request leaves only
  after a router greeted and the note says where it goes. A run stopped
  before that sent nothing and says that of itself. It does not say that
  the prompt started no run, and it does not send the person back to the
  keyboard: another run for the same prompt that waited for the note has
  it the moment this one lets go, and sends. Typed again, the task would
  then be a second run. So it gives the command with the key, which finds
  the run or starts the one. A run stopped after that place, without an
  answer, says that the request was sent or was just about to be. It says
  that it asked only when a router answered. A run that was refused for now
  (nobody listened or greeted in time, or the router answered with a code
  to retry) is no different from a stopped one in this: the run that waited
  asks a moment later and can be given a run. So it keeps the code and the
  message, says that it started nothing itself, and gives the same command
  with the key. Only a refusal that holds for whoever asks the same
  installation under its policy is said of the
  prompt (`This prompt started no run`).
* A note names one destination. A run that sent nothing adds nothing to it,
  wherever it was stopped. No line is added that says the request went to
  another installation or another router, a receipt from another one is not
  written into it, and a run it names is not replaced by another run. Only a
  note that held nothing when a run took it is ever removed by that run.
* A note that is there and cannot be read as one does not say "nothing was
  sent": one with no line of a note in it, one grown past a megabyte, one
  with a whole line that this version does not write, and one with a line
  the reader gives up on (nested too deep, a number too long for it), which
  says nothing of bytes that are missing. A line that was cut
  short is the beginning of a JSON document and is passed over; a line that
  is a whole document was written whole, by a later version if this one does
  not know it, and what it says cannot be passed over. That holds for what
  lies after the last end of a line as well: a whole document there lacks
  only its end of line, which the next line that is added would give it, so
  it is read as the line it is before anything is sent or added. Only a file
  of no bytes is a note in which nothing was written. Where the prompt went is
  then not known, and neither the hook nor the command below sends anything
  for it. The message names the file. Whoever knows that the prompt was
  never answered with a run or a router can delete it.
* One run at a time holds a note. A second run for the same prompt waits for
  the first and then sees how it ended. When its time is up first, it sends
  nothing and says what the note says so far.
* The command line below, run with a key, goes by the note of that key as a
  run of the hook does, and before it sends anything: it takes the note
  (waiting for a run of the hook that holds it, longer than a hook runs),
  goes where the note says the request went, to that router and no other,
  whatever `--dir` names, and writes where it goes and the receipt into the
  note. That the request went to another installation than the one named is
  said once the outcome is known: with the receipt, or when no router
  answered. What a router refuses is printed alone, as the one JSON document
  it is. A note that it cannot take or read stops it, and so does `--router`
  with another name than the note has: nothing is sent to a router it would
  have to guess. A task that differs from the one the key was used for is
  refused as a router refuses it (`idempotency_conflict`, with the run when
  the note names one), and no router is asked.
* The notes are files of the user alone, in one place for every installation
  of that user (`~/.local/state/agent-router/run/asked/`). A note is
  forgotten thirty days after it was last written or confirmed (the same
  receipt again counts), by whoever holds it then: never while a run of the
  hook has it. A hook that cannot write there sends nothing, and tells the
  person the prompt's key.

The command line is

```sh
agent-router task submit --dir <installation> --router <router> --key <the prompt's key> --cwd <directory> -- '<the command>'
```

* `--dir` is the installation the request went to, as an absolute path. The
  command reaches it from any shell, whatever that shell's environment
  selects. Where the hook could not read its note, `--dir` is the
  installation selected then and there is no `--router`: the command reads
  the note itself, and the note decides.
* `--key` makes the command keep a note, as the hook does. A key a person
  makes up is a request like any other: noted before it is sent, and the
  same run wherever the command is run again. It is that request's from
  then on: the same command again asks for the same request, and another
  task, or the same one from another directory, needs another key. Without
  `--key` the command
  makes up a key and keeps no note; when no answer comes it prints the
  command that names the key, the installation and the router.
* `--router` is the name the supervisor greeted with, which is the name of
  the store that keeps its runs. A supervisor at that place that greets with
  another name keeps other runs. It is not asked, because the key would be
  new to it and the task would start a second time: the command fails with
  `router_unavailable` and says which router is there.
* What the name does not prove: that the store still holds every run it ever
  answered for. The name is a file in the state directory. A state directory
  that was put back from a backup, or copied, greets with the same name and
  does not know a key it took after the copy was made. Asked with that key
  it takes the task as new. So the command starts nothing twice **as long as
  the store's history is unbroken**, and nothing in this protocol can tell
  that it is. Whoever restores or copies a state directory deletes its
  `router-id` first; the supervisor that keeps runs for real has to do that
  itself (TCD-69, [ADR 0011](adr/0011-explicit-activation-and-the-client-side.md)).
* Every submission is idempotent on its key
  ([ADR 0004](adr/0004-asynchronous-run-lifecycle.md)): asked again with the
  same key, the same router answers with the run it has for it, or takes the
  task now, once. A new prompt has a new key, so typing the task again is how
  it would be started twice.

While it has time, the hook asks again itself, the same router under the same
key; the message appears when the time ran out first. Every command the hook
prints for a run carries `--dir` in the same way.

A task whose text holds a NUL character is refused before anything is sent
(`invalid_request`). No command line can carry that character, so the task
could not be asked for again.

## What is installed, and who writes it

One writer for each file or entry. No writer touches what another wrote, and
each keeps every other value of a file it shares.

| What | Where | Writer | Drift is shown by |
| --- | --- | --- | --- |
| A copy of the bundle | `vendor/autoroute-client/` in the project (or any directory of its own) | `agent-router client bundle` | The same command: it refuses a copy that differs, `--replace` replaces it |
| The command, as each client's skill | `.claude/skills/autoroute/SKILL.md`; `.agents/skills/autoroute/SKILL.md` and `agents/openai.yaml` | `ai-rulez generate`, from the bundle | `ai-rulez generate --check` (exit 2) |
| The hook entries | One handler under `hooks.UserPromptSubmit` in `.claude/settings.json` and in `.codex/hooks.json` | `ai-rulez generate`, from `[[hooks]]` of the project's own ai-rulez configuration | `ai-rulez generate --check` |
| ai-rulez's own record | `.ai-rulez/.generated-manifest.json`, `.generated-manifest.local.json` (machine-local) | ai-rulez | |
| The direct MCP entry | `mcpServers.agent-router` in `.mcp.json`; `[mcp_servers.agent-router]` in `.codex/config.toml` | `agent-router client install` | `agent-router client status` (exit 2) |
| The same entry for a person, not a project | `~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json`; `~/.codex/config.toml`, or `$CODEX_HOME/config.toml` | The client's own command (`claude mcp add`, `codex mcp add`); `client status` reads the file where the client keeps it and prints the command | The client |
| The gateway's entry | `gridctl` in the client's configuration | `gridctl link`; by hand for Codex ([ADR 0007](adr/0007-compatibility-pins.md)) | `gridctl project status` |
| The router behind the gateway | `mcp-servers[name=agent-router]` in the gateway's stack file | The operator, from `agent-router gateway fragment` | `agent-router gateway check --inbound <stack>` |
| What this machine wrote | `~/.local/state/agent-router/client-entries.json` | `agent-router client install` | |
| Which project a directory is, and its policy | `.agent-router/project.yaml`, `policy.yaml` | The repository's maintainers | [configuration.md](configuration.md) |

The generated instructions carry no policy and nothing of a machine: no path,
no endpoint, no tenant, no limit. What a project may do is in its
`.agent-router/` documents and the operator's policy. Where the router's
configuration lives is bound on the machine (`AGENT_ROUTER_CONFIG_DIR`, or
`--dir`).

ai-rulez profiles select which content is generated. They do not choose plan
or execute and grant nothing.

## Setting it up in a project

`examples/project/` is a minimal project: its `.agent-router/` documents and
the `.ai-rulez/config.toml` below.

```sh
agent-router client bundle             # copies the bundle to vendor/autoroute-client
ai-rulez generate                      # writes the command and the hook entries
agent-router client install            # writes the MCP entry (or use the gateway, below)
agent-router client status             # what is there, for both clients
```

```toml
# .ai-rulez/config.toml
version = "5.0"
name = "example"
presets = ["claude", "codex"]
skip_outputs = ["instructions"]   # leave CLAUDE.md and AGENTS.md to the project
builtins = false                  # none of ai-rulez's own rules

[mcp]
self_server = false               # not ai-rulez's own MCP server

[session_start]
generate = false                  # not ai-rulez's session-start hook

[[includes]]
name = "autoroute-client"
source = "vendor/autoroute-client"
include = ["commands"]

[[hooks]]
event = "UserPromptSubmit"
targets = ["claude"]

[[hooks.hooks]]
command = "agent-router-hook --client claude-code --bundle-version 0.1.0"
timeout = 30

[[hooks]]
event = "UserPromptSubmit"
targets = ["codex"]

[[hooks.hooks]]
command = "agent-router-hook --client codex --bundle-version 0.1.0"
timeout = 30
```

Why it looks like this:

* An ai-rulez include brings content only. Hooks and MCP servers of an
  included configuration are not imported, and an include of an include is
  ignored. So the hook is declared by the project, and the MCP entry has its
  own installer.
* A local include must lie inside the project, so the bundle is copied in.
  The copy comes with the router (`agent-router client bundle`), which makes
  it the bundle that router was tested with. A git include pinned to a tag
  of this repository is the same content; nobody has run it, because there
  is no release tag yet.
* The four switches keep ai-rulez to what was asked for. Without
  `skip_outputs` it writes `CLAUDE.md` and `AGENTS.md`, and refuses to run in
  a project that has hand-written ones. A project that already generates its
  instructions with ai-rulez adds the include and the two hooks to the
  configuration it has.
* `agent-router client install` writes the entry as
  `agent-router mcp serve`.
* `timeout = 30` is three times what the hook takes for itself, so that it is
  never the client that gives up on the hook (limit 3).

`tests/test_bundle.py` does all of this with the pinned ai-rulez in two
projects at different paths and with different configuration directories, one
clean and one with its own settings, hooks, MCP servers and instruction files:
install, a second install that changes nothing, drift in a generated file and
in the entry, an upgrade from an older bundle, and removal, with every
unrelated value compared before and after.

### An installation that is not the default one

The router's configuration is in `~/.config/agent-router` unless something
says otherwise. Two things on the client's side read it, and they must read
the same one: the hook, which hands a task to the supervisor of that
installation, and the MCP entry, which follows its runs. There are two ways to
say otherwise.

* **In the environment.** `AGENT_ROUTER_CONFIG_DIR`, set where the client is
  started from. Nothing in the project names a machine. Both clients hand
  their environment to a hook. Claude Code hands it to the program of an MCP
  entry as well. Codex `0.172.0` does not: it starts an MCP entry with a
  short list of variables (`HOME`, `PATH` and a few more) and with what the
  entry asks for. So the entry `agent-router client install` writes into a
  project's `.codex/config.toml` asks for the two variables that can select
  an installation:

  ```toml
  [mcp_servers.agent-router]
  command = "agent-router"
  args = ["mcp", "serve"]
  env_vars = ["AGENT_ROUTER_CONFIG_DIR", "XDG_CONFIG_HOME"]
  ```

  `codex mcp add` writes no such line. An entry in Codex's own file
  (`~/.codex/config.toml`) needs it added by hand, or the installation named
  as below.
* **By name, in both places.** `--config-dir` on each of the two hook lines,
  and `--dir` for the entry:

  ```toml
  command = "agent-router-hook --client claude-code --bundle-version 0.1.0 --config-dir /srv/agent-router"
  ```

  ```sh
  agent-router client install --dir /srv/agent-router
  ```

  Both are paths of one machine. Keep them out of a shared repository.

Naming it in one place only is the mistake: tasks would go to one supervisor
and the tools would ask another. `agent-router client status` works out, for
each hook and each entry, the installation it reaches when its client starts
it from the environment the command runs in, and exits 2 when the two differ.
It compares where they arrive and not how they were told, so a hook that
finds the directory in the environment and an entry that names the same one
are one installation. Run it from where the client is started. The commands
the hook prints for a run (`agent-router task status --dir ...`) carry the
installation the hook asked, as an absolute path.
`tests/test_bundle.py::test_a_named_installation_is_named_to_the_hook_and_to_the_entry`
sets this up from the two declarations alone, with nothing in the environment,
and reaches one supervisor through the hook, the entry and the printed
commands.

### For a person, in every project

The same two declarations in `~/.config/ai-rulez/config.toml`, with the
bundle copied to a directory of the person's own, and `ai-rulez generate
--user`:

```sh
agent-router client bundle --to ~/.local/share/agent-router/autoroute-client
ai-rulez generate --user
claude mcp add --scope user agent-router -- agent-router mcp serve
codex mcp add agent-router -- agent-router mcp serve
```

ai-rulez writes the skills below `~/.claude/skills` and `~/.agents/skills` and
merges the hooks into `~/.claude/settings.json` and `~/.codex/hooks.json`. It
never writes an MCP entry at user scope, and `agent-router client install`
does not write a client's own file either: each client rewrites that file
while it runs, so the entry is added with the client's command.

To route anywhere on the machine without committing anything, the operator
names a default project in the trusted policy, one of its grants
([ADR 0024](adr/0024-a-run-without-project-documents.md)):

```yaml
# trusted-policy.yaml
grants:
- project: anywhere
  principals: [me]
default_project: anywhere
```

No binding and no project file is needed. A request from a directory with no
`.agent-router/project.yaml` at or above it names no project; the router runs
it under the project that binds the checkout, or else under `anywhere`, with
the trusted policy as it is and no checks. A checkout that commits its own
project documents is routed under `anywhere` narrowed by them, unless they name
a project the operator grants on its own: then it is refused until it is bound.
The router's own directories are never a workspace. A directory in no repository is routed too:
the router reads it into a commit of its own, and a plan that changes its files
does so in one step.

The earlier way still works and is deprecated: the operator keeps one project
in a directory of their own and binds the directory
([ADR 0019](adr/0019-a-project-the-operator-holds.md)):

```yaml
# bindings.local.yaml
projects:
- project: anywhere
  workspaces:
  - repository: local
    under: /home/me          # every repository below it; its real path, no link
```

`/home/me/.agent-router/project.yaml` (project `anywhere`, repository `local`,
no checks) and `policy.yaml` are then the project's documents, and the hook
finds that `project.yaml` from every directory below (by the working
directory's real path). The trusted policy needs a grant of project `anywhere`
to the person, as for any project. Both files, the directory and every
directory above it must be the operator's alone to write, and none of them may
be in a repository: `/home/me` itself must not be a checkout. The two files are
one release: change both, under a new `version` in both, replace each whole
(write it beside the old one and rename it over), and the second right after
the first (a pair of two versions is refused). A repository
below that commits its own `.agent-router/` is its own project, needs its own
binding by its path, and is never routed as `anywhere`.

### Upgrade, removal, drift

| | Do | What tells you |
| --- | --- | --- |
| The router was upgraded and comes with a newer bundle | `agent-router client bundle --replace`, set the new `--bundle-version` in the two hook lines, `ai-rulez generate` | `client status` names the bundle a hook was generated from and the one the router comes with |
| The entry was installed with other options | `agent-router client install` again | `installed by an earlier version or with other options` |
| Somebody edited a generated file | `ai-rulez generate` | `ai-rulez generate --check` names the file |
| Somebody edited the MCP entry | Decide: `agent-router client install --force` puts it back | `changed since it was installed` |
| An entry named `agent-router` that this command did not write | It is left alone. `--force` replaces it | `there, and not written by this command` |
| A hook line with an option the hook does not take, or one a shell cannot read (an open quote) | Correct the line in the ai-rulez configuration, `ai-rulez generate` | `NOT USABLE` with the reason, and exit 2. Such a hook fails for every prompt, and a client lets the prompt through (limit 3) |
| A hook and an entry that reach different installations | Name the same one in both, or install the entry again | `could not be followed` and exit 2 |
| A hook and an entry that name one installation and ask at two places: the entry sets a `HOME` of its own (`env`), and the socket is looked for below the home directory | Take `HOME` out of the entry's `env` | `started with HOME=..., asks for the same installation at ...`, `could not be followed` and exit 2. The places are compared, not their names: a `HOME` that is another name of the same directory is no finding, and an empty one is the root directory, as the front end reads it |
| An entry its client refuses. Each client decides the kind of an entry its own way, and the entry is judged as that kind. **Claude Code** goes by `type`: without one, or with `stdio`, the entry starts a program and needs a `command` (a `url` beside it is not read); with `http`, `sse` or `ws` it is at an address and needs a `url` that is text (a `command` beside it is not read); any other `type` is no server, and so is a `url` without one of the three. **Codex** goes by `command` or `url` and reads no `type`: it refuses both together and neither, a field of the other kind (`args`, `env`, `env_vars`, `cwd` beside a `url`; `bearer_token_env_var`, `http_headers`, `env_http_headers`, `http_headers_helper` beside a `command`), `bearer_token` anywhere, and a field of another form than it reads (`enabled`, `required`, `cwd`, `url`, `bearer_token_env_var`, `env_vars` as names or tables with a `name` and a `source` of `local` or `remote`, the tables of names and values, the lists of words), a time it cannot wait for (`startup_timeout_sec` and `tool_timeout_sec` are seconds, zero or more and finite; `startup_timeout_ms` is a whole number of milliseconds, zero or more; written as a whole number, each is below 2^63) an `http_headers_helper` that is not a text or is empty, and (from Codex `0.174.0` on, which the reason says; `0.173.0` ignores it) an `http_headers_helper_env_vars` that is not a list of names (texts, none empty, none with `=` or NUL) or that names any without a `url` and an `http_headers_helper` that is a whole path. For both: `args` that is not a list of words, `env` that is not a table of names and values | Correct the entry | `NOT USABLE` with the reason, and exit 2, whoever wrote the entry; a rule of a later release than `0.173.0` is said as its, on the verdict too (`codex refuses the entry from 0.174.0 on`), as the release installed is not known. Such an entry starts no server, and is counted for nothing else. Codex refuses its whole configuration over one |
| A Codex configuration with a number Codex's reader does not hold, in any table of the file: a whole number beyond 64 bits with a sign (`9223372036854775808`, `0xffffffffffffffff`), or a fraction too large for a double (`1e400`) | Correct the number | `FAIL ... cannot be read as its client reads it: it holds a ...` and exit 1, as for a file that is no TOML. Codex loads none of such a configuration, and nothing is installed into one |
| An entry named `agent-router` that is at an address, as its client decides that | Nothing | `a server at an address ... not compared with the hook`. The client connects to it and starts nothing, so no socket of this machine is its, and which installation it serves is not something its entry says |
| An entry Codex does not start (`enabled = false`) | Nothing | `disabled`. It is not compared with a hook and does not count as offering `task_submit` |
| Codex: an entry in the user's file and one in the project's | Nothing | Codex has one server of a name. In a project it was told to trust, it lays the project's entry over the user's, key by key, and status judges that one server and nothing else: the user's line says `here the project's entry is laid over it`, and a part of it that Codex never reads alone there (no `command`, a value the project replaces) is no finding. In a project it was not told to trust, the project's line says `codex reads it once it is told to trust this project`, and both are judged: the user's entry alone is what runs now, the two together what runs afterwards. Trust is read as Codex keeps it: what it says of the directory goes before what it says of the repository, and a record of the directory that says nothing of trust leaves it to the repository's |
| A hook, and an entry installed with `--submit`, for the same client | Install the entry again without `--submit` | `also offers task_submit` and exit 2. The tool is for a client without the hook: beside it, a prompt whose hook answer was lost could be handed over a second time |
| An install or a removal that was interrupted, once or several times | Run it again. No `--force` is needed for what the command itself left half done | `was installed and is gone`, `installed by an earlier version or with other options`, or `installed` |
| A bundle replacement that was interrupted or failed | Run it again | The old copy is back in its place. Where it could not be moved back, the message names where it is kept, and the next run puts it back before it does anything else |
| Remove everything | Take the include and the hooks out of the ai-rulez configuration, `ai-rulez generate`, `agent-router client remove`, delete the copy | |

`agent-router client install` and `remove` change one entry and keep every
other value of the file.

* A TOML file keeps its text. The entry's own table, with tables of its own
  below it, is cut out or appended. A comment or a blank line after it
  belongs to whatever follows it, and stays.
* A JSON file is written again from its values, so its values are kept and
  its spacing is not (the same promise `gridctl link` makes).
* A table of servers that was there before the entry stays when the entry
  goes, empty or not. Something under that name that is not a table is the
  person's, and the install is refused.
* A file this command made for its entry goes when the entry goes.
* An entry in a form it cannot cut out safely, a link in place of a file, or
  a file it cannot read, is refused with nothing written.
* A project's file that is a client's own file is not written. With the home
  directory as the project, or with `CODEX_HOME` pointing into the project,
  the command names the client's own command instead.

* An entry with a value its client refuses (`env = false`) is not the entry
  this command writes, whatever else it says, and `client status` reports it
  as not usable whoever wrote it.
* An entry this command wrote and somebody changed is theirs, also when they
  changed it into the client's plain form (the `env_vars` line taken out).
  It reads `changed since it was installed` and is not written again without
  `--force`. The plain form is `installed` only where this command wrote
  nothing, and an earlier form of its own where it wrote exactly that.
* A new file gets the mode the process's umask gives it, and a file that is
  there keeps its mode. The record of what was written is the user's alone
  (`0600`) after every write, whatever mode it was given in between.
* An entry and a file that an earlier version of this command wrote are
  taken out like its own, with the table of servers it made for them.

One installer runs at a time on a machine (a lock beside the record). The
file is read once: whose entry it holds, what the new text is and whether the
file may still be replaced are all answered from that one reading, and the
new file goes in its place only while the file still is what was read. So an
entry somebody saves while the command runs is not overwritten, at whichever
point they save it. The record is written before the file and names the entry
the file is about to lose, until the new one is in its place. Not excluded:
a client that saves the same project file in the instant of the rename.

`agent-router client bundle` makes the copy whole beside the destination and
moves it into place. It writes into no file that is already there, so a
file that has a second name elsewhere is not changed. It follows no link on
the way to a destination below the project. A replacement moves the old copy
aside, moves the new one in, and deletes the old one only then. Whatever
stops it in between, a failure or an interrupt, the old copy is moved back.
If that fails too, it stays whole where it was moved to, the message names
the place, and the next run moves it back first. One command at a time works
on a destination (a lock on the directory it lies in), so a second command
waits and never takes a copy that lies moved aside for an abandoned one. A
new copy that a killed command left beside the destination is cleared away by
the next run, when it holds nothing but what the command would write itself:
files of this bundle, word for word, or the beginning of one, in directories
the bundle has. All of it is looked at first. A directory of that name with
anything else in it, a changed file or the copy of another version, or with
a part that cannot be listed or read, is left alone, and nothing in it is
opened to look. The directory is made with the mode the umask gives.
In a replacement, every file and directory that the old copy and the new one
have in common keeps the mode it had.

Clearing away comes after the bundle is in its place and does not undo it. To
delete a copy, those of its own directories that are closed to this user are
opened as far as deleting needs it, and no other mode is changed: one that
cannot be read, and one that holds something and cannot be searched or
written in. To see that a directory is empty takes the right to read it and
no other, and an empty directory is left as it is, since whether it goes is
for the directory it lies in to allow. So a copy that can be deleted as it is,
a colleague's in a shared project for one, is deleted as it is. The directory
it lies in is never changed. A copy that cannot be deleted, in a directory
that does not allow it or with a directory of its own that cannot be opened,
stays whole, and the command says where it is (`note: ... could not be
deleted`) beside its ordinary result.

## Following a run: the gateway or the direct entry

The session follows a run with three tools: `task_status`, `task_result`,
`task_cancel`. They are served by `agent-router mcp serve`, a front end
without state or authority: every call goes to the supervisor of the
installation over its socket, where the caller is the user the system says
owns the process. A run is followed by asking again, never by one long
request.

**Through the user's GridCTL gateway.** The router is one more downstream
server of the gateway the client is already linked to. No further entry in
the client:

```yaml
# in the gateway's stack file
mcp-servers:
  - name: agent-router
    command: ["agent-router", "mcp", "serve"]
    tools: ["task_status", "task_result", "task_cancel"]
```

The tools are then `agent-router__task_status` and so on; with deferred
discovery the session finds them with `search_tools` and runs them with
`call_tool`. The command's text says so. `agent-router gateway fragment` prints
the entry and `agent-router gateway check --inbound <stack>` reads a stack for it.
The gateway starts the front end under its own account, so whoever reaches that
gateway follows and cancels the runs of the person it runs for: one gateway per
person, on this machine, behind its own credential. No child role's endpoint may
serve these tools, and `agent-router tools check` refuses one that does
([tools.md](tools.md), [ADR 0012](adr/0012-tools-endpoints-and-the-gateway.md)).

**Directly.** `agent-router client install` (project) or the client's own
command (person), as above. The tools are `task_status` and so on, shown by
Claude Code as `mcp__agent-router__task_status`.

Both at once is harmless and pointless: the same tools twice.

In neither path does a session have a tool that starts a run. `task_submit`
is offered only by an entry installed with `--submit`, for a client version
whose hook cannot be used. That is instruction-only activation: the model
decides when to call it, so it is not deterministic, and it is off unless a
person turns it on. Such a call cannot state a budget. "No tool" is not "no
way": a session that can run commands can run the command line below
([What activation proves](#what-activation-proves)).

A session the router started (`AGENT_ROUTER_CHILD` set to anything but the
empty string in its environment) gets no tools from the front end and no
match from the hook. This keeps routing out of a child's sight. The limit
that counts is the router's own lineage check. The front end reads the
variable once, when a client starts it. A gateway has one front end for
everybody it serves and cannot tell a child among them, which is why a
child's gateway must not reach the router at all (an endpoint that serves the
router's tools is given to no profile, [tools.md](tools.md)), and why a child is
started without the user's client configuration (TCD-64).

## The command line

For looking at what is there when a session does not help.

```sh
agent-router client status [--project DIR] [--dir CONFIG]   # entries, hooks, commands; exit 2 on drift
agent-router client overhead                                # the context estimate, below
agent-router task submit -- autoroute plan OPS-1240 staging # what a person types, after --
agent-router task submit --dir <installation> --router <router> --key <key> --cwd <dir> -- '<command>'   # ask again for a request
agent-router task status <run>
agent-router task result <run>
agent-router task cancel <run>
```

`task submit` reads its arguments as the hook reads a prompt, from the
current directory or `--cwd`. A refusal is the `RouterError` on standard error
and a failing exit status. Every one of these takes `--dir` for an
installation that is not the default one.

A request that was sent and not answered is reported as that, with the key it
was sent under and the command that asks again
([When the answer does not come](#when-the-answer-does-not-come)). Without
`--key` the key is made up for the call, so it is printed before it is lost.
`--router` names the router a request is for; a supervisor that greets with
another name is not asked. The command line submits under the account that
runs it, like every front end.

## What activation proves

The hook makes activation deterministic. It does not make it proof that a
person asked. The difference matters for whatever costs money or changes
something.

What holds, and is tested:

* A prompt that does not begin with the command never reaches the router.
* A prompt that does is handed over by a program, from the typed words alone,
  or it is stopped.
* The session's model has no tool that starts a run in the default
  installation, and no tool call states a budget.

What does not hold:

* **The router authenticates an account, not a person.** The supervisor
  answers the user the system names at the other end of its socket. Every
  program of that account is that user. A session that can run commands can
  run `agent-router task submit --budget 5 -- autoroute ...`, or the hook
  itself with an event it wrote, and the router cannot tell either from the
  person's own typing.
* **The client decides what it reports as a submitted prompt.**

| | Claude Code `2.1.334` | Codex `0.172.0` |
| --- | --- | --- |
| What the hook is run for | A typed prompt. By its documentation also: a scheduled task or `/loop` iteration firing, a background sub-agent reporting back to its session, and a message another session sends to the main conversation | The user input of a turn, including input added to a turn that is running. Read from its source at the tag |
| A sub-agent's prompt | Marked with `agent_id`. Never matched | Marked with `agent_id`, the thread's id. Never matched |
| The main session under a named agent | `agent_type` without `agent_id`. Read (observed with the pinned version) | Not a separate case |
| Can the session run the command line itself | Yes, wherever its shell tool is allowed to | The same |
| Text of the first row's other cases that begins with the command | Matched like a typed prompt. What those events hold is not documented, and was not observed | Steering input is a person's own |

So an amount stated with a request is the account's statement and not a
person's signature. [ADR 0005](adr/0005-untrusted-output-evidence-and-review.md)
says the same of the session: the router cannot tell a typed amount from one
that was made up. What stands whoever asked:

* The trusted policy's ceiling on what one run may spend, and its bounds on a
  run's agents. A request can lower the ceiling and never raise it
  ([ADR 0010](adr/0010-budgets-usage-log-and-reports.md)).
* The router's authorization of caller, project, workspace and mode, and the
  gates between a patch and a merge request.

What does not stand: the ceiling is per run. Nothing in the MVP's policy
limits how many runs an account starts.

An installation that needs a person's decision for each submission cannot get
it from these parts. It needs a channel a session cannot write to, which is
left to TCD-69 (ADR 0011, "Left to later tickets"). Until then the ceiling in
the trusted policy is to be set to what an unattended session may spend on a
task, and execute mode is to be allowed only where that is acceptable.

## What it adds to a session's context

`agent-router client overhead` prints the numbers the usage log keeps
(`client_overhead`, [ADR 0010](adr/0010-budgets-usage-log-and-reports.md)).
What an activation adds depends on how the person asked and on how the hook
is installed, so it is three numbers and not one:

| | Tokens | Basis |
| --- | --- | --- |
| Present for every prompt: the three tools and the server's instructions | about 790 | Estimated: bytes handed to the client, three bytes to a token |
| Added by the hook to an ordinary prompt | 0 | Measured: the hook prints nothing (`tests/test_hook.py`) |
| Added to `autoroute <task>` (`prefix`): the hook's block about the run | about 250 | Estimated, the same way |
| Added to `/autoroute <task>` or `$autoroute <task>` (`native_command`): the command's own text, which the client loads because its command was typed, and that block | about 1270 | Estimated, the same way |
| Added with `--routed stop` (`stopped`) | 0 | By construction: the prompt is kept from the model, and the person reads the answer |

The command itself adds nothing to an ordinary prompt, and nothing to the
bare prefix: it is generated with `disable-model-invocation: true` for Claude
Code and `allow_implicit_invocation: false` for Codex, so neither client
lists it to its model or loads it unasked. No client was asked for these
numbers. A client's own count (Claude Code shows one under `/context`) is the
measurement, and it also tells whether the client loads tool definitions at
once or on demand. The measurement, with the activation it was taken for, is
part of this ticket's acceptance in a fresh session; an estimate cannot stand
in for it. With `--submit` the first number is about 1620.

## What was proven, with which version

| Component | Version | Proven here | How |
| --- | --- | --- | --- |
| ai-rulez | `5.15.0` | What it generates from the bundle and the example configuration, in a project and at user scope; that it keeps unrelated hooks, permissions, MCP servers and instruction files; drift, upgrade, removal | `tests/test_bundle.py` runs the release; the pipeline installs it |
| MCP Python SDK | `2.3.0` | The front end over standard input and output, with the SDK's own client | `tests/test_server.py` |
| GridCTL | `v1.0.0-rc.3-9-gc1af8634` | The front end as a local-process server of a gateway: the three tools listed under their gateway names to an MCP client at `/mcp`, and the status of a run carried through from the supervisor | `tests/test_gridctl_live.py`, on a gateway the test starts; run with `AGENT_ROUTER_LIVE_GRIDCTL` naming the program, which CI does not do ([tools.md](tools.md)). First by hand on 2026-12-03. The user's own gateway was not changed |
| Claude Code | `2.1.334` | The hook's answers to events in the shape its documentation gives; the generated skill and hook entry in the documented form; the entry `claude mcp add` writes, and where, with and without `CLAUDE_CONFIG_DIR` | `tests/test_hook.py`, `tests/test_bundle.py`, `tests/test_install.py`; the native command by hand in a scratch home on 2026-12-03. In review the pinned program was run without a model call against the reference ledger: a typed command became one accepted run, a refused plan blocked the prompt, and a main session started with `--agent` sent `agent_type` without `agent_id`. **Not yet run in a live session with a model** |
| Codex | `0.172.0` | The same, against its documentation and the event schema in its source at that tag; the entry `codex mcp add` writes, and where, with and without `CODEX_HOME`; which variables it hands on to an MCP entry (its source, `codex-rs/rmcp-client/src/utils.rs`) | The same tests; the native command by hand in a scratch home on 2026-12-03. In review the pinned program was observed starting an entry: `AGENT_ROUTER_CONFIG_DIR` was absent, and present with `env_vars` naming it. **Its hook was not yet run in a live, trusted session** |

A live session with a successful plan needs a supervisor to answer, which is
TCD-69. Until then the acceptance item "fresh sessions demonstrate bypass,
routing and plan-only output" is open. To be observed there, per pinned
version, and written into this page: the ordinary bypass, the bare and the
native activation, the run and its result as the session shows them, the
client's own count of the context overhead for each activation, and what the
hook is given for prompts no person typed. Until then the limits below are
stated from the documentation and the source, not from a session.

## Limits

1. **The hook does not prove that a person typed the command.** Claude Code
   fires it for more than typed prompts, and a session that can run commands
   can submit through the command line as its user. See
   [What activation proves](#what-activation-proves) for what holds instead.
2. **Codex runs a hook only after the person trusted it** (`/hooks`), and
   skips a new or changed one until then. After every install and every
   upgrade of the hook line, a prompt with the command reaches the model
   unrouted until the hook is trusted again. The command's text then says
   that the hook's answer did not come and stops. Codex reads a project's
   `.codex/` only in a trusted project.
3. **A hook that cannot answer lets the prompt through.** Both clients go on
   with the prompt when a prompt hook fails: it cannot be started, it exits
   with an error, it is killed, or the client's own timeout for it passes.
   Claude Code then discards the hook's output and the prompt reaches the
   model without it; Codex reports the failed hook and continues. What is
   done about it here:
   * The hook stops itself after ten seconds, wherever it is, and answers
     with what it knows. The entry gives it thirty, so the client's timeout
     is not what ends it.
   * A hook line the program refuses is reported by `client status` as
     `NOT USABLE`, with exit 2, before a prompt meets it.
   * Claude Code `2.1.295` and later can be told to stop the prompt instead
     (`"onFailure": "block"` on the handler). ai-rulez `5.15.0` has no key
     for it and drops an unknown one, so the generated entry cannot say it. A
     person who wants that gate writes the handler by hand in place of the
     generated one, and is then its writer. Codex `0.172.0` has no such
     setting.

   A prompt that arrives without the hook's block is therefore no proof of
   anything. The hook may not have run, or the router took the task and the
   client dropped an answer that came too late. A prompt typed with the
   client's own command still loads the command's text, which says exactly
   that: it is not known whether the task was handed over, do not do it, do
   not hand it over another way, and look at `agent-router client status`.
   A prompt typed with the bare prefix loads no such text. For it the same
   is said in the instructions of the MCP entry. Both are instructions to a
   model and nothing more.
4. **No hook can rewrite a prompt or choose the model.** See "What happens to
   a prompt" for what follows from it, and `--routed stop`.
5. **Without the hook there is no deterministic activation.** The command's
   text is an instruction to a model, and a client loads it only when its own
   command was typed (`/autoroute`, `$autoroute`). It says: no
   `[agent-router]` block, nothing is known, stop. An entry installed with
   `--submit` is the one case where the text and the entry's instructions
   let the model hand the task over, once, with `task_submit`. That is for a
   client that has no hook, and `client status` reports a hook and such an
   entry together as a fault. `agent-router client status` shows a client
   without the hook as `not set up`, and recognizes only a handler whose
   program is `agent-router-hook`. A file a hook may be in that is there
   and that the command cannot read is named (`FAIL`, exit status 1) and
   the hook is then `not known`, not `not set up`: what the client makes of
   such a file is not checked.
6. **`gridctl link` has no Codex target** at the pinned version; its gateway
   entry is kept by hand.
7. **The versions are pins, not ranges.** Another version may work. The
   bundle's `manifest.toml` names what it was tested with, and nothing checks
   a client's version at run time.
8. **Linux only.** The supervisor's socket answers its own user and nobody
   else, and it knows who that is from the kernel (`SO_PEERCRED`). On a
   system that does not say who is at the other end, the listener does not
   start and a front end does not ask.
9. **The socket is found by the installation's name and the user's home
   directory.** It is
   `~/.local/state/agent-router/run/<a digest of the configuration directory's absolute path>/supervisor.sock`,
   in a directory of that user alone. Nothing of the configuration is read
   to find it, and nothing of the installation has to be writable, so a
   document the router refuses, or a state directory it will not move to,
   does not hide a running task. What follows from it: the supervisor and
   every front end must have the same `HOME` (both clients hand it on), the
   place does not follow `XDG_STATE_HOME`, an installation reached under two
   names (through a link) has two places, and a home directory shared by two
   machines has one place for both.
10. **A router's name ends with its state directory, and says no more than
    that.** The name a supervisor greets with is kept beside its runs. A
    state directory that was emptied or exchanged is another router, and a
    command printed for the earlier one is refused there and not carried
    out. A state directory that was restored from a backup or copied has the
    old name and not the later runs: the recovery command can start a task
    again there. See "When the answer does not come".
11. **What the hook remembers of a prompt is a note below the home
    directory.** It covers a prompt delivered again under the same key, to
    the same user with the same `HOME`, on the same machine, within thirty
    days, whichever installation is selected. An event without a session
    and a prompt id gets a key of its own every time, and no note finds it
    again. A run of the hook that cannot read the note at all does not know
    where an earlier run sent the request: the command it prints names the
    installation selected now, and no router, and reads the note itself
    before it sends anything. The note directory and the lines of a note are
    read by every later version of the hook: a whole line a version does not
    know, wherever in the note it lies, makes the note one it cannot read,
    and it then sends nothing. A key is one request's for as long as its
    note is kept: the same text under the same prompt id from another
    directory is refused, and typed again it is a new request.
12. **`client status` reads what an entry says, not what its client decided
    about it.** Codex keeps "disabled" in the entry and "trusted" in its
    user file, and status reads both. Claude Code keeps "disabled" in its
    settings and asks a person to approve a project's servers; neither is
    read, so an entry of Claude Code counts as started, and of two entries of
    one name, a project's and the user's, both are judged. For Codex, status
    reads the user's file and the file of the project directory it is run
    for, not a `.codex/config.toml` in a directory between that one and the
    repository's root. It judges the kind of an entry as its client decides
    it and the fields named above, not every field a client has: what the
    client itself says of the entry (`codex mcp get agent-router`,
    `claude mcp get agent-router`) is the last word. The kinds were read off
    Codex `0.172.0` and Claude Code `2.1.335`, by those commands in scratch
    homes.
