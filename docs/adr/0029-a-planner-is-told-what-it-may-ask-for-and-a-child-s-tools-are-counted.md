# ADR 0029: A planner is told what it may ask for, an answer turned down is recorded, and a child's tools are counted

Status: accepted (TCD-106). Amends ADR 0010 (a usage log body for an answer
the router did not take), ADR 0013 (a planner's question lists the
capabilities of each role), ADR 0014 (a Claude Code child given the run's
tools has `ToolSearch`), ADR 0016 (a planner is told the capabilities it may
ask for; a plan turned down is recorded by reason; a dispatch's size counts
its tools) and ADR 0026 (a child is handed the run's tools by name and loads a
definition when it needs it).

## Context

Since the person's gateway tools were offered to the planner profile
(ADR 0026), every first plan of the Claude planner on the reference install
was turned down, and the Codex planner's was taken: five runs of five. Each
Claude planner call read about 290,000 input tokens, against 6,000 to 12,000
before. Codex's planner read about 10,000 with the same tools.

**Why the plans were turned down was not visible.** `make_plan` kept each
answer it did not take, with the reason in its own words
(`Planned.rejected`), and nothing logged or stored it. A run showed a planner
dispatch that succeeded, then a fallback (`fallback_after_failure`), and
nothing between. When no planner's plan was taken, the blocker quoted the
reasons, and with them node IDs and capability names the planner had made up.

**Why they were turned down.** A rerun that recorded each planner's raw
answer showed Claude's plan giving its nodes capabilities nobody had defined
(`aws-waf-read`, `jira-read`, `iac-write`). The policy gives the reviewer
profile `read-repo` and the worker profile `read-repo` and `edit-files`.
`_validated` turned the plan down at its first check. Codex's plan left
`capabilities` empty and was taken. A planner was never told which
capabilities exist: neither its instructions nor the answer's schema mention
them. The runs since TCD-97 ask about outside systems (Jira, AWS), which
invites a name for each.

**Why the question was so large.** The planner profile is given 268 tools
through the run's broker. Their definitions as the gateway serves them are
about 704 KB of JSON (Zabbix alone 514 KB). The Claude Code child sent every
definition to the model with every request. The planner never called one of
them: the call log holds calls of the `router` and `reviewer` profiles only.

Claude Code loads the definitions of MCP tools on demand (`ToolSearch`)
unless it has no `ToolSearch` tool. The adapter starts a child with
`--tools Read,Glob,Grep` (`Edit` and `Write` for a writer): the whole list of
its built-in tools, which leaves `ToolSearch` out and with it the deferral.
Codex 0.174.0 defers on its own. Its model is shown one line per MCP server
("Deferred tool namespaces: `mcp__tools`: ...") and no tool name until it
searches. See "What was checked".

**The size of a dispatch.** The router held the planner's dispatch to
168,000 input tokens on a model whose window the registry gives as 200,000,
and the request sent was 289,000 tokens. `routing.sized` and
`classify.handed` count the question and not the tools the child is handed.
It worked only because the model took more than the registry says. Every
dispatch with tools (planner, investigator, reviewer, implementer) is sized
that way.

## Decision

### An answer turned down is recorded by reason, in the router's words

When the router does not take a planner's answer, the usage log gets an
`answer_rejected` event (`contracts.telemetry.AnswerRejected`): the dispatch
(`agent_run_id`), its role and model, a reason, how many nodes the answer
proposed and how many of them the reason is about. The reason is one of the
router's own codes (`RejectionReason`):

| Reason | The answer |
| --- | --- |
| `not_a_plan` | is no plan in the contract: not JSON, not valid for the schema, or not a graph of nodes (a dependency on no node, a cycle, an ID twice or the router's own) |
| `capability_not_given` | has a node that asks for a capability the policy does not give its role |
| `split_outside_a_repository` | changes files in more than one step in a directory in no repository (ADR 0024) |
| `more_nodes_than_the_budget` | has more nodes, with the reviews the router adds, than the budget allows dispatches |
| `more_dispatches_than_left` | needs more dispatches than the run has left |
| `over_the_ceiling` | costs more than the run's ceiling, one attempt of every node |
| `over_the_plan_limits` | has more nodes, a wider fan-out or a deeper graph than the policy's limits for a plan |
| `risk_unsettled` | is a plan whose risk did not settle |

Like every usage event it holds no text (ADR 0010). A planner's node IDs,
titles and capability names are its own words, and none of them is recorded.
The count of nodes, of nodes at fault and of capabilities not given are
numbers; each reason has the counts it can have. Every reason but
`not_a_plan` is of a plan in the contract, which has a node at least. The
count of capabilities has no bound of its own: whatever a valid proposal asks
for can be recorded. The event is written in the run's account
(`Budgets.reject`), of the record the dispatch was settled with, which
succeeded; its role and model are the hold's. An answer is recorded once
(`Hold.rejected`), however often it is written: the same rejection again
records nothing, and another reason or other counts for that dispatch, or a
rejection first made after the account ended, is refused (`BudgetError`).

The record is kept beside the run first, in the ledger (a note
`rejected/<agent_run_id>`, `REJECTED_NOTE`), in one transaction with what
`task status` says of it (`SqliteLedger.turned_down`). The event is made from
it:

* **A write of the note that fails**, whatever the store's error (the
  ledger's, or SQLite's own, such as a locked database), is made again, three
  times in all. A note that is never kept ends the run, as any ledger failure
  does, before another planner is asked.
* **A run that has ended** has its result: the ledger refuses the note of an
  answer it had not turned down by then (`LedgerRefused`), and the
  supervisor does not write it again or log it. The same note written again
  changes nothing.
* **A write of the log that fails** is made again, three times, then at the
  run's end. The run's account does not end before the log has every answer
  turned down: the next start's `reconcile` makes the event, then ends the
  account. The log never misses one and never has one twice.
* **A supervisor that stops** in between leaves the note with its line of
  progress, or neither. The result the ledger writes itself when it recovers
  the run says what was kept beside it, as it says the reviews; `reconcile`
  makes the event.

The result says what was kept beside the run, not what the supervisor held
in memory. The ledger puts it in, in the transaction that ends the run
(`Ledger.finish`), whatever the offered result says, as it puts in the cost
and the external actions. Reading the run to end it, ending it and reading
what was kept are made again together when the store fails, three times in
all, with the same result (its plan, patch and answer). Then the run is
recovered as a restart would recover it; with nothing readable it is left to
the next start, and the supervisor raises nothing. A result that takes an
answer the run noted as turned down is refused with that reason and not
offered again. A result and the log say the same of each answer.

The usage log's times stay the times it was written: they only go forward,
and a snapshot `--as-of` a moment holds what was written by then (ADR 0010).
What a late write knows of earlier moments is in its body:

* An answer turned down says when it was (`decided_at`, in the note, the
  result and the event).
* A `run_finished` event says when the run ended (`finished_at`, added). A
  cutoff by age (`UsageStore.ended`, pruning, `close_out` and the write-off
  of what is open) goes by it, never later than the event, so a run whose
  account ends days later, after a bill or another record, counts as ended
  when it did.

At a start, `reconcile` takes the runs one by one: a run whose account a
failing store does not let end is tried again three times, then left to the
next start, and the others are reconciled whatever it does.

The same record is said where a person looks:

* **Progress.** `task status` shows it in the router's words, in the
  `planning` phase: "the plan of claude-sonnet was not taken: 4 of its 4
  nodes ask for capabilities the policy does not give their role (5 not
  given)".
* **The result.** `TaskResult.rejected` lists each answer turned down: its
  dispatch, role, model, reason and counts, each of a dispatch of the run that
  succeeded. The dispatch whose plan the run took is never one of them; one
  before it, of the same stage, may be. Nor is, in a run that completed with
  what its readers found, the planner asked again whose answer changed
  nothing (ADR 0025); in a blocked run that planner may be. The field is added. A result without
  it keeps its digest.
* **The blocker.** When no planner's plan is taken, the blocker's message is
  made of the same reasons in the router's words (`Planned.rejected`). It no
  longer quotes a node ID, a capability name or what the plan's contract said
  of the answer.

`make_plan` tells its caller of each answer it turns down, before another
planner is asked (`turned_down`); the executor records it. Usage reports count
the rejections by reason (`answers_rejected`), and metrics as
`agent_router_answers_rejected_total` by model, role and reason.

### A planner is told what each role may ask for

A planner's question lists, for each role a node may have, the capabilities
the policy in force gives that role's profile (`EvalInput.capabilities`, an
added field; `planning.question`). They are data of the run, as its context
is. The planner's instructions say that a node asks only for capabilities the
question lists for its role, and for none when it lists none, and that a
capability is not a tool: a node is given its role's tools whatever it asks
for. `ProposedNode.capabilities` says the same in the schema.

The schema is not narrowed per run. An `enum` of each run's capabilities
would make every run's schema another question than the one the planners
were evaluated on (ADR 0013), and the router checks the answer either way.
The instructions and the schema changed, so `prompts.digest()` changes by
design. An evaluation report made under the old instructions proposes no
qualification under the new ones.

A node that asks for a capability the policy does not give its role still
turns the whole plan down. A capability decides which model a node may go
to and what the policy lets its role do. Dropping it would run the node
without what its planner thought it needed: for `aws-waf-write`, a change the
node may not make. The reason is recorded (`capability_not_given`). The
fallback planner is asked the same question, with the same list. It is not
shown the first planner's answer.

A planner asked again after its readers (ADR 0025) is held to the same: an
answer of readers alone that asks for a capability their role is not given is
turned down and recorded, and is no answer "unchanged".

An evaluation case's planner is shown what the reference policy
(`examples/config/trusted-policy.yaml`) gives each role (`corpus.OFFERED`), as
a run's planner is shown the policy in force, and its plan is scored by it: a
node that asks for anything else fails the case, as a run turns the plan down.
A test holds `OFFERED` to the example policy. `judge.planner` called without
the grants scores by `OFFERED` as well; an empty mapping offers nothing. The
scoring rules are version 7 (`judge.VERSION`): a report of version 6 proposes
no qualification.

### A Claude Code child loads a tool's definition when it needs it

A Claude Code child that is given the run's tools has `ToolSearch` among its
built-in tools (`claude_code.tools`), and every child has
`ENABLE_TOOL_SEARCH=true` in its environment. Its model is shown the name of
each tool and the definition of `ToolSearch`, and it loads a definition by
searching. A deferred tool is called through the relay like any other
(ADR 0026). `ToolSearch` reads nothing but the client's own list of the run's
tools. It needs no entry in `--allowedTools`. Without the run's tools a child
is started as before, in safe mode and without `ToolSearch`; the variable then
has nothing to defer.

The first event of a run (`system/init`) must name `ToolSearch` when the run
was given tools. A client that does not would send every definition with
every request, which its size did not count. It is ended (`policy_denied`),
as a client with more than it was given is.

Planners keep the tools ADR 0026 gave them. Deferred, they cost the planner
the tool names, about 12.6 KB for the reference install's 268, and no
definition it does not search for. Its size counts them at 16,690 bytes on
Claude Code and 335 on Codex (below).

### A dispatch's size counts its tools as its client is handed them

What a child is handed for its tools before it reads anything is counted
with its question or prompt, every byte a token as before
(`tools.handed`). It is what the client's first request grows by, as sent
(serialized), against the same request without the run's tools. The two
clients are handed different things:

* **Claude Code:** the definition of `ToolSearch` and the framing of the
  list (4,096 bytes), and for every tool its name as the model sees it
  (`mcp__tools__<server>__<tool>`) and 4 bytes. With one tool, the first
  request of 2.1.346 grew by 2,062 bytes; 4,130 are counted.
* **Codex:** one entry for the run's server among the deferred namespaces,
  whatever its tools: the namespace and the desk's own description
  (`tools.handed.INSTRUCTIONS`), with 128 bytes of framing. No tool name is
  shown until the model searches. The first request of 0.173 and 0.174 grew
  by 289 bytes; 335 are counted.
* **Any other client:** nothing. The router gives it no tools.

The tools are those the profile may be given (`tool_rules.granted`, as the
broker decides), when a source of the person's is bound through the router
for the profile and the project may read what the sources hold. The run's
terms carry them by profile (`RunConfiguration.tools`, `DispatchTerms.tools`).
That is known from the configuration, before anything is listed, so it is the
same at routing and at launch. A tool the endpoint does not serve is counted
though it is not shown. A count can be too high, never too low: a dispatch is
given the run's tools only when its terms counted them (`Executor._desk`), and
its broker lists only the names they counted. A tool the operator gives back
while it runs is not offered to it; one taken away is withdrawn as before.

It is counted where a question's size is now:

* **Routing** (`route._consider`, `route.tools_handed`): a model whose sized
  input cannot hold its tools beside what its prompt is known to take
  (`Need.reads`) is passed over ("the tools it would be handed are more than
  it may read"), for every role. A schedule's attempts are routed so.
* **A planner** (`planning.make_plan`): the question and the tools are held
  to the planner's input together. A model they do not fit is passed over
  before it is chosen, as a question that does not fit is.
* **The router's own dispatch** (`executor._asker`): the same, again under the
  documents in force. A model they do not fit is not asked (`UNFIT`), and the
  next is chosen.
* **A worker's launch** (`executor._Runner`): the prompt and the tools
  together, or the dispatch is not started.

A definition the child loads by searching is not counted. It is what the
child reads while it works, as a file it opens or a tool's answer is.

## Consequences

* A planner's question on the reference install falls from about 290,000
  tokens to the question and 268 names. The investigator, the reviewer and the
  implementer fall alike.
* A plan turned down says why in the usage log, in `task status` and in the
  result, without a word of the plan.
* A planner that invents a capability is told not to, and is still turned
  down when it does.
* **Known limit.** An endpoint that refuses deferred loading makes Claude
  Code send the request again with every definition. Anthropic's API takes
  it. A child pointed at another endpoint that refuses it may read more than
  its size counted. The router does not see that before the request.
* No configuration changes on the reference install. The capabilities a
  planner is told are the policy's as it is.
* A change of the tool rules or of the bindings changes a run's terms: a
  dispatch held before it is not started, as after any change of its terms.
* The fixed text a planner's question may take beside the context
  (`classify.FIXED_TEXT`, 32 KB) now holds the capability list too. A policy
  whose list does not fit there asks no planner, and the run says so.

## Left to later tickets

| What | Until then |
| --- | --- |
| A classifier's answer that is no claim, recorded as a rejection | A classifier's fallback says only `fallback_after_failure` |
| What the client itself is handed before the question (its own instructions and built-in tools, about 25 KB for Claude Code) | Counted by nobody, as before |

## What was checked, and against what

Claude Code 2.1.346 and Codex 0.174.0, each run offline in a container with
a scratch home, a key made up for the lab and the network off. Each ran
against a stand-in for its API and a stand-in MCP server or gateway with 120
tools of about 7 KB each. No model was asked and no login was read.

* Claude Code with the adapter's `--tools Read,Glob,Grep`: one request of
  834 KB, every definition inline. With `ENABLE_TOOL_SEARCH=true` and no
  `ToolSearch`: the same. With `ToolSearch`: 30 KB, the definitions deferred
  and the names in a reminder. That held for 3, 20 and 120 tools, with
  `ENABLE_TOOL_SEARCH` unset or `true`, and with or without `ToolSearch` in
  `--allowedTools`. With `ENABLE_TOOL_SEARCH=false`: inline again.
* A deferred tool is found and called: the stand-in model searched with
  `select:<name>`, was given a tool reference and called the tool, and the
  call reached the server.
* Codex 0.174.0 through the adapter: one request of 43 KB with no tool name
  in it, the run's server shown as a deferred namespace with the desk's
  description.
* The live tests (`tests/test_runtime_live.py`) with these releases: a Claude
  Code child given the run's tools, in the router's box and out of it, is
  shown `ToolSearch` and the tool's name and no definition in its first
  request, searches with `select:<name>`, calls the tool through the broker
  and is answered.
