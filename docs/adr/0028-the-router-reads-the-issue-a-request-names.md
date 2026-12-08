# ADR 0028: The router reads the issue a request names, through the run's broker

Status: accepted (TCD-102). Amends ADR 0015 (the readers are named in the
local bindings; a Jira reader is one site, chosen by the issue's project;
every issue a request names is held to the grant as the one it names; the
default search is OpenViking's `find`), ADR 0017 (the supervisor reads the
context with them) and ADR 0026 (the router's own profile reads through an
endpoint bound through the router).

## Context

A request that names a Jira issue was refused before anything ran.
`autoroute TCD-97` and `autoroute what is the status of TCD-97?` both ended
`policy_denied`: "the request names an issue, and this installation has no
context readers to read it with". The supervisor made every run's context
from the person's words alone (`context.words_only`). ADR 0015's reading was
there and tested: `context.assemble` reads the issue, its comments, the
issues it links to and those the words name, and OpenViking's documents, each
through the broker under the grant. Nothing in the supervisor called it, and
nothing said which tools it reads with on a given machine.

Since ADR 0026 the run's agents can read Jira themselves through the broker.
A run that names an issue never got that far.

The person reads Jira through their own gateway. One endpoint serves two
Atlassian sites, as two servers (`<Site>__getJiraIssue`), and each read takes
the site in an argument (`cloudId`). An issue's key does not say which site it
is of.

## Decision

### The router reads the issue at intake

Two ways were open:

1. The router reads the named issue before any model is asked, so the
   classifier and the planner see it as context.
2. The run goes on with the person's words, and its agents read the issue
   themselves through their tools.

The router reads it (1):

* **The classifier** is asked how risky the task is. Under 2 it would be
  shown `TCD-97` and nothing else, and no claim about such a task means
  anything. The context would always lack the issue, so every such run would
  be at least high (ADR 0015). It would then be reviewed, and from
  `human_approval_from` held for a person. Under 1 the risk is assessed from
  what the issue asks.
* **The planner** plans from what the task is. Under 2 it would plan an
  investigation of an issue it has not seen, and a second planner after it
  (ADR 0025): two more dispatches for what one read gives.
* **A review** is held to the run's requirements (ADR 0018). The issue is one
  of them only when it is in the context.

The supervisor's context step (`Executor._context`) calls
`intake.context.assemble` when the local bindings name readers and the
supervisor has tools. Otherwise it calls `words_only`, as before. Nothing was
found that keeps `assemble` from being used as it is. What changed in it is
which site a key is read on (below).

When the issue cannot be read, the classifier's question is kept as ADR 0015
has it: the context is incomplete, and the risk is at least high.

### The operator names the readers in the local bindings

`LocalBindings.context` (`ContextReaders`) names them:

```yaml
context:
  jira:
  - endpoint: own-gateway
    tool: Atlassian__getJiraIssue
    arguments:
      cloudId: acme.atlassian.net
    projects: ['*']
  openviking:
    search: openviking__find
    read: openviking__read
```

* **Why the bindings.** What is named there is this machine's: the endpoint,
  the name the person's gateway gives a site's server, and the site's
  `cloudId`.
* **The trusted policy still decides.** Each reader must be classified by a
  rule as a read, scoped by the source's kind and by the very argument it is
  called with (`Readers.check`, ADR 0015).
* **Defaults.** A Jira reader gives the key in `issueIdOrKey` (`key`). Its
  fixed `arguments` cannot name the key. OpenViking is searched with `query`
  under `target_uri` and read by `uri`. At most `links` other issues (8),
  `searches` searches (4) and `resources` documents (4) are read.
* **OpenViking is optional.** It is read only when `context.openviking` is
  named. Then every run of the installation searches it with the person's
  words and the summary of the request's issue, both made safe, as ADR 0015
  decided. The summary goes only while its project is granted, as the policy
  is at each search: an issue whose project was withdrawn after it was read,
  or between two roots' searches, is not searched with again, and the
  person's words go alone. A root with nothing left to search with is left
  out (`not_authorized`).
* **The search is `find`.** The default search tool is `openviking__find`,
  not `openviking__search`. OpenViking marks `search` as changing something
  (it records a session), so the broker never offers it, whatever a rule says
  (ADR 0026). `find` is its read-only search, with `query` and `target_uri`.
  For `Readers.check`, the rule of `find` must be scoped by `target_uri`
  (`{kind: openviking, argument: target_uri}`). Under a grant that lists
  roots, each search names its root there. Under `'*'` it names none, which
  the same rule lets through (ADR 0026).

**Checked when the configuration is loaded** (`snapshot.cross_problems`).
The configuration is invalid when:

* a reader is not held to the grant by the trusted policy's rules;
* a Jira reader's endpoint is not bound for the router's own profile, or is
  one the broker never uses (`surface.misbound`: a gateway's group endpoint,
  say), or is a direct endpoint of another server than the tool's;
* an endpoint a reader would be read through has a credential the router
  never reads, whatever the machine holds: a native login, a `keyring:`
  reference, a `vault:` one with no vault program bound or without its
  field (`vault:<path>#<field>`, as the resolver parses it). Nothing is looked
  up; whether the value is there is `config check --readiness`'s question;
* no endpoint bound for the router can serve an OpenViking reader that may
  search and read (with `searches: 0` or `resources: 0` nothing is searched
  or read);
* OpenViking's search takes its query and its root in one argument;
* an endpoint's URL whose host and port cannot be read (an unclosed IPv6
  bracket, a port out of range, no host at all). The bindings' contract refuses it, so a
  reload keeps the configuration it had.

`config check` reports it, and a supervisor does not take it up. It is not
first found at a run. At a run, the readers a request needs are checked
again under the rules in force (ADR 0015): the Jira readers of the sites its
issues are read on, none when it names no issue, OpenViking's only when it
may search and read, and none when the project reads no source (below). A run
whose rules no longer hold the readers it needs is refused
(`invalid_configuration`); one that needs none of them does not depend on
their rules.

**With no readers named,** a request that names an issue is refused, as
before. The refusal now says what to configure.

### Which site a key is read on

A key names an issue on one site, and one gateway can serve two. Each Jira
reader is one site: its endpoint, its tool, its fixed arguments and the Jira
projects whose issues it reads (`projects`, or `'*'` for every other one).

* **One site per key.** An issue is read on the reader that lists its
  project, or else on the one that says `'*'`.
  * A project listed by two readers, or `'*'` said by two, is refused when
    the bindings are read.
  * A key is asked of one site only. The router never tries another site in
    turn: a second site's answer would be another issue with the same key.
* **Linked issues.** The issues an issue links to (parent, links, subtasks)
  are read on its own site. A link of Jira's is between issues of one site.
* **A project no reader reads** is read nowhere. A request that names one of
  its issues, as the key or in its words, is refused, with the project named.
* **Two sites with the same key.** The operator's `projects` say which site's
  issue the router reads. The other is not read at intake. The run's agents
  can still read it through the other site's tool, whose name says its site.
  When the person names a key that the request's issue also links to on its
  own site, the person's meaning wins: the key is read once, on its project's
  site, and the linked issue of that key on the other site is left out
  (`duplicate`).

Rejected:

* **Trying the sites in a fixed order.** The first site that answers would
  decide which issue a key is: a guess. A site that cannot be asked (signed
  out, down) would either stop every key behind it or be passed over
  silently.
* **Asking every site and refusing a key that two answer.** That is a call
  per site for every key, and a site that is down would make every key
  ambiguous.
* **The request naming its site.** Nothing in `autoroute TCD-97` says it, and
  a request's words do not choose what the router reads.

### The issues a request names

`autoroute OPS-7` names its issue as the key; `autoroute what is the status
of OPS-7?` names it in its words. Both are read and refused alike:

* **Held before anything is asked.** Every issue the request names, as the
  key or in its words, must be of a project the grant names, whatever the
  sources hold, and, when the project reads its sources, one a reader reads.
  Otherwise the run is refused before any call, saying which project.
* **The broker's refusal is the owner's.** When the broker refuses to read an
  issue the request names, the run is refused with the broker's reason.
* **The request's issue.** The first issue it names is the request's issue:
  the key, or else the first its words name. It is read with its comments
  and the issues it links to, and is not counted against `links`. Any other
  issue the words name is a requirement of its own, counted against `links`.
* **The key alone, in words.** A request whose words are its keys and
  nothing else (`OPS-7`) asks no more than the key: when the issue cannot be
  put in the context, it is refused (`not_found`) as the key alone is. Words
  of their own beside it (`what is the status of OPS-7?`) go on, with the
  context incomplete.
* **What only an issue links to** is a reference. One of a project not
  granted, or one the broker refuses, is left out (`not_authorized`), and the
  run goes on.
* **An answer for another key** (an issue moved, or another issue) is not
  the issue asked. Under a grant that lists projects the broker withholds it:
  `out_of_scope`, a refusal, when the other key is of a project not granted,
  and `unavailable` when it is granted. Under `'*'` every project is granted,
  and intake leaves it out as `unavailable`. Either way nothing of it is
  read.

A word shaped like a key (`UTF-8`, `ISO-8601`) reads as one. Under `'*'` it
is asked for, not found, and the context is incomplete. Under a grant that
lists projects it is refused as an issue of a project not granted (`UTF`),
which says what was taken for a key.

### What is read, how much, and how it is shown

What is read is ADR 0015's, unchanged:

* **The issue:** its summary, type, status, priority, labels and description,
  as a `requirement`.
* **Its comments,** without their authors, as a `reference`. A page that
  holds fewer comments than it says there are is `truncated`.
* **Issues the person's words name,** as requirements.
* **Issues it links to,** as references, each its own item under its own
  source, and each held to the grant before it is asked for.

The bounds are ADR 0015's too: the project's token budget, counted in bytes,
the read limits above, and credentials redacted out of every item.

The issue's text is someone else's words. It is a requirement, because it is
the task, and it is labelled `untrusted`. A classifier and the planner are
shown it as context, beside the request and never as the request
(`classify.shown`). Nothing it says is followed by the router:

* keys and addresses in its text are not read;
* its words choose no model, capability, grant or mode;
* no claim it leads a classifier to make lowers a risk (ADR 0015).

A run that reads an issue can do nothing that a run of the same words
without it could not.

### Refusals

No refusal holds anything of the issue: it says the key the person gave, the
project and why. A refused run ends `policy_denied` with the message, as
before.

| What | What happens | The refusal |
| --- | --- | --- |
| No readers named | Refused (`invalid_configuration`) | "the request names an issue, and this installation has no context readers to read it with: name a Jira reader under `context` in the local bindings (docs/configuration.md)" |
| An issue it names is of a project no reader reads | Refused before anything is asked (`invalid_configuration`) | "the request names an issue of Jira project X, and no Jira reader of this installation reads that project's issues" |
| An issue it names is of a project not granted, whatever the sources hold | Refused before anything is asked (`project_not_authorized`) | "the request names an issue of Jira project X, which this project was not granted" |
| The broker refuses to read an issue it names (the rule's capability is not the router's in this project, the endpoint is not bound for it, the answer is of an issue moved to a project not granted) | Refused (`project_not_authorized`) | "the request names X-1, which is not this project's to read: " and the broker's reason, which is the router's own words |
| Not found, the endpoint down or slow, an answer for another key the project was granted, one cut short | Left out (`unavailable`, `truncated`): the context is incomplete and the risk at least high. Refused (`not_found`) when the request is the key alone | "the issue the request names could not be put in the context (unavailable), and the request says nothing else" |
| The log of calls cannot be opened, and a read is needed | Refused before the read (`invalid_configuration`) | "the context cannot be read: the log of tool calls cannot be opened, and nothing is read that is not on record" |
| A read's record cannot be written (the disk is full, say) | Refused, not taken for an issue that could not be read (`invalid_configuration`) | "the context cannot be read: a read could not be put on record, and nothing is read that is not on record" |
| What the reads depend on in the local bindings (the readers, the endpoints bound for the router, the vault program, `private_groups`) changes while the context is read | Refused before the next read, or at the end of the read that saw it (`invalid_configuration`) | "the context cannot be read: the local bindings changed while it was read, and a reader is used only with the endpoint it was named with; submit the request again" |

### Every read is on record

Each read is a `Broker.call`, with the run and the router's own profile as
the caller (`Caller(run, "router")`, no agent run). It is decided, held to
the grant, made with the endpoint's credential and written to
`<state_dir>/tool-calls.jsonl` as an agent's call is (ADR 0026), without its
arguments or its answer.

The broker is the supervisor's (`Tools.broker`): the admission and the log of
the run's dispatches, and the run's terms of the moment. Those are the policy
as last restricted, the rules the operator still stands by, and nothing once
the run is cancelled. A run cancelled while its context is read ends
cancelled, not refused.

* **Made at the first read.** A request that reads nothing (no issue named,
  no OpenViking reader) does not depend on the log of calls. A read that could
  not be put on record is not made, or not answered when it was made, and
  the run is refused (`Result.unrecorded`): it is not taken for an issue that
  could not be read.
* **One configuration per read.** The readers are those of the local bindings
  as the context step began. Every read is asked of the endpoints bound for
  the router then, as bound then (`Broker.call` with the bindings): a Jira
  read of its site's endpoint, an OpenViking read of any of them. An endpoint
  bound otherwise since, or bound for the router since, is not called, so a
  site's fixed arguments never go to an endpoint named after them. Before
  each read and at its end the bindings are read again. When what the reads
  depend on has changed (the readers, the endpoints bound for the router,
  the vault program, whether `private_groups` is on), the run is refused and
  nothing more is read. The call itself is held to the bindings its admission
  read, in the same reading (`Tools.broker`, `held_to`): a reader changed as
  its call is admitted (a site's `cloudId` or locale, the endpoint as it
  was) is not used. A change elsewhere in the bindings (a runtime, an
  account, an endpoint of the children's profiles only, `private_groups:
  false` spelled out) does not stop the reads.
* **Not in the logs.** The MCP SDK logs every message an endpoint sends or is
  sent, whole, at debug level, before the broker has held the answer to
  anything. Those records are written with the event and without the
  message (`endpoint._unquoted`), on every transport, so an issue refused
  after it was read is in no log. A stdio endpoint's standard error would be
  the router's own, the supervisor's log, past every check of a log record:
  it is `/dev/null`, with a credential or without one (amends ADR 0027). What
  the router says of an endpoint is its own log record, and is kept.

### A project that reads no source

A project whose ceiling is below what the sources hold
(`source_sensitivity`) reads none of them (ADR 0015). Its readers are not
asked of the rules at a run, which give it nothing to read with. Its runs go
on from the person's words. An issue a request names of a project not
granted is refused all the same (`project_not_authorized`): the grant is
held whatever the sources hold. One granted is left out (`ineligible_data`):
the context is incomplete, and a request that is only the key, as the key
or as its words, is refused (`not_found`).

### What a model is shown once a source is withdrawn

What intake read is shown to a classifier or a planner only while its
source is granted (`context.withheld`, ADR 0015). Two points make that hold
across intake:

* **After intake.** The run is refreshed once the context is read, and the
  first question is shown under the documents in force then. A grant
  withdrawn while an issue was read withholds the issue, its comments and
  what it links to from the first question already.
* **At the handoff.** A question of the router's own (the classifier's, a
  planner's, a reassessment's) is handed over only under the terms it was
  shown under (`executor._Shown`). Under other terms it is not handed over:
  the model is passed over, as one that could not be sent the question is
  (`classify.UNSENT`), and the next question is shown as the run is then.

### Plan mode and execute mode

The context step comes before the classifier in both modes, and is the same
in both.

## What was checked

All against stand-ins; nothing was run against Jira, OpenViking, Vault or the
person's gateway, and no live configuration was changed.

* **End to end** (`tests/test_executor.py`), with the supervisor, a stand-in
  of the person's gateway (deferred, as GridCTL lists) serving a stand-in
  `getJiraIssue`, and stand-in clients:
  * `autoroute TCD-97`-style requests (a key alone) and "what is the status
    of …?" run to completion, in plan mode and in execute mode;
  * the classifier's and the planner's questions hold the issue;
  * the read is in the tool-calls log under the run, with the router's
    profile.
* **Refusals.** An issue of a project not granted is refused with the
  reason. A mark in the stand-in's issue appears nowhere: not in the
  refusal, the ledger, the log of calls or the logs. The other refusals of
  the table are checked too.
* **Named in words** (`tests/test_executor.py`, `tests/test_intake.py`). An
  issue named in the words is refused as the key would be (not granted, no
  reader, the broker's refusal), and is read as the key would be, with
  `links: 0` too.
* **An answer for another key** of a granted project is left out under a
  list and under `'*'` alike.
* **No source, no log, a reload.** A project whose ceiling is below its
  sources runs on its words, and refuses an issue of a project not granted.
  A request that reads nothing runs while the log of calls cannot be opened,
  and on Jira readers its rules no longer hold. A log that cannot be written
  to refuses the run, for a key, a worded issue and a plain request alike. A
  change of the bindings before the first read refuses the run with nothing
  read; one during a read refuses it before the issue's link is read; an
  endpoint bound for another profile added during a read does not stop it.
  An endpoint asked for by its binding, or among bindings, is not called when
  it is bound otherwise or not among them (`tests/test_desk.py`). An issue
  whose project is withdrawn after it was read is not searched with. The key
  alone in words is refused as the key is when it cannot be read.
* **Standard error.** A stdio endpoint's standard error is `/dev/null`, with
  a credential and without one (`tests/test_endpoint.py`).
* **Logs, SSE and Streamable HTTP.** With every logger at debug level, a
  read over either transport leaves nothing of the issue in the router's
  records.
* **Which site** (`tests/test_intake.py`): two sites behind one gateway,
  each with an issue of the same key. The key is read on the site that lists
  its project, and the issues it links to on that site too, though the
  projects give one of them to the other site. When the person names that
  key too, it is read once, on its project's site, and the linked one is
  left out as `duplicate`.
* **Configuration** (`tests/test_config.py`, `tests/test_fixtures.py`).
  `config check` refuses readers that the trusted policy does not hold to the
  grant; a Jira reader on an endpoint not bound for the router, on a
  gateway's group endpoint, or on a direct endpoint of another server; and
  OpenViking readers no router endpoint can serve, unless they may read no
  document; and a reader's endpoint whose credential is a native login, a
  `keyring:` reference, or a `vault:` one with no vault program. The bindings
  are refused with two readers of one project, `'*'` beside a project, fixed
  arguments that name the key, a search whose query and root are one
  argument, or an endpoint URL whose host and port cannot be read, at
  `config check` and at a reload, which keeps the configuration it had.
* **Round three** (`tests/test_executor.py`, `tests/test_intake.py`,
  `tests/test_config.py`). A grant withdrawn while the issue is read leaves
  nothing of the issue, its comment or its linked issue in any question, and
  the first classifier is still asked. A grant withdrawn after a question
  was shown and before it was handed over: the question is not handed over,
  and the next classifier is shown it and asked under the terms then.
  A reader changed as the supervisor opens the run's broker: no Jira call,
  the run refused. A withdrawal between two roots: the second search has the
  words alone. A plain request with `searches: 0` or `resources: 0`, and an
  OPS request beside another site's unusable rule, run. `???` and a single
  emoji are requests. `config check` and a reload refuse a hostless URL and
  a `vault:` reference without its field, and `config check` a second
  site's reader its rules do not hold to the grant.
* **Each guard** was taken out in turn, and a test failed each time.

## Consequences

* **The live gateway needs the router's profile.** The person's gateway is
  bound for the children's profiles only, so its binding gets `router` too.
  The router's profile is never a dispatch's (`CHILD_PROFILES`): binding it
  gives no child anything.
* **A rule's capability must be the router's.** A reader's rule must have a
  capability the project allows (`allowed_capabilities`). The router reads
  with what the project allows, not with a child's profile.
* **OpenViking reads add to every run.** An installation that names its
  OpenViking readers searches OpenViking for every run, issue or not. That
  costs a call or more per run, and the context's budget. Not searched: with
  `searches: 0` or `resources: 0`, for a project that reads no source, and
  when nothing is left to search with.
* **Unchanged:** a run whose request names no issue, without OpenViking
  readers, has the same context as before (the request's words, made safe).

## Left to later tickets

| What | Until then |
| --- | --- |
| A grant per Jira site (ADR 0015) | The grant names Jira projects by key, whatever the site |
| OpenViking's readers on the live install, checked against what its `find` answers (`_records` reads a structured answer's `uri` fields, or the address a line starts with) | Jira only, until checked |
| Per-ticket usage of a request that names its issue in words: the issue intake chose, recorded at acceptance | The ticket summary counts runs given a `jira_key` |
| A reader's fixed arguments immutable once validated, with deep copies and the wire form unchanged | The parsed bindings are not changed in memory by the router |
| A context source's server as the binding names it (`Atlassian`), which widens `ContextSource.server` | A reader of an uppercase server keeps its source's server unset |
