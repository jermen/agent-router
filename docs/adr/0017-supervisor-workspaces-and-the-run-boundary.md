# ADR 0017: The supervisor, the run's workspaces and what a child can see

Status: accepted (TCD-69). Amended by ADR 0023 (TCD-88): an accepted patch is
written into the person's working tree, uncommitted; the run branch stays in
the run's own repository and nothing is handed to the person's repository.
Amended by ADR 0025 (TCD-95): the planner asked again after a plan of readers
is a router node of its own, `replan`, as a planner's dispatch
(`contracts.run.REPLAN`). Amended by ADR 0028 (TCD-102): the context is read
by the readers the local bindings name, through the run's broker.

## Context

ADR 0001 gives each installation one supervisor that owns live runs and their
recovery; ADR 0004 fixes the lifecycle it serves and ADR 0011 the socket the
front ends reach it by. ADR 0006 names five controls and leaves two of them,
the source edits and the filesystem, and the mechanism of the second, to this
ticket. ADR 0014 starts a vendor client for one dispatch; ADR 0016 decides
what is dispatched and leaves the runner to this ticket. What was missing is
the process that takes a submitted run to its result, where a writer works,
how the work of several writers comes together, and what a child can see.

What has to hold:

* the person's checkout (its branch, index and files, uncommitted ones
  included) is never touched, and no program the person's repository
  configures (a hook, a filter, a text conversion, an fsmonitor) runs for a
  run; the person's repository gets the run's objects and one new branch,
  once, at the hand-over;
* writers whose scopes cannot meet work at the same time, and their work
  comes together without any of it being lost or changed;
* what a writer leaves is checked as bytes against its scope, not taken from
  its word;
* a child sees its working directory, its private directory and what its
  client needs to run, and nothing of other runs, the router's state, the
  configuration or the person's home;
* a restart repeats no dispatch and loses no result; a session that
  reconnects reads the same result; another caller reads nothing;
* every artifact is bound to its run, base, head and digest, and a reader
  works on an immutable snapshot of the exact revision;
* nothing is pushed, merged or deployed.

## Decision

### One supervisor per installation, started on demand

`agent-router supervise --dir <config>` runs `ledger.supervise.Supervisor`.
It serves the one identity the bindings give no credential, as a local
process (`auth: local_process`); an installation with none or several is not
served. When the documents, read again, bind another person, the request is
refused (`router_unavailable`) and the supervisor ends, for the next one to
start for them. In order, it:

1. takes `flock` on `<state>/supervisor.lock` without waiting (a second
   supervisor that finds it taken ends with status 0) and writes its PID there;
2. opens the store, which cuts off any earlier opening (`SqliteStore.open`);
3. recovers (`Executor.salvage`, then `Ledger.recover`). A dispatch of a run
   under way whose end was not recorded ends by its hold: never marked
   launched, it is given back; otherwise it is `uncertain`. A run whose
   hand-over was recorded (below) ends blocked with what was recorded: the
   commit, the patch, what blocked the work, the gate's decision with the
   risk it was made at, and whether the branch is in the person's repository
   as far as that can be found out. Every other run that was running is
   failed as `interrupted`.
   Nothing is dispatched or published again. Then the budget of every ended
   run is ended as the ledger says (`Executor.reconcile`): an uncertain
   dispatch is settled as uncertain, so a dispatch paid by use keeps what it
   held for a charge that may still come, and the account ends with the
   stored result and the registry kept with the run when its account was
   opened, whatever the operator changed since. What the
   ended runs left in their directories (writers' directories, snapshots,
   their clients' files) is removed (`supervise.tidy`); their repositories
   stay;
4. removes a socket an earlier supervisor left (only the lock's holder may),
   listens at `wire.make_room` of the installation, and queues the runs the
   ledger has queued.

*Amended by TCD-107, 2026-12-12.* Step 3 ends each run under way by itself
(`Executor.salvage`, `Ledger.recover_run`), no longer by one `Ledger.recover`
of all of them. A run whose holds or hand-over a failing store does not let
it end is owed rather than failed as `interrupted`. The supervisor ends it
while it serves (`Executor.settle`), and the start goes on with the others
(ADR 0029).

*Amended by TCD-108, 2026-12-12.* What a run has on the host, its directory
with the `private` and `questions` directories in it, is made only while the
supervisor's opening of the store holds it: inside the ledger's write
transaction, which checks that no later opening took the store over
(`SqliteLedger.held`), and which an opening that takes it over waits for. A
run another opening took over before that is that opening's: nothing of it is
made here, and what follows writes through the ledger, which refuses an
opening it no longer holds.

The operator's documents are read again before every submission is pinned
and before every refresh of a run (`ConfigStore.reload`, one at a time): a
restriction the operator makes reaches the runs under way at their next step.

It carries out `RUNS` (2) runs at a time, each in a thread of its own, and
ends after `IDLE_S` (900 s) with nothing asked and nothing running, or on
`SIGTERM` or `SIGINT`. A run still running then is ended by the next
supervisor as after a crash: blocked with its hand-over if one was recorded,
otherwise failed as interrupted.

A front end starts a supervisor when the socket is missing or nobody answers
on it (`wire.SocketTasks`): detached, in a session of its own, writing to
`supervisor.log` (mode 0600) beside the socket. `AGENT_ROUTER_START=0` turns
that off. The front end waits up to 15 s for a supervisor that greets on the
socket (`wire.greets`): a socket an ended supervisor left is not one. Only
connecting is tried again; a request is sent once.

The processes of an earlier supervisor are not looked for. Each dispatch's
client runs under a process supervisor of its own (`runtime.supervisor`, ADR
0014) that ends everything the client started when the router's end of its
control pipe closes, as it does when the router's process is killed. The
store can keep the PID of a dispatch (`SqliteLedger.started`) for a runtime
that has no such supervisor; none is used yet.

### The ledger and the artifacts are in the state directory

The ledger is kept in the router's SQLite file, the usage store's: one row
per run, every operation done by the reference ledger
(`contracts.lifecycle.ReferenceLedger`) inside one `BEGIN IMMEDIATE`
transaction, and a dispatch recorded in the transaction that holds it in the
budget (`Recorded`). The scenarios of the contracts run against it, closing
and reopening it included.

An artifact is kept by its content (`ledger.artifacts.Artifacts`): written
once and atomically under `<state>/artifacts/<two hex>/<rest>`, mode 0400,
named `sha256:<hex>`, and checked against that digest whenever it is read.
The ledger records each one against its run, kind, size, base and head. A
child never sees the directory.

### A run is carried out under the pins it was accepted under

A submission is pinned when it is accepted (`Configuration.pin`), and the
ledger records the versions and the authority it was pinned to. When the run
is taken from the queue, `Configuration.restore` makes the same run
configuration again: the operator documents of those versions, the project
documents at the pinned commit. When they cannot be had, the run fails and
says to submit it again. Before every step the configuration is refreshed,
and a refresh that refuses ends the run. A run whose pinned commit is no
longer in the repository fails before anything is dispatched. A commit the
person makes on top of it changes nothing for the run: it works from its pin,
and the patch is against that commit.

### The context is the request's words, for now

`intake.context.words_only` makes the request's text the run's one
requirement, redacted as every context item is. A request that names a Jira
issue is refused: it is not run without the context it asks for. Reading Jira
and OpenViking through the broker in the supervisor is a follow-up.

*Amended by ADR 0028 (TCD-102), 2026-12-07.* When the local bindings name
context readers, the supervisor reads the context with them
(`Executor._context`, `intake.context.assemble`), through a broker of the
run's on the supervisor's tools (`Tools.broker`), as the router's own
profile: the issue the request names, the issues it links to and the words
name, and OpenViking's documents when its readers are named, each held to
the grant and on record. Without readers it is the words alone, and a request
that names an issue is refused, saying what to configure. A run cancelled
while its context is read ends cancelled.

### The router's own questions are dispatches of the run

The classifier, the planner and the reassessment of the final diff are asked
as dispatches of nodes of the run's own (`classify`, `plan`, `reassess`,
`contracts.run.ROUTER_NODES`). Each is an `AgentRun` like any other: held
in the budget before it starts and settled after it ends, recorded in the
ledger, on an empty directory of its own, in a client's read-only mode. A
failed classifier is a missing claim (ADR 0015).

A question goes the way of every dispatch (`drive`): held, and asked only
when the hold is new (one held before is never asked again, and one still
open is ended); not launched, and its hold given back, when the run was
cancelled or its terms changed while it was held; marked launched before its
client starts. A dispatch whose end is not recorded ends by its hold: never
marked launched, it is given back; otherwise it is `uncertain`. That holds
for a failure of the router at any step of a question, its launch and
settlement included, and for every dispatch of a run the router fails. A run
whose end the ledger refuses is ended again with every dispatch's end, and
failing that recovered as after a restart: it never stays running.

A dispatch of a model paid by use is started only through a client that can
be held to the token limits the budget priced (`Task.input_tokens`,
`output_tokens`, `Capabilities.token_limits`). Neither Claude Code nor Codex
can be today, so such a dispatch is refused as `policy_denied` before its
launch is recorded (`dispatch.unheld`, `drive`'s `refuse`): its hold is given
back, nothing is counted, the client is not started, and the run is blocked
with that reason. Models run by subscription are not affected.

### The run's own repository, writers' directories and readers' snapshots

Everything of a run is under `<state>/runs/<run>/`:

* `git`, the run's own bare repository, of the person's object format (SHA-1
  or SHA-256). It reads the person's objects through `objects/info/alternates`
  and writes only its own. Every git command of the run runs here, with
  `GIT_DIR` set, without system or global configuration, without attributes
  or exclude files other than the tree's own, with hooks pointed at
  `/dev/null`, without an fsmonitor, signing or automatic gc, and with no
  transport protocol allowed. The person's repository and its configuration
  are not read by any of them;
* a writer gets `work/<agent run>`, a plain directory with the files of the
  revision the run has reached when the dispatch starts
  (`Schedule(head=…)`), written by the router from the tree and blob objects:
  no `.git`, no checkout, no filter;
* a reader gets `snapshots/<revision>`, the tree of that exact revision
  written the same way with nothing in it writable. Packaging attributes
  (`export-ignore`, `export-subst`) change an archive, not a snapshot. Two
  readers of one revision each write a directory of their own and the first
  one renamed into place is the one both get;
* writers' directories and snapshots are removed at the run's end; the
  repository stays.

**A writer's work is what it left in its directory.** `Workspaces.collect`
looks at every path of the start's tree and every file git lists as untracked
there (against a temporary index of the start). Each path is reached from the
directory opened component by component, with no link followed on the way
(`O_NOFOLLOW`, `dir_fd`): a directory a writer replaced by a link or a file is
gone, and nothing below it is read through it. Files are named as git names
them while they are streamed; only the changed ones are read again, checked
against that name, and held. The work fails the dispatch with
`policy_denied`, and nothing of it is kept, when a path:

* is outside the node's write scope, has a traversal or a `.git` part;
* is a nested repository, or changes one the start has (its placeholder
  removed, replaced or written into);
* is a symbolic link that, resolved through the tree it will be committed in
  (links on the way included, inherited ones too, at most 40 hops), leaves
  the repository, enters git's own files or does not end; a link of the
  person's that already left the repository and is unchanged is theirs;
* is not a file, an executable or a link, or a file and a directory clash;
* or the change holds more than 2000 paths or 8 MiB.

Ignored files are not kept; telling the caller about them is a follow-up. Otherwise the router writes the
objects (`hash-object --no-filters`), the tree and the commit (`commit-tree`)
itself, on the start, and keeps it under `refs/autoroute/<run>/<agent run>`
in the run's repository. The writer's own commits, messages and hooks count
for nothing.

**Work comes together on the run branch, one writer at a time.** Under a
lock, `Workspaces.integrate` puts a writer's commit on `autoroute/<run>` in
the run's repository:

* when the writer started from the branch's tip, it is a fast-forward;
* otherwise the paths changed on the branch since the writer's start are
  compared with the writer's own, a file against a directory of the same name
  too. A clash fails the dispatch as retryable, and ADR 0016's retry does the
  node again from the newer head, on the same model;
* without a clash the writer's paths are put on the tip through a temporary
  index, and the links of the tree that gives are checked in it, as one
  writer's are in theirs: links of writers apart can lead out together. A
  tree that fails is a clash; the branch stays at its last checked tree.

The ref is moved only from the value it was read at (`update-ref` with the
old value). After each writer's work is on the branch, the diff so far is
held to the policy's floors (`assess.reassess`, no model asked), and the
dispatches after it are decided at the risk that gives (`drive`'s
`reassess`).

Writers run side by side only when their scopes cannot meet
(`routing.schedule.disjoint`). Patterns may meet when the fixed directory
part of one is a prefix of the other's. A run starts at most four dispatches
at a time.

What a reader reports is kept with the run, made safe (`redact`) and bounded
(16 000 tokens as the budget counts them, the cut mark included; an empty
report is said to be one), and given to the nodes that depend on it. A
reviewer is shown the change from the base to its snapshot as a classifier is
(`context.admit`: made safe, within the context's budget). What others wrote
(material, the change, findings) is shown only when it fits the context's
budget together, and the whole prompt within that and 4 000 tokens for the
router's and the plan's own words; otherwise nothing is shown in part and the
dispatch fails before anything is started.

When the work so far cannot be read to be assessed, the schedule goes on at
least high. A partial result assesses the work it hands over on those very
bytes, at least high as no classifier saw them, or says that it could not; a
whole one is assessed on its final diff as always.

**The hand-over.** At the run's end the hand-over is recorded with the run
as it goes: the commit, the plan, the risk and what blocked the work before
the diff is read; the patch, or why there is none, before the person's
repository is written; the risk the gate decides at before its decision is
recorded. A run branch that cannot be read is not taken for no change. `Workspaces.publish` then gives the
repository the run's objects as git sends them (`pack-objects` from the run's
repository, `unpack-objects` there, which writes only the objects it lacks,
packed ones included), checks that everything the head reaches is there, and
only then creates `refs/heads/autoroute/<run>` at the head: against zero,
never through a symbolic ref. It is created once and never moved: a branch the
person checked out stays where it was. Nothing else of the person's repository
is written, and nothing is checked out, reset or staged there. Each part is
tried on its own, and what fails of it is a blocker naming the commit, never
a lost patch: a diff that cannot be read or kept leaves the commits to be
handed over, a branch that cannot be made leaves the diff, and both are said
when both fail. A branch is named only once it is made.

### Claude Code runs inside bubblewrap; Codex inside its own sandbox

`runtime.sandbox.Sandbox` starts a Claude Code client under `/usr/bin/bwrap`.
It uses new user, PID, IPC, UTS and cgroup namespaces, `--die-with-parent`
and a session of its own. Inside, the client sees:

* the system read-only (`/usr`, its library and binary links, `/etc`, the
  resolver's directory);
* its own `/proc`, `/dev` and an empty `/tmp`;
* the client program, read-only;
* the working directory: writable for a writer, read-only for a reader;
* the dispatch's private directory and the login's home, writable;
* read-only, the absolute stdio MCP programs the task expects and the
  certificate files named by the inherited environment outside `/etc` and
  `/usr`.

It does not see other runs, the state directory (ledger, usage, artifacts),
the configuration directory, the person's home or other logins. The network
is shared: the client needs its API, and HTTP MCP endpoints are reached over
it.

Before a run, `ClaudeCode.ready` starts `/bin/true` in such a box. A box that
cannot be made fails the dispatch as `runtime_missing` and says why, and the
client is never started outside one: its version, its help and the sign-in
check before every run are asked inside the same box as the run, in the
dispatch's private directory, with the login's home.

The login's home is in the box, writable, because a subscription renews its
token there. What keeps the model away from it is the client's own rules
(read and write tools only, no shell, `--setting-sources ""`, no hooks or
plugins, and its file tools denied the login's home and `/proc`,
`claude_code.denied`): the client is the only program in the box. A
subscription run is therefore given no stdio MCP server, which the client
would start inside the box and none of its rules would hold (`BESIDE_LOGIN`);
HTTP endpoints are reached outside it. The box does not separate the login
from the model's process: that needs the token kept outside it, a follow-up.

A sandbox cannot be made inside another on the hosts this was tested on.
Ubuntu's AppArmor profile for bubblewrap gives its children no user
namespace. So Codex is not boxed by the router: its own permission profile
(`:minimal`, the working directory, its release directory) keeps its
commands to the same places, and the adapter checks it before every run
(ADR 0014).

### The result

When the work is done, the final diff of `autoroute/<run>` against the pinned
base is formed: binary, with full object names, no external diff, text
conversion or rename detection. A head whose tree is the base's (work that
undid itself) is no change. Otherwise the diff is kept as an artifact and
recorded with its run, base and head, and the run's commits are handed over
(`publish`).

The risk is assessed again on those bytes (`assess.reassess`): a classifier
is asked about this diff when it may be shown it, and a diff that cannot be
shown counts as a classifier that gave no claim, at least high (`unjudged`).
The documents are read again after that last answer: a run whose
configuration no longer lets it go on is blocked (`policy_denied`) with its
patch, and otherwise the gate decides (`contracts.gate.decide`) under those
terms on a candidate made of the recorded dispatches, the contributors and
the patch, and its decision is recorded. A plan-mode run is offered its plan
only under the documents as they are after the planner answered.

The result is `completed` only when the gate accepted, and otherwise
`blocked` with the gate's blockers. A plan made while the operator's terms
changed is blocked as `stale_evidence`. Work that changed nothing is blocked
as `no_change`. A run blocked during the work (a failed node, a refused model)
returns the work already on its branch as its patch, handed over the same
way, with what blocked the rest and no gate decision. The result carries the
plan, the risk, the patch (base, head, digest, the diff artifact), the gate's
decision, the dispatches with the revision each started from, and
`deployed: false`. The run's budget ends with the result the ledger keeps
(`Budgets.finish`).

### Cancellation and failure

A cancel ends a queued run in the ledger; a running one is told through its
event. The dispatches it started are ended by their adapters, `drive` stops,
and the run ends failed as `cancelled`. Every exception in the router ends
the run as failed (`internal`), and every dispatch that was started gets an
end: its own, or `uncertain`.

## Consequences

* A Claude Code dispatch needs bubblewrap and unprivileged user namespaces.
  Where they are missing, Claude Code dispatches fail as `runtime_missing`,
  and Codex still runs. A container that runs the boundary tests needs
  `seccomp`, `apparmor` and `systempaths` unconfined; elsewhere they are
  skipped.
* A Claude Code child can read and write its login's home, because a
  subscription login renews its token there. The model's tools are kept from
  it by the client's own rules (ADR 0014); the box does not.
* The person finds an `autoroute/<run>` branch in the repository for every
  run that changed something. Removing it is the person's decision. The run's
  repository with its dispatches' refs stays in the state directory.
* A model paid by use runs nowhere until a client can be held to a
  dispatch's token limits.
* A subscription run of Claude Code gets HTTP MCP endpoints only.
* Required local checks run before each review (ADR 0020). A project that
  requires a CI job ends blocked with the patch there and `missing_evidence`
  named, since nothing is pushed.
* A run is not resumed after a restart. It fails as interrupted, or ends
  blocked with a hand-over already recorded, and the person submits it again.
  Nothing was dispatched twice.
* A queued run whose operator documents changed before a restart cannot be
  restored and fails with that said. The store keeps documents by version
  (`SqliteLedger.keep_document`), but the supervisor does not use them yet.

## Left to later tickets

| What | Ticket | Until then |
| --- | --- | --- |
| Context readers (Jira, OpenViking) through the broker in the supervisor | Decided in ADR 0028 (TCD-102) | |
| Restoring a run from the documents kept by version, after the operator changed them | follow-up | The run fails and says to submit it again |
| Resuming a run's schedule after a restart | follow-up | Failed as interrupted; uncertain dispatches are not repeated |
| Verifying at a child's start that its servers list the tools its task needs, and ending a child whose tools no longer stand (ADR 0014) | follow-up | A Claude Code child gets no MCP endpoint that needs a credential (T62); Codex reads its servers back |
| Continuity of the key history for a restored or copied state directory, metrics and reports behind the interface (ADR 0011) | follow-up | The store's name is the state directory's identity |
| Holding a client to a dispatch's token limits, so that a model paid by use can run | follow-up | Such a dispatch is refused before it starts |
| Separating a subscription's token renewal from the box the model works in | follow-up | The client is the only program in the box; no stdio server for a subscription run |
| Reporting the ignored files a writer left; removing artifacts after their retention; guarding the socket by installation as well as the lock by state directory | follow-up | Ignored files are not kept and not reported to the caller; artifacts stay; a stopped supervisor before moving a state directory |
| A Codex child inside the router's own boundary | follow-up: needs nested user namespaces or another mechanism | Codex's own permission profile, checked before every run |
| Review results as evidence; approval | Decided in ADR 0018 (TCD-71) | |
| Required checks | Decided in ADR 0020 (TCD-72) | |
| Pushing the run branch for CI | TCD-75 | A required CI job is `missing_evidence`; nothing is pushed |
