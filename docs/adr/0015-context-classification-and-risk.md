# ADR 0015: Context, classification and the risk of a run

Status: accepted (TCD-67). Amended by ADR 0028 (TCD-102): the supervisor
reads the context with readers the local bindings name; a Jira reader is one
site, and a key is read on the one that reads its project; every issue the
request names is held to the grant as the one it names; the default search
is OpenViking's `find`.

## Context

A run starts from a request: the person's words, a Jira issue, or both. Before
anything is planned the router has to know what the task is about and how
risky it is, and both answers are made from text that nobody vouches for: an
issue, its comments, a runbook, a file. ADR 0005 makes a model's view of the
risk a claim and the effective risk the policy's; ADR 0008 leaves the
classifier, its prompt and the floor matchers to this ticket; ADR 0009 says
how floors are read and when an assessment is stale; ADR 0012 says that the
router's own reads go through the broker under the project's grant.

What has to hold:

* nothing of another tenant, another project or above the run's sensitivity
  reaches a model, whatever a ticket says, and nothing a ticket says decides
  who reads it;
* a cheap model may say how risky a task is only where it may see the task;
* no model lowers a risk: a missing or damaged answer, an injection that
  declares a task harmless, a one-line change of a destructive resource, all
  end at least as high as policy demands;
* hard and risky are told apart: a long task can be harmless, a one-line one
  critical.

## Decision

### The context is read by the router, through the broker, under the grant

`intake.context.assemble` puts a run's `TaskContext` together, for a pin, the
identity a ledger recorded from it and the request that identity was made
for; `context.bound` refuses the three, and later a context, when they are not
of one run (caller, mode, project, workspace and commit, versions,
fingerprint, run and tenant). `classify`, `assess` and `reassess` ask the same
first, as the gate does of its own inputs. Every read is a call of the
router's own profile through the broker of TCD-66, so each is held to the
project's grant, refused or recorded there. The names of the tools and of the
arguments the grant is held to are a `Readers` value (`jira__getJiraIssue`
with `issueIdOrKey`, `openviking__search` with `target_uri`,
`openviking__read` with `uri`, as a GridCTL gateway names them). Before the
first call each reader must be classified by a tool rule in force as a read
whose scope is of the source's kind and names that very argument, and fixed
arguments may not name the key; otherwise the context is refused
(`invalid_configuration`). Jira is read through one endpoint
(`Readers.jira_endpoint`, or the only one the router is bound to; the broker
is told to use no other, `Broker.call(endpoint=)`): two endpoints could serve
the same tool for two sites, and one key would then name two issues. It is
chosen at the first Jira read, so a task that reads no Jira does not depend
on it; with no endpoint, or more than one and none named, the context is
refused.

*Amended by ADR 0028 (TCD-102), 2026-12-07.* The readers are named in the
local bindings (`LocalBindings.context`) and checked against the trusted
policy's rules when the configuration is loaded. A Jira reader is one site
(`JiraSite`): its tool, its endpoint, its fixed arguments and the Jira
projects it reads. A key is read on the site that lists its project, or else
on the one that reads every other, and never on another; the issues an issue
links to are read on its site. Every issue the request names, as its key or
in its words, is held as "The issue" below says: a project not granted
(whatever the sources hold, a project below their ceiling included), one no
site reads, or the broker's refusal refuses the request, with the broker's
reason. The first of them is the request's issue, read with its
comments and links; the others the words name are requirements of their
own, as "What the person names" says. An answer for another key that the
project was granted is `unavailable` under any grant. The request's words
that are its keys alone ask no more than a key. The issue's summary is
searched with only while its project is granted, checked at each search.
What intake read is shown under the documents in force once it was read,
and a question is handed over only under the terms it was shown under. OpenViking is searched
with its `find` (`openviking__find`): its `search` is marked by its server as
changing something, and is never offered.

* **The request.** The person's words are the first item, `requirement`, and
  must fit the token budget, or the request is refused (`invalid_request`).
  The item names the words it was made from by their digest
  (`source.revision`), and its text must be what `contracts.redaction.redact`
  makes of them: a review must cover the words as they were shown, made safe,
  and they are bound to the request (`TaskContext.requirements`; the journey
  check holds a context to the same relation, and an older item that names no
  words to showing the words themselves).
* **The issue.** The issue the request names must be one of the project's
  Jira projects (`source_allowed`), or the request is refused
  (`project_not_authorized`) before anything is asked. The broker's refusal
  (not granted, out of scope, unclassified) refuses it too. An answer for
  another key than the one asked (a moved issue) is out of scope. Only a JSON
  object that names this very key, has a fields object and says something
  the issue asks (a summary or a description that holds a word: the
  punctuation and layout an editor leaves ask nothing) is the issue; any
  other answer (an empty object, a key with empty fields, an empty list, a
  server's sentence) is `unavailable`, and
  one the broker cut short is `truncated`: a server's words never stand in for
  the issue. Fields of another shape are left out. The issue is a
  `requirement` item; its comments, without who wrote them, a `reference`; a
  page of comments that holds fewer than it says there are is `truncated`.
* **What the person names.** Issue keys in the person's words, as they were
  made safe, are part of what is asked: each is read under the grant as a
  `requirement`, and one that is not in the context makes it incomplete. A key
  inside what was taken out of the words is neither read nor said to be
  missing.
* **What it links to.** The issues of the issue's own link fields (parent,
  links, subtasks) are read as references, each held to the grant before it is
  asked; another project's is left out as `not_authorized` and never asked
  for. Nothing of another issue is in the text of the issue that names it,
  and nothing of that issue in the linked one's: each is an item of its own
  source alone, and how two issues are related (which would be the words of
  both) is said by neither. A project withdrawn later takes all that was read
  from it, in the body and the title of a question. Keys or addresses that the
  issue's text (its description, its comments) names are not read: what a
  ticket says is data. Its summary helps to search the granted roots (below);
  nothing it names is followed.
* **Documents.** OpenViking is searched under the roots the project names,
  with the person's words as they were made safe and the redacted summary of
  the issue when the issue was kept; nothing is sent to a search before it
  was redacted. A result is a record: a structured answer's `uri` fields, or
  the address a line starts with. A revision a result states is not recorded:
  the document is read after the search and may have changed between the two;
  what was shown is named by its digest. An
  address inside what a record says (a link in an abstract) is not a result.
  A found address is held to the roots before it is read. One under `/skills/`
  is a `skill` item. A search or document cut short is `truncated`, and a
  document is then not shown in part.
* **Bounds.** At most `links` other issues, `searches` searches and
  `resources` documents are read (8, 4 and 4); the rest is left out as
  `read_limit`, and no search is made when no document may be read. Every
  item is cut out of the budget of the project (`context.token_budget`),
  counted as its bytes in UTF-8: a byte-level tokenizer gives every token at
  least one byte, so the count is a bound for any text (an average is not: a
  run of letters and digits that alternate is a token a character). What does
  not fit is left out, with its source, as `token_budget`. A text read twice
  is kept once (`duplicate`).
* **Labels.** What the granted Jira projects and OpenViking roots hold is
  the operator's word: `ProjectGrant.source_sensitivity` in the trusted
  policy, or the tenant's ceiling when the grant says nothing
  (`EffectivePolicy.source_sensitivity`; a later trusted policy can raise it
  for a running run, never lower it). The project's own ceiling, which its
  repository sets, narrows what the project may read and never what the data
  is: a project whose ceiling is below that word reads nothing from those
  sources (`ineligible_data`; already read, it is withheld from every
  question), and its requests are as incomplete as their sources are. The
  rule is part of what a source is allowed (`source_allowed`), so the broker
  asks it again at every read under the terms of that moment, and a journey
  is checked by it. Every
  item is `untrusted`, of the run's tenant, and labelled at the project's
  ceiling, which is then never below what the sources hold. Eligibility is
  decided from that label by policy alone, before any model sees anything
  (`RunConfiguration.eligibility`).
* **Redaction.** What looks like a credential is taken out of every item
  before it is kept (`contracts.redaction`, which the gate uses too: private
  keys, provider key shapes, JWTs,
  authorization headers to the end of their value or to the quote it was
  opened with, named secrets whatever
  their name begins with, passwords in URLs) and counted.
* **What is missing.** A source that could not be read is left out as
  `unavailable`. When the issue the request names, or one its words name, is
  not in the context, or is no longer granted under the policy in force, the
  context is incomplete and the risk is at least high. When nothing says what
  to do (only an issue was asked for, and it is not there), the request is
  refused (`not_found`).
* **A plan or a diff.** Before a classifier is shown one, `context.admit`
  makes it an item like any other: redacted, labelled at the ceiling,
  counted against what the context left of its budget, and named by the run
  and the digest of its bytes (`context.subject_uri`). One that does not fit
  is refused as such (`NotAdmitted`): it is not shown, in part or whole, and
  nothing else is classified in its place. A plan or a diff may repeat what it
  was made from: once anything of the context is withheld under the run as it
  is then (a grant withdrawn), it is shown to no classifier, which is no claim.

### A classifier is a model that may see the task and was qualified to judge it

`intake.classify` asks for a `ModelRiskClaim`. The models asked are those the
context is eligible for and the registry qualifies as `classifier`, the
cheapest known first (a subscription costs nothing per run, a metered price is
input plus output per million tokens, an unknown price last, the registry's
order otherwise). Right before each question the dispatch rule is asked of the
run as it was refreshed for it (`RunConfiguration.dispatch_refusal`): may the
model have the data, is it a classifier. At most two are asked, and the second
only as a fallback of the first after it gave no claim: along an edge both
registries name, and, where the step may bill, with the budget the request
stated as consent. The first may take a while: before the second, the run is
refreshed again (`refresh`, `Configuration.refresh`), and the rule and the
question are made under the run as it is then; without a refresh no second
model is asked. `Ask` is told the model it takes over from, so the dispatch
holds it to the same rule (TCD-69). Amended by ADR 0021: the caller's
manufacturer's models go first, each priced at the upper estimate of its
question's dispatch under both registries, ranked again before every model; a
model the run saw run out or cannot launch is not asked, and one the
question was not sent to after all (`classify.UNSENT`) is no try.

A model is shown what the evaluation of ADR 0013 measured: the same
instructions and answer schema (`evaluation.prompts`), the person's words as
the request and everything read as context pieces of their kind, without the
items whose source the policy in force no longer grants. What the request
names and the context lacks is said, in the router's words. A text longer
than one piece is shown whole, in pieces, never cut. The text a question shows
is at most the context's budget and `ROUTER_TEXT` (8 KiB: the title, a
pointer to a long request, the list of what is missing), and the question as
a model is handed it (`EvalRequest.canonical_json`, the form the evaluation
hands a program) is at most that and `FIXED_TEXT` (32 KiB: the instructions,
the schema and the framing) in bytes: escaping and per-piece framing are
counted, not assumed. A question past either bound is asked of nobody. A
classifier's word on a plan or a diff (`classify.judge`) is a `Judged`: the
run, the admitted item that names the bytes, and the claim or none. The answer
is asked for as one JSON document and nothing else; the executor takes the one
JSON object out of an answer that wraps it in a fence or in prose
(`executor.answer_document`) and reads it as a claim of the model asked.
Anything else, or a model that cannot be asked, is no claim. Which model gave
it is the router's word: the claim names the model that was asked, whatever
the answer calls it. A model may call itself by its provider's name (Sonnet
5.5 did, on a diff, in the first live run), and an answer that did is not a
lesser one. The evaluation reads an answer strictly, as it is, and still holds
a program to `you` (docs/evaluation.md), which it measures. No claim from any
model is a missing claim.

### Floors are matched by router code

`intake.floors` matches the policy's floors (`EffectivePolicy.floors()`, each
with its `revision`; the operator's are `trusted`) by paths, as the gate
matches them (`glob_matches`), and by keywords without regard to case. A
keyword that starts with a word character starts a word where it matches and
may end inside one: `destroy` matches "Destroyed", not "indestructible";
`aws_iam_` matches `aws_iam_role`. A request has no changed paths yet: what its
words name that reads as a path is matched as one, and a floor on a file
without an extension (`Makefile`, `**/Dockerfile`) is met where the words name
the file. A plan's write scopes meet a floor whose paths they overlap: some
path could match both, decided towards yes (`floors.overlaps`: both read as
the gate reads them, `./ci/*.yml` as `ci/*.yml`; compared segment by segment,
from the back past a `**`; two wildcard segments meet unless what they say
literally at their start or end disagrees). A diff's paths are read as Git
writes them (`assess._changed`): `diff --git`, `---`/`+++` outside a hunk (a
name with a space ends in a tab, one with what must be escaped is quoted),
`rename` and `copy` lines; lines inside a hunk are content. The prefix Git
puts before a path (`a/`, the mnemonic `i/` or `w/`, one of the caller's, or
none) cannot be told from it, so each name is read with and without its first
segment; the diffs the router makes (TCD-69) are to use Git's default
prefixes. A part of a diff
whose paths cannot be read meets every path floor. What a model says it saw
matches nothing.

### The effective risk is the policy's

`intake.assess.assess` decides the risk of a request: the highest of the
claim, every floor its requirement items meet, and **high** when there is no
claim, the claim is highly uncertain (and its own level when that is higher),
the context is incomplete, or the claim
itself says the task touches production, cannot be undone, has a wide blast
radius or holds data more sensitive than the context was labelled. A claim is
believed when it raises the risk, never when it lowers one. Complexity is the
claim's, `complex` without one, and never moves the risk. The controls (an
independent review, a person's approval) are the policy's for the level
(`EffectivePolicy.controls`), as the gate reads them. The subject is the
request's fingerprint.

`intake.assess.reassess` assesses a run again on a plan or a diff: floors
matched by what the subject itself says it touches (a diff's changed paths, a
plan's write scopes by overlap), more paths the caller read, and all of its
text; the floors met before kept while the policy in force still has them;
**high** when the subject removes or replaces a resource (change actions with
`delete`, or the count its evidence gives); never below the risk decided
before. It is made under the policy in force and names it, so it asks again
what `assess` asked of the request: the floors the requirement items meet,
and **high** when the context no longer holds what the request asks for. When
a classifier was asked about the subject (`judged`, which must be about this
run and these very bytes, and must have shown what `admit` makes of them),
its claim counts and no claim is a missing claim
(high). When none was asked, the
earlier claim stands and the assessment names the subject it was a claim about
(`RiskAssessment.claim_subject`). Its subject is the digest of the bytes, as
an artifact is named. `stale` says that an assessment was made under another policy than
the one in force; the run is then assessed again before anything is decided
by its risk (ADR 0009).

## Consequences

* An injection in a ticket can make a claim say "low"; the floors, the
  missing-claim rule and the claim's own flags still decide, and what a ticket
  names in its text is not read.
* Context labelled at the ceiling keeps cheap models out of work they could
  have seen if the sources were labelled one by one. Labels per source are a
  later refinement of the grant, not of this code. A project that narrows its
  ceiling below what its grant says the sources hold reads none of them, and
  its requests that need them are high.
* A floor that matches too much asks for a review nobody needed; one that
  matches too little lets a risk through. The keyword rule above errs towards
  the first.
* The quality of a classifier is measured by the corpus of ADR 0013, with the
  same prompt; a model without that evidence is not asked.

## Left to later tickets

| What | Ticket | Until then |
| --- | --- | --- |
| Who asks the classifier (the dispatch of a model as a classifier, its budget hold and record) | TCD-69 | `classify` takes the question as a function (`Ask`) and decides nothing about how it is sent. |
| The task class of a run from its write scope | follow-up (ADR 0016) | `qualified` is asked without a class. |
| Assessing again when the policy in force changes, at the points the ledger knows | TCD-69 | `stale` says when; `reassess` and `assess` do it. |
| A grant per Jira site, and labels per source | follow-up | One endpoint serves every Jira read of a run, and one label (`source_sensitivity`) covers all of a project's sources. |
| Ambiguity as its own answer of a classifier, apart from its uncertainty | follow-up, with the corpus (ADR 0013) | A requirement that cannot be read is incompleteness (high); an ambiguous one is the claim's uncertainty. |
