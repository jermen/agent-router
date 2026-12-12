# ADR 0026: Routed agents read the person's own tools, through the run's broker

Status: accepted (TCD-97). Amends ADR 0012 (a source of the person's is bound
through the router and judged tool by tool; a child is given scoped reads
through the broker) and ADR 0014 (each client is given the relay; a Claude
Code run with it starts without safe mode). Amended by ADR 0027 (TCD-103):
OpenViking's key is bound by a `vault:` reference. Amended by ADR 0028
(TCD-102): the router's own profile reads the issue a request names through
an endpoint bound through the router. Amended by ADR 0029 (TCD-106): a Claude
Code child loads a tool's definition when it searches for it, and what each
client is handed for the tools counts in a dispatch's size.

## Context

A routed task is meant to work as the calling session would (ADR 0023). An
agent that needs a Jira ticket or an OpenViking memory for its work should
read it itself. Until now no agent the router starts had an MCP tool. The
trusted policy classified none. ADR 0012 gave tools only through a gateway
per role, each behind its own token. A Claude Code agent could be given no
token at all (`projection.NO_TOKEN`). And `--safe-mode`, which every Claude
Code run is started with, starts no MCP server at all, not even one of the
run's own file (seen with `2.1.337`, below).

The person's own setup is not a gateway per role. Their gridctl gateway
listens on this machine without a credential and uses deferred discovery: it
lists `search_tools` and `call_tool`, and `call_tool` reaches every tool of
every server behind it. Those are Jira of two companies, Slack, Zabbix, a
domain registrar, accounting, a demo server and the router's own front end.
Names are `<server>__<tool>`, and each server's annotations
(`readOnlyHint`, `destructiveHint`) are that server's own claims. OpenViking
is not behind the gateway: it has its own MCP endpoint behind an API key.

The person decided that routed agents only read. No agent may post, comment,
transition, send or change anything outside the repository, whatever a rule
or a server says.

## Decision

### A dispatch's tools are the run's broker, behind a relay

A dispatch that is given tools gets one MCP server, `tools`, and no other.
Its tools are `mcp__tools__<server>__<tool>`. The server is a relay
(`tools/relay.py`): a script of the standard library alone, copied into a
directory made for the dispatch and started by the client with
`python -I -S`. It passes what the client writes to a Unix socket in that
directory, and what comes back to the client. It decides nothing, holds no
credential and reads no file.

*Amended by ADR 0029 (TCD-106), 2026-12-12.* Neither client hands its model a
definition up front: Claude Code is shown each tool's name and loads a
definition with `ToolSearch`, Codex one entry for the server and no tool
name. A dispatch is given the tools its size counted (`RunConfiguration.tools`),
none when it counted none, and its broker lists only the names it counted,
whatever the operator gives back while it runs.

On the other end of the socket the supervisor serves the run's broker for
that dispatch (`tools/desk.py`, `Desk`):

* **What it lists** is what the dispatch's profile may call now
  (`Broker.offered`), under the server's name and with the server's own
  description and schema, handed on as data (ADR 0012). Each tool is marked
  `readOnlyHint` and not `destructiveHint`. That is the router's word: the
  operator's rule classifies the tool as a read, the only effect a child is
  given. It is also what lets a client that asks a person before any other
  call (Codex, whose approval policy for a run is "never") call it at all.
* **Every call** is `Broker.call` with the dispatch as the caller: decided,
  held to the project's grant, recorded and made by the router, as its own
  reads are (ADR 0012, "Through the router").
* **Which dispatch a call is for** is the socket it came through. The
  directory is the router's, mode `700`, made when the dispatch starts and
  removed when it ends, with the socket in it. A connection from another
  user is closed unanswered (`SO_PEERCRED`). Nothing a call says names its
  caller.

The directory lies beside the dispatch's private directory
(`<run>/private/<agent_run_id>.tools`). The socket is bound through the
directory's descriptor and the relay changes into the directory before it
connects, so the socket's path is short whatever the state directory's
length. A desk that cannot be made (a failure of the file system, a log of
calls that cannot be opened, a directory of that name already there) is a
dispatch without tools, logged, and not a failed dispatch. So is one whose
thread cannot be started: it closes what it opened and removes what it made.
It removes nothing it did not make. A session whose thread cannot be started
is ended, and the desk goes on; only threads that run are waited for.

When the dispatch ends, its desk is closed under the lock it takes
connections on. None is taken on after, a session still open lists nothing,
and a call still made through it is refused (`not_granted`) and recorded.
The directory and the socket go with it.

A child therefore holds no credential and no address of a source. The
person's gateway and OpenViking are reached by the router alone.

### The person's sources are bound through the router

`EndpointBinding.through_router: true` binds one of the person's own
sources: their gateway without a credential, or OpenViking's endpoint behind
its key, by reference as every credential is
(`valid/LocalBindings/laptop-own-sources.yaml`).

*Amended by ADR 0027 (TCD-103), 2026-12-07.* The example bound OpenViking's
key as `env:OPENVIKING_API_KEY`. The supervisor that reads it is started by
whichever front end calls first, so such a variable is that front end's, and
is not the operator's. The example now binds it as
`vault:kv/data/alice/openviking#api_key`, read at each use by the program
`LocalBindings.vault` names. Only an endpoint reached through the router over
HTTP may have a `vault:` credential: its value goes into the router's own
header and to no other program.

Such an endpoint:

* **is never handed to a client.** `projection.for_run` leaves it out and
  names it (`projection.THROUGH_ROUTER`). Only the broker calls it.
* **is judged tool by tool, not whole** (`surface.judge`). For any other
  endpoint, one unclassified tool or one beyond the profile makes it unusable
  (ADR 0012, "An endpoint is one surface"), because a client given it reaches
  all of it. Nobody is given this one: what the profile may not have is not
  offered, and a call of it is refused before anything leaves. What it
  serves beyond a profile is therefore no problem of the endpoint, and
  `tools check` does not report it as one.
* **needs no credential over HTTP, on this machine or over TLS.** An address
  without a credential is nobody's surface when a client is handed it
  (ADR 0012). Here no client is, and the person's gateway asks for none. What
  comes back is the person's tickets and documents, so plain HTTP to another
  machine is refused (`surface.misbound`), with or without a credential.
* **may answer anybody.** Whom else an endpoint answers is a reason not to
  hand it out (`Admission`, `exposed`). It takes nothing from calls the
  broker holds one by one, so it is not asked of such an endpoint: its
  inventory tries it with no credential and with no made-up one
  (`inventory._answers`).
* **is called by each tool's own name.** A gateway's own operations
  (`search_tools`, `call_tool`) reach whatever their arguments name, bare or
  under a server's name (`inner__call_tool`, a gateway behind a gateway).
  They are reserved, as the router's own server is
  (`contracts.tools.reserved`): no rule may classify one, `tools draft`
  leaves them out, an endpoint handed to a client that serves one is
  unusable (`Verdict.operations`), and a call of one is `not_granted` before
  anything leaves. The pinned gridctl gateway answers a call by a tool's own
  name (ADR 0012), and the broker reads its whole listing through
  `search_tools`, as it reads any deferred gateway.

### Read-only, and who says so

The operator's rules stay the classification (ADR 0012). A tool that no rule
names is given to nobody, and every profile's ceiling is `read`
(`PROFILE_EFFECTS`). No rule and no server can give a child a write: a tool
classified as anything else is given to no child, and the broker refuses it
however it is reached. A server's word can only take a read away. A tool its
server marks as changing something (`readOnlyHint: false` or
`destructiveHint: true`, as last listed, in either of the two descriptions a
deferred gateway gives a pinned tool) is not given, whatever a rule says
(`inventory.Described.changes`, `Verdict.contradicted`). That is part of the
endpoint's verdict, decided from one inventory, so the listing, the call, the
endpoint a call goes to and the capabilities reported missing agree. An
endpoint handed to a client whole that serves such a tool is unusable. This
is how "read-only" is enforced. It is not the client's list of allowed tools:
`call_tool` reaches every tool, which is why the gateway is never handed out
and its own operations are never forwarded.

What this rests on is the operator's classification. The person's gateway
calls each server with the person's own credentials, which can write. The
router holds every call to the tools the operator classified as reads; it
does not see what a tool does. A tool classified as a read that writes, or
one a server changes under the same name without saying so, is a wrong rule,
and nothing between the router and the server stops it (threat model T80).
Where a source offers a credential that can only read (a Jira user that may
only browse, an OpenViking key of a reader), binding that one makes the
source refuse a write too. It is recommended and not required.

The owner decided this on 2026-12-07: for now read-only rests on the
operator's classification and the server's veto, as above, and logins that
can only read, bound behind the router, are a later ticket. Until then a
tool classified as a read that writes is a risk the operator carries, and
what narrows it is the draft the operator reads and the server's own word.

With little setup the default is a command, not a rule set:
`agent-router tools draft --endpoint E --capability C`
(`tools/draft.py`). It reads the endpoint's whole listing (through
`search_tools` for a deferred gateway) and prints a `ToolRule` for each tool
its server marks `readOnlyHint` and not `destructiveHint`, grouped by server.
The router's own tools, the meta-tools and everything else are named as not
drafted. Nothing is called and nothing is written. The operator reads the
draft and puts it into the trusted policy, where it is pinned and versioned
as any rule (`valid/TrustedPolicy/acme-every-source.yaml`).

Rejected:

* **Rule sets shipped with the router.** A tool's name depends on the
  server's implementation and on the name the operator gave the server
  (`Atlassian_Acme__getJiraIssue`), so a shipped list would be someone
  else's guess at the operator's setup.
* **Taking a server's hints as the classification.** A server that marked a
  tool read-only would give a pinned run a tool nobody classified. A tool's
  classification is the operator's and is pinned with the run (ADR 0009); a
  server's claim is at most a draft of it, and at call time it only takes a
  tool away.
* **Requiring credentials that can only read.** Children would be given a
  source only behind a credential or an adapter that refuses writes itself.
  For the person's setup that is a gateway per role again, with tokens of its
  own, which the ticket rules out: the person's session reads with the
  credentials it has. The ticket names the broker as the enforcement, and the
  owner decided on read-only through it.

### What the project may read: one grant of everything

A scoped tool reads a source the project was granted: a Jira issue of one of
its projects, an OpenViking URI under one of its roots. Until now only the
router could call one (ADR 0012, "A scoped tool is the router's alone"),
because only the router holds a call against the grant argument by argument.
Through the broker every call is held that way, so a child profile is given
scoped reads too. Each call is held against the grant as the router's own
reads are (`out_of_scope`). A read of the person's sources without a scope
would read whatever its arguments say, whatever the grant, so every such
rule has one (`valid/TrustedPolicy/acme-every-source.yaml`, the policy
`docs/tools.md` shows).

The person wants agents to read what their own session reads, without
listing every Jira project and OpenViking root. So `jira_projects` and
`openviking_roots` take `'*'`, for every project and every root
(`contracts.project.EVERY`):

* **It is an explicit entry, and stands alone in its list**
  (`invalid/TrustedPolicy/every-project-beside-a-project.json`,
  `invalid/ProjectConfig/every-root-beside-a-root.json`). No list means
  nothing, as before.
* **The grant gives it, a project's documents narrow it.** A grant of `'*'`
  lets a project's `context` list any project and root, or say `'*'` itself.
  A list keeps narrowing as before. A project whose grant lists does not
  get `'*'` by saying it. The default project (ADR 0024) takes its context
  from its grant, so `'*'` there is what every checkout without documents
  reads. A checkout's own `.agent-router/` still narrows it.
* **A later grant only narrows.** A run accepted under `'*'` keeps what
  today's grant lists, and one accepted under a list keeps its list when the
  grant becomes `'*'` (`restricted`).
* **A read that names no source** (a search of everything) is let through
  only under `'*'` for its kind (`contracts.project.whole`). A rule says a
  tool is such a read by a scope without an argument (`scope: {kind: jira}`
  for a JQL search): under a list a call of it is `out_of_scope`, since
  nothing in its arguments says which projects it reads. A scoped read whose
  argument is left out is `invalid_arguments` under a list. The router's own
  context search under `'*'` names no root.
* **A source named is one in form.** An issue key is a Jira key, a root an
  OpenViking URI (`viking://...`). Anything else is `invalid_arguments`
  before the grant is asked.
* **A key names an issue on one site.** Two endpoints can serve the same
  read for two Jira sites, and one key then names two issues. Under a list,
  a read of one issue is made only where one endpoint of the profile serves
  it: one that two serve is offered by neither and refused (`not_granted`)
  before it leaves, and so is one that another endpoint may serve and that
  could not be asked. An endpoint of another server only (its `server`) is
  no other site. The router's own reader names its one endpoint (ADR 0015,
  `Broker.call(endpoint=)`). Under `'*'` every project of every site is
  granted, and the first endpoint serves it. A site chosen by an argument of
  one endpoint (`cloudId`) is the follow-up below, as it was for intake.

  *Amended by ADR 0028 (TCD-102), 2026-12-07.* For intake it is decided: the
  router's reader of a site names its tool, its endpoint and its `cloudId`,
  and the Jira projects whose keys it reads. An endpoint bound through the
  router may be bound for the router's own profile too, and the router then
  reads the issue a request names through it, as its own call, held to the
  grant and on record. The router's profile is never a dispatch's: binding it
  gives no child anything.
* **What comes back is held too, for an issue.** An issue key is no address:
  an issue moved to another project still answers by its old key. Under a
  list, the answer to a read of one issue is handed on only when it says it
  is that very issue, by its `key`: in the issue object a server gives beside
  its words (`structuredContent`), or in its words when they are that object.
  Words that name one member twice are no one object (a parser keeps one, a
  model reads both), and are `unavailable`. Only what was checked is handed
  on, as it was read: the object, not the words beside it nor a member the
  parser did not keep. Under any grant the issue object is what is handed on
  when there is one, so widening a grant takes nothing from the router's own
  reader; under `'*'` words that are no object are handed on as they are.
  The answer of an issue of another project is withheld (`out_of_scope`), and
  so is one of another issue, one that names none or one that cannot be read
  (`unavailable`), after the call was made and recorded. What a failure says
  is recorded by its digest and not handed on either: it is of no issue known
  to be the one asked. A rule that scopes another read of one issue by its key
  (its links, its comments) is held the same way, so its answers are withheld
  unless they say the issue's key. An OpenViking URI is the address of what is
  read, and is not checked again.
* **The sources' sensitivity still bounds it.** Above the project's ceiling
  nothing of them is read under `'*'` either (`source_allowed`).

### Who gets the tools

The planner, the reviewer and every worker (investigators and writers alike)
get the same reads, on Claude Code and on Codex. A reviewer can therefore
check what a writer took from a source. The classifier gets none: it answers
one question from what it is told (ADR 0015).

A dispatch is given them when (`Executor._desk`):

* the supervisor binds a source through the router for the profile, and the
  project's terms leave the profile at least one tool (`granted`);
* the client is a native one (Claude Code or Codex);
* the sources' sensitivity (`source_sensitivity`) is not above the project's
  ceiling (`max_sensitivity`). At or below it, what they hold is no more than
  the run's own data, which is held at the ceiling (`intake.context`), and
  the dispatch was already refused for a model that may not have that
  (ADR 0014). No second check is made of the model.

The terms are read again at every call: the policy as last restricted, the
classification the operator still stands by, and nothing at all for a run
that has ended or is refused, or whose sources the operator now says hold
more than its ceiling.

### The router's own tools are never given

The router's own server (`agent-router`) is classified by no rule and bound
under no name (ADR 0012). Behind the person's gateway its tools are among
those served. They are not offered and a call of one is `not_granted`, as a
call through the router always was. A run still does not start a task.

### Every call is recorded; the result is unchanged

Every call, refused or made, is a `ToolCallRecord` in
`<state_dir>/tool-calls.jsonl` (`FileAudit`), with the run and the agent run
the socket was made for, the tool, the endpoint and the outcome, and without
arguments or answers (ADR 0012). `TaskResult` gets nothing new: a result is
what the session would have produced (ADR 0023), and the log is where calls
are read.

### Claude Code: the relay in the box, without safe mode

Claude Code starts a stdio server itself, inside the router's box (ADR 0017)
and with its own whole environment. ADR 0014 gave a subscription run no
stdio server, because one would run beside the login's files and no rule of
the client holds it. The relay is the router's own program, started with
`-I -S` from a copy in the router's directory. It reads nothing there and
holds nothing, so it is exempt. Only it is: a projection that names the relay
holds exactly its launch and nothing else (`Projected`): this interpreter,
`-I -S`, the copy's path and the socket's name, no environment, no other
server and no endpoint, and it shows the child the Python installation
alone. Every other stdio server is still refused beside a login.

The box shows the relay's directory and the Python installation it needs
(`sys.base_prefix`, where the system the box shows does not hold it),
read-only (`claude_code.shown`). A socket on a read-only mount is still
connected to (`tests/test_sandbox.py`, with bubblewrap). The router's own
files are hidden wherever a child would see one, in a place it is shown as
in the system: a credential or state of the router's in that installation is
masked (`Configuration.hidden`, `Sandbox.masks`). A place shown besides the
child's own (the client's program, the relay's Python, a certificate) is
never one of the router's, and never lies in one outside the child's own
home: the box is not made (`Place.auxiliary`). A mask hides what is known,
and a directory of the router's holds more. The relay's directory is the
one place among the router's a child is shown: the dispatch's own, made by
its desk beside its scratch directory (`projection.desk_place`), and shown
read-only like its other places (`Sandbox.wrap(relay=)`). A relay directory
anywhere else is shown, if at all, as any other place besides.

`--safe-mode` starts no MCP server at all, not the run's own either: the
client's first event lists none. So a run given the relay starts without it.
What else safe mode kept out, the other options keep out: `--restricted`,
`--setting-sources ""`, `--strict-mcp-config` and `--disable-slash-commands`.
With them and without safe mode, nothing reached the model of a `CLAUDE.md`,
a `CLAUDE.local.md`, the auto-memory, skills, agents, commands, rules or
output styles of the login's home or of the project, and the first event
listed no skill and no command. The first event is held to that from now on:
it must list `skills` and `slash_commands`, and list them empty. A client
that lists a skill or a command is ended (`policy_denied`), and so is one
that does not say (`malformed_output`): without safe mode only its word says
that nothing was loaded. A run that is given no tools keeps safe mode.

### Codex: the relay outside the model's sandbox

Codex starts its MCP servers itself, outside the sandbox of the model's
commands, and the relay's socket is reached from there. The model's
commands see the system, the working directory and the client's own files,
and nothing of the router's state, so no command of a model reaches another
dispatch's socket. The relay is in the run's configuration like any server
and read back before the run (`codex mcp list`/`get`, ADR 0014). What the
model would be shown is asked with it there (`debug prompt-input`): the
release's own tools and `mcp__tools__…`, and nothing else.

The release shows a model its tools inside `exec`, a script that calls them
by name. A call of an MCP tool that is not marked read-only "requires
approval", which a run's policy never gives. The tools the relay lists are
marked read-only, which is the operator's rule and not the server's claim.

## What was checked, and against what

* **Both clients reach the broker through the relay**, with the installed
  releases (Claude Code `2.1.337`, Codex `0.173.0`), each in a home of its
  own, against a stand-in for its API and a stand-in of the person's gateway
  (deferred, no credential), in a container without network:
  `tests/test_runtime_live.py`. Claude Code calls
  `mcp__tools__jira__getJiraIssue` with and without the box. Codex calls it
  from `exec`. The call reaches the stand-in once, by its own name, and the
  log holds `dispatched` and `ok`. Codex starts the relay outside the
  model's sandbox: the call got through, and the model's sandbox does not
  show the directory the socket is in.
* **What safe mode leaves out:** the same client, with the run's file and
  without `--safe-mode`, given a config directory and a project with marked
  `CLAUDE.md`, `CLAUDE.local.md`, auto-memory, skills, agents, commands,
  rules and an output style. No mark reached the stand-in API. With
  `--safe-mode` the first event listed no MCP server, and the run's tool was
  not there.
* **A relay in the box:** bubblewrap as the router starts it, the relay
  started inside, listing and calling through a socket shown read-only
  (`tests/test_sandbox.py`).
* **A plugin is no way around safe mode:** a plugin of the run's own
  (`--plugin-dir`) whose server is the relay was not started under it either.
* Nothing was run against the person's gateway, OpenViking or any real
  server, and no live configuration was changed.

## Consequences

* The person's setup works as it is: their gateway and OpenViking's
  endpoint, bound through the router, and the reads the operator classified
  (with `tools draft`). No gateway per role has to be set up for them.
* The policy needs rules for the reads before anything is given. Until then
  every tool of the gateway is unclassified and a dispatch is given none.
  The live install is configured after the merge, with the person's
  approval.
* A gateway per role (ADR 0007, ADR 0012) still works as it did, for an
  operator who wants children to call a surface without the router.
* A Claude Code run with tools starts without `--safe-mode`. Whether the
  other options keep out what safe mode did is checked for this release; a
  release that loads more is held by the first event's lists, which a later
  release may extend.
* The relay is a second program beside a subscription's login in the box.
  It is the router's own, reads nothing, and the box still does not separate
  the login from the model's process (ADR 0017, a follow-up).
* A call by a child costs a round trip through the supervisor. The broker's
  inventory of the gateway is shared by the supervisor's runs (five minutes,
  ADR 0012), each dispatch on an event loop of its own. What is kept is
  decided under a lock: a reading is kept only when none began after it and
  the endpoint was not forgotten since it began, so one that ends late does
  not bring back an older listing or veto (`inventory.Inventories`). A
  listing gives each tool with the words of the inventory its verdict was
  decided from (`Verdict.described`).

## Left to later tickets

* Rules for the person's live sources, drafted with `tools draft` and read
  by the operator, and their gateway and OpenViking bound through the router
  on the live install.
* A grant per kind of source finer than a project (a Jira project for
  reading and another for nothing), if one is wanted.
* Logins that can only read, for the sources that offer them, bound behind
  the router on the live install, so that a wrong rule is refused by the
  source too (the owner's decision of 2026-12-07 leaves this to that
  ticket).
* A share of the answer budget for tool answers in a dispatch's prompt, if
  long answers turn out to crowd it.
