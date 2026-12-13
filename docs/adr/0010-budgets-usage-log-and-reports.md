# ADR 0010: Budgets, the usage log and what is reported

Status: accepted (TCD-73). Amended by ADR 0029 (TCD-106): an `answer_rejected`
event records an answer the router did not take, by its reason and counts, and
a run's account ends only once the log has each, and a cutoff by age goes by
when a run ended, however late its end was written. Amended by TCD-107: a
snapshot of a moment past reads the same whenever it is read. Amended by
TCD-108: the store is of format 5, with an index of run ends, and converts a
file of format 4 as it opens it; the raw log can be read by when what each
event records happened; a clock that goes back is an assumption, not a guard.

## Context

ADR 0005 ("Money") fixed three things: a run has a ceiling, metered spending
needs the person's consent, and usage that was not reported is never zero. It
left the reservation itself to this ticket, and ADR 0008 listed what it owes:
a place in the budget before any paid dispatch, settlement with what was
reported, provenance of every amount, reconciliation of a late charge without
rewriting a terminal result, and events without customer content.

This record decides how a run's spending is bounded and recorded, what the
usage log holds, and how metrics and reports are made from it.

## Decision

### One account per run

A run has an account (`budget.Account`): its ceiling, its bounds on the number
of dispatches and of those at once, the money kept back for steps the gate
demands, and one hold per dispatch. The rules are functions over that value
(`budget.account`): each takes an account and returns the account after the
step with the event that records it. They read no clock, no file and no
provider.

| Bound | From | Changes |
| --- | --- | --- |
| Ceiling | The policy's `max_cost_usd`, lowered by `TaskRequest.budget` | Down when the operator lowers the policy (`restrict`), up by the run's owner and never above the policy (`raise_ceiling`) |
| Dispatches | The policy's `max_agent_runs` | Down only |
| At once | The policy's `max_parallel` | Down only |

An account is checked whenever it is read, as it is when it is made: a hold
that contradicts itself is refused, wherever it was written.

An account is opened when its run is accepted and keeps what the run was
accepted as (`budget.Admission`): the digest of its identity, its mode, the
registry it pinned by version and by content, the policy pair it was accepted
under and the project configuration. These are the documents the identity
names and the submission the identity was made for, by its idempotency key and
its fingerprint, or the account is not opened. The fingerprint alone would not
do: it leaves out the key and what the client says about itself, so another
submission of the same payload could put its own client into the record of
this admission. The same submission again may describe its client differently
and changes nothing.
Opening it again changes nothing; opening it as something else (another
ceiling, another mode, a registry that says something else under the same
version) is refused. Every later step is held to these pins, whatever is
handed in with it.

### A place before the dispatch

`Budgets.reserve` is asked before every dispatch, paid or not. It answers with
the dispatch's place (`Reservation`) or raises `BudgetRefused`, and a refused
dispatch does not happen.

* The hold of a metered dispatch is an upper estimate of what it can cost
  (`estimate`): the most tokens the adapter will let it read and write, every
  input token at the highest input rate the registry states (a cached rate may
  be above the plain one), rounded up to a micro-dollar.
* A dispatch is priced by the registry the run pinned and by the operator's
  registry of the moment, and the worse word of the two counts (`priced`): the
  higher rate, metered when either meters it, unknown when either does not
  know.
* A model whose price is unknown cannot be held for, so it does not run on a
  budget (`unpriced`). An unknown price is not a price of zero.
* A subscription login has no price per use. Its dispatches hold no money and
  are never refused for money, also when charges have gone past the ceiling:
  a review under a subscription can still run. They count toward the number
  of dispatches and toward how many run at once.
* The limits of one dispatch are at most a billion tokens each
  (`MAX_DISPATCH_TOKENS`). More is a mistake and is refused as one. Under
  that bound every quote, at any rate a registry can state, is an amount an
  event can state: a quote far above any ceiling is refused as `ceiling`, and
  the refusal says how much it was.

A place is given to one dispatch under the terms it was asked with
(`budget.Terms`): what was authorized, the limits it runs under, the rates,
whether the gate demands it and what kind of attempt it is. What was
authorized is everything about a dispatch that is fixed before it runs
(`AgentRun.as_authorized`, the fields the ledger holds a dispatch to), kept by
its digest. The model it asks for is the one the registry names under that id:
another engine under a registered name has no place. The terms are kept in
the hold. Asking again says which of three things happened:

| `Reservation.outcome` | Meaning |
| --- | --- |
| `new` | The place was given now. The dispatch may be launched |
| `replay` | It was given before under these very terms and the dispatch has not ended. Nothing is held twice and nothing is recorded |
| `ended` | The dispatch was settled before. It is not dispatched again on the strength of its old place |

The same dispatch id under other terms is refused (`BudgetError`): other
limits, another price, another step, attempt, role, model or engine, or
anything else of what was authorized. What was held was held for something
else.

A refusal has one reason, the first of these that applies:

| Refusal | Meaning | The run |
| --- | --- | --- |
| `unpriced` | The model has no known price | Does not use that model. It is the answer whatever else is in the way, since waiting changes nothing about it |
| `agent_runs` | The run has used its number of dispatches | Ends blocked |
| `parallel` | Too many dispatches are running | Waits and asks again (`BudgetRefused.waits`) |
| `required_reserve` | The estimate would fit only with money kept for a required step | Ends blocked (`budget_exhausted`): that money is not available to other work |
| `ceiling` | The estimate does not fit under the ceiling | Ends blocked (`budget_exhausted`), unless its owner raises the ceiling |

The two refusals for money are given only to a dispatch that asks for money.

### Launch is recorded before it happens

Between its place and its end a dispatch is launched. The router records that
first (`Budgets.launch`, the event `dispatch_launched`) and starts the runtime
after. The mark is what later tells a dispatch that never ran from one that
may have, and it survives a restart with the account.

### What a dispatch is counted as

`Budgets.settle` replaces the hold by what is known when the dispatch has
ended. The record it is given must be of the dispatch the place was given to,
by the digest of what was authorized. Only what a dispatch reports when it
ends may differ: its state and error, its usage, its work products, its times
and the model that answered. The log describes the dispatch as it was fixed at
its reservation, not as the caller describes it now. The hold keeps the digest
of the record it was settled with: the same record again changes nothing, and
another record for a settled dispatch is refused.

| Reported by the runtime | Counted | Recorded as |
| --- | --- | --- |
| A measured amount | That amount, also above the hold | `measured` |
| An estimated amount | That amount | `estimated` |
| Nothing, subscription login | Nothing | `subscription` |
| Nothing, metered, never launched, cancelled, no trace of having run | Nothing | `released` |
| Nothing, metered, anything else | The hold | `unresolved` |

A hold is given back only on proof that nothing ran: the dispatch has no
launch mark, it ended as cancelled, and its record shows no start time, no
token count, no model that answered and no work product. A missing start time
alone proves nothing, and a diff, a log or a report is a trace: nothing
produces one without running. A failed, a cancelled or an interrupted dispatch
that was launched may have been charged. Whether it was is exactly what is not
known, so its hold stays as an unresolved charge and keeps counting against
the ceiling.

An open amount is closed in one of two ways, each its own event. The terminal
result of the run is never rewritten (ADR 0004).

* `Budgets.reconcile` puts a measured charge in the place of an unresolved or
  an estimated amount. The same charge again changes nothing; another charge
  for the same dispatch is refused.
* `Budgets.write_off` is the operator's decision that a charge is no longer
  waited for, on a run that has ended: a held amount is closed without having
  become a cost, an estimate stands as the last word. It carries the
  operator's name. A written-off amount takes no charge afterwards.

The ceiling is hard for everything the account decides and cannot bind what a
provider charges. A charge above its hold is recorded as it is. The account is
then past its ceiling and gives no further place to work that costs money.

Measured, estimated, unresolved and written-off amounts are never added to
one number, in an account, an event, a metric or a report.

### Running out of money never relaxes a control

A step the gate demands is a dispatch like any other to the account: when it
cannot be paid for, it does not run. Nothing in this package can answer that a
review or a check may be skipped, and no rule lowers what the policy requires.
The run ends blocked with `budget_exhausted`, the gate still refuses a
candidate without its review, and the person decides whether to raise the
ceiling.

So that this is not the usual end, the router can keep money back for a
required step when it plans one (`Budgets.keep`). Other work is refused that
money (`required_reserve`); the step's own dispatch takes its reserve as its
hold.

### Lowered by the operator, raised by the owner

Every reservation is made under the terms of the moment (`DispatchTerms`,
ADR 0009): the policy in force, the registry the run pinned and the operator's
registry of the moment. When the operator has lowered the budget since the run
was accepted, the account is brought under it first, in the same transaction,
and the change is its own event. Money that already counts stays counted. A
policy that allows more gives the run nothing. A policy of another tenant or
project than the run's is refused and moves nothing.

What is handed in as the run's own is compared with what the account kept.
The pinned registry is the admitted one, by version and by content, before a
price is read from it: a cheaper registry in that place prices nothing, under
another version or under the same one. The policy is the accepted pair, or
what a later trusted policy left of that pair, under the pinned project
configuration. The registry of the moment is named apart from the pin and is
the operator's present one; it can only make a hold dearer. One that has the
pinned version and says something else is refused before anything is priced,
so the pinned version never stands for two price lists in a run's records.

Each decision about a dispatch, a place or a refusal, names what it was made
under (`Governing`): the version of the policy in force, of the pinned
registry and of the registry of the moment. A reload that changes a price or
an eligibility and no budget is therefore visible in the log, and two
decisions that look the same under different documents are told apart.

The run's owner can raise the ceiling up to the policy's. The owner is a
person of a tenant: the verified principal's tenant and name are compared with
the account's inside the transaction that raises the ceiling, and the same
name in another tenant is somebody else. Above the policy's ceiling it is the
operator's document that changes.

### One transaction per step

A store applies a step and writes its events and what they add to the metric
series in one transaction (`budget.store`). `SqliteUsageStore` is one file in
the router's state directory, created for the router's user alone. It is
refused when the directory or the file is somebody else's to write, and when
anybody but its owner can read the file: the log names people, tickets and
amounts, and a reader's scope means nothing to `cat`. Every write is
`BEGIN IMMEDIATE`, so dispatches that ask at once take turns, in one process
or in several, and cannot both be given the last of the money. A commit is on
disk when it returns. `MemoryUsageStore`, for tests and synthetic runs, keeps
the same promise: everything is worked out first and published last.

The records of a run have one order. A step is dated by the clock and never
before the run's last record (`Account.recorded_at`): a clock that goes back
does not put a bill before the settlement it replaces.

Moments are instants. A timestamp has one form in every contract, UTC
(`contracts.base.utc`), whatever offset it was written with, so a record that
comes back saying the same moment in local time is the same record, with the
same digest. The ledger already takes it as the same (ADR 0004); the account
would otherwise refuse a result the ledger accepted. The clock a step is given
and every moment a reader asks by are brought to UTC before they are compared.
Two times of one zone are otherwise compared by their wall clocks, and in the
hour a zone repeats each autumn the later one reads earlier.

A run ends once (`Budgets.finish`), as the run that was accepted and with the
dispatches it recorded. Nothing about the end is taken on the caller's word:

* the identity is the admitted one, by its digest, and the result is of that
  run and project in the admitted mode;
* the registry is the pinned one, so a kind of work is a name of that registry;
* the result names exactly the dispatches the account gave a place to, each by
  the very record it was settled with, and its cost is what those records
  reported. It is the rule the ledger holds a result to (ADR 0004). A result
  that adds a dispatch, leaves one out or tells one differently is not this
  run's result, so the end names no model and no amount the account did not
  see.

The end is a step like the others: the event and its samples are written with
the account they were counted from. The account keeps the digest of the
result, the moment and the event, and the receipt is returned from that same
transaction, the first time and every time the same result is offered again.
Nothing is looked up afterwards. A retry that meets a prune therefore has a
plain answer (`NoAccount`). Another result is refused, and so is an end while
a dispatch is still open. An ended run gives no further place. A charge that
comes later changes the account and the reports, and never the recorded end.

A restart finds every account as it was. Nothing resets what was spent.

The file states what it is and its format (`budget.store.APPLICATION` and
`FORMAT`, SQLite's `application_id` and `user_version`). Only a file with
nothing in it that names no application is taken for a new one. A usage store
of another format, a file that holds anything at all and no number, whatever
its tables are called, and a file that names another application, however
empty, are refused when they are opened, before anything is read or written,
and stay byte for byte as they were. For a usage store the message says what
to do: open it with the release that wrote it, settle or write off what is
open there, and move the file away. The file holds money that is still open,
and a release that might misread it does not touch it.

Not touching it means that SQLite does not open it. SQLite brings a database
up to date as it opens it: a write-ahead log is replayed into the file and
removed, and a rollback journal that a crash left is played back and deleted.
For the router's own store that is the recovery it relies on. For a file that
is then refused it is a change, and a database restored from a backup of a
running program has exactly such a log beside it. The file is therefore read
as bytes first (`budget.sqlite_file`). What a database is, it says on its
first page, and newer or older versions of that page are in the log and in
the journal. The store is opened only when every one of them is this
release's or says nothing at all: the page in the file, every version of it
in a log, and every version a journal would restore. Which of them SQLite
would make the current one is not decided, because that would repeat its
recovery, and a mistake there would let through the very file this protects.
A state too many refuses a file that could have been opened, and names what
it found. An empty or missing file with a log or a journal of another
database beside it is refused as well, since SQLite would delete those. The
check as SQLite reads the file is made again inside the transaction that
would initialize it, for a second process of the router that got there first.

One journal beside an empty file is not another database's: the one whose
header says the database had no page, with nothing after the header. That is
what the first start of a store looks like from outside until it commits, and
what it leaves when it is killed. No page of anybody's is in it. A second
process that starts at the same moment takes it for nothing, opens the file
and waits for the first one's lock, as it waits for any writer; a start after
a kill begins again. There is no lock file of the router's own for this:
SQLite's lock already puts the two starts in order, and a lock file would
not tell a killed first start from somebody's journal either.

The bytes are read by a process of their own (`budget.sqlite_reader`, started
for each opening). SQLite holds its locks on the database as POSIX locks of
the process, and the system drops all of them when the process closes any
descriptor of that file. A store opened a second time in a process, beside a
transaction in progress, would take the writer's lock away by looking. So the
process that has the connections never opens the file itself: it looks at it
by name, and the file is made, with its owner-only mode, and read by the
other process.

The format is more than the tables. An account keeps digests: of the identity
it was admitted for, of the record each dispatch was settled with, of the
result the run ended with. A step that comes again is the same step by that
digest. A release that writes one of those records differently could open an
older file and would then refuse every retry and every end of the runs in it,
so such a release raises the format. Format 3 is that case: since a timestamp
is digested as its instant in UTC, a file of format 2 may hold receipts of
records that said a moment with another offset.

*Amended by TCD-108, 2026-12-12.* Format 5 keeps when each run ended apart
from the log (`run_ends`): one row for each `run_finished` event, under its
place in the log, with the run's end as that event gives it (`_run_ended`),
indexed by tenant and time and by tenant, project and time. A cutoff by age
(`UsageStore.ended`, pruning and the write-off) selects runs by the index
instead of reading every `run_finished` event in scope, and answers what
reading them gave: a run that ended before the moment, in the order of its
first such end in the log. The index is brought up to the log at each
cutoff, in the cutoff's own transaction: it reads the `run_finished` events
written since it was last brought up to date (a high-water mark of the log's
sequence), whoever wrote them. A trigger deletes an event's row with the
event, whoever deletes it. Each scope seeks its own index (`INDEXED BY`),
whatever statistics the planner has. So bringing the index up to date and
selecting the runs hold the writer's lock for the events written since and
the ends of the runs the cutoff selects, not for what else is kept, in
another project or tenant or not yet ended by the moment. What pruning
deletes besides, a client's overhead by the time it was written, it selects
as before. The index keys a year in four digits, also before 1000; the log
keeps its time key (`events.at`) as the releases before wrote it.

This is the one conversion the store makes: a file of format 4, the release
before, is given the tables, indexes and trigger of the index, with nothing
read yet, in the transaction that opens it, and is of format 5 from then on.
No record and no digest in it changes, and the check of the bytes takes a
first page of format 4, in the file, a log or a journal, as this release's.
The ends already in its log are read into the index at the first cutoff. A
supervisor of the release before that is still running writes its ends into
the file as before, and the next cutoff reads them too; the runs it forgets
leave the index as their events leave the log. Any other format is refused
as before, and a release before this one refuses a file of format 5.

The ledger of TCD-69 joins the reservation to its own dispatch authorization.
The rules do not change for that: a step is a function, and the store that
applies it can be the ledger's database.

### The usage log

Every step leaves a `UsageEvent`: when, tenant, project, run, and one of
thirteen bodies (`contracts.telemetry`; twelve before ADR 0029).

| Event | Says |
| --- | --- |
| `run_accepted` | Mode, caller, ticket key, client, pinned versions, ceiling and bounds |
| `reserve_set` | Money kept for a required step |
| `dispatch_reserved` | The dispatch (attempt, role, model, manufacturer, provider, adapter, account alias, login, use mode, pricing), whether it is an initial attempt, a retry, a revision or a fallback and of what, routing reason codes, risk, task class, the versions it was decided under, the limits and rates, the hold |
| `dispatch_refused` | Why the budget had no place for it, and the versions it was decided under |
| `dispatch_launched` | That the dispatch is about to be started |
| `dispatch_settled` | State and error code, whether it had been launched, latency, tokens as reported, the number of work products, the reported cost and its basis, how it was counted, whether the model that answered was the one requested, the runtime's version, what the runtime said about its quota |
| `answer_rejected` | *Amended by ADR 0029 (TCD-106), 2026-12-12.* That the router did not take a settled dispatch's answer: the dispatch, its role and model, the router's reason code, how many nodes the answer proposed, how many of them the reason is about, how many capabilities they asked for that the policy does not give, and when it was turned down. Nothing the answer said |
| `charge_reconciled` | A charge that became known later, and what it replaces |
| `charge_written_off` | An open amount the operator closed, and who did |
| `ceiling_raised`, `budget_restricted` | Who or which policy changed the bounds |
| `run_finished` | Status, the gate's decision about the patch, blocker codes, claimed and effective risk, required controls, counts of dispatches, rework, reviews, findings and checks, the cost summary, duration |
| `client_overhead` | What a client bundle measured of its own context cost |

The parser accepts only records that can be true together: a hold is what its
limits can cost at its rates, to the micro-dollar (`quote`, the one arithmetic
the account also holds with); a dispatch whose price is unknown has neither a
reservation nor a settlement, whatever was reported for it; nothing is held
for a subscription; a reported amount is counted as reported; a hold is
released only without a launch and without a trace; a refusal of a priced
model says what it needed; an accepted run's ceiling is the policy's lowered
by what was stated. What holds of the reservation is checked before anything
about the report. A stored hold is checked by the same rules when its account
is read.

An event has no field that can hold text. Every string is an identifier of a
fixed form, an enumeration or a timestamp, an amount is a decimal number, and
no object takes a field the contract does not name. A prompt, a ticket's
wording, a finding, a path or an error message has no place in the log to end
up in, whoever writes it. Redaction is the shape of the contract and does not
depend on a filter that somebody has to keep complete. A blocker is logged by
its code, an error by its code, a routing reason as one of a closed list of
the router's own codes.

An identifier is text too, so each kind has a known origin:

| Identifier | Origin |
| --- | --- |
| Run and dispatch IDs | Made by the router, in a fixed form |
| Modes, roles, states, error and blocker codes, routing reasons, client names | Enumerations of the contracts |
| Tenant, project, principal | The operator's trusted policy and the machine's bindings; the caller's verified identity |
| Model, manufacturer, provider, adapter, account alias, the model a fallback replaces | The operator's registry. An alias is never a credential |
| Task class | One of the names the registry's qualifications use, or nothing. The classifier's own word is not recorded |
| Registry and policy versions | The operator's documents and the project's documents at the pinned revision; the router's own release |
| Ticket | A Jira key, in its fixed form |
| Client, bundle and runtime versions | What a client or a runtime reports about itself, kept when it is a plain release number (`Release`) and unknown otherwise |

Nothing a client, a runtime or a model says about itself is written down as it
came. The name of a plan's step is the planner's word: it is kept in the
account, to tell the attempts of a step apart, and is in no event. The schema
test lists every place of an event where a chosen name fits and fails when a
new one appears without its origin.

A quota a runtime said nothing about is `unknown`, with no number. It is never
zero and never unlimited, in the event, in the metrics or in a report.

### Metrics

`telemetry.metrics` turns an event into samples and renders series in the
Prometheus text format (`agent-router usage metrics`), for a scrape or for the
textfile collector of a node exporter. Counters are added to in the
transaction that records the event, so they never go down: forgetting old runs
removes events and leaves the totals, and a restart changes nothing.

A label is an enumeration of the contracts or a name the operator gave. No
series has a label for a run, a ticket, a person, a path or a version somebody
reported about itself: a label stays when the records it came from are
forgotten. Measured and estimated cost are separate series, an unresolved
charge is its own series and never a cost, a reconciled amount and a
written-off amount are counted in series of their own, so that what is still
open is a difference of counters.

What is not known has no sample. The quota gauge is what the last observation
said: one that reported nothing takes the gauge away in the transaction that
records the silence, so a number from before never reads as the present.
`agent_router_quota_known` says which of the two it is now and
`agent_router_quota_observed_timestamp_seconds` when that was said. A
reported zero is a sample of zero.

### Reports

`telemetry.report` reads events and compares (`agent-router usage report`):

* **by model**, within a kind of work: dispatches, successes and failures,
  retries, revisions, fallbacks to and from it, rate limits, dispatches
  without usage, tokens, latency, cost by provenance, and the runs it wrote
  in with their outcomes, rework, findings, failed checks, escalations, human
  approval and the cost of the accepted tasks among them;
* **by kind of work and risk**: runs by status, accepted tasks, accepted
  patches that were not handed over, rework, escalations, blocker findings,
  failed checks, required human approval, budget refusals, blocker codes, and
  cost of everything that was tried next to cost of the accepted tasks.

`--json` prints the rows whole; the table picks numbers out of the same rows.

A report is about whole runs. Runs are chosen by when they were accepted
(`--since`, `--until`), and each comes with everything recorded about it, or
with what was recorded before a moment (`--as-of`). A slice of events by time
is not a smaller report but a wrong one: it shows an outcome without what led
to it, or a charge without the hold it replaces. The raw log
(`agent-router usage log`) is filtered by the time of each event.

What was recorded before a moment is the beginning of a run's history, in the
order it was written, up to its first record at or after that moment. A
snapshot therefore holds the predecessor of everything it shows: no bill
without its settlement and no amount below zero, also for a log that some
earlier writer dated out of order. *Amended by TCD-107, 2026-12-12.* A
snapshot of a moment that has passed reads the same whenever it is read: it
waits for the writes under way, and a record (a step of an account, the
opening of one, a client's overhead) is dated by the clock inside its
transaction, so one that waited for the store is dated after the snapshots
taken while it waited (ADR 0029). This assumes a clock that does not go back:
one set back below a moment a snapshot was taken at can date a later record
before it.

*Amended by TCD-108, 2026-12-12.* That assumption stays an assumption, with no
guard. The router runs on one host, its records are dated by that host's
clock, and a clock kept by NTP is slewed for small differences, not set back.
What a clock set back changes is narrow: a snapshot of a moment past can,
read again, hold a record written after it was first read. Amounts held,
charges, ceilings and the order of each account's own records do not change,
since a step is dated no earlier than the account's last record. A guard
that held would have to keep every moment a snapshot was taken at, which
makes every report a write, or refuse the budget's steps while the clock is
behind, which stops the router's work over a report. An operator who sets
the clock back knows that a report of a moment before it may read
differently afterwards.

*Amended by TCD-108, 2026-12-12.* The raw log can also be read by when what
each event records happened (`agent-router usage log --time occurred`): an
answer turned down by when it was decided (`decided_at`), a run's end by when
the run ended (`finished_at`), every other event, and one that says nothing
of it, by when it was written. No event is placed later than it was written.
The default stays the time each was written, which is what a snapshot goes by.

Two facts about a run's end are kept apart. Its status is how it ended for the
person. The gate's decision is about the patch. A patch the gate accepted is
handed over only in a completed run; when opening the merge request failed or
its outcome is not known, the run is blocked with an accepted patch. An
**accepted task** is an execute run that completed: the gate accepted its
patch and it was handed over. Accepted-task cost is the money of those runs
and of no others. A plan run that completed is completed, and no gate decided
about it.

A run nobody classified is `unclassified` and is compared with nothing else.

`agent-router usage ticket KEY` is the per-ticket summary: run ids, statuses,
counts, models and amounts, as text that can be posted to the ticket or as
JSON. It contains nothing the ticket says and nothing a model wrote, because
the log has no such thing to give. It repeats the key it was asked for, so a
string that is not a Jira key is refused and not repeated.

### What a client costs before any run

A client bundle can report what its installation costs in context tokens
(`client_overhead`), as three numbers, each only when it was measured: what
the installed command and tool descriptions add to every prompt, what the
bundle adds on top of that to a prompt that asks for no routing, and what an
explicit activation adds to the prompt that asks for it. A measured zero is a
measurement. An ordinary prompt starts no run, so this event belongs to none
and no run's report counts it.

The three numbers are of one release of the bundle. Observations of one
release add up, a later one replacing only what it states. An observation of
another release takes away everything from before, on either basis: what one
release measured is not shown as if it held for the next. A bundle that does
not say which release it is vouches for what it states now and for nothing
earlier. The release is kept with the series and is never a label.

### Who reads what

A reader is given a scope: one tenant and, in it, some projects or all
(`budget.Scope`). The store filters the log and the series by it, and reports
are made from what a reader was given. A run of another tenant is not found by
its id either: the answer is empty and confirms nothing. Whoever removes old
records or writes amounts off is given a scope in the same way.

The command line serves an installation of one person. Whoever can run it as
the router's user is the principal its bindings name, and reads the tenant of
the operator's trusted policy and the projects that policy grants to that
person. `--project` narrows that and cannot widen it. Bindings that serve
several principals are refused: nothing on the command line can tell which of
them is asking, and their usage is read through the router, which verifies its
callers (TCD-69).

### Retention

The log is the audit trail of spending and is kept until the operator removes
it. `agent-router usage prune --older-than-days N` forgets the runs in the
caller's scope that ended before then, each with its account and all of its
events. Two kinds of run are kept whatever their age: one that has not ended,
since its account is what bounds its spending, and one with an amount still
open, since its account is where the bill is put when it comes. Forgetting it
would settle the bill by accident. Such a run goes when its charge is recorded
or when the operator closes it (`agent-router usage write-off
--older-than-days N`), and the command says how many it kept. The metric
totals stay. The router deletes nothing on its own in the MVP.

*Amended by ADR 0029 (TCD-106), 2026-12-12.* A run ended when its result says.
The `run_finished` event carries that moment (`finished_at`, added) beside its
own time, which is when the log was written. Pruning, `close_out` and the
write-off of what is open select by it, never later than the event. A run whose
end is written days later, by the next start's `reconcile`, therefore counts as
ended when it did, and the log's times still only go forward.

Which amounts are open is decided in the transaction that closes them, run by
run and amount by amount. A bill that arrives while the command runs stands as
a charge, the other amounts are closed all the same, and the command counts
the closings it made. Each is its own event with the operator's name.

## Consequences

* A run cannot spend more than its ceiling by anything the router decides.
  What a provider charges above an estimate is recorded and stops further
  paid work.
* The account is pessimistic. A dispatch that fails without reporting keeps
  its whole hold until somebody reconciles it, so a run with many failures can
  end blocked on money that was never charged. That is the intended side to
  err on, and the owner can raise the ceiling.
* An estimate needs the limits a dispatch runs under. An adapter that cannot
  bound a dispatch cannot run a metered model.
* The launch mark is one more write before every dispatch. Without it no hold
  is ever given back.
* A run's result has to name every dispatch that was given a place, as it was
  settled, also one that was cancelled before its launch. A result made from
  anything else does not end the run.
* The account refuses a current registry that reuses the pinned version with
  different content: no dispatch of that run is priced with it. That is all
  the account can tell about a current registry. Two registries of another
  version that differ from each other are both taken, each under the name it
  gives. Keeping one content to a version is the configuration store's part:
  it rejects changed content under an already loaded version and retains the
  previous configuration (ADR 0009), so the runs go on under the registry
  they pinned.
* A usage store of another format stops the usage commands until the operator
  has dealt with it. There is no upgrade between formats yet, and a change to
  how a contract is serialized is a change of format. *Amended by TCD-108:*
  format 4 is converted to 5 as it is opened, which adds an index and
  changes no record; there is no other conversion.
* The store reads a part of SQLite's file format itself: the first page, and
  where a log and a journal keep versions of it. It reads more states than
  SQLite would recover, never fewer, and it opens nothing on its own reading
  alone: SQLite's answer inside the first transaction still decides. A
  release that upgrades a store in place has to leave no older first page
  behind in a log or a journal, or this check refuses the upgraded file.
* Every opening of the store starts one short-lived process of the same
  Python that reads those bytes. Code of the router that wants to look at the
  database file without SQLite goes through `budget.sqlite_file` and never
  opens it in the router's process.
* Old runs with open amounts stay until somebody closes them. That is a
  decision with a name to it and not a side effect of retention.
* The log cannot be used to find out what a run was about. That needs the
  run's result, which its owner reads through the task interface.
* Free-text routing explanations do not exist. A new reason is a new code, and
  a new kind of work is a name the operator adds to the registry.
* A client's or a runtime's version that is not a release number is unknown
  in the log.

## Left to later tickets

| What | Owner | Constraint |
| --- | --- | --- |
| Joining the reservation and the launch mark to dispatch authorization in the ledger's transaction, and the account to the run's lifecycle | TCD-69 | The steps of `budget.account` as they are; one transaction per step with its events; the account is opened with the identity, request, policy and registry of the acceptance; `launch` is committed before the runtime is started; the run is finished with the result the ledger recorded, which names every dispatch that was given a place; an account outlives its run until it is pruned |
| Keeping usage across releases of the router | TCD-69 | Before an installation retains usage across releases, give the store a format version and an upgrade path that preserves outstanding money, audit and metric provenance, or refuse an unsupported store at open with an actionable recovery message. The format number and the refusal are here (`FORMAT`); the upgrade path is not |
| A state directory in which SQLite cannot make its journal | TCD-69 | Before accepting work, the integrated ledger must verify that the router can create the SQLite journal files it needs in the configured state directory and name that directory in the startup error if it cannot. The store checks at its opening that the database file can be written; a directory that cannot be written still fails at the first reservation, with nothing changed |
| Token limits per dispatch, reported usage, runtime version and quota observations | TCD-64, TCD-65 | A dispatch runs under the limits its hold was estimated from; nothing reported is `unknown`, never zero |
| Calling `keep` and `reserve` with the terms of the moment, the decision kind, reason codes and task class; ending a run on a refusal; waiting on `parallel`; acting on `Reservation.outcome` | Decided in ADR 0016 (TCD-68): `routing.schedule.drive`; the ledger's transaction is TCD-69 | A refusal ends the paid path and never a required control; reason codes are the closed list; a `replay` or `ended` place is not launched a second time |
| Exposing metrics, reports, `raise_ceiling` and `write_off` behind the task interface; reading on installations that serve several principals; recording what a client measured of its context overhead | TCD-69 | The caller's verified identity gives the scope and the name; a raise is the owner's own word and is never taken from a tool call; ordinary and routed prompts are reported apart. TCD-70 made the interface, its front ends and the estimate (`agent-router client overhead`, ADR 0011); the supervisor that serves them is here |
| Posting the per-ticket summary to Jira | TCD-75 | As a draft the person approves; the summary as it is, nothing added from the result. The client bundle does not post |
| Reports as evidence for model qualification | TCD-69, by the rules of ADR 0013 (TCD-74), which qualifies a model one role at a time until there are whole runs | Whole runs, compared within a task class and risk; unknown stays unknown |
| A Grafana dashboard for the pilot and a schedule for `usage prune` and `usage write-off` | TCD-75 | From the documented series only; a write-off is the operator's decision and is not scheduled without one |
