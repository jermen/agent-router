# Tools and MCP endpoints

How the router and the runtimes it starts reach MCP tools, and how the router
sits in a person's own GridCTL gateway. This is the operator's guide. The
decisions and their reasons are in
[ADR 0012](adr/0012-tools-endpoints-and-the-gateway.md) and
[ADR 0007](adr/0007-compatibility-pins.md).

The short version:

* The operator says which tools exist and what each does (**rules**).
* The operator says where they are served and for whom (**endpoints**).
* An endpoint that serves anything its profile may not have is **not used**.
* `agent-router tools check` asks the endpoints and says what the router
  makes of them.
* Your own gateway and OpenViking can be bound **through the router**: no
  child is handed them, each child reads them through its run's broker, and
  only what your rules call a read is given (section 7,
  [ADR 0026](adr/0026-routed-agents-read-the-person-s-tools.md)).

## 1. Classify the tools

Rules live in the trusted policy, next to the capabilities they realize
(`fixtures/v1/valid/TrustedPolicy/acme-with-tools.yaml`):

```yaml
tools:
- capability: monitoring-read
  server: zabbix
  tools: [host_get, problem_get]
  effect: read
- capability: edit-files
  server: repo
  tools: [write_file]
  effect: write_workspace
- capability: read-repo
  server: jira
  tools: [getJiraIssue]
  effect: read
  scope: {kind: jira, argument: issueIdOrKey}
```

| Field | Meaning |
| --- | --- |
| `capability` | A capability of `allowed_capabilities`. A profile that holds it in a project may be given the tools |
| `server` | The server's name: the prefix a gateway gives its tools (`zabbix__host_get`), or the `server:` of a direct endpoint |
| `tools` | The tools, as that server names them |
| `effect` | `read`, `write_workspace`, `write_external` or `deploy`. Your statement, not the server's |
| `scope` | For a read whose credential reaches more than one project: the argument that names the source. `kind: jira` holds an issue key against `jira_projects`, `kind: openviking` a URI against `openviking_roots` |

What a profile gets at most, whatever the rules say:

| Profile | Effects | Scoped tools |
| --- | --- | --- |
| `router` | `read` | yes: it holds each call against the project's grant |
| `planner`, `reviewer` | `read` | through the run's broker only (section 7) |
| `worker` | `read` | through the run's broker only (section 7) |

A tool that is `write_workspace`, `write_external` or `deploy` can be
classified and is then given to nobody. Classify it anyway when a server you
bind has it: a tool no rule names makes its endpoint unusable, and the
message then says "no rule classifies" where it should say what the tool is.

A worker has no MCP tool that writes. It changes its worktree with the file
tools of its own runtime. A server's `write_file` writes wherever that server
can, and nothing in a call binds it to the worktree of the run that asked.
`write_workspace` is given to a worker once an endpoint can be bound to one
run's worktree (a later ticket), and not before. So a worker's surface is a
stack of read tools, and a stack that also serves a writing tool is used for
nobody.

A tool no rule names is given to nobody. That is the default for every tool,
and there is no way to switch it off.

## 2. Bind the endpoints

`LocalBindings.endpoints[]` says where tools are served and which profiles
get each endpoint. Two shapes:

**A gateway** (`fixtures/v1/valid/LocalBindings/gateway.yaml`): no `server:`.
Its tools are named `<server>__<tool>`.

```yaml
endpoints:
- name: reviewer-tools
  profiles: [planner, reviewer]
  transport: streamable_http
  url: http://127.0.0.1:8182/mcp
  credential: env:GRIDCTL_REVIEWER_TOKEN
```

**One server directly**
(`fixtures/v1/valid/LocalBindings/laptop-direct-servers.yaml`): `server:` says
which server of the rules it is.

```yaml
endpoints:
- name: openviking
  profiles: [router]
  server: openviking
  transport: stdio
  command: [/usr/local/bin/ov, mcp]
  credential: env:OPENVIKING_API_KEY
  credential_env: OPENVIKING_API_KEY
- name: repo
  profiles: [reviewer]
  server: repo
  transport: stdio
  command: [/usr/local/bin/repo-mcp, --read-only]
  cwd: /srv/repo-mcp
```

| Transport | Needs | Credential |
| --- | --- | --- |
| `streamable_http` | `url` | Sent as `Authorization: Bearer` |
| `sse` | `url` | The same. Codex has no SSE transport: such an endpoint is left out of a Codex run and named |
| `stdio` | `command`, its program by its whole path; `cwd` when the program reads anything relative | Put into the variable `credential_env` names, in the server's own process |

Rules that bindings must keep (they do not load otherwise):

* one credential per endpoint, never shared and never an identity's (two
  references that resolve to one value load, and neither endpoint is used);
* a stdio endpoint names its program by its whole path
  (`/usr/local/bin/ov`, not `ov`). A bare name is looked up along the `PATH`
  of whoever starts it, and the router and a client do not look in the same
  places. `which ov` says the path;
* `cwd` is the directory a stdio endpoint's program is started in, by its
  whole path, and only a stdio endpoint has one. Without it the program is
  started in `/`. The router starts it there to ask what it serves, and a
  Codex child starts it in the same place. Name one when the program reads
  a relative path, a configuration file beside it or anything else from
  where it stands;
* a stdio endpoint with a credential names `credential_env`, and nothing else
  does;
* `credential_env` is not a variable every process has, one a client reads
  itself or one an interpreter reads: not `HOME`, `PATH`, `USER`, `LANG`,
  `TMPDIR` and their like, not `NODE_OPTIONS`, `RUBYOPT`, `PERL5LIB`,
  `JAVA_TOOL_OPTIONS`, `CLASSPATH` and their like, and nothing that begins
  with `AGENT_ROUTER_`, `ANTHROPIC_`, `OPENAI_`, `CLAUDE_`, `CODEX_`,
  `PYTHON`, `LC_`, `LD_`, `DYLD_`, `BASH_`, `SSH_` or `XDG_`. Codex hands
  every stdio server `HOME` and `PATH`, so a token there would be every
  server's, a key in a client's own variable is the account that client
  then runs as, and a value in an interpreter's variable is a path it loads
  code from. A server that reads its token from such a name is started
  through a small wrapper that hands it over under another;
* no endpoint is bound as `server: agent-router`.

A credential goes over `https://` or to this machine. An endpoint with a
credential and an `http://` address of another host loads and is never
connected to: `tools check` says that the credential is not sent unencrypted.

An endpoint reached over the network needs a credential. Without one it is
not used and not asked: every process that reaches its address has its tools.
A stdio endpoint is a process the router starts itself and needs none.

Another server is added the same way: a rule for its tools and a binding for
its endpoint (or a `tools:` list in a surface's stack). The router's code names
no server. It knows two kinds of scope, `jira` and `openviking`, because those
are the two sources a project's grant bounds.

Do not bind a group endpoint of a gateway (`/groups/<name>/mcp`). It is
refused by its address: the same token lists everything at `/mcp`, and a
group can show a tool under another name.

## 3. Ask what you have

```
$ agent-router tools check --project infra
reviewer-tools (gateway, streamable_http, 4 tool(s), calls itself 'autoroute-reviewer')
  planner   ok: 4 tool(s)
  reviewer  ok: 4 tool(s)
worker-tools (gateway, streamable_http, 3 tool(s), calls itself 'autoroute-worker')
  worker    NOT USED: it serves 1 tool(s) no rule classifies (zabbix__host_delete)
router: no usable endpoint serves capability 'read-repo' (jira__getJiraIssue, openviking__read, repo__read_file)
```

The command connects to every bound endpoint with its bound credential and
asks what it lists. It calls no tool of a server. A gateway with deferred
discovery is asked through its own `search_tools`, with an empty query: that
is how such a gateway says what it serves. Over HTTP an endpoint is asked
twice more, with no credential and with a made-up one, and has to refuse
both. Exit status 0, or 1 when an endpoint is not used for a profile it is
bound for.

What the check decides is what happens at run time: a call through the
router and the configuration a child is started with ask the same question
of the same code. An endpoint that is `NOT USED` here is not called and not
handed out.

| Line | Meaning | What to do |
| --- | --- | --- |
| `ok: N tool(s)` | The profile gets these tools from this endpoint | |
| `NOT USED: it serves N tool(s) no rule classifies` | A tool nobody classified | Classify it, or take it off the endpoint (`tools:` of the server in the stack) |
| `NOT USED: it serves N tool(s) a reviewer may not have` | Classified, and not this profile's | Serve it from another surface |
| `NOT USED: it serves the router's own tools` | The endpoint reaches `agent-router` | Never on a role's surface. See section 5 |
| `NOT USED: it is a group endpoint of a gateway` | See above | Bind the gateway's `/mcp` |
| `NOT USED: it is reached over the network and has no credential` | Every process that reaches it has its tools | Set `gateway.auth` and bind the token |
| `NOT USED: it does not refuse a caller ...` | It answered without a credential, or with a made-up one | Set `gateway.auth` |
| `NOT USED: it is opened by the same credential value as endpoint 'x'` | Two bindings, one surface. Both are named and neither is used | One token per stack |
| `NOT USED: ... the credential of N other endpoint(s) could not be read` | While a credential is missing, nobody knows that it is not the same value as this endpoint's. No endpoint with a credential is used or asked until it is there | Put the missing credential back (the `FAIL endpoint ...` line above names it), or take that endpoint out of the bindings |
| `NOT USED: it could not be asked what it serves` | Refused credential, a credential that is not there, no answer in time, not reachable, a tool name listed more than once, a listing of more than 5,000 tools, one with an entry that is no tool, or a gateway's search that does not add up to the number of tools it says there are | The line says which |
| `note: it also offers N resource(s)` (`and M prompt(s)`) | Not classified. Resource templates count as resources. A runtime that is given the endpoint can read them | Decide whether that surface may |
| `note: it announces resources and did not list them` | How many there are is not known | Ask the server's owner, or bind a surface without them |
| `note: it calls itself '<gateway>/<group>'` | It looks like a group endpoint behind another address. The name is the server's own word and stops nothing | Bind the default endpoint |
| `<profile>: no usable endpoint serves capability ...` | Not a failure. A run that needs the capability is told so before it starts | Bind an endpoint, if the capability is meant to be there |
| `<profile>: no rule classifies an MCP tool a <profile> may have for: ...` | Not a failure. Capabilities that are about a runtime's own tools (`edit-files`, `terraform`) are always listed here | Nothing, unless an MCP tool was meant to realize one |

What a made-up credential shows is that the endpoint checks one. That it
refuses every value but its own is not tried: a credential is sent to the
endpoint it is bound to and to no other.

`agent-router tools list --project infra --profile planner` prints the tools
one profile is given now: name, capability, effect and the endpoint a call
goes to.

`tools check`, `tools list`, `gateway stack` and `gateway check --project`
look at a project and start nothing. They do so in a mode the project allows,
or in the one you name with `--mode`.

Run `tools check` after every change of a stack, a server or the rules. An
inventory is trusted for five minutes at run time, and is read again at once
after a call that failed in any way, so a surface that grew is found at the
next reading. The policy and the rules are asked for at every call: what you
take away is gone at the next one.

## 4. One GridCTL stack per surface

A profile's surface is a gateway of its own: its own stack file, port and
token, and only the tools its profiles may have. `gateway stack` writes the
skeleton from the rules:

```
$ agent-router gateway stack --project infra --profile planner --profile reviewer
# The surface of: planner, reviewer. Generated by 'agent-router gateway stack'
# ...
version: '1'
name: autoroute-reviewer
requires:
  gridctl: '>=1.0.0-rc.3'
gateway:
  name: autoroute-reviewer
  bind: 127.0.0.1
  auth:
    type: bearer
    token: ${AUTOROUTE_GATEWAY_TOKEN}
  code_mode: 'off'
mcp-servers:
- name: grafana
  tools:
  - search_dashboards
- name: repo
  tools:
  - read_file
- name: zabbix
  tools:
  - host_get
  - problem_get
```

What is left to you: how each server is reached (a `url`, a `command` or an
`image`, and the server's own credential), the token's value, and the
binding of the same value to the endpoint. Then:

```
$ agent-router gateway check autoroute-reviewer.yaml --project infra --profile planner --profile reviewer
$ gridctl validate autoroute-reviewer.yaml
$ agent-router tools check --project infra      # once the gateway runs
```

`gateway check` reads the file. Of what the file says it prints only names
your trusted policy holds (a server or a tool a rule classifies): any other
server is named by its place in the list, and tools nobody classified are
counted. It refuses a surface that is bound beyond this machine, has no
bearer token that is a reference and nothing else, extends another file, has
code mode on, has a server without a `tools:` list or with one that holds
anything but names written as text (a disabled server's too: the gateway
reads the whole file before it starts anything), lists a tool its profiles
may not all have, or carries the router's own front end. It notes `groups`,
`clients` and `link`: they narrow what a cooperating client is shown and are
not a boundary.

The token is `"${NAME}"`, `"${var:KEY}"` or `"${secret:provider/path}"`.
GridCTL also expands `"${NAME:-default}"` and text around a reference. Either
puts a value into the file, and is refused.

Why a stack of its own and not a group or a client profile of your existing
gateway: with a bearer token, whoever holds the token can call every tool the
stack serves at `/mcp`. A child runtime holds the token of the surface it was
given.

**Tokens.** One random value per stack, in a variable the gateway reads and
behind the reference the binding names (`env:`, `file:`). To rotate: change
the value in both places, restart that gateway, run `tools check`. The router
reads a credential at every connection and needs no restart.

**Deferred discovery** (`gateway.tool_discovery.mode: deferred`) is fine: the
router asks the gateway's search for everything it serves. **Code mode** is
not: the gateway then lists `search` and `execute`, which no rule classifies.

## 5. The router in your own gateway

Your own sessions can follow a run through your own gateway. Print the server
entry and add it to the `mcp-servers` of your stack:

```
$ agent-router gateway fragment
- name: agent-router
  command:
  - agent-router
  - mcp
  - serve
  tools:
  - task_status
  - task_result
  - task_cancel
$ agent-router gateway check --inbound ~/.gridctl/configs/mine.yaml --installed
```

What this means:

* The gateway starts the router's front end under **its own account**, and
  the router takes the caller from that account. That is all the router
  knows of a caller behind a gateway: the account, not the person. Whoever
  can reach your gateway follows and cancels your runs. So: one gateway per
  person, bound to `127.0.0.1`, behind `gateway.auth`. A gateway several
  people share cannot carry the router, and nothing in the router can see
  that a gateway is shared: keeping it yours is your part.
* The entry does not offer `task_submit`. A task is started by `autoroute` in
  your own session ([clients.md](clients.md)). You can add `--submit` to the
  command and `task_submit` to the tools. Whoever holds your gateway's token
  then starts tasks as you, and a model's reading of a prompt decides when.
  `gateway check --inbound` refuses such a stack until you say that you mean
  it, for that stack, with `--allow-submit`.
* Write the command as `[agent-router, mcp, serve]`, with its options spelled
  out. The check reads the command line exactly as the front end does. No
  option is taken by a part of its name (`--sub` is an error, not
  `--submit`), a command line the front end refuses is a problem, and so is
  `agent-router` followed by anything else than `mcp serve` (`mcp serv`,
  `--help mcp serve`): the program ends there and serves nothing. Write
  every word of the command as text: a bare `7` or `true` is a word the
  gateway hands on in its own spelling, and the check refuses the entry
  instead of guessing it. The same goes for the names in `tools:`: a list
  with a bare number in it is not "no list" to the gateway, which then
  serves a tool of that name and none of the front end's. A `${NAME}` in the
  command is read as it stands, not as what your gateway puts there: write
  the value out. An entry
  that starts the front end through another program (`env`, a shell, a
  wrapper script) is refused unless `--allow-submit` is given: what that
  program hands on is not in the file.
* The entry must be named `agent-router`, so that its tools read
  `agent-router__task_status` behind the gateway and every check knows them.
* Do not set `env:` with another `HOME` on the entry: the front end finds the
  supervisor's socket from the home of the account that started it.
* This entry belongs in **your** gateway only. A stack that is a role's
  surface must not have it: a run could then reach the router, and `tools
  check` refuses such an endpoint for every profile.

`--installed` asks the `gridctl` on your `PATH` for its version and holds the
stack against it. Releases before `v1.0.0-rc.3` read past keys they do not
know and past `requires`, so a stack written here can mean something else to
them. The stack's own `requires.gridctl` is decided as GridCTL decides it: a
stack your `gridctl` would refuse is a problem here too. What cannot be
established is a problem and not a pass: a build that names no release, a
requirement that is not text (write it in quotes: `1` is a YAML number), or
one in a form that is not read here. Read are comparisons with a whole
version (`>=1.0.0-rc.3`, `<2.0.0`), joined by blanks, `,` or `||`. Not read
are `~`, `^`, a partial version (`>=1.0`), and anything GridCTL itself
refuses, such as a trailing comma. A digit is `0` to `9`, a blank is a space
or a tab and a number has at most 18 digits: a requirement pasted with a
no-break space or a full-width digit in it is not read, and GridCTL refuses
it too. A yes here is always a stack your
`gridctl` takes; a "not verified" can be one it takes too. `gridctl
validate` has the last word on a file.

## 6. What a run is given

* **Claude Code and Codex children** get a configuration file with the usable
  endpoints of their profile and nothing else: no server of yours, not your
  gateway, not the router. The file names variables and holds no token. An
  endpoint that serves no tool of a capability the task needs is left out,
  and a capability the task needs that nothing serves is said before the run
  starts.
* **A child gets the tokens only for the servers it was given, run the way
  they were given.** The client is first started with values that open
  nothing and asked how it would run each MCP server: the command or the
  address, the directory a program is started in, the variables it hands
  over, anything of its own laid on top, and whether it keeps any of the
  server's tools from its model. A server nobody projected, or one of the
  same name that a managed configuration or a trusted project changed (other
  arguments, another directory, one more variable, a list of enabled tools),
  means that no token is handed over. Codex can be asked this
  (`codex mcp list --json`, and `codex mcp get <name> --json` for each
  server). The two answers have to agree about the server: a configuration
  that changed between the two questions is described by neither, and no
  token is handed over on it. **For Claude Code no way to ask is known yet,
  so a Claude Code child is given no token**: the router refuses to hand
  one over, whatever it is told about the client, until the ticket that
  starts children finds a way (TCD-64). An endpoint that a token opens is
  therefore left out of a Claude Code run and named, and a capability only
  that endpoint would serve is said to be lacking before the run starts.
* **Claude Code is given no stdio endpoint.** It starts a server's program in
  the directory of its session and with its whole environment, and has no
  setting for either: the program would not run where the router checked
  it, and it would hold every token the client was given. Such an endpoint
  is left out of a Claude Code run and named. Put a local program for such a
  run behind a gateway. Together with the line above this means that, until
  TCD-64, a Claude Code child has no endpoint of its own to call.
* **What the comparison does not say** is which tools a server lists when
  the run starts. That a task's tools are there is checked when the child is
  started (TCD-64).
* **What a child was given is checked again** while it runs: the same
  bindings, the same surfaces, today's policy, and the same token. When you
  exchange a token, a child that was started with the old one is ended even
  though nothing else changed. When the answer is no, the child's process is
  ended. Nothing else takes a token back from a process, so exchange a token
  you withdraw for good.
* **One missing token stops all of them.** Every call reads each endpoint's
  token once and compares them. While one cannot be read, no endpoint with a
  token is called or handed out. A store that is away, a file that cannot be
  opened and a store that answers with nothing are all a token that cannot
  be read: the call is refused and on record, and the store's own words are
  in no record and no answer.
* **For a run that has ended, no store is asked.** A run that is not
  admitted any more is refused before any token is read.
* **Runtimes without an MCP client** call through the router, which decides
  every call by the same rules.
* **Scoped tools** (Jira, OpenViking in the reference rules) are never put
  into a child's file. The router calls them, and a child reads them through
  its run's broker (section 7); each call is held against the project's
  grant.
* **Every call through the router is recorded**: who, which tool, the
  outcome, sizes and digests. Never the arguments, their names or the answer,
  and a tool no rule classifies only by a digest of its name. A call that
  leaves has two lines with one `call_id`: `dispatched` before it leaves and
  what came of it. A `dispatched` line with nothing after it is a call that
  may have been made. A call that cannot be written down is not made, and
  one whose end cannot be written down is not answered. Several processes
  can write one log: each takes a lock on the file, and ends a line another
  one left cut short before it writes its own. A writer waits five seconds
  for the lock and then gives the record up, which is a call that is not
  made. Other runs' calls go on while one waits.
* **An answer is data.** It is cut to 64 KiB and handed to a model marked as
  that server's output, which grants nothing. A tool's own error message is
  such an answer and is handed on the same way. A failed connection has no
  text of the server's: the router says in its own words how it failed.
* **Nothing is retried.** After a timeout nobody knows whether a tool ran.

Calls a child's own MCP client makes to an endpoint it was handed do not
pass the router and are not in its log. The surface's gateway is where to
record those. Calls through the relay of section 7 are the router's and are in
its log.

## 7. Your own sources, through the router

Your gridctl gateway and OpenViking's endpoint are what your own session
reads. Bind them through the router, and every agent of a run (planner,
investigators, writers, reviewer; never the classifier) reads them, on Claude
Code and on Codex alike
(`fixtures/v1/valid/LocalBindings/laptop-own-sources.yaml`):

```yaml
endpoints:
- name: own-gateway
  profiles: [router, planner, reviewer, worker]
  transport: streamable_http
  url: http://127.0.0.1:8180/mcp
  through_router: true
- name: openviking
  profiles: [router, planner, reviewer, worker]
  server: openviking
  transport: streamable_http
  url: https://openviking.example/mcp
  credential: vault:kv/data/alice/openviking#api_key
  through_router: true
vault:
  program: /home/alice/bin/vault-field
```

OpenViking's key stays in Vault: the router runs the program `vault` names at
each use, with the path and the field, and sends what it prints as the bearer
(ADR 0027). An `env:` reference would be read from the environment of
whichever front end started the supervisor. Only an endpoint reached through
the router over HTTP may have a `vault:` credential: one started on standard
input, or handed to a client whole, would give the value to another program,
and is not used.

* **No child is handed them.** A dispatch gets one MCP server, `tools`: a
  small relay the client starts, which talks to the run's broker over a
  socket of that dispatch alone. The child holds no address and no token.
  Its tools are `mcp__tools__<server>__<tool>`. Neither client hands its
  model a tool's definition until the model searches for it (ADR 0029), and
  what each shows before that differs:
  * **Claude Code** shows the name of each tool, with the definition of its
    `ToolSearch`. A rule of many tools costs a dispatch their names.
  * **Codex** shows one entry for the server `tools`: its namespace and what
    the router tells it of the server. Tool names come only from a search, so
    the entry costs the same for one tool or many.

  A dispatch's size counts what its client's first request grows by, as
  sent, so a model too small for it is passed over before it starts.
* **Only reads, and only yours.** A tool is given only when a rule of yours
  classifies it as a `read` the profile holds. Everything else the gateway
  serves (comments, transitions, messages, changes in Zabbix or at a
  registrar, the gateway's `search_tools` and `call_tool`, the router's own
  tools) is not listed and a call of it is refused before anything is sent.
  A server's word never gives a tool. It can take one away: a tool its server
  says changes something is not given, whatever your rule says. Your rules
  are what stands between an agent and your gateway's credentials, so read
  each before it goes in. Where a source lets you, bind a credential that
  can only read.
* **No credential is needed** for an address on this machine; anything else
  goes over TLS. What else such an endpoint serves, and whom else it answers,
  is no problem of it: `tools check` reports only that it cannot be reached
  or is bound over plain HTTP to another machine.
* **Every call is in the log** (`tool-calls.jsonl` in the state directory),
  with the run and the agent that made it.
* **A dispatch is given them** when your rules leave its profile a read, and
  the sources' `source_sensitivity` is not above the project's
  `max_sensitivity`.

Write the rules with the servers' help, then read them:

```console
$ agent-router tools draft --endpoint own-gateway --capability read-repo
# Drafted from what the servers say of their tools: their own claim. Read each one
# before it goes into the trusted policy (tools:). Nothing is called until it is there.
# A read of one Jira issue or OpenViking document needs its scope (scope: {kind: jira,
# argument: issueIdOrKey}); a search of every one, a scope of its kind alone.
- capability: read-repo
  server: Atlassian_Acme
  tools:
  - getJiraIssue
  effect: read
  ...
# Not drafted (412): no read-only hint, or not a server's:
#   "Atlassian_Acme__addCommentToJiraIssue"
#   ...
```

A tool is drafted when its server marks it `readOnlyHint` and not
`destructiveHint`. That is the server's claim: nothing counts until you put
the rules into the trusted policy. A gateway's own operations are never
drafted. Give every read of Jira or OpenViking a scope, or a call of it reads
whatever its arguments say, whatever the grant:

```yaml
- capability: read-repo
  server: Atlassian_Acme
  tools: [getJiraIssue]
  effect: read
  scope: {kind: jira, argument: issueIdOrKey}   # one issue: held to the grant
- capability: read-repo
  server: Atlassian_Acme
  tools: [searchJiraIssuesUsingJql]
  effect: read
  scope: {kind: jira}                           # any project: only under '*'
```

Under a list of projects, the answer of a read of one issue is handed on
only when it says it is that issue, and what a failure says is not handed on.
Such a read is made only where one endpoint of the profile serves it: bind
one site's Jira for a profile, or grant `'*'`.

To let agents read every Jira project and every OpenViking root, as your own
session does, grant `'*'` (`fixtures/v1/valid/TrustedPolicy/acme-every-source.yaml`):

```yaml
grants:
- project: anywhere
  principals: [alice]
  jira_projects: ['*']
  openviking_roots: ['*']
  source_sensitivity: internal
default_project: anywhere
```

`'*'` stands alone in its list. A project's own `.agent-router/` can still
list fewer, and a project under a grant that lists cannot say `'*'`. Under
`'*'` a read that names no source (a search of everything) is allowed; under
a list it has to name one.

### The issue a request names

`autoroute OPS-7` and `autoroute what is the status of OPS-7?` need the
issue. The router reads it before any model is asked, through the run's
broker as its own profile, and shows it to the classifier and the planner as
context (ADR 0028). Name the tools it reads with in the local bindings, and
bind the endpoint for `router` too:

```yaml
context:
  jira:
  - endpoint: own-gateway
    tool: Atlassian_Acme__getJiraIssue
    arguments:
      cloudId: acme.atlassian.net
    projects: ['*']
```

* **One reader per site.** A key you name is read on the reader that lists
  its project, or else on the one with `'*'`, and never asked of another
  site. With two sites behind one gateway, give each its reader and list the
  projects of one of them.
* **Linked issues come from the same site.** The issues an issue links to are
  read on that issue's site, whatever reader lists their projects: Jira links
  issues of one site. A key you name yourself wins: it is read once, on its
  project's site, and a linked issue of that key on the other site is left
  out (`duplicate`).
* **The key or your words, alike.** An issue you name in your words is read
  and refused as the key would be. A project not granted (whatever your
  sources hold), one no reader reads, or the broker's refusal refuses the
  run, saying which. `autoroute OPS-7` written as words is the key alone: an
  issue that cannot be read refuses it.
* **The rules decide.** The tool must be classified as a read scoped by the
  argument the key goes in (`scope: {kind: jira, argument: issueIdOrKey}`),
  with a capability the project allows. `config check` refuses readers your
  rules do not hold to the grant, and a Jira reader on an endpoint not bound
  for `router`, on a gateway's group endpoint, on a direct endpoint of
  another server, or on one whose credential the router never reads (a
  native login, `keyring:`, `vault:` with no `vault` program or without its
  `#field`). A run depends only on the rules of what it reads: the site its
  issues are read on, and OpenViking only when it may search and read.
* **Change the bindings between runs.** A change to the readers, to the
  endpoints bound for `router` or to the `vault` program while a context is
  read refuses that run; submit it again. Other changes do not stop it.
* **What it costs.** One read per issue, plus the issues it links to and the
  others your words name (at most `links`, 8). Each is in the log, under the
  run, with the router's profile.
* **OpenViking too, if you want it.** `openviking: {}` searches OpenViking
  for every run (not with `searches: 0` or `resources: 0`) with your words
  and the summary of the issue you name (while its project is granted, at
  each search), both made safe, with `openviking__find` (its `search` records a session, and is
  never offered), and reads what it finds with `openviking__read`. Scope
  `find` by its root: `scope: {kind: openviking, argument: target_uri}`.

Without `context`, a request that names an issue is refused, and the refusal
says to name a Jira reader.

## What was and was not tried

The ordinary tests run against MCP servers they start themselves. The same
checks were run against the pinned GridCTL program
(`AGENT_ROUTER_LIVE_GRIDCTL=/path/to/gridctl pytest tests/test_gridctl_live.py`,
skipped without the variable and in CI). No gateway anybody runs, and no real
Jira, OpenViking, Grafana, Zabbix or repository server, was asked. The first
`tools check` on your installation is the first time your endpoints are held
against your rules.

What Codex says of a generated configuration was read from Codex `0.172.0`
itself (`AGENT_ROUTER_LIVE_CODEX=/path/to/codex pytest
tests/test_codex_live.py`): only its `mcp list --json` and
`mcp get <name> --json`, with a home of its own. The same tests pass with
`0.173.0` and `0.174.0` (TCD-107). That Codex starts a program
in the directory its entry names was read from its listing and its
documentation and not seen. Of the endpoints handed to a client whole
(section 6), no Claude Code or Codex session was started with a generated
configuration yet, and nothing ends a child whose configuration no longer
stands: both come with the tickets that start children (TCD-64, TCD-69).
Until then section 6 describes what the interfaces require of that code, and
what the tests show of them, not something you can run. The run's own
tools through the relay (ADR 0026) were: both clients reached the broker
from a stand-in gateway, Claude Code inside the box too
(`tests/test_runtime_live.py`, `tests/test_sandbox.py`).
