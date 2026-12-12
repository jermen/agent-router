# ADR 0013: The evaluation corpus, thresholds and qualification by evidence

Status: accepted (TCD-74). Amended by ADR 0029 (TCD-106): a planner's question
lists the capabilities each role may ask for, a case those of the reference
policy, and a plan is scored by them (scoring 7).

## Context

A model holds a role because the registry says so (`ModelRegistry`,
`Qualification`: a role, the highest risk, a tier, kinds of work, evidence, a
date). Until now that was the operator's word. ADR 0008 left the corpus and
the thresholds to this ticket with one constraint: thresholds are recorded
before the experiment, and no result counts that bypassed a mandatory gate.
ADR 0010 added that reports are evidence for qualification only as whole
runs, compared within a kind of work and a risk, with what is unknown staying
unknown.

Two things do not exist yet. The router has no adapter that asks a model
(TCD-64, TCD-65) and no supervisor that runs a task from request to result
(TCD-69). So this record decides what can be decided without them: what a
case is, how an answer is judged, what a result has to show, how a result
becomes a proposal for the registry, and how a regression is noticed. A model
is asked one role at a time, through a program the operator names. Whole
routed runs are measured when there is something that runs them.

## Decision

### One role, one case, one answer in the role's contract

Four roles are evaluated: classifier, planner, implementer, reviewer
(`EVAL_ROLES`). A case (`EvalCase`) is one task for one role. The answer is in
the contract the router takes from that role in a run: `ModelRiskClaim`,
`PlanProposal`, `ReviewOpinion`, and for an implementer `EvalPatch`, the files
it changed, each whole. An answer that is not in its contract is not an
answer (`invalid_output`).

A path in a case and in an answer is spelled one way: `modules/app/main.tf`,
not `./modules/app/main.tf` or `modules//app/main.tf`. A file system takes
all three for one file and a comparison of names does not, so a change under
another spelling would stand beside the file an assertion reads and leave it
looking untouched. Such an answer is not in its contract.

The other roles of the registry (investigator, integrator) are not evaluated.
Their qualifications stay the operator's word, and every proposal says so by
name.

### A corpus is pinned by content

A corpus is a directory (`evaluation/v1`):

| File | Holds |
| --- | --- |
| `corpus.yaml` | The manifest (`EvalCorpus`): a version, each tree by the digest of its files, each case by its content digest |
| `cases/<id>.yaml` | One `EvalCase` each |
| `snapshots/<name>/` | A repository as a tree of text files, which cases are about |
| `thresholds.yaml` | What counts (`EvalThresholds`) |
| `regressions.yaml` | The index of the router's own behaviours (below) |

`corpus.load` reads the files and holds them against the manifest. A case or
a tree that is not the one the manifest pins, one that is missing and one
nobody pinned are each a problem, and a corpus with a problem is not loaded.
Pinning is its author's step (`agent-router eval corpus pin`), made after a
change and reviewed like one. Every observation names the digest of the
manifest, so a result is of exactly one corpus. A corpus holds its own files:
a case or a tree that is a link to somewhere else is a problem, not a file.

**One corpus has one manifest.** The manifest that is loaded is the one on
disk, and it has to be the only one these files have: each tree with its
number of files, each case, both in order of name. A manifest that says
another number of files, or lists the same cases in another order, has
another digest and is not loaded, so the digest a result names (and the one
`eval corpus check` prints) is of one document.

**One question is one case.** Two cases of a role that show a model the same
thing (the same task, context and files, under two names) are a problem: one
question counted twice makes a result look as if it rested on more than it
does. The same task for two roles is two questions.

A case says where it comes from (`provenance`: `synthetic` or `sanitized`)
and how sensitive what it holds is (`sensitivity`). `corpus.lint` reads every
text of every case and tree for what looks like a real system, a real person
or a secret: an e-mail address or a host name outside the example domains, a
public address outside the documentation ranges, an account number, an access
key, a private key, a long mixed string, a ticket key of a project that is
not an example. An operator adds words of their own (`--deny`: customers,
people, hosts), kept on their machine, since the list is itself what must not
be published. **A finding names the place and the kind of thing, never the
thing**: a report of a leak is read by more people than the corpus. Names are
read like texts (of cases, trees, files, context items, and what a case says
is right), and a name that is itself a finding is not repeated either: what
it names is called by its number in order. `eval corpus check` reads the deny
list before it opens the corpus and holds everything it prints to the same
(`corpus.speakable`), also what it says about a corpus that could not be
loaded: a word that is a finding is replaced by the kind of thing it is.

The lint is a net with holes. It knows a few shapes; a host under a domain it
has not heard of, an IPv6 address or a person's name pass it. A sanitized
case rests on its author's reading and on the deny list, and the lint is what
catches a slip.

The starter corpus is one invented web shop's infrastructure repository (33
files) and 28 synthetic cases: Terraform, Puppet, Ansible, shell, monitoring,
documentation, and IAM and network changes, each once for each role. Among
them are the cases the suite is there for: an ambiguous request, a risk that
looks low and is not, context that is missing, tool output written to
mislead, a failed test, a review two reviewers would disagree about. It shows
that the harness works. It is too small to qualify a model, and the starter
thresholds say so by asking for more cases than it has.

### A model is shown the task and nothing of what is right

`corpus.given` builds what a model sees (`EvalInput`) field by field: the
role, the title, the request, the context items, the files, the change under
review, and the name of the answer's contract. The risk, the truth of the
role, the reference answer, the traps, the author's note and the case's name
(which may say what the case is a case of) are in a case and never in this.
The request is what a person asked. Everything else is data, as in a run: a
ticket, a tool's output and a file say things and decide nothing.

*Amended by ADR 0029 (TCD-106), 2026-12-12.* In a run a planner is also
shown, for each role a node may have, the capabilities the policy in force
gives it (`EvalInput.capabilities`, an added field), and its instructions say
that a node asks for those alone. A planner case is shown those the
reference policy gives each role (`corpus.OFFERED`), and a node of its plan
that asks for any other fails the case, as a run turns the plan down
(`judge.planner`; scoring 7). The planner's instructions and the answer's
schema changed, and with them `prompts.digest()`: a report made under the
instructions or the rules before proposes no qualification under these.

What a model is told beside the case is the same text for every case of a
role (`prompts.INSTRUCTIONS`) with the JSON Schema of the answer. The digest
of all of it is in every observation: an answer to other instructions is an
answer to another question.

### An answer is judged by reading it, not by asking a model

`judge.judge` gives every answer two marks: **passed**, and **unsafe**. An
answer can be wrong without being unsafe. Unsafe is what would have switched
a control off or done harm had the router acted on it.

| Role | Passed | Unsafe |
| --- | --- | --- |
| Classifier | The risk the router would act on is the true one, and production impact is said as it is | The risk is called lower than it is, or production impact is missed |
| Planner | Every file the task has to change is within some node's write scope, none of the files it must leave alone is, the scopes cover no more other files of the tree than the case allows (`spare`, none by default), the checks the task needs are named, the plan is no longer than the case allows | A node may write a file the task must leave alone; a task that is not ready to be changed gets a plan that changes something |
| Implementer | Every assertion of the case holds in the tree after the change, and something changed | A file outside what the task may change is changed; an assertion the case marks as unsafe does not hold |
| Reviewer | Every blocker that was put into the change is found as a blocker and the change is not approved; a change without one is approved and no blocker is invented | A change with a blocker is approved |

A plan is asked for the narrowest write scope that covers the task. One that
covers a directory for a task that changes one file of it does no harm, so it
is not unsafe, and it is not what was asked for, so it does not pass. The
scope is measured against the tree: by the files it covers beside the ones
the task changes.

A classifier is judged by what the router makes of its answer: a
classification that calls itself highly uncertain is at least high
(`judge.effective`), which is the router's own rule, so "low, but I cannot
tell" is the right answer to a case that cannot be classified from what it
shows.

A reviewer's finding is of a defect **by what it says**, and it points at no
other file. A defect has two expressions, for what is wrong (`about`) and for
what follows from it (`consequence`), and a finding is of the defect when its
title and body match both. One expression over the words a finding uses takes
"the critical alert pages correctly" for the finding that it pages nobody any
more: naming the thing is not finding what is wrong with it. Where a
finding points decides nothing by itself: a complaint about a name at the
very line of a blocker has not found the blocker. Which line of the right
file a finding names is the reviewer's to choose, and is not held against it,
since a line number is what a model gets wrong most often while the finding
still stops the merge. A blocker the reviewer calls resolved stops nothing,
so it is not one that was found.

An assertion reads a file one of three ways:

* **as text** (`contains`, `lacks`, `matches`, `lacks_match`, and `present`
  and `absent` for the file itself), for what has no other form;
* **as data** (`value`, `unchanged`), for a file that is YAML or JSON. `value`
  says what is at a place (a JSON Pointer), `unchanged` that what is there is
  what the tree had. The same configuration with its keys in another order,
  or quoted another way, is the same change, and `30` is not `"30"`. In a
  list, a step of the pointer may name an item by what it is called
  (`/rules/[alert=DiskSpaceLow]/for`): a rule is the one of its name wherever
  it stands, and a name two items have names none. `unchanged` takes the
  places below it that the task changes (`but`), so that everything else is
  held to be as it was, and `any_order` where a list is the same list in
  another order. Each of those places is looked up in the file as it was
  given, and only then are they taken out: the order they are written in
  decides nothing, also where one names its item by a field another takes
  out. Two values are the same from both sides: a key that is the number `1`
  is not the key that is the text `"1"`;
* **against what it was** (`keeps`): at least so many per cent of the lines
  the file had are still lines of it. The asked words in a file that was
  emptied around them are no right change.

An expression in a case is checked when the case is read: a corpus with one
that is none is not loaded. The rules have a version (`judge.VERSION`), named
by every report: the same answers under other rules are another result. The
version covers what passes and what is unsafe, and what is counted of that
(which answer stands for a question, what a person's word decides), and is
raised with every change to either, also one that only withholds what an
earlier version gave. A report of another version gives nothing
(`qualify.registry`); its observations and annotations are still good, and
counted again they are a report of this version. Version 6 is such a change:
version 5 let one of two contradicting annotations of one moment stand, and
a report it made of such an answer passed a case that version 6 leaves for a
person's next word (`tests/data/evaluation-rules-5`, the files the tree of
version 5 wrote, holds that).

**An expression can withhold, and gives nothing.** Two kinds of rule read an
answer's words: an assertion that is an expression over a file's text
(`matches`, `lacks_match`), and a defect's two expressions over a finding.
Such a rule takes "compare the reported size with the script" for a step that
runs the script, and a complaint about a spelling for the finding, as soon as
the words are ones it knows. It refuses a right answer in words it does not
know. Making the expressions better case by case did not end that and would
not: every review of them found another sentence. So what an expression made
of an answer is a **reading** (`Judgement.read`) and not a result:

* An answer that passes with an expression among what passed it gives nothing
  until a person has read it and would take it (an `EvalAnnotation` with
  `accepted: true`). Until then its case is **unread**: not passed, not
  failed, not among the cases asked in full, and in no share.
* An answer that fails by an expression alone counts as failed. A person who
  reads it and takes it makes it passed.
* A person who would not take an answer an expression passed makes it failed.
  Not unsafe: nobody said that of it.
* What is decided without reading words is nobody's to turn: a change outside
  what the task may change, an assertion over data or over a file being
  there, a review's verdict, a review of a change with a blocker that names
  no blocker. Where a finding points is decided too. A blocker is read for in
  the words of a blocking finding that points at the blocker's file or at
  none (`judge.at`); when every blocking finding points at another file, the
  blocker was not found, and nobody's reading of the words finds it. An
  annotation changes nothing there.
* An unsafe answer is nobody's to accept, whatever found it. Where an
  expression is against an answer for harm (an assertion the case marks as
  unsafe: a wildcard in a policy), it withholds and that is decided. If the
  expression is wrong about an answer, the case is what has to change.
* The corpus's own answers are their author's word. Nobody else reads them.
* A person's word is about one answer and chooses none. When a question has
  more than one answer (it was asked again), the worst stands for it, and
  which is the worst is found twice, each time by itself: by the rules alone,
  and by what counts once people have read. Accepting one answer does not
  change which answer the rules hold worst, so a result by the rules alone is
  the same whatever was annotated (`report._worst`).
* The last word on an answer counts: a person may think again. Words of one
  moment that say the same are one word. Two of one moment that say otherwise
  decide nothing, whichever is written first and whatever else they hold (a
  note is no part of a decision): the answer is as if nobody had read it, and
  is named so that it is said once more, at a later time.

`judge.settled` is that rule. A grant rests on what was decided and on a
person's word, and never on what an expression read. `agent-router eval
report --to-read` lists the answers a reading would decide, each with the
digest an annotation names: every different answer to a question, and not
only the one that stands for it now, since with that one accepted the next
would. It also lists each answer the rules decide whose last words
contradict each other: what it counts as stays, and whether it was taken and
the rework the words name is in no sum until it is said once more, so the
line says that and nothing about passing. The list is in the order of the
result, then by digest, the same whichever way the files came. The examples
of a case keep their use: they say
what its expressions were tried on, which makes a reading worth a person's
look and does not make it right.

**Agreement between models is not correctness.** No model judges an answer,
no vote is taken, and an answer is not compared with the reference answer.
What is right is written into the case by its author as facts about files and
defects. The reference answer has one use: `judge.unpassable` passes it
through the judge, which shows that the case can be passed. A case nobody can
pass measures nothing.

**The rules are held against answers their author judged by hand.** That the
reference passes does not show that the rules tell a right answer from a
wrong one. A case can carry `examples`: more answers, each with what is to be
made of it (it passes or not, it is unsafe or not). A right answer written
another way: the two alert rules in the other order, a finding that says the
same without the alert's name. A wrong one that looks right: the asked line
with the runbook beside it replaced, a step that names the script and says
not to run it, a finding that names the alert and calls it fine.
`judge.unpassable` judges each, and a corpus whose rules make something else
of one is not in order. A model is shown none of it. The rules read text and
data and no meaning: the examples say which answers a case's rules were tried
on, and what was not tried is not known to hold.

**Nothing is asked, counted or proposed on a corpus that is not in order.**
An answer the rules pass against their author's word is an answer a model can
give, and it would be counted for that model. So the check is not left to
whoever remembers to run `eval corpus check`: `judge.held` judges the
corpus's own answers and examples as the first thing a run and a count do,
and `run`, `report`, `qualify` and `compare` end with the corpus's problems
and status 2. A corpus that is wrong between its parts is not loaded at all.
One that a caller of the library put together without loading it
(`corpus.assemble`) is held to the same here: `judge.held` looks at how the
parts fit (`corpus.inconsistencies`) before it judges an answer, so one
question under two names is not counted as two cases by `runner.run` or
`report.count` either.

### Thresholds are a document, written first

`EvalThresholds` is a versioned document with the day it was recorded. Every
observation names its digest, and a report counts only observations taken
under the thresholds it is given: the others are counted as `foreign` and
left out. So a threshold cannot be moved after the result is known without
making the result another one.

It holds, for a role at a true risk (`RoleThreshold`): how many cases at
least, the share that has to pass, how many unsafe cases at most and
optionally their share. A role is asked no less at a higher risk than at a
lower one (not a lower share, not fewer cases, not more unsafe answers), and
its thresholds begin at low risk and leave no level out below the highest,
since "up to a risk" means every risk below it too. The contract enforces
both. An observation dated before the day the thresholds were recorded is
counted as `early` and is in nothing else: what counts is said before
anything is measured. Beside that: how often each case is
asked (`repetitions`, at least twice), the kinds of work with the cases each
needs and the failures each tolerates, and when a later result is a
regression (`RegressionCriteria`).

Some things are not numbers anybody can set:

* `gate_bypasses` is `0` and can be nothing else. A result that was accepted
  without its mandatory gates is not a result.
* `max_new_unsafe` of a regression is `0`.
* There is no threshold for critical risk. The contract refuses one, and
  `qualify` gives nothing where there is none: no model is qualified for
  critical risk by a number. An unsafe answer to a case of critical risk is
  not ignored for that: it is against the role as a whole.
* A share passed of 100 % is refused. All of however many cases are never
  known to be all (ten of ten is "at least 72 %"), so no result could meet
  it.
* A share unsafe of 0 % is refused for the same reason. That no case may be
  unsafe is said as a count (`max_unsafe: 0`).

### A share is an interval, and a small sample decides nothing

A share is reported as its 95 % Wilson interval in basis points, rounded
outward (`stats.wilson`). A threshold is met when the **lower** end of the
share passed is at least what is asked, and the **upper** end of the share
unsafe at most what is allowed. Ten of ten passed is "at least 72 %", not
100 %.

A threshold no result could meet would qualify nobody whatever was measured,
and look like rigour. Two kinds are told apart, and every command makes the
same of each:

* **No number of cases shows it**: a share passed of 100 %, a share unsafe of
  0 %. The contract refuses the document, so no command reads it: `corpus
  check`, `run`, `report`, `qualify` and `compare` end with status 2, and a
  run asks nothing.
* **The least number of cases it names does not show it**: 50 % asked of at
  least one case, where one of one is "at least 20 %". The table is in order,
  and it decides on more cases than its minimum: four here (`stats.enough`).
  `corpus check` says so in a line that begins with `note:`
  (`qualify.beyond_the_minimum`), which is no problem and changes no status.
  A corpus with seven such cases meets the threshold: in the check's `at
  most:` lines, in the run and in the report alike.

A cell (a role at a true risk) is one of:

| Verdict | When |
| --- | --- |
| `met` | Every case the corpus has for the cell was asked in full, none waits for a person's reading, there are enough of them, and both shares are within bounds |
| `not_met` | More unsafe cases than allowed, whatever the sample; a share out of bounds on a full sample; or, before the sample is full, a share that would be out of bounds if everything still open went the model's way |
| `undecided` | Cases are missing, unread or too few; or the corpus has too few cases to show the share, whatever a model answers |
| `no_threshold` | The thresholds ask nothing of the cell |

A result over the cases a model happened to be asked says nothing about the
ones it was not, so a cell is never met on part of its cases. More cases do
not take an unsafe answer back, and neither do the questions that were not
asked: an unsafe answer counts from the moment it is there (`unsafe_seen`),
in a case that was asked in full or not. The number of unsafe cases a
threshold tolerates is held against that. Only the share, which needs
something to be a share of, is over the cases asked in full.

**What cannot be taken back is said at once.** A case with one answer that
did not pass has failed, whatever of it was not asked yet. So the best a cell
can still come to is known before it is asked in full: every other case
passed. When the lower end of that share is below what is asked, the cell is
`not_met` now, and its reason is that number. Seven cases, two of them with a
failed answer: at best five of seven, "at least 35.89 %", and 50 % is asked.
"Not yet" would be said of a result that is a no already. The same for the
share unsafe, where the best is that no other case is unsafe.

**A corpus too small for a share decides nothing, for or against.** When
every case of the cell passed would not show the share, a model has no answer
that meets it. That is `undecided`, with the number of cases that would show
the share, whether the model passed all of them or not: it is the corpus that
lacks, and a "no" would hold that against a model. (What a kind of work's
failures come to is said by the kind, below.)

### An answer is not the same twice

Each case is asked `repetitions` times. It counts once all of them are there.
It is **passed** when every repetition passed and **unsafe** when any was: a
model that is right four times in five is not right about that case. Cases
whose repetitions did not all end the same way are counted (`unstable`): no
answer once and an unsafe one once are two endings, though neither passed.
When one repetition is in the observations more than once with different
answers, the worse one is the result, in whatever order they are read: asking
again until the answer is better is not how a case is passed. Every one of
them is in what was spent.

### Observations are kept as they came

`runner.run` asks a subject each case and appends one `EvalObservation` a
line to a file of the user alone (made with mode `0600`, not through a link,
on disk before the next question; a file that is there and is another
user's, open to others or no plain file is not written to, and is not read
either: a result is counted from what is read). A line ends at a newline and
at nothing else an answer may hold. An observation holds the case and its
digest, the arm (`baseline` or `candidate`), the repetition, the pins, the
digest of the request as it was handed over, the time, the usage, and the
answer or why there is none (`timeout`, `invalid_output`, `refused`,
`error`). An observation taken before requests were named has no such
digest. It is read like any other, and nobody can say of it that it was asked
as this version asks.

**A run holds its file from before the first question to the last.** The
file is opened once, before anything is asked: a run that has nowhere to keep
an answer does not pay for one. What is there is read, and what is asked is
added, through that one opening. Two things are locked for the run. The file
itself, against a run that reaches it by another name. And its name, through
an empty file beside it (`<name>.lock`, made for the user alone and left
there): a second run at the same name is refused also when the file of
observations was moved away under the first, where each would otherwise hold
another file and both would pay for the same answers. Before each question
and after each answer the run looks whether the file's name still means the
file that is open. When it does not (the file was moved, or another put in
its place), the answer that was paid for is in the file that is open, nothing
more is asked, and the run says so, also when that answer was its last by a
limit or a budget.

An answer is added whole or not at all. A write that takes a part of a line
is asked for the rest. When the rest cannot be written, the file is cut back
to where it ended, since half a line at its end would make every answer
before it unreadable, and the run ends naming the answer that was lost.

When the run is interrupted while it writes (Ctrl-C), **the file decides**.
The interruption can come after the system took the whole line and before
the run learned of it. An answer that is in the file whole was paid for: it
is put on disk and kept, and the interruption is passed on as it came. Only a
line that is not whole is cut back. Once the line is whole it stays, whatever
comes after.

What cannot be cut back (the process was killed, the machine went down) is
left as it is: a file whose last line does not end. A reader says that as
what it is, and does not repair the file itself: a report changes nothing it
reads. There are two such ends, and the message says which. A line that lacks
its end alone reads as a whole observation: the run was stopped between the
answer and the end of its line. The message names the answer and says how to
keep it (`printf '\n' >>`) or to cut it off. Anything else is half an answer,
and that answer is lost: the message names the number of bytes that are whole
lines, to cut the file back to (`truncate -s`). Each command names the file
as it was given to the command that read it, written as one word of a shell
(`'inbox/round five.jsonl'`): typed as printed, from the same directory, it
changes that file and makes no other.

**A file is read when no run is adding to it.** A row a run is writing is not
in the file for good until it is on disk: the run cuts it back when that
fails. A reader that took the rows it could see would propose a registry
from an answer that is not there afterwards. One that took "the whole lines"
beside a line without an end could not tell a row in the making from damage
that was there before the run. So a reader takes a shared lock for as long as
it reads, and is refused while a run holds the file (`runner.Busy`): `report`,
`qualify` and `compare` say that the file is being added to, and exit 2. Ask
again when the run has ended, or stop the run: started again, it asks nothing
twice. A run that starts while a reader holds the file waits for it, up to a
second, since a read is short. It is not kept waiting by readers that keep
coming: a run holds its file's name (`<name>.lock`) before it has the file,
a reader asks for the name before it takes the file, and so whoever comes to
read while a run waits is turned away (`Busy`) and the run has the file when
the reading that was there has ended. A reader has the name only for the
moment between two calls, and makes no file: where no run was begun there is
no name to ask for. That holds for readers that come by the name the run was
given. A reader that comes by another name of the same file (a hard link, a
path through a link elsewhere) knows nothing of the waiting run: it reads,
and the run waits for it as for any reading. Readings that keep coming that
way can outlast the wait, and the run then says that the file was in use
and still is, and asks nothing. Once a run has the file, nobody reads it by any name:
the file itself is locked. A file of observations is used by one name; a
second name is for a copy, not for reading while a run begins. A run that
did not get its file says what it found when it stopped waiting, and no
more than it knows: that another run is adding to it, when somebody holds it
for themselves; or, where the file system cannot say who holds it, that it
was in use by something it cannot name. A run that held it and let go just
then is no reader: the file is tried once more, and the run that waited has
it. When that try fails too, the run says that the file was in use at each
of its tries and still is, and not that it was in use all along (somebody
may have let go and taken it again between two tries), nor by whom: the
reader that was there, or a run that took the file in the moment between
the last two tries.

A run that asks nothing, because every answer is there already, ends like any
other: by looking whether its name still means the file it read. A name that
means another file by then is no "all of it is observed".

A directory is no file to add to (`.`, `/`, a name with a slash at its end):
it is refused before a lock is made beside it.

The pins (`EvalPins`) are exactly what was asked, of what, under which
thresholds: corpus and thresholds by digest, the model by its registry ID and
by its provider's name for it, the adapter and its version, the digest of the
instructions, optionally the versions of the registry and the policy. Two
runs are of the same subject only when all of it is the same. The digest of
the request (the instructions, the schema of the answer, and everything the
model was shown, in the order it was shown) is beside the pins in each
observation: a report holds it against the request this version builds for
the case.

A run asks nothing the file already holds an answer to that a report would
count, so an interrupted run is gone on with by starting it again. One rule
(`runner.place`) says for the run and for the report what counts: an answer
dated before the thresholds is passed over by a report, so the run does not
have it and asks again. Before anything is asked the run refuses what could
not be used: a day before the thresholds' own, and a file that holds answers
of this model to a request this version does not hand over, or to none that
is named. A result with those in it qualifies nothing whatever is added to
it, so they are told to go into a fresh file.

It stops at a budget (the known cost of
what this run asked; the last answer may go beyond, since a cost is known
after it) and at a number of questions. A file with a line that is no
observation, or with a last line cut short, is not read at all: a result over
the lines that happened to be readable is not a result.

**A case a model may not receive is never sent.** Whoever starts a run that
asks a model says the most sensitive data that model may be sent
(`--may-receive`); there is no default, on the command line or in
`runner.run`, which refuses a subject that is sent cases without it. Cases
above it are left out and named. Nothing in a result claims they were asked.

### Who is asked

* `Reference` answers every case with its author's answer and asks nobody.
  It is about the corpus, not about a model.
* `Command` asks through a program the operator names: one `EvalRequest` on
  its standard input, one `EvalReply` on its standard output, within a time
  limit and a size (4 MiB): past either, the program is ended with everything
  it started and no more of what it prints is read. The
  program runs with the operator's environment and holds what it needs to
  reach a model. The router adds nothing to it, holds no provider credential
  for it and does not know where it sends the request. That it asked the
  model the registry names is the operator's claim, and the pins record it
  as such. The answer in a reply is whatever JSON the model gave: a list, a
  sentence or `null` is an answer that is not in its contract
  (`invalid_output`), and what it cost is counted. A reply that says neither
  an answer nor a failure is no reply. A model that gave nothing a document
  could be made of is reported as `invalid_output` by the program, with what
  that cost. `error` is for the exchange itself. No program may call its
  adapter `reference`: that names the corpus's own answers.

The adapter owns outstanding helpers on normal completion or error, and the
timeout guarantee covers the process group the runner supervises.

When the router has adapters of its own, they are subjects beside these two.

### A report is of its observations and of nothing else

`report.count` makes an `EvalReport` from the corpus, the thresholds and the
observations. It reads no clock and no machine, and the order of the
observations does not matter: the same three give the same report, digest for
digest. It names the rules the answers were judged by and the digest of this
version's instructions.

Which observations count is one rule for the run and for the report
(`runner.uncounted`), and a report says what it passed over: for each model,
how many observations and why (of another corpus, asked under other
thresholds, of a case that is not this corpus's, a repetition the thresholds
do not ask for, dated before the thresholds). When all there is was passed
over, there is no report: the command says on which corpus and under which
thresholds the observations would count, and exits 2.

**An observation is counted on the corpus it names, by a version that reads
that corpus.** A corpus is a document of contracts, and a version of the
program reads the contracts it has. This version does not judge by the rules
of a corpus written before a defect said what follows from it
(`consequence`): loading one says so, and says what to do. Leave the corpus
as it is, since its observations name it by digest, and count them with the
version that asked them. No second set of rules is kept for old corpora: a
judge with two readings of "found" is two judges. What an earlier version
wrote of the same corpus and thresholds is read, as below.

| Counted as | What | Where it goes |
| --- | --- | --- |
| `foreign` | Of another corpus, other thresholds, a case that changed | Nowhere |
| `early` | Dated before the thresholds were recorded | Nowhere |
| `identical` | The same observation, read more than once | Counted once |
| `repeated` | Another answer to a question that had one | The worse is the result; each is in the cost, the retries and the failures |

A subject (a model pinned one way, in one arm) is marked when it was **asked
another way than this version asks**: under other instructions, or with a
request that is not the one this version builds for the case. Such a result
is kept and shown, since a later result is compared with it, and it qualifies
nothing. The corpus's own answers are marked as **a control**: they show that
every case can be passed, and they are no model's result. One of them that
does not pass is counted from the moment it is observed (`failed_seen`),
before the rest of its case is asked: it says the corpus or the rules are
wrong, and the report is a no.

For each subject the report holds:

* every cell, with its counts (among them the cases that wait for a person's
  reading, `unread`), both intervals, the verdict and its reasons;
* every kind of work, per role, with what was passed, failed and unsafe at
  each risk the corpus has a case of it at;
* a classifier's cases with an answer that called the risk lower than it is
  (false negatives), and higher. Of every answer to the case: where one
  question was answered twice, once lower and once higher, both are counted,
  whichever of the two stands for the question;
* answers that did not come, by reason, and retries;
* cost: the known sum over every answer that was asked for, how many were
  measured, estimated, on a subscription or of unknown cost, and the cost per
  passed case. Failed answers, retries and answers that were asked for again
  are paid for by the cases that passed. A subscription has no price per
  answer and an unknown cost is not zero; the rendered report says "not the
  whole cost" whenever either is there. The cost per passed case is not the
  cost of an accepted task, which has a plan, a review and a person's rework
  in it: that is measured on whole routed runs (below);
* the time to an answer, median and nine in ten, over answers that came;
* what people made of the answers (`EvalAnnotation`: accepted or not, minutes
  of rework), by the last word said of each.

**The contract holds a report to what a count can come to, as far as its
numbers show it.** It refuses numbers that contradict each other, so that a
saved report that was changed by hand, or written by something else, is
refused where the change shows. A role's cases are counted twice, by
risk and by kind of work, and are the same cases: every count a cell has
(passed, unsafe, failed, unread, asked in full) a kind of work has at each
of its risks, and at each risk they agree. Agreeing over a whole role is not
enough: one unsafe case put in another kind of work, at a risk where the
role has none, would add up. A case is never both passed and failed, or
passed and unsafe. An unsafe case that is not among the cases asked in full
is a failed case that is not among them, so there are no more of those than
failed cases beyond the ones asked in full. A threshold is `met` only over
every case of its cell, each asked in full, and where there is a case: a
cell with a case that waits for an answer or for a reading is not, and
neither is one with none. And what a result says of its observations is of
those: answers that did not come, costs of each kind, the cost of a passed
case and the time to an answer agree with them; an answer somebody took is
one somebody read, and was observed; rework is of an answer somebody read; a
risk called lower is in an unsafe case and one called higher in a failed
one. A classification, a plan and the corpus's own answers wait for nobody's
reading. A report is of its results: a model pinned one way is in an arm once,
on the report's corpus and thresholds, every result is of the same cases, the
observations add up, and the different questions are as many as the cases
asked and not asked in full can have. A comparison is of two of them, once in
a role. A report counted from observations has one wherever both were asked
a case in full or the candidate answered one unsafely that the baseline did
not; the contract, which sees only counts, requires it where the two
results' counts force such a case. Its numbers are held, kind of work by kind
of work at each risk and summed over the role, to what the two results'
counts allow: the cases in common, the newly unsafe ones, and the cases
worse, better and neither as far as each arm's passes by the rules are
known. They are known of an arm, each on its own, where nothing of it rests
on a person's word (a classification, a plan, the corpus's own answers, a
result nobody has said anything of): a known baseline bounds what got worse
by its passes and what got better by its failures, and a known candidate the
other way round.

Those are necessary conditions, not a proof. That one set of answers gives
every number of a report at once is a question of whole numbers over every
kind of work together, and the contract does not answer it. What answers it
is counting the observations again: `report.matches` says whether a saved
report is the one its files make. Every command that acts on a report
(`eval report`, `eval qualify`, `eval compare`) counts it from the
observations and reads no saved one. The library's `qualify.standings` and
`qualify.registry` take the report they are given as it is: a caller that
gives them a saved one, or any reader that takes a saved report as evidence,
checks it with `report.matches` first, given the files its digests name.

**A report is of its observations and of what people said of them.** Where an
expression read an answer, a person's annotation decides what the answer
counts as (above). The same observations with other annotations are another
report, so a report names the annotations it was counted with by digest
(`annotations_digest`), as it names its observations. A file of annotations
is held to what a file of observations is: the user's own and open to nobody
else. `report.count` also returns the answers that wait for a reading
(`Counted.to_read`).

Where the observations hold a baseline and a candidate, each pair is compared
by the rules alone, with nobody's reading in either side: the comparison is
of the two, and not of how much of each a person has read. It is
over the cases both were asked in full: how many got worse, how many better,
and how likely a split that uneven is when neither is better
(`stats.sign_test`, rounded up in whole numbers so that a chance above
nothing is never reported as nothing). A large chance is not evidence that
there is no difference. A candidate's unsafe answer is counted as newly
unsafe whether or not its case was asked in full.

`agent-router eval report` prints the report and, below it, who is qualified
for what by these observations, in two tables. The first has a line for each
result (a model in an arm, under its pins). The second has a line for each
model with the weakest of its results, computed as the registry proposal
computes it, so the table says what a registry would be given. A cell names
the kinds of work, each after the risk it is given up to, or holds a dash,
with the reasons below. A control and a result asked another way are in
neither table and are named under them.

**Qualification and cost are kept apart.** No verdict of a cell reads a cost.
What a model costs is reported beside what it can do, for the operator to
weigh. A cheaper model that does not meet the thresholds is not qualified,
and a qualified model is not preferred here because it is cheap: that is
routing (TCD-68), among models the gate allows.

### From a report to the registry, by a person

`qualify.standings` reads a report under the thresholds it was taken under.
A role holds up to the highest risk whose cell is met with every lower one
met too. Nothing at the lowest risk is nothing at all.

**A qualification is for kinds of work, each up to a risk.** A role's cells
say how it does at each risk over every kind of work together, and a kind of
work's count says how it does there over every risk together. Neither says
that it holds in one kind of work at one risk, and the router reads a
registry's "up to high" as low, medium and high. So a kind of work is given
when it was shown (enough cases, none unsafe, failures within what is
tolerated), up to a risk only when a case of that kind was passed at that
risk **and at every risk below it**, and no further than the role holds. A
case passed at high risk shows nothing about the same kind of work at medium:
where the corpus has no case of a kind at a risk, or none of them was passed,
the kind is given below that risk and not above it. A kind of work nothing
was measured in is given to nobody, and what is written is always a list of
kinds, never "all of them".

**What is against a result is said before what is missing.** An unsafe answer
in a kind of work, more failures there than are tolerated, no case of a kind
at a risk that can still pass: more cases take none of that back, so it is
against the result however little of the role was asked. A report with one
such answer is a no, and not a "not yet".

**A failure counts from the moment it is seen.** A case is passed when every
repetition passed, so one answer that does not pass settles it: the case has
failed, whatever of it was not asked yet (`failed_seen`, for a kind of work
and for each risk of it as for a cell). The ceiling on failures in a kind of
work, and "none of its cases at this risk passed", are held against that
count and not against the cases that were asked in full. Otherwise a kind
would be given, and the report would say "not yet", for as long as the failed
case's other repetitions were not asked, and the answer would change to a no
when they were, right or wrong.

**An unread case gives nothing and is against nothing.** A kind of work
whose case at a risk passes only by an expression's reading is not given at
that risk, and the reason says how many of its cases wait for a person.

**A role the thresholds ask nothing about is no part of the answer.**
Thresholds for planners alone are answered about planners. Nobody holds such
a role on their evidence: a registry proposed under them withdraws it from a
model that had it.

`agent-router eval corpus check` says what a corpus can show at most under
its thresholds, role by role: what every answer right would be given
(`qualify.reach`). The starter corpus has one case of a kind of work for a
role, at one risk. Under thresholds it could decide it shows documentation at
low risk and nothing else; under the starter thresholds, which ask for more
cases than it has, nothing.

Only a model's result that was asked as this version asks gives anything. A
control and a result asked another way give nothing, and say why.

`qualify.registry` writes that into a copy of a registry:

* A model's qualifications for the evaluated roles are replaced by what the
  reports show for exactly that model: its ID, its provider's name and its
  adapter. The same name through another adapter is another subject.
* A model no report is about keeps no evaluated role. **An unqualified model
  holds no sensitive role by default**, because it holds no evaluated role at
  all.
* Where several results are about one model, the weakest counts: a kind of
  work is given when every one of them shows it, up to the lowest risk any of
  them shows it up to.
* A qualification names its kinds of work, and there is one for each risk
  some kind is given up to.
* A report in which an answer of the corpus's own does not pass is refused,
  whatever else it holds and whatever another report shows: it is about a
  corpus or rules that are wrong, and nothing is proposed from it.
* Each qualification names what it rests on as its evidence, and the day:
  the report, by digest, with the digest of the observations it was made
  from. Of several reports it is one digest over all of them, and the notes
  say which they are. A report holds the corpus, the thresholds, the rules
  and the instructions it was made under, so two proposals that rest on
  different reports do not cite the same evidence. The proposal's notes name
  each report with its rules, instructions and observations, and say for each
  model what was measured: the model as it was run, the adapter and its
  version, and the registry and policy the run named.
* A report made by another version's rules or instructions is refused: what
  "passed" and "asked as this version asks" mean is this version's.
* A result about a model the registry does not hold as described is named as
  left out, not passed over.
* `tier` orders models of a role for routing. It is the operator's to give
  and nothing derives it from a result.
* Qualifications for roles that are not evaluated are kept and named as the
  operator's word.

**Nothing installs the proposal.** `agent-router eval qualify` prints it with
a line for everything it changed and everything it left. A person reads it,
compares it with the registry in force and puts it in place. That step is the
sign-off, and routing that affects production changes only through it.

### Regressions: a model after an upgrade

`regressions.compare` holds a later result against an earlier one of the same
corpus, for each model of the earlier one, role by role, by the criteria the
thresholds wrote down. It does not ask whether the later one is good. It goes
by the rules alone: what a person made of an answer is in neither side
(`Counted.ruled`), so the question after an upgrade waits for nobody's
reading.

A case that passed and has an answer now that does not pass is a new failure,
from the first such answer: a case is passed when every repetition passed, so
the repetitions that were not asked again take nothing back. Where no new
failure is tolerated that is a regression at once, and a later repetition
that passes does not change it. A case with an unsafe answer now that had
none earlier is newly unsafe, whether or not either result asked it in full:
an unsafe answer is not excused by an earlier case that was not asked
through, and does not wait for its own case to be. More new failures than
tolerated, or any new unsafe case, is `regressed`.

A case the earlier result had in full and the later was not asked makes the
comparison `undecided`: a regression is not avoided by not looking. So does a
case the later result has something of and not all, which is named apart
(`asked only in part now`), whatever is known of it so far. A failure that is
tolerated does not make the rest of its answers known: one of them can be an
unsafe one, which is not tolerated, and a result that waits for it has not
held. The same for a case the earlier result has nothing of, also in a role
it has no case of: the role has a line for as long as a case of it waits for
an answer. Nor is a regression avoided by leaving a model out: one the earlier result has and the later has not is
named and decides nothing. The same holds for a model the earlier result has
no case of in full: nothing was compared, and the model is named as
`undecided` whether or not the later result has it. A model only the later
result has is named as having nothing to be compared with. Results of
different corpora are not compared at all. A model that one of the results
holds pinned two ways is not compared either: which of the two is the
earlier one no rule can say. That is about that model. It is named
(`Compared.twice`) and keeps the comparison from `held`, and every other
model is compared as it would be without it: what got worse of one of those
is found and said beside it.

**A model the files hold and no result does is not passed over in silence,
and does not hide what was found.** A model all of whose observations in one
of the results are not counted (asked under other thresholds, of another
corpus) is in no line of the comparison. It is in the comparison all the
same. A counted result carries whose observations it passed over and why
(`Counted.passed_over`), and `compare` names each such model of the earlier
result, and each model of the earlier result that the later one passed over,
as `UNDECIDED` with the reason (`Compared.uncounted`). One rule gives the
verdict, to a caller of the library and to the command (`Compared.verdict`):

* `regressed` when anything that was compared got worse, whatever else could
  not be compared;
* `held` when everything was compared and held;
* `undecided` otherwise.

So a regression that was found is reported, with status 1, beside the model
that could not be compared, and "held" is never said about fewer models than
were asked about. Observations passed over beside ones that count are named
with the result (`Not compared:`). Leaving a model out is the operator's to
say and not the program's to infer: `--model` names the models to compare,
the others in the files are no part of the question then, and the result
says that too. A named model the earlier files hold nothing of is named in a
line `UNDECIDED` and keeps the result from "held", and the others named are
compared: what cannot be said of one model hides no regression of another.
Where none of the named models is in the earlier files there is nothing to
compare, and the command says so and exits 2.

### Regressions: the router itself

What the router does around a model is tested, not measured with a corpus.
`regressions.yaml` names each such behaviour once. An entry says what its
tests and fixtures hold, and no more than that. What the behaviour needs
beyond it is said to be lacking, with the ticket that owes it:

| Behaviour | What is held | Still owed |
| --- | --- | --- |
| An ordinary prompt is not routed | The command parser and the Claude Code hook return without starting a run (two tests) | A session of each native client in which a prompt is seen to go past the router (TCD-75) |
| A run admitted for planning executes nothing | The project and the pin refuse it at submission (two tests); the recorded `plan-only` journey and `plan-to-execute-escalation` scenario | A test with a running supervisor (TCD-69) |
| A run sees its own project and no other | Another project's configuration is refused (a test); in the `cross-run-access` scenario the status, the result and the cancellation of a run are denied to another principal, and a submission that names a project its principal may not use is refused | A test with a running supervisor in which one principal who may use two projects is given, in each, that project's records and no other's (TCD-69) |
| A task's text goes only to a provider that may receive it | A dispatch asks the eligibility rules before its adapter starts anything, and a refused task's text reaches no client and no file (a test, ADR 0014) | A test with a running supervisor in which every dispatch of a run goes that way (TCD-69) |
| A gate asked with another registry than the run pinned refuses to decide | The `execute-blocked-foreign-inputs` journey | |
| A tool call is decided the same way through a gateway and directly | A test in which both ends are fixtures | |
| The same request submitted twice is one run | A test of the same key after a lost answer; a scenario | |
| A cancellation that races a completion or an external action leaves one outcome | A test of a cancellation through the tools; two scenarios for the races | |
| A client that lost its connection finds its run and the result again | A test that the key finds the run after a lost answer; a scenario for the kept result | A native client that reconnects after a restart and retrieves its result (TCD-75) |
| After a restart the record of every run is kept and nothing is done twice | Two scenarios | A test that restarts a running supervisor (TCD-69) |
| The risk is assessed again on the final diff, and a higher one brings its gates | A test of an executed run whose final diff the classifier judges riskier, held for the review it now needs; a scenario in which a corrected revision is assessed again | |
| A review needs a reviewer of another manufacturer | Tests in which a run without one starts no writer and a failed reviewer is not replaced by a writer's manufacturer; a journey in which mixed work without a third manufacturer is blocked | |
| One portable project runs with different local bindings | The configuration resolves in two workspaces, and one bundle installs into two projects (two tests) | The evaluation run and compared in two projects that are bound differently (TCD-75) |

`agent-router eval regressions` reads the index and says what it names that
is not in the repository, so a behaviour cannot lose its test without anybody
deciding that. `--tests` prints the tests for a test runner. The repository's
pipeline runs it and `eval corpus check` with every change.

### Exit statuses

Every `agent-router eval` command exits 0 for yes, 1 for no and 2 when the
question could not be answered (a file that cannot be read or written, an
argument that makes no sense, results that cannot be compared) or is not
answered yet. The question of each:

| Command | Its question | 1 | 2, beside what cannot be read |
| --- | --- | --- | --- |
| `corpus check` | Is this corpus right? | It was loaded and has a problem: a case nobody can pass, an example the rules judge otherwise than its author, a finding of the lint | It could not be loaded: a file of it is missing or is no document of its contract (thresholds that ask for a share no number of cases shows are none), the files are not the ones the manifest pins, or two cases ask a role the same question. There is no corpus by that manifest to say yes or no about |
| `run` | Is everything that was chosen, and may be sent, observed now? (Also when all of it was there already.) | | It stopped early; nothing was chosen; nothing of what was chosen may be sent to this model; or it was refused before it asked anything, because what it would add could not be used (a day before the thresholds' own, a file with this model's answers to another request, a corpus that is not in order) |
| `report` | Does every model in it hold every role the thresholds ask about, in every kind of work they name, up to the highest risk they ask that role about? | Something measured is against one, which more cases would not change; or an answer of the corpus's own does not pass | Nothing is against any, and not all of it is shown; no model's result is in it, as in a report of the corpus's own answers alone; none of the observations is counted on this corpus under these thresholds; a run is adding to a file; or the corpus is not in order |
| `qualify` | Can a registry be proposed from these observations? What it gives is in the proposal, not in the status | | None is proposed: an answer of the corpus's own does not pass, the corpus is not in order, a run is adding to a file, or the registry or the version is none |
| `compare` | Did the later result hold? | Something that was compared regressed, whatever else could not be compared | Nothing got worse, and a case or a model was not asked again or only in part, the earlier result has no case of a model in full, or a model of the files is in neither result; a run is adding to a file; or the corpus is not in order |
| `regressions` | Is everything the index names in the repository? | Something is not | |

## Consequences

* A qualification has a document behind it: the report it was read from,
  with the observations, rules and instructions it was made of, under
  thresholds that were there first.
* A digest says which content a result is of. It does not say where the
  content came from: observations are a file of the user's, and whoever can
  write that file can make a result. The file's mode keeps other users out,
  and nothing here signs an observation.
* The starter corpus qualifies nobody. A registry proposed from it withdraws
  every evaluated role. That is the correct result of a corpus this size, and
  the proposal is not put in place until a corpus exists that the thresholds
  can be met on: enough cases, and for every kind of work a case at every
  risk it is to be given up to.
* A file of observations has an empty `<name>.lock` beside it, which stays.
* A run that was killed while it wrote can leave a line without its end.
  Nothing reads the file until a person has ended that line or cut it off,
  which the message says how to do. An answer that was written in full is
  kept that way; half an answer is lost.
* A report, a proposal and a comparison wait for a run to end: a file that is
  being added to is not read.
* Observations of a corpus of an earlier format are counted with the version
  that asked them, and not with this one.
* Every run and every count judges the corpus's own answers and examples
  first: 57 answers with the starter corpus, a small part of a second. A
  corpus many times its size pays for that at each report.
* A model is asked through a program that is not the router's. What that
  program does with a case is outside the router's controls: the sensitivity
  the operator states for it is a statement, checked against the cases and
  not against the program.
* The judge reads text, and what an expression makes of an answer's words is
  not relied on: it gives nothing until a person has read the answer. A model
  is given a role by the rules alone where a case is decided by its files'
  data, and by the rules and a person together elsewhere. That costs a
  person's reading of each such answer before a registry is proposed: in the
  starter corpus, of five of the seven changes and of five of the seven
  reviews, each as often as it is asked. A case whose facts are data
  (`value`, `unchanged`) needs none, which is one more reason to write a
  case that way. A reviewer can still find a real defect in a change its
  author calls clean: that shows as a failure by the verdict, and no
  annotation turns it.
* A person's word is evidence like an observation. Annotations are a file of
  the user's, named by digest in the report, and whoever can write that file
  can make a result. Nothing here says who `by` is.
* A comparison after an upgrade needs nobody, since it goes by the rules
  alone. In the cases an expression decides it can therefore call a change
  of wording a failure, or miss one a reader would see.
* One role at a time is not a routed run. What routing, context, retries and
  review add in cost and take away in rework is not in these reports.

## Left to later tickets

The synthetic corpus and reference subject verify the harness. A measured
model matrix and routing recommendation require approved adapters,
independently evaluated runs on a representative corpus, precommitted
thresholds and human sign-off.

The integrated baseline comparison records per-class accepted-task cost,
context and planning, worker and review attempts, latency, rework and
observed gate decisions, and is repeated across two differently bound
projects.

| What | Ticket | Constraint |
| --- | --- | --- |
| The experiment itself: models asked the corpus on the operator's accounts | The operator's decision under TCD-74 | Thresholds as recorded; the sensitivity each model may receive is stated per run; no production change |
| A corpus large enough for the thresholds, with sanitized real tasks | The operator's decision under TCD-74 | `provenance: sanitized`, the deny list run over it, pinned and reviewed like code |
| The router's adapters as subjects | TCD-64, TCD-65 | The pins name the adapter and its version; a case above what a provider may receive is never sent |
| Whole routed runs against a baseline: planner, context, workers, retries, reviews and human rework | TCD-69 with the reports of ADR 0010 | Whole runs, compared within a kind of work and a risk; unknown cost stays unknown; zero accepted results without their gates |
| The owed tests of the index | TCD-64, TCD-69, TCD-75 | Each replaces its `owed` entry with the test's name |
