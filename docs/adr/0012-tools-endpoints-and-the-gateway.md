# ADR 0012: Tools, endpoints and the gateway

Status: accepted (TCD-66). Amended by ADR 0026 (TCD-97): the person's own
sources are bound through the router (`through_router`), never handed to a
client and judged tool by tool; a child is given its reads, scoped ones
included, through the run's broker, which holds each call against the grant;
a grant may give every Jira project and OpenViking root (`'*'`). Amended by
TCD-107: Codex `0.174.0` lists one more setting of a URL server, read as any
other; a program that makes a server's headers is a difference.

## Context

ADR 0006 gave every child role a tool profile and ADR 0007 said how profiles
are kept apart: one gateway instance and one credential per tool surface.
ADR 0009 left open how a capability of the policy (`monitoring-read`) becomes
the tools of an endpoint, and ADR 0011 left the fragment that puts the router
into a person's own gateway.

Three facts decide most of what follows. The first two were read from the
pinned configuration reference of GridCTL (ADR 0007) and then observed with
the pinned program itself (see "What was checked, and against what").

* **A credential opens an endpoint whole.** A runtime that holds an endpoint's
  address and credential can call every tool the endpoint answers, whatever
  list it was shown. A group, a client profile and a deferred listing change
  what is shown, and none of them changes what is answered.
* **What a server says of its tools is the server's own word.** A description,
  a `readOnlyHint` and a tool's name are text from the server. A group of a
  gateway can show a tool that writes under a name that reads.
* **Who calls is not something a call can say.** An MCP request carries no
  caller the router could trust: a label, a header and an argument are chosen
  by whoever sends them.

[tools.md](../tools.md) is the operator's side of this record: the rules, the
bindings and the commands.

## Decision

### The operator classifies tools; nobody else does

A capability is a word of the policy. A rule of the trusted policy
(`TrustedPolicy.tools`, contract `ToolRule`) says which tools of which server
realize it and what a call to one of them does:

| Effect | A call |
| --- | --- |
| `read` | changes nothing outside the caller |
| `write_workspace` | changes the run's own worktree and nothing else |
| `write_external` | changes something others see: a ticket, a merge request, a message, a stored document |
| `deploy` | changes a running system |

A tool has one canonical name across endpoints, `<server>__<tool>`, which is
how a GridCTL gateway names it. A server's name therefore holds no `__` and
does not end in `_`, and a tool is classified by one rule only
(`invalid/TrustedPolicy/tool-classified-twice.json`,
`invalid/TrustedPolicy/server-name-hides-the-separator.json`). A rule names a
capability the policy allows (`invalid/TrustedPolicy/rule-beyond-the-ceiling.json`).

**A tool that no rule names is given to nobody.** Not to a profile, not as a
read, and not because its server calls it read-only: a rule states an effect
(`invalid/TrustedPolicy/effect-left-to-the-server.json`). An unclassified
write is denied the same way as an unclassified read: there is no default
effect to be wrong about.

The rules are part of the trusted policy, so they have its version and owner
and are pinned with a run (ADR 0009). The policy of today can take from a
pinned run and never give: a tool counts for a run only while today's policy
classifies it word for word as the pinned one did (`rules.in_force`). A tool
that was reclassified from a read to a write is in force under neither
classification until the run ends.

### What a profile may have

Three things decide whether a profile is given a classified tool
(`rules.refusal`), and none of them is said by a model, a client or a server:

1. **The effect is within the profile's ceiling**, whatever a rule or a
   project says (`PROFILE_EFFECTS`):

   | Profile | Effects |
   | --- | --- |
   | `router` | `read` |
   | `planner` | `read` |
   | `reviewer` | `read` |
   | `worker` | `read` |

   No profile has `write_external` or `deploy`. The two external actions of a
   run are the router's own, after approval (ADR 0004), and are not tool
   calls of a model. A rule can still classify such a tool (`tf__apply` as
   `deploy` in the reference rules). The tool is then known and given to
   nobody, and an endpoint that serves it is not used for any profile.

   **No profile has `write_workspace` either, a worker included.** A worker
   changes its worktree with the file tools of its own runtime, inside the
   sandbox of TCD-69. An MCP tool that "writes the workspace" writes wherever
   its server can: a call carries a tool's name, its arguments and the
   endpoint's credential, and nothing that binds it to the worktree of the
   run that asked. Two workers of two runs at one endpoint would write into
   whatever the server serves. The class stays, so that such a tool can be
   classified and is then refused by name. It is given to a worker once an
   endpoint is bound to one run's worktree and to nothing else (a server
   started for the run, with that root, by the supervisor of TCD-69), and
   not before.
2. **The profile holds the capability in the project** (`EffectivePolicy`):
   the operator's ceiling, narrowed by the project (ADR 0003).
3. **A scoped tool is the router's alone.** A rule can name the argument that
   says which of a project's sources a call reads (`scope`: a Jira issue key,
   an OpenViking root). A Jira or OpenViking credential reaches more than one
   project, and only the router can hold a call against the project's grant
   argument by argument. So a scoped tool is called through the router and is
   never put into a child runtime's own configuration. A scope bounds a read;
   a tool that writes has none (`invalid/TrustedPolicy/scope-on-a-write.json`).

   *Amended by ADR 0026.* A child that calls through the router is held the
   same way, call by call: the broker is the router. So a scoped read is a
   child's too when it is reached through the run's broker (the relay of
   ADR 0026), and it is still never put into a client's own configuration.
   The reason: an agent that needs a ticket or a memory for its work reads it
   itself, as the person's session would, and nothing in that needs the
   client to hold the source. A scope may also name no argument, for a read
   of a whole kind (a JQL search): nothing in its arguments says which
   source it reads, so it is made only under a grant of every source of its
   kind (`'*'`), and is `out_of_scope` under a list.

The router's own MCP server is named `agent-router` everywhere. No rule can
name it (`invalid/TrustedPolicy/rule-for-the-routers-own-tools.json`), no
endpoint can be bound under that name
(`invalid/LocalBindings/routers-own-server-bound.json`), and an endpoint that
serves one of its tools is given to no profile. A run does not start a task.
Keeping the tools out of a run's sight is not the control that counts: a
submission that comes from a run is refused by the router itself, by the
run's lineage (`recursion_denied`, ADR 0011), and what a run dispatches is
bounded by its limits and its budget (ADR 0010) whichever way a request
arrives.

The ticket also names a submitter profile. That is a person's own session,
which is no run: what it has of the router is the fragment's three tools (see
"Inbound" below), and no endpoint is bound for it
(`invalid/LocalBindings/endpoint-for-the-submitter.json`). A classifier is
given no tools at all.

### An endpoint is one surface

`LocalBindings.endpoints[]` binds an endpoint for the profiles that get it:
over stdio, Streamable HTTP or the older SSE, to a gateway (tools named
`<server>__<tool>`) or to one server directly (`server:` says which, and its
tools take that prefix).

**An endpoint that serves more than a profile may have is not used for that
profile** (`surface.judge`): not called through, and not put into a runtime's
configuration. One unclassified tool, one tool beyond the profile, or one of
the router's own tools is enough. The only way to give a profile less is an
endpoint that serves less.

What follows from the same rule:

* A gateway's **group endpoint** (`/groups/<name>/mcp`) is not bound. Its
  credential opens the gateway's default endpoint with everything, and a
  group can rename a tool. Such a binding is refused by its address before
  anything is sent to it.
* An **address without a credential** is not bound either. Every process
  that reaches it has its tools, a run of another profile included, so it is
  nobody's surface whatever it serves. A stdio endpoint is a process the
  router starts and speaks to through its own pipes, and needs none.

*Amended by ADR 0026.* All of this is about an endpoint someone is handed
whole. An endpoint bound `through_router` (the person's own gateway, or
OpenViking's endpoint) is handed to nobody: only the broker calls it, a tool
at a time. It is judged tool by tool. What a profile may not have is not
offered and not called, and does not keep the rest from the profile. It may
be an address without a credential on this machine or over TLS, and whom else
it answers is not asked. The reason: the person's gateway reaches every
server they use, writes included, and asks for no credential. A rule that
needs a gateway per role keeps all of it from every run. The broker can give
the reads and refuse the rest call by call, which a client handed the address
could not.
* **A listing is read whole, or the endpoint is not used.** An endpoint is
  judged by all it serves, so a part of a listing is no listing: one that
  does not end, that holds more than 5,000 tools, or that holds an entry
  which is not a tool with a name, is an error and not a shorter list.
* **Deferred discovery** is a way of listing. An endpoint that lists
  `search_tools` and `call_tool` is asked through `search_tools` for all it
  serves, and that is what is judged. What is pinned is in the listing and
  again in the search, which is how such a gateway works.
* **A search is read whole by the gateway's own count.** A page of the
  pinned gateway's search says how many tools it shows the caller
  (`total_visible`), how many the query matched (`matched`), how many are in
  the page (`returned`), and names the next page while there is one
  (`nextCursor`). The reading holds every page against those numbers and the
  whole against the count of the first page. A search that stops before it
  has listed what it said there is, that says another number from one page
  to the next, that does not say the numbers, or that names a next page by
  something that is no name, has not been read whole, and the endpoint is
  not used.
* A name **listed twice** makes an endpoint unusable: which of two tools a
  call reaches is the server's choice. Each listing is checked by itself, the
  gateway's own and its search, so a name twice in one of them is found even
  when the other has it too. A caller is told how many names, and not which:
  a name is the endpoint's text.
* **Code mode** makes a gateway list `search` and `execute` in place of its
  tools. No rule classifies those two, so such an endpoint is not used.
* **Resources, resource templates and prompts** are not classified and the
  router reads none. A runtime that is given an endpoint can read them, so
  `tools check` counts them and says so, and says when an endpoint announces
  them and does not list them: how many there are is then unknown, which is
  not none. An operator who cannot accept that binds an endpoint without
  them.

An inventory of an endpoint (names, counts, a digest, and whom else the
endpoint answers) is true for five minutes and for the credential it was
read with. It is read again after that, when the binding or the value of the
credential changed, and before the next decision after any call that left
and did not come back with an answer: a tool's own report of a failure, a
timeout, a refused credential and an endpoint that could not be asked. Which
of those mean that the surface changed cannot be told without reading what a
server wrote (a gateway reports a tool it stopped serving as that tool's
failure), so none of them is trusted. Asking an endpoint what it serves is
not a retry: no tool is called a second time by the router, after a timeout
least of all, when nobody knows whether the first call ran. An inventory is
read when a profile first needs the endpoint and not before (lazy
discovery): a run that needs no tool asks no endpoint.

### One admission, asked the same way by everyone

Whether an endpoint is used for a profile is decided in one place
(`admission.Admission.verdict`). The operator's check (`tools check`), a call
through the router and the configuration a native client is started with all
ask there, with the same evidence, so what the check calls unusable is not
called through and not handed out, and the other way round. The decision
rests on five things, in this order:

1. **One reading of what is bound and of every credential**
   (`admission.Seen`). A decision begins by reading the machine's bindings
   and each endpoint's credential once, and everything after that uses this
   reading: the comparison between endpoints, the question of what an
   endpoint serves, and the call or the document the decision ends in. The
   value an endpoint is admitted with is the value it is called with and the
   value a run is given. A credential that is exchanged while a decision is
   made is the next decision's. The bindings are asked for each time as
   well: `Admission` is given a way to read them and keeps no copy, so an
   endpoint that a reload took out is in no decision after it.
2. **The binding**: not a group endpoint, not an address without a
   credential. Such an endpoint is not asked anything.
3. **The credential's value.** A value that cannot be read is an endpoint
   that cannot be asked, and is reported and recorded as that, in the
   router's own words. **Two endpoints that one value opens are one surface,
   whatever they are bound for, and neither is used**: each is told which
   other one it is, and neither is sent the value. And **while any
   endpoint's credential cannot be read, no other endpoint with a credential
   is used**: whether the two are opened by one value is then not known,
   which is not the same as knowing that they are not. One credential that
   is missing so stops every endpoint that has one, until it is there again
   or its endpoint is taken out of the bindings. The comparison is made in
   the router's process and nowhere else.
4. **What the endpoint serves, and whom it answers.** Over HTTP an endpoint
   is asked twice more when its inventory is read, without a credential and
   with one made up on the spot, and must refuse both. One that answers
   either is every local process's and is used for no profile.
5. **The terms of the moment** (`admission.Terms`): the policy a run goes on
   under and the classification in force, with whether the run is still
   admitted. A broker does not hold them: it asks whoever holds the run
   (the supervisor of TCD-69) at every call and at every question about an
   endpoint. A tool or a capability the operator took away is gone at the
   next call, and for a run that ended or that today's documents no longer
   admit nothing is called at all.

What the made-up credential shows is that the endpoint checks one. That it
refuses every value but its own, another endpoint's included, is not tried:
trying it means presenting one endpoint's credential to another, which is
the one thing a credential is never used for here. It rests on the endpoint
comparing what it is given with its single token, as a GridCTL gateway with
bearer authentication does by its reference.

### One decision, two ways to a tool

A tool is reached in one of two ways, and both are decided by the same rules.

**Through the router** (`Broker.call`): the router's own reads, and every call
of a runtime that has no MCP client of its own (an API adapter). In this
order:

1. The run is still admitted, under the terms of this moment. Otherwise
   `not_granted`.
2. The tool is classified, or the call is `unclassified`. One of the router's
   own tools is `not_granted`.
3. The caller is of the run the broker was made for and its profile may have
   the tool. Otherwise `not_granted`. Who the caller is (`Caller`) is the
   router's statement, made when it starts a run or a child. No argument,
   tool name, label or header changes it.
4. A scoped tool names a source the project was granted. Otherwise
   `invalid_arguments` (it names none) or `out_of_scope`.
5. An endpoint bound for the profile is admitted and serves the tool.
   Otherwise `not_granted`, or the way the endpoints failed.
6. The call is written down as `dispatched`, and then made with a deadline
   and with the credential the endpoint was admitted with in step 5: each
   endpoint's credential is read once for a call, and kept by nothing after
   it. A call that cannot be written down is not made.

**By a native client itself**: Claude Code and Codex have MCP clients of
their own. *Amended by ADR 0026:* a client may also reach the router this way,
through the relay of a dispatch, and then every call is a call through the
router above, the dispatch its caller. A child that runs one is given the admitted endpoints of its
profile (`projection.for_run`) and calls them without the router. That is why
an endpoint is only ever given whole, and why a scoped tool is not given this
way at all: `for_run` takes a child's profile and refuses the router's own.

What a native client is given is bounded in more ways, because a document
cannot enforce anything on the program that reads it:

* **A program is one program, started in one place.** A stdio endpoint is a
  command. The router starts it to ask what it serves, and a client starts
  it again for the run. The two starts are one server only when the same
  program is started in the same directory: a bare name is looked up along
  the `PATH` of whoever starts it, and a program reads its relative
  arguments, its configuration and its data from where it stands. So a
  binding names its program by its whole path (`command[0]`) and may name
  the directory it is started in (`cwd`, a whole path). Without one that
  directory is `/`, which every machine has and which holds nothing of the
  user's. The router starts the program there (`endpoint.use`), the Codex
  entry names the same directory (`cwd`), and the directory is part of how a
  server is to run (`Descriptor.directory`): a client that would start it
  elsewhere is given no credential
  (`invalid/LocalBindings/stdio-program-by-a-bare-name.json`,
  `stdio-directory-not-a-whole-path.json`, `directory-on-an-address.json`).
  A whole path does not say that the file there is the same file at both
  starts. The binding is the operator's word about a path, and whoever can
  replace a program the operator bound can do what that program may.
* **Claude Code is given no program to start.** It starts a stdio server in
  the directory of its session and with its own whole environment, and has a
  setting for neither (its documentation of MCP servers, read for
  `2.1.335`). The program would not run where it was checked, and it would
  hold every credential the client was given. So a stdio endpoint is left
  out of a Claude Code document and named, with a credential or without one
  (`projection.NO_DIRECTORY`). A server of that kind reaches such a run
  behind a gateway.
* **Claude Code is given no endpoint that a credential opens.** The
  credential would not be released for it (below), and an endpoint the
  client cannot open is not one the run has. So such an endpoint is left out
  of a Claude Code document and named with why (`projection.NO_TOKEN`), and
  it serves that run nothing: a capability the task needs and only that
  endpoint would serve is said to be lacking before the run starts
  (`Projected.unserved`), and is not counted as there. Through the router
  the same tools are still to be had (`Broker.offered`).
* **No credential under a name every server has, or one an interpreter
  reads.** A stdio endpoint's credential is put into the client's
  environment under the name its server reads (`credential_env`). Codex
  hands every stdio server `HOME` and `PATH` whatever its entry names (seen
  with `0.172.0`), so a credential under such a name would be every
  server's. The binding contract refuses those names, the names a client
  reads itself (an API key in `ANTHROPIC_…` or `OPENAI_…` is the account the
  client then runs as), the names an interpreter reads (`PYTHON…`,
  `NODE_OPTIONS`, `RUBYOPT`, `PERL5LIB`, `JAVA_TOOL_OPTIONS` and their like:
  a value there is a path code is loaded from, or the interpreter's own
  options) and the router's own `AGENT_ROUTER_…`, where the tokens of HTTP
  endpoints are handed over (`contracts.project.RESERVED_VARIABLES`,
  `invalid/LocalBindings/credential-in-a-variable-every-server-has.json`,
  `credential-in-an-interpreters-variable.json`). The names are about where
  a credential is put: a launcher still gives a process its ordinary `HOME`
  and `PATH`. A server that reads its credential from such a name is started
  through a wrapper that gives it another.
* **Credentials are released only to the configuration that was asked for.**
  The document is meant to be all the MCP servers of the run. Whether it is,
  is the client's to say: a managed or system-wide configuration, or a
  project the client's home trusts, can add servers, and can lay settings of
  its own over a server of the same name (other arguments, a working
  directory, more variables to hand over). A name therefore says nothing. So
  `for_run` returns a document and no value. Whoever starts the client
  (TCD-64) first starts it the way the run will be started, with
  `Projected.placeholders()` in place of the values, reads back from the
  client how it would run each server, and gets the values from
  `Projected.release(effective)` only when that is exactly
  `Projected.expected`: for every server its transport, its command and
  arguments or its URL, the directory its program is started in, the
  variables it is handed, that it is enabled, and that nothing else of the
  client's is laid over it (`projection.Descriptor`). One difference in one
  server, one server more or one fewer, and nothing is released. The refusal
  names the document's endpoints and which part differs, and no value of the
  client's. The client is then started with the file that was read back
  (`Projected.digest`) and the environment the reading was made with.
* **A projection is what it was when it was made.** `Projected` holds the
  text of the file, the digest of that text and how each server of it is to
  run, all taken once from the text itself when the endpoints are admitted
  (`Projected.of`). `Projected.document` is a copy read from the text, so
  nothing done to a document afterwards changes what was admitted or what it
  is held against. One made from another (`dataclasses.replace`) is refused
  unless its digest and its servers are those of its file, and it holds a
  credential only for a variable the file hands to a server. However one is
  made, what it holds is its own: how each server is to run is read from the
  file's text again, the lists are copied and each credential is read out
  once into a value of the projection's own, so that nothing its maker still
  holds and changes later is part of it. A credential that cannot be read
  out is none to hold, and such a projection is not made.
* **What a client says of itself.** Codex `0.172.0` prints its servers with
  how each is run (`codex mcp list --json`), a trusted project's settings
  laid over them included. Asked about one server
  (`codex mcp get <name> --json`) it also says which of that server's tools
  it keeps from its model (`enabled_tools`, `disabled_tools`), which the
  listing leaves out. `projection.codex_listing` reads both into
  descriptors. A restriction of tools is named as a difference, and so is
  any setting this release was not seen to print, whether it is on or off:
  what an unknown setting means off is not known either. *Amended by
  TCD-107, 2026-12-12.* A setting printed with nothing in it (`null`, an
  empty text, list or table) is one that is not there, as it was read
  from the start. Codex `0.174.0` prints one more of a URL server,
  `http_headers_helper_env_vars`: the variables Codex hands the program
  that makes the server's headers (`http_headers_helper`, which `0.172.0`
  already printed, as `"<redacted>"` when there is one). Each entry the
  router writes has `[]` there and is read as it was given. A helper, and
  variables handed to one, are differences: the router sets neither, and
  what the server is sent is then that program's. **The two answers
  are one description only when they agree**: each command answers for the
  configuration as it is when it is asked, so whatever both say of a server
  (how it is reached, whether it is enabled, its time limits) has to be said
  the same by both, and the answer about one server has to hold both
  settings that keep tools from a model, with nothing where none is set, as
  the release prints them. Otherwise nothing is read from them
  (`projection.TWO_ANSWERS`): a configuration that changed between the two
  questions is described by neither. **Which servers there are is the
  listing's word alone**: asked about one server, Codex says nothing of a
  server that was added after the listing, so two answers that agree do not
  show that the set of servers stood still between them. That the whole
  effective configuration is one and the same from the first question to
  the start of the client is the launcher's to make so (TCD-64), by
  starting the client with the file that was read and with nothing else of
  its configuration able to change meanwhile. **What this reading
  says is how Codex would start and reach each server and that it hides none
  of its tools. It does not say which tools the server lists when the run
  starts**: the launcher verifies the effective tools the task needs
  (TCD-64). For Claude Code `2.1.335` no such listing is known: its
  `mcp list` does not show the servers of `--mcp-config`.
  `projection.described` reads a file in either client's format, which says
  that a file is still what was written and does not say that the client
  runs nothing else. **So `release` refuses for Claude Code whenever there
  is a credential to release, whatever it is told**
  (`projection.NO_READBACK`): a matching answer would be its caller's word
  and not the client's. That is a limit of what is known of the client, kept
  as a refusal in the code and not as a convention of whoever calls it. And
  since nothing would be released, `for_run` does not put such an endpoint
  into a Claude Code document in the first place (`NO_TOKEN`, above): what
  a run is told it has is what it can open. An address without a credential
  is nobody's surface and a program is not given to Claude Code, so until
  the launcher can read Claude Code back (TCD-64) a Claude Code run is given
  no endpoint of its own to call, and has what the broker offers
  (`Broker.offered`).
* **What was handed out is checked again.** `projection.standing` says
  whether a document that was given to a run would still be given now: the
  same bindings, the same surfaces, the terms of this moment, **and the same
  credential**. A projection keeps a mark of the credential each endpoint
  was given with (`Seen.generation`: a keyed digest whose key is made when
  the process starts and written nowhere), and an endpoint whose credential
  is another one now does not stand, even when it serves the same and takes
  the new one: the run holds the old one. After a restart of whoever holds
  the runs no earlier mark equals anything, and every run that was given a
  credential is to be ended. A credential in a process cannot be taken back
  from it. Whoever holds the run asks before each dispatch and while it
  runs, and ends the process when the answer is no (TCD-69). An operator
  who takes an endpoint away for good exchanges its credential.

Native processes receive credentials only after the effective client
configuration and the worktree boundary have been verified for this run, and
supervisor revocation invalidates their access. This ticket builds the
interfaces that make the first and the last of those unavoidable for whoever
starts a child (`release`, `standing`, `Terms`) and gives no profile a tool
that would need the second. Starting a client, reading its servers back and
ending its process are TCD-64 and TCD-69: no client was started with a
projected document here.

A runtime without an MCP client has the same tools: `Broker.offered` lists,
for a profile, the tools of its admitted endpoints (and, for the router's own
profile, the scoped ones), each with the server's description and schema cut
to a size and handed on as that server's text. **Tools are chosen for a
task** in both ways by the capabilities the task needs (`wanted`): an adapter
shows its model only those tools, and a native client is given only the
endpoints that serve at least one of them, since it is given an endpoint
whole. A capability the task needs and nothing can serve is said before the
run starts (`Broker.lacking`, `Projected.unserved`), with the tools that
would do, or as one for which no rule classifies a tool the profile may have.

### What comes back is data

A server's answer is cut to 64 KiB, and what is not text is named and left
out. A model is given it between marks that carry a number made for that
answer, with the tool and the endpoint it came from and the sentence that it
is data and grants nothing (`Result.quoted`). Nothing in the router reads an
answer to decide anything.

Two kinds of failure are told apart, and they are handled differently on
purpose:

* **A tool's own report that it failed** (`isError`, outcome `tool_error`) is
  an answer. Its text is the server's, and it is handed on exactly as any
  answer is: cut, marked, quoted, and shown to the model that made the call
  and to nobody else. It may hold a host name or a ticket's text as any
  answer may, and it decides nothing.
* **A failure of the exchange** (a refused credential, a timeout, an endpoint
  that cannot be reached or answers the protocol with an error) has no text
  of the server's at all. What an endpoint says while failing (an error
  message, a redirect's target) is not passed on: a caller is told in the
  router's words which of four ways it failed. Which way it was is read
  from what happened and from the protocol's codes, never from a message.

### Every call is recorded, and no call's content is

`ToolCallRecord` is one line per step of a call the router made or refused:
run, child, profile, endpoint, outcome, the policy version it was decided
under, digests and sizes of arguments and result, how many arguments there
were, and how long it took. By name it holds only what the operator's own
policy names: a tool when a rule classifies it, with its effect, and a bound
endpoint. The name of a tool nobody classified and the names of a call's
arguments are whatever the caller wrote, a secret included, so the record
keeps a digest of the one and a count of the others. It holds nothing that
was said in either direction, so the log can be kept and shipped without
becoming a copy of the tickets and hosts the calls were about
(`valid/ToolCallRecord/`, `invalid/ToolCallRecord/`).

**A call that leaves the router has two lines with one `call_id`**:
`dispatched`, written before it leaves, and what came of it.

* A call that cannot be written down is not made. Nothing left the router,
  and there is nothing to reconcile.
* A call whose end cannot be written down is not answered: its output would
  be in a model's hands with no trace of how it got there. Withholding an
  answer undoes nothing, so the log says what is true: a `dispatched` line
  with no later line of its `call_id` is a call that may have been made
  (`audit.unfinished`). Nothing is retried, and the `call_id` is the
  router's own: the server was not given it, so a server's log is matched by
  time and tool, and by its own means.
* A credential that cannot be read, when an endpoint is asked or when a call
  is about to be made, ends the call as `unavailable` with a line like any
  other and nothing sent. That is so whatever the resolver does but answer:
  a store that is away, a file that cannot be opened, a mistake in the
  resolver, an answer of nothing (see "Credentials").
* A caller that gives up while the `dispatched` line is written is told so
  only when that write is over, and a `cancelled` line follows it: nothing
  left the router, and the log does not read as a call that may have been
  made. That holds however the caller gave up. A cancellation of a scope is
  held back while a thread works; a cancellation of the task itself
  (`asyncio.Task.cancel`) is not, so `Broker._write` does not return or
  raise before the write has ended, or has been taken back from a thread
  that had not begun it, in which case nobody writes it later. So the
  `cancelled` line is never before the `dispatched` one and never waits for
  the log behind it.
* **Only the `dispatched` line can be taken back.** It says that a call
  leaves, and a call whose caller gave up before the line was begun does not
  leave. Every other record says what came of something that is decided
  already: a refusal, an answer that came, a call that was given up. Such a
  record is written whatever its caller does. Given up while it waits for
  one of the loop's threads, it is written from a thread of its own and
  waited for, however often the caller gives up again, and the caller is
  told only then. So a call the endpoint answered does not stay in the log
  as one that may have been made because nobody waited for its last line,
  and a refusal does not go unrecorded. That thread runs with a copy of the
  caller's context, as the loop's threads do: a log that reads it (a
  person's own sink) reads the same for every line of a call, and what the
  log sets there is not the caller's.
* **What is written for a caller that has given up waits for no thread of
  the loop's.** Whoever called may itself be on one of those threads and
  keep it while it waits to be told (`anyio.from_thread.run` from a worker):
  with the last of them in its hand, the line that ends its call would wait
  for the caller and the caller for the line. So a `cancelled` line, and any
  record whose caller gives up while it waits, has a thread of its own from
  the moment the caller gave up, and the first giving up is enough.
* **No record is written on the event loop, and a call that could come to
  that is not made.** A process may refuse to start a thread (its limit of
  threads, its memory). The broker therefore keeps one thread of the process
  for records (`_Spare`), and makes sure of it before a call decides
  anything: a call that can have none is answered `unavailable` and nothing
  is called. A record that can get no thread of the loop's and none of its
  own is written by that one, in the caller's context all the same, while
  the loop goes on. It writes one record after another, so records that
  come to it together wait for the log one after another: that is a process
  that can start no threads, and still none of its records is lost or holds
  up the rest. **It is the thread of the process that started it.** A log of
  a person's own may fork while it is written to, and the child is then this
  thread alone, with a copy of every record that waits behind the one it was
  writing. Those are the parent's and the parent writes them: in a child the
  thread takes nothing more and ends, so no record is written twice.
* **What a log is called from** is thus one of three threads, and never the
  loop's own: a worker of the loop's, a thread of the record's, or the one
  that is kept. The last two are no workers of the loop's and have nothing
  to call back into it with. A log that a person provides (`Audit`) does
  its work on the thread it is called on.

The log is an append-only file of the user alone (`FileAudit`), one line per
record. **Any number of writers may append to one file**, processes and
several logs of one process alike: a record is written under a lock on the
file that all of them take (`flock`), and under it the writer first looks at
how the file ends. A line that was cut short (a full disk, a process that
died), by this writer or by any other, stays in the file as what it is and
is ended before the record is written, so the record is a line of its own
whoever wrote before it. This holds for the `dispatched` line a call waits
for as for any other. A file whose lock cannot be taken is a record that
cannot be kept, which is a call that is not made.

**The lock is waited for a bounded time, and not on the event loop.** A
writer waits `FileAudit.WAIT_S` (5 s) for the lock and then gives the record
up as one that cannot be kept: a writer that hangs with the lock in its hand
stops the calls of the others for that long each, and not for good. The
broker writes every record from a thread (`Broker._write`), so the calls of
other runs go on while one waits. The record still comes before the
dispatch. **A lock belongs to an open file and not to a process**: a process
that was forked with a log open would share its parent's lock and write
under it, and would keep a dead parent's lock held for as long as it lived.
A child therefore closes what it inherited as soon as it exists, and a log
opens its file anew the first time it is used in another process than the
one that made it. **It opens the same file, as the system finds it.** A
whole path is used as it is written, and nothing is asked about where the
process is. A path that is not whole is looked up from the directory the
process was in when the log was made, which the log keeps open for as long
as it is open itself (a directory handle, not a name, and opened to be
looked up from, not to be read: of that directory a log needs what the system
needs to open the file, to search it and to write it when the file is new,
and no more): a process that has
gone to another directory since does not start a second file there, and a
directory that has no name any more, because it was removed, is still the
place a path like `../logs/tool-calls.jsonl` is looked up from. The parts of
a path are kept as they were written and looked up as the system looks them
up: `link/../file` goes through the link and up from where it leads, and is
not rewritten to the file beside the link. The last part is not followed
when it is a link. The supervisor opens its audit writer in each writing
process (TCD-69).

A reader (`audit.read`) tells three kinds of line apart and reads on: a
record, a line that is no whole JSON document (`damaged`: cut short, or not
the router's), and a whole document that is not a record as this version
writes it (`unread`: another version's, or somebody else's). **No log was
written before this format**: the tool layer is new in this ticket, so a
file holds no older records to be read another way. A later change to what
a record holds changes the contract's version, and a reader that does not
know it counts those lines as `unread` and takes nothing from them.

Calls a native client makes itself are not in this log: they do not pass the
router. The gateway of that surface is where they can be recorded, which is
one more reason a surface is a gateway of its own.

### Credentials

* A credential belongs to one endpoint (ADR 0007). It is resolved when a
  connection is made and kept by nothing in the router.
* **A resolver gives a value, or the credential was not read.** It is asked
  only about an endpoint whose binding names a credential. Whatever it
  raises (a store's own error, an `OSError`, a mistake in the resolver), an
  answer of nothing, a credential with nothing in it and an answer that is
  no credential are one thing: the endpoint is not used, what is said of it
  names no reference and no value, and a call that needed it is on record as
  `unavailable`. Only a caller's own interruption goes on as what it is
  (`Admission.look`).
* **What a resolver gives is read out once, into a value of the router's
  own** (`credentials.own`). A resolver is somebody's code and may return an
  object of its own kind, one that asks its store each time it is read or
  fails when it is. The text is taken from it in the same guarded step, and
  it has to be a text with something in it that can be written as UTF-8,
  which is what a credential's mark is made of and what is sent. Reading it
  out fails, or gives something else: the credential was not read, as above.
  From there on a decision, a mark, a call and a projection hold that one
  text, and nothing of the resolver's that could say something else later.
* **For a run that is not admitted no credential is read.** A call, a look
  at what a profile has (`surface`, `lacking`, `offered`) and a document
  (`for_run`, `standing`) all answer a run that has ended, or that today's
  documents no longer admit, before any store is asked. The endpoints are
  still named in the answer. A store that is away does not turn a refusal
  that is already decided into anything else. A broker asked what is bound
  without being told by which terms (`Broker.look()`) answers by its run's
  terms as they are now, and so reads nothing for a run that is not
  admitted. Only the admission itself, asked for no run, reads whatever a
  run may have: that is the operator's check of what is bound
  (`tools check`).
* It is sent over TLS or to this machine, never over plain HTTP to another
  host. A redirect is not followed, and no proxy is taken from the
  environment: neither a server's answer nor a variable decides where a token
  goes next.
* A stdio server gets its credential in the variable its binding names
  (`credential_env`, `valid/LocalBindings/laptop-direct-servers.yaml`) and
  otherwise `HOME`, `PATH` and the locale, not the router's environment.
  The name is not one of those, nor any other a client or its servers have
  anyway or read themselves (`RESERVED_VARIABLES`).
* A child's MCP configuration (`mcp.json` for Claude Code, `config.toml` in a
  `CODEX_HOME` made for the run) names variables and holds no value. The
  values go into the environment of the one process started for the run, and
  only after that client has said that it runs the document's servers, each
  as the document has it, and no other
  (see "One decision, two ways to a tool"). The file is meant to be the whole
  MCP configuration of that process (`--mcp-config` with
  `--strict-mcp-config`; a home of its own for Codex), so that the person's
  own servers, their gateway and the router's own tools are not in it. That
  it is, is read back from the client and not assumed.
* A run can read the credentials it was started with: they are in its
  environment. Such a credential opens the endpoint the run was given whole
  anyway, and it is the endpoint's own and nobody's identity.

ADR 0008 left three questions about credentials to this ticket:

* **The submitter credential.** None is issued, stored or rotated behind a
  gateway. The gateway starts the front end as a local process, and a front
  end is authenticated by the account at the supervisor's socket (see
  "Inbound" below). `LocalBindings.identities[].credential` stays what maps a
  presented credential to a principal for a caller that is not a local
  process. No front end of the MVP is one, and none of them goes through a
  gateway's credential.
* **The credential of a surface.** The operator makes one random value per
  stack. The gateway reads it from the variable its stack names
  (`gateway.auth.token: "${NAME}"`, never a value in the file), and the
  router reads the same value through the reference of the endpoint's
  binding. To rotate one: change the value where both read it and restart
  that gateway. The router reads a credential at every decision, so it
  needs no restart, and a run that was started with the old value loses the
  endpoint: its own calls are refused by the gateway (`unauthenticated`),
  and `standing` says of its document that the endpoint is opened by another
  credential than the run was given, on which the run's process is ended
  (TCD-69). `tools check` says whether the two agree. Two endpoints that
  share a value are used by nobody until each has its own.
* **Gateway OAuth with client profiles in place of separate stacks.** Not
  adopted here. The pinned reference says that in OAuth mode a `clients:`
  profile is keyed by the verified identity claim of the token and applied to
  listing and calling alike, which would be a boundary bound to a credential.
  In bearer mode the same profiles are keyed by a name the client chooses,
  and are none. OAuth mode needs an issuer and a token per role, and neither
  that nor the gateway's behaviour in it was built or tried in this ticket.
  Separate stacks stay the one supported configuration, a surface's gateway
  uses a bearer token, and a `clients:` block is said by `gateway check` and
  counted on for nothing.

### Inbound: the router in a person's own gateway

`agent-router gateway fragment` prints the server entry for a person's own
GridCTL stack:

```yaml
- name: agent-router
  command: [agent-router, mcp, serve]
  tools: [task_status, task_result, task_cancel]
```

The gateway starts the router's front end as a local process under its own
account, and the front end asks the supervisor at its socket. **The
supervisor takes the caller from the account at the other end of that socket**
(ADR 0011) and from nothing a client or a gateway says. This replaces what
ADR 0007 said before (a static credential of the server entry, bound to a
principal): a local-process entry carries no credential, and no caller
identity passes through the gateway at all.

**What is verified is the account, and only the account.** The socket shows
which local account the front end runs under. A gateway's bearer token shows
that whoever reached the gateway holds that token, and the router never sees
it. Nothing here tells one person who reaches a gateway from another. So the
identity this integration supports is exactly this: *the caller is the
account the gateway runs under.* For a gateway that one person runs for
themselves, on their machine, behind their own token, that account is that
person. A gateway that several people can reach makes all of them that
account, and no check of the router can see that it is shared.

So:

* **One gateway per person**, bound to the machine and behind `gateway.auth`.
  A gateway shared by several people cannot carry the router. That it is one
  person's is the operator's provisioning and is not enforced by the router:
  `gateway check --inbound` reads a file and finds what would make a stack
  everybody's (a bind beyond the machine, no authentication, a token written
  into the file). A file that passes is necessary for the claim above and is
  not proof of it.
* The fragment serves the tools that follow a run and not `task_submit`. A
  task is started by a person's explicit request in their own session
  (ADR 0011). **A front end that also starts tasks (`--submit`) is a decision
  of its own**: whoever holds the gateway's token then starts tasks as that
  account, and when one is started is left to a model's reading of a prompt.
  `gateway check --inbound` refuses such a stack until the person says for
  that stack that it is meant (`--allow-submit`), and then says what it
  means. **The check reads the entry's command line as the front end itself
  reads it** (`serving`): one grammar, used by the program and by whoever
  checks an entry that starts it. No command of the router takes an option
  by a part of its name, so there is one spelling of `--submit` to find. A
  command line the front end would refuse is a problem (it serves nothing).
  So is the router's own program told anything else than `mcp serve`: a
  word of the command cut short, `--help` before it, another command. It is
  the program that reads those words (`serving.direct`), it ends, and
  whatever stands after them, `--submit` included, is offered by nothing.
  **Every word of the command is a text.** A stack file may hold a number or
  `true` where a word is expected, and the pinned gateway makes a text of it
  and starts the program with it (seen: `7` arrives as `"7"`). A check that
  left such a word out would judge another command than the one that is
  started, so `gateway check --inbound` refuses the entry and asks for the
  word in quotes. **So is every name in a `tools:` list**, in an entry of the
  person's own stack and in a server of a role's surface alike. A list with
  a number in it is not the same as no list: the pinned gateway took
  `tools: [7]` for the one tool `"7"` and served none of the server's, where
  a check that dropped the entry read "no list, everything is served". Both
  checks refuse such a list, and a `tools:` that is no list, as a problem of
  its own. On a role's surface that holds for a server that is switched off
  too: the gateway reads the whole file before it starts anything, and the
  pinned one refuses a file in which any server's `tools:` is a text, a
  number, a mapping or a list with a mapping in it. **A reference in a command is not followed.** The gateway puts a
  value in the place of `${NAME}` in a command word before it starts the
  program, and the check reads the word as it is written: an entry with a
  reference in its command is judged by a text the front end is not started
  with, and is refused or held unknown. That errs to the safe side and is
  left so: what the reference stands for is in the gateway's environment and
  not in the file.
  An entry that reaches the front end through another program (`env`, a
  shell, a wrapper) is one whose options that program decides: the check
  cannot say that it does not start tasks, and refuses it unless
  `--allow-submit` is given.
* The front end finds the socket from the home of the account that started
  it. A server entry that sets an environment of its own can move that.

`agent-router gateway check --inbound <stack>` reads a stack file for this
(`gateway.inbound`). With `--installed` it also holds the stack against the
`gridctl` installed here: the release it names, and the stack's own
`requires.gridctl`, decided as GridCTL decides it. A stack the installed
program refuses is not approved, and what could not be established (a build
that names no release, a requirement in a form that is not read here) is a
problem and not a pass. **The one rule is that a yes here is a stack the
pinned program takes.** The requirement is read by a strict grammar:
comparisons with a whole version, joined by blanks, a comma or `||`, and
nothing that GridCTL refuses read as what it nearly says (a comma with
nothing on one side, a number in a pre-release with a zero before it, an
operator in two pieces). A requirement that is not text (a YAML number, a
list) is a problem of the file: GridCTL refuses it, or takes it for another
requirement. Some forms GridCTL takes are not read here (`^`, `~`, a
partial version) and are reported as not verified, never guessed at. The
rule is held against the program: 2,548 ways to write a requirement were
put to the pinned build's own `validate` and its answers are in the suite
(`tests/data/gridctl-requires.json`). **The grammar is ASCII's and its
numbers are bounded.** To Python a full-width `２` is a digit, a no-break
space is a blank and a number has any length. To GridCTL the first two are
neither, and a number is one that fits in 64 bits. So a digit is `0` to `9`,
a blank between comparisons is a space or a tab, and a number has at most 18
digits, which always fit: anything else is a requirement that is not read
here, and so not verified. The third review named three such spellings (a
no-break space between two comparisons, `<1２.0.0`,
`<18446744073709551616.0.0`); 404 more rows of that kind were put to the
pinned `validate` and are in the table. Nothing the file says is printed, but
for names the trusted policy itself holds and a version requirement that is
one.

### Outbound: a stack per surface

`agent-router gateway stack --project <p> --profile <profile>...` prints the
skeleton of a stack that serves exactly what all the named profiles may have:
its servers and their `tools:` lists, `requires`, a loopback bind, bearer
auth from a variable and code mode off. How each server is reached is the
operator's to add. A surface is built up from what its profiles may have and
never cut down from a stack that serves more.

`agent-router gateway check <stack> [--project <p> --profile ...]` holds a
stack file against that. A gateway's token there is a reference and nothing
beside it (`${NAME}`, `${var:KEY}`, `${secret:provider/path}`): GridCTL also
expands a default (`${NAME:-value}`) and text around a reference, and either
is a value written into the file. A file says what a gateway is meant to
serve. `agent-router tools check --project <p>` asks the running endpoints
(`conformance.check`), with the credentials that are bound. No tool of a
server is called. A gateway with deferred discovery is asked through its own
`search_tools`, with an empty query, which is how such a gateway is asked
what it serves. The decision about each endpoint is the admission above, so
the check reports what a call and a client's configuration go by:

* each endpoint is asked what it lists, and that is held against every
  profile it is bound for;
* over HTTP it is asked twice more, without a credential and with a made-up
  one, and must refuse both;
* two endpoints opened by one credential value are one surface, whatever
  they are bound for, and neither is used. Every credential is read once
  before anything is asked, and while one cannot be read no endpoint with a
  credential is used or asked: the report names the one that is missing
  first;
* an endpoint that announces itself as `<gateway>/<group>`, as a group
  endpoint of a GridCTL gateway does, is said, however it is reached. That
  is the server's own word: it proves nothing and stops nothing;
* a capability of a profile that no usable endpoint serves is said, and so
  is one for which no rule classifies an MCP tool the profile may have. The
  question is asked from the capabilities, so nothing classified and nothing
  bound is a report of everything missing and not a clean one. A run that
  needs such a capability is told so before it starts.

These commands look at a project and start no run. They do so in a mode the
project allows, planning before execution, or in the one named with `--mode`:
a project that only executes can have its worker's surface generated and
checked without planning being allowed.

This revises the conformance check ADR 0007 sketched. Group endpoints are not
listed with a role token: they are refused by their address. A token of one
stack is not presented to another stack: a credential is sent to the endpoint
it is bound to and to no other one.

### The reference servers

The reference rules (`valid/TrustedPolicy/acme-with-tools.yaml`) classify
tools of the five servers the ticket names:

| Tool | Capability | Effect | Scope | Given to |
| --- | --- | --- | --- | --- |
| `openviking__read` | `read-repo` | `read` | `openviking`, argument `uri` | the router |
| `jira__getJiraIssue` | `read-repo` | `read` | `jira`, argument `issueIdOrKey` | the router |
| `jira__addCommentToJiraIssue` | `edit-files` | `write_external` | | nobody |
| `repo__read_file` | `read-repo` | `read` | | every profile that has the capability |
| `repo__write_file` | `edit-files` | `write_workspace` | | nobody, until an endpoint is bound to one run's worktree |
| `grafana__search_dashboards` | `monitoring-read` | `read` | | every profile that has the capability |
| `zabbix__host_get`, `zabbix__problem_get` | `monitoring-read` | `read` | | every profile that has the capability |
| `tf__apply` | `terraform` | `deploy` | | nobody |

They are an example of a classification and were not read from a running
server. The tool names of an installation are the operator's to check against
what their servers list: `tools check` names every tool no rule classifies.

## What was checked, and against what

* **In the ordinary suite**, against MCP servers the tests start on the
  machine (`tests/mcp_servers.py`): the three transports, credentials and
  redirects, inventories and their expiry, deferred discovery, every outcome
  of a call, the audit file, both projections, the conformance check and the
  commands. The servers of the tests are shaped after what the pinned gateway
  was seen to do: its search gives full definitions with an argument schema
  and the three counts of a page, and so does the tests' one. Also there:
  one reading of each credential per call, per document and per question
  about a document; several writers of one audit file; the answers the
  pinned `gridctl validate` gave about 2,548 requirements; what Codex
  `0.172.0` printed for a projected configuration, as a listing and server by
  server, and `0.174.0`'s listing of it (TCD-107), and two such answers that
  do not agree; a resolver that fails in
  each way; a run that is not admitted; an audit file whose lock another
  writer holds, in this process and after a fork, and one named by a path
  from a directory its process has left; and a task that is cancelled while
  its call is written down, with a log in memory and with the file.
* **Against the pinned GridCTL program** (`v1.0.0-rc.3-9-gc1af8634`, ADR
  0007), by `tests/test_gridctl_live.py`. These tests start the real gateway
  with a temporary home and local-process servers, and are skipped unless
  `AGENT_ROUTER_LIVE_GRIDCTL` names the program, which CI does not. Observed
  there: a stack written by `gateway stack` is accepted and serves exactly
  its `tools:` lists under `<server>__<tool>`; a tool outside a list is
  neither listed nor callable; a missing and a wrong bearer token are
  refused; the gateway announces `gateway.name`, and a group endpoint
  `<gateway>/<group>`; deferred discovery lists the two meta-tools and its
  search returns the whole surface; code mode lists `search` and `execute`
  in place of the tools; a group shows `repo__write_file` as `read_file` and
  calls it, with the same token that lists everything at the default
  endpoint; the gateway refuses a rename that contains `__`; and with the
  fragment in a stack, a session that speaks to the gateway alone reads the
  status of a run from the supervisor. A deferred surface is read page by
  page, one tool a page, and comes out the same and whole, and a page says
  `total_visible`, `matched`, `returned` and `nextCursor` as the reading
  expects. And which forms of `requires.gridctl` its own build satisfies:
  the same program's `validate` is asked every row of both tables the
  ordinary suite goes by (`tests/test_gateway.py`,
  `tests/data/gridctl-requires.json`), and a stack it refuses is one
  `gateway check --installed` refuses, the three the second review named
  included (a trailing comma, a zero before a pre-release number, a YAML
  number) and the three the third one named (a no-break space, a full-width
  digit, a number beyond 64 bits).
* **Against Codex `0.172.0` itself**, by `tests/test_codex_live.py`, skipped
  unless `AGENT_ROUTER_LIVE_CODEX` names the program. Only
  `codex mcp list --json` and `codex mcp get <name> --json` are run, with a
  home of its own and no network: no session, no model and no server of the
  configuration is started. Observed there: a configuration `for_run` writes
  is listed back as the same descriptors, the directory of each program
  included; a project's own `.codex/config.toml` is not read in a project
  the home does not trust; in a trusted one its settings are laid over the
  entry of the same name (other arguments, another directory, more
  variables) and each shows in the listing, on which `release` refuses; and
  a restriction of a server's tools does not show in the listing and does
  show when the server is asked about alone, on which `release` refuses too.
  *Amended by TCD-107, 2026-12-12.* The same tests pass against `0.173.0`
  and `0.174.0`. Each release's listing of the configuration is one the
  ordinary suite reads (`test_projection.CODEX_LISTINGS`), and a helper
  laid over an entry is listed as `"<redacted>"`, not by its path, and
  `release` refuses on it.
* **Not checked**: any gateway a person actually runs, any real Jira,
  OpenViking, Grafana, Zabbix or repository server, and OAuth or API-key
  gateway auth. The reference rules were not held against a live server's
  tool list. A release of GridCTL after the pinned one is unknown until the
  live tests are run with it. No Claude Code or Codex session was started
  with a projected document, and no server of one was started by a client:
  what the projection says of how the two clients start a server is from
  their documentation, from Codex's source and from what the second review
  observed (Codex gave a stdio server its named variable, `HOME` and `PATH`).
  Reading a client's servers back before credentials are released is how
  that is not relied on. **That Codex starts a program in the directory its
  entry names was not observed here**: the third review saw Codex start a
  program in its own home when the entry named none, the entry now always
  names one, Codex lists it back, and its documentation says that `cwd` is
  where the server is started. Whether it does is the launcher's to see
  (TCD-64). For Claude Code the reading back does not exist yet: no command
  of `2.1.335` was found that lists the servers of `--mcp-config`, so
  nothing is released for it. That a second writer of the audit file on
  another machine's file system (NFS) takes the same lock was not tried:
  where `flock` fails, no record is kept and no call is made.

The reference integrations establish fixture-level compatibility, while
adapter delivery and reads against operator-approved OpenViking, Jira,
repository, Grafana and Zabbix installations remain acceptance work. That
part of the ticket's acceptance stays open: it needs an operator's word, a
surface per role and their tokens.

## Consequences

* A surface costs a gateway instance: a stack file, a port and a token. That
  is the price of a boundary that does not depend on what a client was shown.
* An operator who adds a tool to a server breaks nothing and gives nothing:
  with a `tools:` list the gateway does not serve it, and without one the
  endpoint stops being used until a rule classifies the tool.
* A tool that reads by a project's grant costs a call through the router and
  is slower than a native client's own call. A child cannot have it directly.
* A worker has no MCP tool that writes. It edits its worktree with its
  runtime's own tools, and a server that writes files is of no use to it
  until an endpoint can be bound to one run's worktree.
* A Claude Code run is given no stdio endpoint, and no credential until
  the launcher can read the client back (TCD-64): until then it has no
  endpoint of its own to call. An operator who wants a local program for
  such a run puts it behind a gateway.
* A stdio binding says where its program is (`/usr/local/bin/repo-mcp`, not
  `repo-mcp`) and, when the program reads anything relative, where it is
  started. A binding written with a bare name is refused when it is loaded.
* Starting a native client costs more than one start: Codex is started once
  to list its servers, once for each server to say what it does with its
  tools, and once for the run.
* A writer that holds the audit file's lock and hangs costs every other call
  five seconds and then a refusal, until it is gone.
* One credential that cannot be read stops every endpoint that has a
  credential, for every profile, until it can be read again. That is the
  price of not guessing that two values differ.
* Every call reads the credential of every bound endpoint once, the ones it
  does not call included. A reference that is slow to resolve is paid for at
  every call.
* A stdio server that reads its credential from a reserved variable name
  (`OPENAI_API_KEY`, say) needs a wrapper that hands it over under another.
* A supervisor that restarts ends every child that was given a credential:
  the marks of what was given do not outlive the process.
* The router cannot see, bound or record what a native client does at an
  endpoint it was given. The endpoint's own surface is the whole control.
* The classification is as good as the operator's reading of each tool. A
  tool classified `read` that writes is a wrong rule, and nothing here
  detects it.
* What an endpoint serves is known from what it lists. A server that answers
  a tool it does not list is found by no check here: whoever binds an
  endpoint vouches for the server behind it. (A GridCTL gateway of the pinned
  release does not answer a tool outside a server's `tools:` list; that was
  observed.)

## Left to later tickets

| What | Ticket | Constraint |
| --- | --- | --- |
| Starting a child with a projected configuration: the files in the run's private directory, the process environment, their removal | TCD-64 | The native launcher preserves the issued configuration and verified launch context through startup, verifies the effective tools the task needs, and withholds Claude Code credentials until effective readback is available. `Projected.text()` holds no credential. The client is started with `placeholders()` and asked how it runs its MCP servers (for Codex its listing and each server alone, read by `codex_listing`; for Claude Code a way to ask is still to be found, and until then `release` refuses and `for_run` gives it no endpoint that a credential opens). `release` takes what its caller says the client answered: it has no evidence of where that came from, so the launcher is what asks the client, both questions about one unchanged file, and passes on only what it read itself. It keeps the complete effective configuration unchanged from the first listing through the last answer about a server to the start: a server added in between is in no answer about another one. The values come from `release(effective)` for exactly `expected`, and the run is started with the file of `digest`, each program in the directory its entry names, and the environment of that reading. A reserved name is one no credential is assigned under: the launcher still gives a process its ordinary `HOME` and `PATH`, and keeps endpoint credentials apart from what configures an interpreter (`PYTHONPATH` and its like) |
| The broker in a running supervisor: one per run, the audit file's place and retention, a capability a run needs and no endpoint serves | TCD-69 | The supervisor publishes current terms and bindings together, ends children holding superseded credentials, and opens its audit writer in each writing process on storage with verified locking semantics. It grants workspace writes only to an endpoint confined to that run's worktree. It is the source of `Terms` and of the bindings at every call, keeps one `Admission` for as long as it runs (a credential's mark means something to the one that made it), asks `projection.standing` before each dispatch and while a child runs, and ends the child's process when the answer is not empty. A run is told what it lacks before it starts. At recovery `audit.unfinished` names the calls that may have been made, and every child that held a credential is ended. The log bounds how long its lock is waited for, not how long a write that has begun may take: a shutdown waits for an append that is underway, and a bound on storage that does not answer is the supervisor's to give. What a caller's deadline means once a call is decided is the supervisor's to say too: the broker ends what it began, so a deadline that passes while the last line of an answered call is written is told to the caller after that line, and the caller may be handed the answer and not the deadline. Moving the audit file aside while a broker runs is the supervisor's to define with its recovery: a process keeps the file it has open and a child that forked opens the path again, so what is written after is in two files. A child of a log that forks and then makes calls of its own has its own thread for records, and ends when it says so and not by coming back from the log |
| A worker's own writing tool: a server started for one run with that run's worktree as its only root | TCD-69 | `write_workspace` is given to a worker only through such an endpoint. Until then `PROFILE_EFFECTS` gives it to nobody |
| The API adapter that shows a model `Broker.offered` and hands back `Result.quoted` | TCD-65 | A description is that server's text; a call is decided again by `Broker.call` |
| The router's own context reads (Jira, OpenViking) through the broker | Decided in ADR 0015 (TCD-67): `intake.context` | A scoped tool, each call held against the project's grant; an answer becomes a context item of `trust: untrusted` with its provenance |
| Stores for `vault:` and `keyring:` credential references | TCD-64 | ADR 0009 |
| Gateway OAuth with verified client profiles in place of separate stacks | not planned for the MVP | Tried against a running gateway in OAuth mode with a token per role, and `tools check` passes for it |
