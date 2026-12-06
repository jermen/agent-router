# ADR 0011: Explicit activation and the client side

Status: accepted (TCD-70). Amended by ADR 0023 (TCD-88): what the session does
with a result's answer and its delivery into the working tree.

## Context

ADR 0008 left three things to this ticket: the exact form of prefix
activation in each client, how a person states a budget with the command, and
the socket protocol of the front ends. ADR 0002 named the files of a client
that somebody has to write, and ADR 0007 listed what the pinned versions of
ai-rulez, GridCTL, Claude Code and Codex can and cannot do.

Two facts about the clients shape everything here, and both were read from
their documentation and, for Codex, from its source at the pinned tag:

* A command or skill is text for a model. Whether a prompt "begins with
  autoroute" is then a model's opinion, and no two readings are guaranteed to
  agree.
* Both clients run a program for every prompt a person submits
  (`UserPromptSubmit`) and hand it the prompt's text. The program can add
  context or stop the prompt. It cannot rewrite the prompt, take it away from
  the session's model, or choose a model.

[clients.md](../clients.md) is the user's side of this record: syntax, files,
commands, and what was proven with which version.

## Decision

### A program decides that a prompt asks for routing

Activation is `agent-router-hook`, the program both clients run for a
submitted prompt, and not the command's text.

* `client.activation` decides from the prompt's text and the installed
  convention and from nothing else: the phrase at the very beginning, without
  regard to case, to a word boundary, the longest phrase first. The beginning
  is the first character of the first line that is not a space or a tab; a
  line break before the phrase means it is not at the beginning. It imports
  nothing of the router.
* An ordinary prompt is answered with nothing. The hook prints nothing, asks
  no router and loads no module of the router beyond itself
  (`tests/test_hook.py::test_an_ordinary_prompt_loads_nothing_of_the_router`).
  "No router, classifier or delegated call for an ordinary prompt" is
  therefore a property of a program and can be tested.
* A prompt that matched is handed to the router by the hook itself
  (`client.routing`). The request holds what the person typed and where: the
  mode is the phrase's, the task is the text after it, the budget is the typed
  `--budget`, the project is the nearest `.agent-router/project.yaml`, the
  working directory is the client's. The model of the session contributes
  nothing to it and first hears of the task when it is told the run.
* From the moment a prompt matched, the hook never lets it through as an
  ordinary prompt. Accepted, it comes with the run. Refused, unreachable or
  failed in any other way, it is stopped. This is T22: a failed routing
  request is not executed another way, and here that does not rest on a model
  obeying. It rests on the hook answering, which is the next section's
  subject.
* Only a prompt submitted in the main session is read. An event of a
  sub-agent is never matched: both clients mark one with `agent_id`. An
  `agent_type` without an `agent_id` is the main session under an agent the
  person chose (`claude --agent`), and it is read. Nothing is matched in a
  session the router started (`AGENT_ROUTER_CHILD` set to anything but the
  empty string).
* The client's own spelling of the bundle's command (`/autoroute`,
  `$autoroute`) stands for the first prefix, so the native command and the
  common prefix are one thing with one behaviour.

The generated command stays, as text for the session's model: what the
`[agent-router]` block means, how to follow the run, and that a missing block
means the hook's answer did not come: it is then not known whether the task
was handed over, and the task is not to be done. It is generated so that
neither client offers it to its model unasked.

What a client cannot do is not assumed. A routed prompt still reaches the
session's model; that it leaves the task alone is an instruction, and the run
does not depend on it. `--routed stop` stops the routed prompt too, for an
installation that wants no instruction in that place.

### The hook answers in its own time, and says what it knows

A client gives a hook a time and goes on with the prompt when the hook has
not answered: Claude Code discards the output of a prompt hook that reached
its timeout, and Codex marks it failed and continues. For a prompt that asked
for routing that is the one outcome nothing may have.

* The hook has one deadline, ten seconds, counted from the moment it
  recognized the command (`client.deadline`). It covers everything after
  that: loading the router's code, finding the project, finding the
  supervisor and the whole exchange. A timer interrupts whatever is running
  when it is up. The installed entry gives the hook thirty seconds, so the
  client's timeout is not what ends it.
* The socket has one deadline per operation as well (`wire.SocketTasks`):
  connecting, the greeting, sending and reading the answer together, and not
  a fresh one for every read.
* A front end tells three failures apart. `Unsent`: nothing left the process,
  so no router acted. `Unanswered`: the request was on its way and nothing
  settles it. No usable answer came back, or the router answered that it
  failed while it served the request. Nobody on this side knows whether it
  was carried out. Any other refusal is the router's own answer: it did not
  carry the request out.
* An error is not proof that nothing happened. A router can record a run and
  fail before it has made the receipt, so the supervisor answers a failure
  while serving as `unknown` and never as an error a caller would read as
  "nothing was started" (`wire.answer`). An `internal` error is treated the
  same, however it arrives.
* "Not routed" is said only for the first and the third, and for the third
  only when nothing sent before is still open. The router judges each asking
  by what holds when it arrives (grants and workspace before the key), so a
  refusal of a second asking does not say what became of the first. The hook
  keeps "not known" until a receipt: a later attempt that reaches nobody, or
  is refused, does not make an earlier one undone (`routing.Handoff`).
* For the second the hook says that it does not know, tells the person not
  to type the task again, and gives the command that asks again:
  `agent-router task submit --dir <installation> --router <router> --key ...`.
  It pins what the request was sent to. The installation is resolved once,
  when the hook starts, used for every attempt and printed as an absolute
  path, so the command does not depend on the shell it is run in. The router
  is the name the supervisor greeted with; another store at the same place
  is not asked (next section). Asked again with the same key the same router
  answers with the run it has or takes the task once (ADR 0004). A new
  prompt would be a new key, and that is how a task would be started twice.
  While it has time the hook asks again itself under the same key.
* What a run of the hook knows does not end with its process. A prompt can
  reach the hook more than once (an event delivered again, two hook entries
  of one client), and every run makes the same key of it. A request is
  therefore noted (`client.notes`): a file of the user's alone, named after
  the key, that says `asked`, the request's fingerprint, the installation
  and the router, and after a receipt the run. It is written when the router
  has greeted and before the
  first byte of the request leaves (`SocketTasks(greeted=...)`), and a note
  that cannot be written then stops the request. So at every moment at
  which a router can have the request, the note names that router, whatever
  stops the hook afterwards. A run that finds `asked` starts from "not
  known" and goes on with that installation and that router, whichever
  installation its environment selects by then: the notes are in one place
  for all installations of a user. A run that finds a run still asks, and
  falls back on the note only when the router gives no answer or refuses the
  later asking. A note is only added to, so a line that could not be written
  leaves the earlier ones, and the last whole line is what it says, with all
  of the note read to find it. No line is written that would make the note
  longer than it is read, and a confirmation that cannot be kept (neither
  the note's time set nor the line written again) is an error and not a
  confirmation. What a note says holds whoever uses it, and
  is kept by the note itself (`Note.write`, `settle`, `drop`): it is of one
  request, so a request with another fingerprint is not written into it and
  therefore not sent, because under the old key it would go where the first
  one went and be started there if the first never arrived; it names one
  destination, so no line says the request went to another installation or
  router and no receipt from another one is written into it; a run it names
  is not replaced by another; a run that sent nothing adds nothing; and only
  a note that held nothing is removed by the run that made it. A note that
  is there and holds no line of a note, or a whole line this version does
  not write, cannot be taken, and that is "where the prompt went is not
  known", never "nothing was sent": a line that was cut short is the
  beginning of a JSON document and is passed over, a whole document is a
  line somebody wrote whole, also when it lies at the end and lacks only its
  end of line (the next line added would end it), a line the reader gives
  up on (nested too deep, a number too long) is not known to be cut and so
  is not passed over either, and only a file of no
  bytes holds nothing. What a note says is said of a prompt only once the
  prompt's request was compared with the one the note is of: the hook makes
  the request in every run, also when it could only read a note another run
  held, and a run with no request to compare, or stopped before the
  comparison ended, names the note's request as the earlier use of the key.
  The hook's deadline can stop a run between any two steps, so what a run
  says of an earlier request (its run, and the installation to follow it
  in) is read from one line of the note at the moment of the answer, never
  from what the run had copied out of it or from the installation selected
  now. What a run did itself is one value, said at the one place from
  which a request can leave (a router greeted, the note is about to say
  where it goes, and the transport sends next): stopped before it, the run
  sent nothing and says that of itself; stopped after it without an answer,
  the request was sent or was just about to be; that it asked is said only
  of an asking a router answered. A run that was stopped says nothing of
  the prompt beyond that, and in particular not that typing it again is
  safe: a run that waited for the note has it the moment the stopped one
  lets go, and sends, so the stopped run gives the key and the person is
  not sent back to the keyboard. The same holds for a run that was refused
  for now (no router reached, no greeting in time, a code to retry): the
  refusal is of one asking, the waiting run asks a moment later, and a
  durable "refused" line in the note would only make a transient refusal
  final. So that run keeps the code, says what it did itself and gives the
  key; "this prompt started no run" is said only of a refusal that holds
  for whoever asks the same installation under the same policy (another
  installation, selected by a second hook entry, is another router and can
  answer otherwise). One
  run at a time
  holds a note, so two runs for one prompt take their turns, and a note is
  forgotten thirty days after it was last written or confirmed, by whoever
  holds it then. The command a person runs with a key
  (`agent-router task submit --key`) is one more run for that key and goes
  by the note in the same way, before it sends anything: the command a hook
  prints when it could not read its note names the installation selected
  then, which is a guess, and a guess does not get a request. A run that
  could not look for a note (it cannot be kept, another run holds it past
  the deadline, the hook failed first, the router's code could not be
  loaded) sends nothing, says only what it did itself, and gives the person
  the command with the prompt's key: an earlier run may have handed the
  prompt over, and a prompt typed again would be a second task. What that
  command needs is made of the event with the standard library alone
  (`client.again`, `basics`). The note directory and the lines of a note are
  an interface between versions of the hook from the first one that is
  installed anywhere: a later version reads them, and a whole line it does
  not know, wherever it lies, makes the note one it cannot read. The command
  refuses a task that differs from the one its key was used for as a router
  does (`idempotency_conflict`), without asking one, and says that a request
  went elsewhere than `--dir` names only beside a receipt or when no router
  answered, so that a router's refusal stays the one JSON document it is.
* A request that could not be asked for again is not sent: a task whose text
  holds a NUL character is refused first, because no command line carries
  it.
* The key is made from the client, the session, the prompt's id as the client
  gives it and the prompt's text. Codex gives the id of the turn, and a turn
  takes more input while it runs, so without the text two different commands
  in one turn would be one key and the second would be refused.

What is left when the hook cannot answer at all (it cannot be started, it is
killed, the machine stalls past thirty seconds) is the client's behaviour, and
both clients then let the prompt through. Claude Code can be told otherwise
(`onFailure: "block"`, from `2.1.295`); the pinned ai-rulez has no key for
it, so the generated entry does not say it ([clients.md](../clients.md),
limit 3). `client status` runs the hook's own reader over every installed
handler and reports one it refuses before a prompt meets it.

### What activation proves

The hook makes activation deterministic. It is not proof that a person
asked, and nothing in this record says it is.

* The supervisor authenticates an operating-system account, read from its
  socket. Every program of that account is that user to it. A session that
  can run commands can run `agent-router task submit`, or the hook with an
  event it wrote, and neither can be told from a person's typing. The
  command line is a front end like the others, and taking it away would
  change nothing: the socket is the account's.
* A client decides what it reports as a submitted prompt. Claude Code
  documents events that no person typed (a scheduled task or loop iteration,
  a background sub-agent's report, a message from another session). Where
  such text begins with the command it is matched.
* So the hook gives determinism, and the router's authorization gives the
  boundary: caller, project, workspace and mode, and the trusted policy's
  ceiling for one run, which a request can lower and never raise. An amount
  stated with a request is the account's statement (ADR 0005 already says
  the router cannot tell a typed amount from one that was made up).
* Not bounded by anything here: how many runs an account starts.

No guess at "was this typed" is offered as a boundary. A check of that kind
inside the hook or the command line would run in the process it is meant to
judge.

### A session's tools follow a run and do not start one

The MCP front end (`agent-router mcp serve`) offers `task_status`,
`task_result` and `task_cancel`. It offers `task_submit` only when it is
started with `--submit`.

* In the default installation a session's model has no tool to start a run
  with. A prompt that did not pass the hook does not become a run through
  what a model makes of it or of a tool's output. A session that can run
  commands has the command line, as the section before says.
* `--submit` is for a client version whose hook cannot be used. It is
  instruction-only activation, said to be that, and a person turns it on. It
  is an alternative to the hook and not an addition to it. Beside a hook, a
  prompt whose hook answer was lost could be handed over a second time, so
  `client status` reports the two together as a fault.
* What the front end tells a client about a prompt that came without the
  hook's block depends on which of the two the installation has
  (`server.instructions`). With the hook: the answer did not come, the
  router may have the task all the same, so it is not known whether it was
  handed over; say that, do not do the task, do not hand it over another
  way. With `--submit`: there is no hook whose answer could be lost, hand
  the task over once. The command's text says the same.
* A tool call never states a budget. The contract has the field for the hook
  and the command line, where a person typed it; the front end leaves it out
  of the tool's schema and refuses a call that sends it. An amount is consent
  to metered spending (ADR 0005), and a tool call is a model's word.
* A child of the router gets no tools and a `recursion_denied` for any call.
  The router's lineage limits are the authority; this keeps the tools out of
  sight. The front end reads `AGENT_ROUTER_CHILD` once, when it is started,
  so it says something about the process that started it and nothing about
  the callers of a gateway it sits behind.

Every answer of a tool is a contract or a `RouterError` marked as an error.
Nothing is raised to the client, so there is no second kind of failure for a
model to interpret.

### One interface, three front ends, one socket

`interface.OPERATIONS` defines submit, status, result and cancel once: name,
what it takes, what it answers. The MCP tools, the socket protocol and the
command line are made from it.

A front end holds no state and no authority. It asks the supervisor of the
installation over a Unix socket (`interface.wire`). The supervisor speaks
first:

```
greeting  {"v": 2, "router": "<name>"}
request   {"v": 2, "op": "task_status", "arguments": {...}}
answer    {"v": 2, "outcome": "done",    "result": {...}}
          {"v": 2, "outcome": "refused", "error": {...RouterError...}}
          {"v": 2, "outcome": "unknown", "error": {...RouterError...}}
```

One request and one answer per connection, one line of JSON each, validated as
the operation's contracts on both sides. `refused` is the router's statement
that it did not carry the request out. `unknown` is its statement that it
failed while serving and cannot say. A request names no caller. The
supervisor serves one principal and answers only connections of its own user,
which it reads from the socket (`SO_PEERCRED`). A peer the system cannot name
is not that user: on a system without the call the listener does not start
and a front end does not ask, so the router's socket needs Linux. A front end
that cannot reach a supervisor answers `router_unavailable` and does nothing
else instead.

**Where the socket is.** An installation is named by its configuration
directory. The socket is in a directory of the user's alone, below the home
directory and named after a digest of the installation's absolute path
(`wire.socket_of`):
`~/.local/state/agent-router/run/<digest>/supervisor.sock`. A front end
arrives there from the name and the home directory. It reads no document.

* Nothing an operator saves hides the runs a supervisor still serves. An
  earlier form of this record found the socket through the state directory
  named in the bindings. A running router refuses a change of that value
  (ADR 0009) and goes on with the directory it has, while a front end
  followed the new value at once and found nobody: status and cancel of a
  live run were cut off by a change that had been refused. Admitting a
  configuration is the supervisor's work, and finding the supervisor may not
  depend on a document it has not admitted.
* Nothing of the installation has to be writable. ADR 0009 allows a
  configuration directory that root keeps for the user, so the socket is not
  put into it.
* It depends on nothing a client may or may not hand on. Codex starts an MCP
  entry with `HOME` and little else, so the place is not an XDG location.
* It is outside a child's filesystem boundary like the state directory
  (ADR 0006): a child sees nothing of the user's home. This replaces ADR
  0001's "in the state directory".

**Which router answers.** The greeting names the router: the store of runs
behind the socket (`wire.identity`, a random name kept in the state directory
beside the runs, made once). A front end reads it before it sends anything.
An idempotency key means something to one store only. So a front end that was
told which router a request is for (`--router`, or the router of an earlier
attempt) does not ask another one: a state directory that was emptied or
exchanged greets with another name, the request is not sent, and the front
end says which router is there. Without this the command that "asks again"
would start the task anew in a store that does not know the key.

What the name proves is that the answering supervisor serves the state
directory in which the name was made. It does not prove that this directory
still holds every key it ever took. A state directory restored from a backup
or copied carries the name and lacks what came after the copy; asked with a
later key it takes the task as new, with a receipt that says `created`. The
guarantee of the recovery command is therefore: **the same run or one start,
as long as the history of the store behind the name is unbroken.** This
protocol cannot check the condition, and the documents do not promise more.
Keeping it is the store's work (TCD-69, below): a store that cannot show its
history is continuous is another router and takes another name, or does not
create on a key it is asked for with `--router`. The name is written whole or
not at all (written beside its place and linked into it), so a start that was
interrupted leaves no file that a later start refuses.

A front end and a supervisor of different protocol versions do not talk: a
greeting that is not this version's is `Unsent`.

So a reconnect, a second session and a restarted client reach the same runs,
closing a session ends none, and no MCP request waits for a run.

The listener's side of the protocol is here (`wire.Listener`, `wire.answer`),
with the reference ledger behind it in the tests. The supervisor as a process
is TCD-69. A listener ends its own thread before it closes its socket: closed
under a thread that is on its way into the wait for a connection, the socket
would leave that thread with a descriptor's number, which the next socket of
the process gets, and the thread would take that one's connections. A thread
that has not ended in time is an error of `close`, which then leaves the
socket open and at its place.

### One writer for each entry, revised

ADR 0002's table stands, with three corrections from what the pinned tools
do.

| Artifact | ADR 0002 said | Now |
| --- | --- | --- |
| Hook entry | ai-rulez, from `[[hooks]]` of the bundle | ai-rulez, from `[[hooks]]` of the project's or the person's own ai-rulez configuration. An include brings content only |
| Direct MCP entry in a client's own file (`~/.claude.json`, `~/.codex/config.toml`) | `agent-router client install` | The client's own command. Both clients rewrite that file while they run; a second writer would lose to them or corrupt it. `client status` reads the file and prints the command |
| Direct MCP entry in a project (`.mcp.json`, `.codex/config.toml`) | `agent-router client install` | Unchanged |

`agent-router client install` owns exactly one entry per file and proves it:
the new text, read as the client reads it, must be the old settings with that
entry set or gone, or nothing is written. What it wrote is recorded for the
machine, so an entry it did not write (a gateway's, under the same name) and
one that was edited since are both left alone until a person says otherwise.
An entry that starts the same server reads as installed on every machine,
whoever wrote it, the client's own command included.

What the proof cannot see is covered apart from it:

* Text that is not a value. A TOML file is changed as text: the entry's own
  table is cut out, and comments and blank lines after it stay with what
  follows them.
* What was there before. A table of servers that existed stays, empty or
  not, and one of another type is refused.
* Another writer at the same time. One installer runs at a time on a
  machine. The file is read once, and whose entry it holds, what the new
  text is and whether it may still be replaced are answered from that one
  reading: an entry saved between two readings cannot be taken for the one
  that was judged. The record is written before the file and names the entry
  the file is about to lose until the new one is in place, so an install
  that was interrupted, however often, is finished by running it again.
* What an earlier version wrote. A record without the later fields is read
  for what it says: a file made for the entry had its table of servers made
  with it.
* What the process was told about modes. A new file and a new bundle
  directory get what the umask gives; a file that is replaced keeps the mode
  it had, and so does every file and directory a new copy of the bundle has
  in common with the one it replaces. The record of what was written is the
  one exception: it is the user's alone after every write.
* Whose change it is. An entry this command wrote and somebody changed is
  theirs, whatever they changed it into, the client's plain form included.
* Whose file it is. A client's own file is found where the client keeps it
  (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`), and a project's file that is that file
  is not written.

The hook and the entry each name the installation they belong to
(`--config-dir`, `--dir`), or both take it from the environment. The
environment is not the same for both: a client hands all of it to a hook,
Claude Code hands all of it to an MCP entry, and Codex hands an entry a
short list and what the entry asks for. The entry this command writes for
Codex therefore asks for the variables that select an installation
(`env_vars`). `client status` works out where each hook and each entry
arrive as their client starts them and compares that, because a hook that
hands tasks to one supervisor and tools that ask another lose the run. What
is compared is where the socket is (`install.listens`, `install.at`), not
the installation's name alone: the socket's place is the name and the home
directory, an entry can set a home of its own, a home that is another name
of the same directory is the same place, and an empty `HOME` is the root
directory for the front end and so for status. It also reads a hook line as
a shell would, and reports one a shell cannot read; it reports an entry its
client refuses, whoever wrote it; and it leaves out an entry that says its
client does not start it.

What status judges is the server a client makes of its files, not each file
alone (`install.as_read`). Codex has one server of a name: in a project it
was told to trust it lays the project's entry over the user's key by key,
and elsewhere it reads the user's file only. Both were observed with
`codex mcp get` at the pinned version, as were the forms of an entry it
refuses and how it reads trust (the directory's record before the
repository's, and a record without a word on trust as none). Every file is
still listed for whose it is, and only an entry that counts is judged: a
file whose entry another one stands in for can hold a part that is no
server alone. An entry is judged as the kind of server its client takes it
for, which the two decide differently: Claude Code by `type` alone (none or
`stdio` starts the `command`; `http`, `sse` and `ws` connect to the `url`;
any other is no server), Codex by `command` or `url`, refusing a field that
belongs to the other kind. An entry at an address is a server the client
connects to. It has no socket of this machine, and is compared with no hook.
Status reads the fields it names and not a client's whole schema: the
client's own word on an entry (`codex mcp get`, `claude mcp get`) is the
last one. One thing is read of a whole Codex file, because Python's TOML
reader and Codex's differ on it: a whole number beyond 64 bits with a sign,
or a fraction too large for a double, anywhere in the file, and Codex loads
none of it. Such a file is one that cannot be read as its client reads it
(`install.codex_toml`), for status, for an installation into it and for
the question whether Codex trusts the project.

The bundle comes with the router package (`agent_router/client/bundle/`) and
is copied into a project by `agent-router client bundle`. The copy is made
whole beside its destination and moved into place: no file that is there is
written into and no link below the project is followed on the way. A
replacement is two moves, the old copy aside and the new one in, because the
pinned Python has no call that exchanges two directories. The old copy is
deleted only after the new one is in place. Any failure or interrupt in
between moves it back, and when that fails too it stays whole under a name
the message gives and the next run restores it first. The directory the
destination lies in is locked for all of it, so "a copy lies moved aside"
means that a command was killed, never that one is between its moves. What a
killed command left is cleared away only when all of it could be looked at
and it holds nothing the command would not write itself, and clearing away
changes nothing outside the copy it deletes and no mode inside it that does
not stand in the way: a copy that cannot go stays whole and is named, after
a result that is about the bundle alone. A
local ai-rulez
include must lie inside the project, and a copy taken from the router is the
bundle that router was tested with. The bundle's `manifest.toml` states its
version and the versions it was tested with; the hook passes the bundle's
version to the router with every request (`ClientInfo.bundle_version`).

The pinned ai-rulez (`5.15.0`) is a development dependency, and the tests run
it: what it generates from the bundle is asserted, not described.

## Consequences

* An ordinary prompt costs one process start and no context. What the
  installed entry adds to every prompt is the three tools; it is stated as an
  estimate (`agent-router client overhead`) until a client measures it. What
  an activation adds is stated per way of asking: the bare prefix, the
  client's own command, and a stopped prompt.
* Deterministic activation exists exactly where the hook runs. A client
  version without the event, a hook the person has not trusted (Codex), or a
  hook that cannot answer, leaves instructions. A prompt typed with the
  client's own command loads the command's text, which refuses to do the
  task and names the missing hook. A prompt typed with the bare prefix loads
  nothing; for it there is one sentence in the MCP entry's instructions.
  Both are instructions to a model and are called that.
* A person can be told "it is not known whether the router took this task".
  That is the price of not saying "nothing was done" when it is not known.
* The router's socket works on Linux only.
* The socket's place depends on `HOME`. A supervisor and a front end with
  different home directories do not meet, and the front end then says that
  no router is running and sends nothing. An installation reached under two
  names has two places; the installation's lock (TCD-69) decides that there
  is one supervisor.
* Protocol 2 does not talk to protocol 1. Front ends and supervisor are one
  package and are upgraded together.
* A router's name ends with its state directory. A recovery command printed
  for an earlier store is refused by the next one, and the person is told
  which router is there. A store that went back in time under its old name
  is not told apart, and the recovery command can start a task again there.
* Every routed prompt leaves a small file in the user's home for thirty
  days, and the hook writes it before it sends. A hook that cannot write
  there routes nothing.
* A project's `.mcp.json` can be committed with the plain entry. An entry
  with `--dir` names a path of one machine.
* Nothing checks a client's version at run time. The pins are what was
  tested.

## Left to later tickets

| What | Owner | Constraint |
| --- | --- | --- |
| The supervisor as a process: start on demand, lock, idle exit, serving `wire.Listener` over the persistent ledger | TCD-69 | The protocol and the peer check as they are; the caller is the socket's, never the request's. It admits a configuration itself and keeps serving existing runs through a reload that was refused. It listens at `wire.make_room` of its installation and greets with `wire.identity` of the state directory whose ledger it serves, both taken while it holds the installation's lock; an operator who moves the state stops it first. Reconciling an `unknown` outcome without the person's command is its work too. **Continuity of the key history is its to keep:** a state directory that was restored, copied or forked may lack runs it once answered for, so the supervisor either gives such a store a new name (`router-id`) or refuses to create on a key that is asked for with `--router`, and its acceptance tests cover a restore and a clone with a lost receipt in between. A request does not say today that it was asked with `--router`: if the supervisor is to refuse a creation on such a miss, the protocol has to carry that, and that is part of this work |
| A person's decision that a session cannot make for them: a consent channel a session of the same account cannot write to, for submissions that may spend or execute; and a bound on what an account's runs spend together | TCD-69 for the verified principal it needs; TCD-71 for the approval itself, with ADR 0008's row on human approval | "What activation proves": until it exists, the trusted policy's ceiling is what an unattended session may spend on a task. An authenticated operation outside the model-driven interface, as ADR 0008 says of approval inside a run |
| A live demonstration in fresh Claude Code and Codex sessions: the ordinary bypass, the bare and the native activation, the run and its result, the client's own count of the context overhead for each activation, and what the hook is given for loop iterations, scheduled tasks, sub-agent reports and messages of other sessions | TCD-70 acceptance, once TCD-69 can answer | Observed per pinned version and written into clients.md; an event that is not a person's prompt and cannot be told apart is a blocker to state. The observation of the overhead stays here: an estimate cannot stand in for the client's count |
| Keeping `client_overhead` as measured; metrics, reports, `raise_ceiling` and `write_off` behind the interface | TCD-69 | ADR 0010; a raise is the owner's own word and is never taken from a tool call |
| The stack fragment that puts the router behind the user's gateway, and the check that no child role's gateway reaches it | Decided in ADR 0012 (TCD-66): `agent-router gateway fragment`, `agent-router tools check` | ADR 0007; the front end is the `agent-router mcp serve` of this record |
| Starting child runtimes with `AGENT_ROUTER_CHILD` and without the user's client configuration | TCD-64 | A child has no hook match and no router tool. Its filesystem boundary leaves out the directory of the supervisor's socket, which is below the user's home like the state directory |

TCD-64 and TCD-66 isolate child processes and gateway access, TCD-69 binds a
verified principal and persists the client's measured overhead, and TCD-75
owns the human-approved Jira posting.
