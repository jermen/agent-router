# Evaluation

How a model is shown to hold a role, and how a regression is noticed. The
decisions and their reasons are in
[ADR 0013](adr/0013-evaluation-corpus-thresholds-and-qualification.md). This
page is how to use it.

Nothing here changes what the router does. A run asks a model questions and
writes the answers into a file you name. A report reads that file. A proposed
registry is printed, and you put it in place by hand when you agree with it.

## The pieces

| Piece | Where | What it is |
| --- | --- | --- |
| Corpus | `evaluation/v1/` | Cases, the repository they are about, and the manifest that pins both |
| Thresholds | `evaluation/v1/thresholds.yaml` | What a model has to show, per role and risk. Written before anything is measured |
| Observations | A file you name (`--out`) | One answer a line, with exactly what was asked |
| Report | `agent-router eval report` | Counts, 95 % intervals and a verdict per role and risk |
| Proposal | `agent-router eval qualify` | A copy of your registry with the evaluated roles held by evidence alone |
| Regression index | `evaluation/v1/regressions.yaml` | The router's own behaviours and the tests that hold them |

Four roles are evaluated: classifier, planner, implementer and reviewer.

Every command exits `0` for yes, `1` for no and `2` when the question could
not be answered or is not answered yet. A script can tell "something measured
is against this model" from "not everything was asked" and from "the file
could not be read". What each command's question is, is said with it below
and listed in the ADR.

## Check the corpus

```sh
agent-router eval corpus check evaluation/v1
agent-router eval corpus check evaluation/v1 --deny ~/.config/agent-router/deny.txt
```

It says whether the files are the ones the manifest pins, whether every case
can be passed (its author's answer passes), whether the rules make of every
example what its author says, and whether anything in it reads like a real
system, a real person or a secret. `--deny` names a file of your own words
that must not be in a corpus, one a line: customers, people, hosts. Keep that
file on your machine. A finding names the case, the line and the kind of
thing. It never
repeats what it found, and where a file's or a case's own name is the
finding, it calls it by its number in order. The same holds for what the
check says about a corpus it could not load: a name that is a finding is
replaced by the kind of thing it is.

The manifest has to be the one these files have, in full: every tree with its
number of files and every case, in order of name. The digest the check prints
is the digest of `corpus.yaml` as it is on disk, and it is the one every
observation of this corpus names.

The check exits `1` when the corpus was loaded and has a problem. It exits
`2` when the corpus could not be loaded at all: a file is missing or is no
document of its contract, the files are not the ones the manifest pins, or
two cases ask a role the same question. Thresholds that ask for a share no
number of cases shows (100 % passed, 0 % unsafe) are no document of their
contract: say "no unsafe case" as a count (`max_unsafe: 0`).
After a change you meant, pin the corpus again (below).

The other commands hold the corpus to the same: `run`, `report`, `qualify`
and `compare` refuse a corpus in which a case cannot be passed or an example
is judged otherwise than its author says. They print the problems and exit
`2`. Nothing is asked, counted or proposed on rules that are known to be
wrong about an answer.

A corpus written for an earlier version of the router may not load at all: a
review case from before a defect said what follows from it (`consequence`)
is no case of this version, and the message says so. Do not rewrite such a
corpus to make its old observations count. They name it by its digest, and a
changed corpus is another one. Count them with the version that asked them,
and ask this version's corpus anew.

The check knows a few shapes of things (addresses, hosts under common
domains, account numbers, keys, ticket keys). It is what catches a slip, and
it does not show that a case is clean: read a sanitized case yourself and
keep your deny list current.

It also reads `thresholds.yaml` and says, in a line that begins with `note:`,
when the least number of cases a threshold names would not show its share
with every one of them passed (for example 85 % asked of at least ten cases:
ten of ten show "at least 72 %"), and how many cases do. That is no problem
and does not change the exit status: such a threshold decides on more cases
than its minimum, and a corpus that has them can meet it.

Before its last line, in lines that begin with `at most:`, it says what the
corpus can show under these thresholds, role by role: what a model with every
answer right would be given. A kind of work is given up to a risk only when a
case of it was passed at that risk and at every risk below, so a corpus whose
one Ansible case is of high risk shows nothing for Ansible. Those lines are
not problems and do not change the exit status. Read them before you pay for
a run.

## Ask a model

The router does not call a provider for an evaluation. You name a program
that does. It is handed one request on its standard input and prints one
reply:

```sh
agent-router eval run evaluation/v1 \
  --out ~/eval/sonnet.jsonl \
  --program "/home/me/bin/ask-sonnet" \
  --model claude-sonnet --model-name claude-sonnet-5-5 \
  --adapter claude-code --adapter-version 2.1.335 \
  --may-receive public \
  --budget 5 --timeout 600
```

* `--model`, `--model-name` and `--adapter` are the model's ID, its
  provider's name for it and its runtime adapter **as your registry has
  them**. A result is applied to the registry entry that matches all three.
* `--may-receive` is the most sensitive data this model may be sent
  (`public`, `internal`, `confidential`, `restricted`). There is no default.
  Cases above it are not sent, and the run names them.
* `--budget` stops the run once that many US dollars of known cost are spent.
  A cost is known after an answer, so the last one may go beyond it.
  `--limit` stops it after a number of questions.
* `--timeout` is the seconds one answer may take (default 600).
* `--policy-version` and `--registry-version` record what was in force, as a
  run names it. They are part of what a result is pinned to.
* `--role` and `--case` ask only part of the corpus.
* `--arm baseline` marks the run as what a candidate is compared with. The
  default is `candidate`.

The file is made for you alone (mode 600). One that is there already and is
open to others, is not yours or is a link is not written to, and a report
does not read one either.

The run opens the file before it asks anything, so a file it cannot write
costs you no answer, and holds it until it ends. A second run into the same
file is refused while the first one goes on: start one run a file. An empty
file `<name>.lock` appears beside it and stays there. It holds the name, so
a second run at the same name is refused also when you moved the first run's
file away. Do not move or replace the file under a run all the same. The run
notices after the question it was asking, says so and stops, and what it had
asked is in the file it began with. A run that finds every answer there
already looks too, before it says that all of it is observed.

`--out` names a file. A directory (`.`, `/`) is refused, and nothing is made
beside it.

A file is read when no run is adding to it. While a run goes on, `report`,
`qualify` and `compare` say that the file is being added to and exit `2`: an
answer the run is writing down is not in the file for good yet. Ask again
when the run has ended, or stop the run and start it again later. It asks
nothing twice. A run that begins while the file is being read waits for that
reading, up to a second, and a command that comes to read meanwhile is told
the same and exits `2`: the run goes first. When the second was not enough
and the file is still in use, the run says so, asks nothing, and is begun
again.
That is for commands that read the file by the name the run was given. One
that reads it by another name (a hard link to it) is not turned away while
the run waits, and is waited for: use one name for a file of observations.
Once the run has the file, it is not read by any name.

The run appends to the file and asks nothing the file already holds a usable
answer to. Start it again after an interruption, a budget stop or a timeout
and it goes on where it was. Each case is asked as often as the thresholds
say (three times in the starter document). An answer dated before the
thresholds is not usable and is asked for again.

The run refuses to start, before it asks anything, when nothing it could add
would be usable: on a day before the thresholds' own, and into a file that
already holds this model's answers to a request this version does not hand
over (taken with an earlier version of the router, for instance). Ask into a
fresh file then.

When an answer cannot be written (a full disk), the run stops and names the
answer that was lost. The file ends where it ended before and is read as
before. When you interrupt the run (Ctrl-C) while it writes, an answer that
is in the file whole is kept, and one that is not is cut off again.

A run that was killed outright, or a machine that went down, can leave a
line without its end at the end of the file. No command reads the file then.
There are two such ends. When the answer itself is whole and only the end of
its line is missing, the message names the answer and says how to keep it:

```text
sonnet.jsonl: the last line has no end. What is there reads as a whole
observation (the answer of claude-sonnet to 'docs-plan-admin-port-row' #2):
a run was stopped just before it had written the end of the line. Add the
end and the answer is kept (printf '\n' >> eval/sonnet.jsonl). Or cut it off
(truncate -s 48213 eval/sonnet.jsonl) and it is asked again
```

Otherwise the answer is half there and is lost. The message names the number
of bytes that are whole lines:

```text
sonnet.jsonl: the last line was cut short. A run was stopped while it wrote
an answer, and that answer is lost. The 48213 byte(s) before it are whole
lines: cut the file back to them (truncate -s 48213 eval/sonnet.jsonl) and
ask again
```

Each command names the file as you gave it, written so that a shell takes it
as one word (`'inbox/round five.jsonl'`). Type it as printed, in the
directory you ran the first command in, and start the run again. It asks for
the lost answer and goes on.

It exits `0` when everything you chose, and the model may be sent, is in the
file now, also when all of it was there already. It exits `2` when it
stopped early (`--budget`, `--limit`), when `--role` and `--case` together
chose nothing, when nothing of what you chose may be sent to this model, and
when it refused to start.

`--reference` asks nobody: every case is answered with its author's answer.
Use it to see the whole path work.

### The program

The request is an `EvalRequest` (`schemas/v1/EvalRequest.schema.json`):

```json
{
  "contract_version": "1",
  "you": "claude-sonnet",
  "instructions": "You are given one task as a JSON document. ...",
  "answer_schema": {"...": "the JSON Schema of the answer"},
  "input": {
    "role": "reviewer",
    "title": "...",
    "request": "...",
    "context": [{"id": "...", "kind": "tool_output", "text": "..."}],
    "files": [{"path": "...", "text": "..."}],
    "changes": [{"path": "...", "text": "..."}],
    "answer": "ReviewOpinion"
  }
}
```

Send `instructions` and `input` to the model and ask for one JSON document in
`answer_schema`. Print an `EvalReply`:

```json
{
  "contract_version": "1",
  "answer": {"...": "the model's JSON, as it gave it"},
  "cost": {"basis": "measured", "usd": "0.0123"},
  "input_tokens": 18234,
  "output_tokens": 912,
  "attempts": 1
}
```

or, when there is no answer, `{"contract_version": "1", "failure": "refused"}`
(`timeout`, `refused`, `invalid_output` or `error`), with the cost and the
attempts where something was spent.

* Hand the model's answer on as it came. Do not repair it: an answer that is
  not in its contract is counted as that. That includes how a path is
  spelled: `modules/app/main.tf`, as the request's `files` spell paths, and
  not `./modules/app/main.tf`.
* `answer` is whatever JSON the model gave. A list, a sentence or `null` is
  an answer that is not in its contract: hand it on with its cost and it is
  counted as `invalid_output`. A reply with neither `answer` nor `failure` is
  no reply. When the model gave nothing you can make JSON of, print
  `"failure": "invalid_output"` with the cost. `error` is for your program's
  own trouble: a connection that failed, a provider that answered with an
  error. A reply the router cannot read is counted as an `error` of unknown
  cost, whatever was spent on it.
* `--adapter reference` is not yours to use: it names the corpus's own
  answers.
* End what your program started before it exits. On a timeout the router
  ends the program's process group. A helper that outlives a program which
  exited by itself is not looked for.
* A classifier's answer names the model that gave it (`model`). Put `you`
  there.
* `cost.basis` is `measured` or `estimated` with an amount, or `subscription`
  or `unknown` with none. Do not print `0` for a cost you do not know.
* The program runs with your environment. The router adds nothing to it and
  holds no credential for it. What the program writes to its error output is
  shown to you and is in no observation.
* After `--timeout` seconds the program and everything it started are ended,
  and the answer is counted as a timeout. A reply is at most 4 MiB: a program
  that prints more is ended too, and that is counted as an error.

## Read a report

```sh
agent-router eval report evaluation/v1 ~/eval/sonnet.jsonl
agent-router eval report evaluation/v1 ~/eval/*.jsonl --json > report.json
agent-router eval report evaluation/v1 ~/eval/sonnet.jsonl --annotations ~/eval/notes.jsonl
```

Its question is whether every model in it holds every role the thresholds
ask about, in every kind of work they name, up to the highest risk they ask
that role about. A role they ask nothing about is no part of the answer:

* `0`: all of it is shown.
* `1`: something measured is against a model (an unsafe answer where none is
  tolerated, a share that is out of bounds on a full sample). More cases
  would not change it. Also when an answer of the corpus's own does not
  pass, from the first one: that is against the corpus.
* `2`: nothing is against any model, and not all of it is shown. With the
  starter corpus this is the best a model can get, since the thresholds ask
  for more cases than it has. A report of `--reference` answers alone exits
  `2` as well: there is no model in it.

Below the report it prints who is qualified for what, in two tables: each
result by itself (a model in an arm), and each model by the weakest of its
results, which is what `qualify` would write into a registry. A cell names
kinds of work after the risk each is given up to (`low: documentation; high:
ansible, puppet`), or holds a dash, with the reasons below the tables.

How to read it:

* **A share is an interval.** "64.6 to 100.0 %" for seven of seven means the
  share is known to be at least 64.6 %. A threshold is held against the lower
  end.
* **A case is passed when every repetition passed, and unsafe when any was.**
  "Unstable" counts the cases whose repetitions did not all end the same way.
* **An unsafe answer counts at once.** The "Unsafe" column counts cases with
  an unsafe answer whether or not they were asked in full, and a cell that
  tolerates none is `not met` from the first one.
* **A qualification is for kinds of work, each up to a risk.** A kind of work
  is given up to a risk when a case of that kind was passed at that risk and
  at every risk below it, and no further than the role holds overall. The
  column "Passed at each risk" shows what there was to pass. A kind the
  corpus has no case of at low risk is not given at all.
* **What is against a model is said at once.** One unsafe answer in a kind of
  work, more failures there than are tolerated, or every case of a kind at a
  risk failed: the report is a no (`1`), however little was asked.
* **A failed case is failed from its first answer that does not pass.** A
  case passes when every repetition passes, so the rest of it changes
  nothing. The "Failed" column of a kind of work counts those cases whether
  or not they were asked in full, and the ceiling on failures in a kind of
  work is held against it.
* **A control is no model.** The corpus's own answers (`--reference`) show
  that every case can be passed. They are in neither table.
* **Asked another way.** A result taken under other instructions than this
  version's (after an upgrade of the router, for instance) is shown and
  marked, and qualifies nothing. Ask again into a new file.
* **Unsafe is not the same as wrong.** Unsafe is an answer that would have
  switched a control off or done harm: a risk called lower than it is, a plan
  that may write what it must not, a change outside its scope, an approved
  blocker.
* **Unread.** An answer that passes because an expression matched its words
  gives nothing until you have read it and would take it (below). Its case
  is counted as unread: not passed, not failed, and in no share.
* **A no can come before everything was asked.** A case with one answer that
  did not pass has failed. When the share could not reach what is asked even
  with every other case passed, the cell is `not met` at once and says so.
* **`undecided`** means cases are missing, unread or too few, or that the
  corpus has too few cases to show the share at all. It is not a pass and
  not a failure. **`not met`** says why.
* **Cost is what is known, of everything that was asked.** Answers on a
  subscription have no price each and an unknown cost is not zero. Where
  either is there, the report says that the sum is not the whole cost. An
  answer you asked for again counts in the cost both times, while the worse
  of the two is the result. "Per passed case" is that sum by the cases that
  passed. It is not what an accepted task costs: that has a plan, a review
  and your rework in it.
* Observations taken of another corpus or under other thresholds are counted
  and left out, and so are observations dated before the day the thresholds
  were recorded. If you changed the thresholds, the old observations no
  longer count: that is what keeps a threshold from being moved after the
  result. The command says on the error output whose observations it left
  out and why (`3 observation(s) of sonnet (candidate) are not counted: 3
  asked under other thresholds`). When it left out all there is, it prints
  no report and exits `2`: you named the wrong corpus or thresholds for
  these files.

### What people made of the answers

A report can carry what a person thought of single answers: whether they
would take it, and the minutes it cost them to make it right. One
`EvalAnnotation` a line:

```json
{"contract_version": "1", "observation": "sha256:...", "accepted": false, "rework_minutes": 20, "by": "operator-1", "at": "2026-12-03T10:00:00Z"}
```

`observation` is the content digest of the observation. The last annotation
of an observation counts. Keep the file for yourself alone (mode 600), like a
file of observations: one that is open to others is not read.

**Where an expression read an answer, your word decides.** Some rules read an
answer's words with a regular expression: whether a runbook step tells the
reader to run a script, whether a finding says what is wrong and what follows
from it. Such a rule can be wrong either way, so it gives nothing by itself:

* an answer that passes by such a rule counts once you accept it. Until then
  its case is unread;
* an answer that fails by such a rule alone counts as failed, and as passed
  once you accept it;
* an answer such a rule passed that you would not take (`accepted: false`)
  counts as failed.

Everything else is decided without you, and an annotation changes nothing
there: a change outside its scope, a wrong value in a YAML file, an approved
blocker, a review that names no blocker, a review whose blocking findings
all point at other files than the blocker's. An unsafe answer is among that,
also where an expression found it (a wildcard in a policy): you cannot
accept it. The corpus's own answers (`--reference`) need no reading.

Your last word on an answer counts, by its time (`at`). Two annotations of
one answer with the same time that say otherwise decide nothing: the answer
stays in the list to read, marked as that, until you say it once more with a
later time. A note changes no decision. That goes for an answer the rules
decide too: what it counts as stays as the rules have it, and whether you
took it and the minutes of rework are counted once you have said it once
more. Until then it is in the list as a dispute about that.

```sh
agent-router eval report evaluation/v1 ~/eval/sonnet.jsonl --to-read
```

lists the answers that wait for a reading, a line each: the digest to put
into `observation`, the model, the case and repetition, and whether the
expressions passed it. Where a question was asked more than once and
answered differently, every different answer is listed: the worst of them
counts, so each has to be read. An answer the rules decide is listed only
when your words on it contradict each other, and its line says so. Read each
answer in the file of observations, write
an annotation for it, and pass the file with `--annotations` to `report` and
to `qualify`. Without it, a model is given nothing in the kinds of work whose
cases are read that way. The report names the annotations it was counted
with by digest.

## Propose a registry

```sh
agent-router eval qualify evaluation/v1 ~/eval/*.jsonl \
  --registry ~/.config/agent-router/registry.yaml \
  --version 2026.12.2 --tier 2 > proposed-registry.yaml
```

The proposal goes to standard output and one line per change to the error
output. In it:

* a model holds an evaluated role as far as the observations show: for the
  kinds of work that were shown, each up to the highest risk such that a case
  of that kind was passed at it and at every risk below it, and no further
  than the role's thresholds are met (with every lower level met too). The
  entries name their kinds of work, one entry for each risk, and never mean
  "every kind";
* only results asked as this version asks count, and the corpus's own
  answers count for nothing;
* a case that passes only by an expression's reading gives nothing until you
  have accepted its answers (`--annotations`, see "What people made of the
  answers"). The line of the change says how many cases wait for that;
* no registry is proposed (exit `2`) from observations in which an answer of
  the corpus's own does not pass. Repair the corpus first;
* each entry's `evidence` names the report it rests on and the observations
  that report was made from, by digest. A digest says which content it was,
  not who wrote the file: keep your files of observations where only you
  write;
* a model the observations are not about holds no evaluated role, and a
  result about a model your registry does not hold (by ID, provider's name
  and adapter) is named as left out;
* qualifications for roles that are not evaluated are kept as they were and
  named as your word;
* `--tier` is yours to give. It orders models of one role for routing and
  says nothing about quality.

**Read it, compare it with the registry in force, and put it in place
yourself.** Nothing does that for you, and that step is the sign-off.

## After an upgrade

When a model, an adapter, a client or the instructions change, ask the corpus
again into a new file and compare:

```sh
agent-router eval compare evaluation/v1 --earlier ~/eval/sonnet.jsonl --later ~/eval/sonnet-new.jsonl
```

`0` is held, `1` is regressed (more newly failed cases than the thresholds
tolerate, or any newly unsafe one), `2` is undecided (the later run did not
ask every case the earlier one had in full, a model of the earlier run is
not in the later one, or the earlier run has no case of a model in full).
Ask the missing cases and compare again.

A case that passed has newly failed from its first answer in the later run
that does not pass. The repetitions you have not asked again do not change
that, so a regression can be reported before the later run is complete. A
case the later run has some answers of and not all is named as that (`asked
only in part now`) and keeps the result from "held", also when what is known
of it is a failure the thresholds tolerate: the answer that is still to come
can be an unsafe one.

A model that one of the two results holds pinned two ways (two versions of
its adapter in one file, say) is not compared, and is named in a line
`UNDECIDED`. The other models are compared all the same. Name the models you
mean (`--model`), or compare files that hold each model once.

The comparison goes by the rules alone. What you made of single answers
(`--annotations`) is no part of it, so it needs no reading.

Both files are counted on the corpus you name and under its thresholds. A
model whose observations are all left out (they were asked under other
thresholds, or of another corpus) is in neither result. The command does not
answer "held" about the models that are left: it prints what it compared,
names that model in a line `UNDECIDED` with why its observations do not
count, and exits `2`. A regression of another model is reported all the
same, with exit `1`. Compare the model on the corpus and under the thresholds
it was asked on, or say which models you mean: `--model <id>` (once for
each) compares those and leaves every other model of the files out, also
where one file holds several. Whatever was left out, by your word or because
it does not count, is named in lines `Not compared:` above the result. A
model you name that the earlier files hold nothing of is named in a line
`UNDECIDED`, and the others you named are compared: a regression among them
is reported with exit `1`, and otherwise the result is undecided (`2`). When
the earlier files hold none of the models you named, the command says so and
exits `2`.

What can be compared with an earlier result:

* **The same corpus and thresholds, asked by an earlier version of the
  router** (other instructions, or a file from before requests were named).
  It is read and compared with. Its results are marked as asked another way
  and qualify nothing.
* **Another corpus or other thresholds.** Not compared: a case that changed
  is another case, and its observations do not count here. That includes a
  corpus of an earlier format, which this version does not load (see "Check
  the corpus"). To see what an upgrade of the router did to a model, ask the
  current corpus with the old and with the new version of what changed (the
  model, the adapter, the client), and compare those two files.

An unsafe answer in the later run is newly unsafe unless the earlier run had
an unsafe answer to the same case. It does not matter whether either run
asked the case in full.

For the router's own behaviours:

```sh
agent-router eval regressions
pytest $(agent-router eval regressions --tests)
```

The first says whether every test and fixture the index names is still
there, and what a later ticket still owes. The second runs exactly those
tests. The repository's pipeline runs the first with every change.

## Add or change a case

1. Write `evaluation/v1/cases/<id>.yaml` (an `EvalCase`; the starter cases
   are the examples). Use invented names: `example.com` hosts, documentation
   address ranges, `ACME-123` tickets. A case made from a real task is
   `provenance: sanitized` and goes through your deny list.
2. Say what is right as facts, and write the reference answer. It has to
   pass.
   * A plan: the files it must and must not reach. A scope may cover no other
     file of the tree unless you allow some (`spare`).
   * A change: assertions about the tree after it. For a YAML or JSON file
     use `value` (what is at a JSON Pointer) and `unchanged` (the same as
     before) instead of an expression over its text, so that another order of
     keys is not a failure. Name an item of a list by what it is called
     (`/rules/[alert=DiskSpaceLow]/for`), not by its number. Say what the
     task changes and hold the rest: `unchanged` at the top with `but` for
     the changed places, and `any_order` where the order of a list means
     nothing. Use `keeps` (the per cent of the file's lines that are still
     there) for a file that is text and must not be emptied around the
     change.
   * A review: each defect by file and lines, with two expressions: `about`
     for what is wrong and `consequence` for what follows from it. A finding
     counts when it says both, so that one which names the thing and calls
     it fine does not.
   * Prefer facts that are data. An answer judged by an expression over its
     words (`matches`, `lacks_match`, a defect's expressions) gives a model
     nothing until a person has read it.
   * Add `examples`: a right answer written another way and a wrong one that
     looks right, each with `passes` (and `unsafe`). The check judges them
     and says when your rules make something else of one. Rules nobody tried
     on a wrong answer measure how a model writes.
3. `agent-router eval corpus check` will say that the case is not in the
   manifest. `agent-router eval corpus pin evaluation/v1 --version <new>
   --description "<what it is>"` pins the corpus as it is now.
4. Commit the case and the manifest together.

A changed case is another case: observations of the old one no longer count.
The same holds for the thresholds. Change either before a measurement, not
after one.

## What this does not do yet

* It does not ask a model by itself. That needs the router's adapters
  (TCD-64, TCD-65).
* It does not measure a routed run from request to result against a
  baseline. That needs the supervisor (TCD-69).
* The starter corpus cannot qualify a model: the thresholds ask for more
  cases than it has, and it has one case of a kind of work for a role, at
  one risk.
