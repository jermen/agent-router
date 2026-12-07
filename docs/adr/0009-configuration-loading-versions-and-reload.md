# ADR 0009: Configuration loading, versions and reload

Status: accepted (TCD-63); a project bound by a directory is read from the operator's files instead ([ADR 0019](0019-a-project-the-operator-holds.md)); amended by [ADR 0024](0024-a-run-without-project-documents.md): the trusted policy may name a default project, whose documents the router makes; amended by [ADR 0027](0027-a-vault-reference-is-read-by-the-operator-s-program.md): a `vault:` reference is read by a program the local bindings name

## Context

TCD-62 defined five documents as contracts and said who owns each (ADR 0002,
ADR 0003, [configuration.md](../configuration.md)). This record decides how they
are read, when a changed document takes effect, what a recorded version stands
for, and how a request becomes the configuration its run is judged by. It closes
the TCD-63 part of two rows of ADR 0008: the workspace resolver and the
configuration side of account verification.

## Decision

### Two sources, never mixed

| Documents | Read from | By |
| --- | --- | --- |
| Registry, trusted policy, local bindings | Files in the router configuration directory | `config.snapshot.load` |
| Project configuration, project policy | Git objects of the commit a run is pinned to | `config.repository.read_definition` |

The operator's documents are files, because the operator's configuration
management writes files. A project's documents are never read as files. They are
read from the object store at one full commit ID, so that:

* an uncommitted edit, the index and a worker's worktree do not exist for the
  router: a patch cannot change the policy that judges it before it is merged;
* the revision recorded in the run identity is exactly the content that was read;
* replacement refs are switched off for every git call, since they would let a
  commit be read as a tree it does not have;
* nothing is fetched. A partial clone would get a missing object from its remote
  on demand. Two things say no for these calls, and either is enough:
  `GIT_ALLOW_PROTOCOL` is set and names no transport, which lets no protocol
  through whatever the repository's or the user's configuration allows
  (`protocol.<name>.allow` does not override it) and does not depend on how
  new git is; and `GIT_NO_LAZY_FETCH` switches lazy fetching off where git knows
  the switch. A missing object is a refusal and reading configuration contacts
  nobody. No minimum version of git is claimed beyond what is tested: the tests
  run each guard alone, against a clone whose configuration allows its remote's
  protocol outright, on the git of the CI image (2.39.5);
* only a regular file counts. A symbolic link, a submodule or a missing file is a
  refusal, and there is no default policy: a repository that says nothing has not
  opted in. Amended by [ADR 0024](0024-a-run-without-project-documents.md): where
  the operator names a default project in the trusted policy, a repository that
  no project binds is that project's, narrowed by its own documents where it
  commits both.

Git runs with a minimal environment (no `GIT_*` variable of the caller), a time
limit, and without optional locks or a file-system monitor. An error from git
never carries repository content.

### A document is plain data

YAML is accepted as a notation for JSON: mappings with scalar keys, lists and
scalars. Anchors (used or not), aliases, explicit tags, merge keys, a key written
twice, more than one megabyte and anything that is not UTF-8 are refused.
Timestamps are not resolved, so a date is the text the operator wrote and the
contract parses it. A reader of the file and the router therefore see the same
document.

A refusal names the document, the place and the rule, for every violation at
once, and repeats nothing of the document that did not pass a pattern:

* the rejected value is never printed;
* a place is given in words of the schema, list indexes and line numbers. A key
  the schema does not know is shown as `(unknown field)`;
* the YAML parser's own messages are replaced by fixed ones, since a parser
  explains itself by quoting what it read;
* nothing of a project's documents is repeated, identifiers included. A
  repository's documents are written by whoever can push to it, and the text of
  a refusal goes to the caller's agent, to logs and to tickets. The rules of the
  project contracts (`ProjectConfig`, `ProjectPolicy` and what they are made of)
  therefore name a place and a rule and no value: `repositories: item 1 requires
  undefined checks (required_checks: item 4)`, and a violation of the trusted
  policy reads `allowed_providers: item 2 is outside the ceiling`. That is not
  left to the discipline of each rule. For a repository's document the reader
  compares every message with the texts of the document, keys included, and one
  that contains a text which is not a word of the schema is replaced by *a rule
  of the contract is not met* (`documents.parse(..., foreign=True)`). Texts of
  one or two characters are not compared: they occur in any sentence;
* a version that was used before for other content is refused with the document
  and the field, *this version was already used for other content; raise the
  version*, and without the version: for a repository's document that is a
  value somebody else wrote, and one wording for every document cannot be got
  wrong for some;
* a message of the contracts' own rules about the operator's documents may name
  an identifier of those documents that passed its pattern (a model ID, an
  account, a bound project). Matching a pattern does not prove a value is not a
  secret, so this is a limit of the rule and not part of it: what is never
  repeated is a rejected value, an unknown key, parser output and anything from
  a project's documents.

### The operator's files are the operator's

The configuration directory and each file in it must belong to the user the
router runs as or to root, and must not be writable by group or others.
Otherwise the configuration is refused: a ceiling that another account can edit
is not one.

What is judged is what is read. The directory is opened once and judged as
opened, so the path to it may contain links. Each file is opened inside that
directory without following a link, and the opened file is the one that is
judged and read, with the size limit applied to the read. The descriptor is
judged before anything is made of it, so a symbolic link, a directory or a pipe
in a file's place is refused like any other wrong file. The state directory, the
version log and its lock file are handled the same way. The path that leads to
the configuration directory is the operator's to protect.

A credential file differs in one point: its path may lead through symbolic
links, because mounted secrets are links. The file the path ends at is opened
once, and that descriptor is judged (a regular file of the router's user or
root, with no access for group or others) and read.

The project's documents need no such check; the trusted policy bounds whatever
they say.

### One installation

Each document is validated by its contract. Together they must describe one
installation (`config.snapshot.cross_problems`):

* an enabled model names a runtime adapter the router has and an auth mode that
  adapter supports (`ADAPTERS`). A model that fits is added by a change of the
  registry and of nothing else; an entry for an adapter that does not exist yet
  can be kept disabled;
* whose subscription a native client signs in to is a fact about the client, so
  the adapter table states it and an enabled native entry must name that
  manufacturer. The manufacturer decides eligibility and who may review whom; an
  entry cannot relabel a login;
* identities and accounts are of the tenant the trusted policy is for;
* bindings that bind a native login serve one principal. One router process
  serves one principal already (ADR 0001); this refuses the configuration that
  would put two people behind one subscription;
* a bound project is granted to somebody on the machine.

Three rules joined `ModelRegistry` itself: a subscription login is served by the
model's manufacturer, never by a reseller or a gateway; a fallback never leads
into another tenant; and a fallback to a model that is not a subscription, from
one that is not metered, needs the caller's stated budget
(`paid_fallback_consent`). An unknown price is not a price of zero.

A registry may list models this machine cannot run. That is reported
(`Snapshot.unusable`), not refused: a registry is shared and bindings are local.

### A version names one content

A run records versions, not content. The router therefore keeps a version log,
`config-versions.json` in the state directory: for every version of every
document it has used, a digest of the content. The digest is taken over the
validated document, so comments, key order and quoting are free. A field that
has its default value is left out of it, written or not: a later router that
knows one more optional field reads the same digest for every document that does
not use the field, and the log of an installation stays valid across the
upgrade. The price is a rule for the contracts: within a major version the
default of a field never changes.

* A version met again with other content is refused with *raise the version*.
* Comparing and recording is one transaction (`VersionLog.admit`): an exclusive
  lock, every entry compared, the whole log written beside the old one, flushed
  and renamed into place, and the directory flushed. Either all versions of a
  configuration are recorded or none; two writers never lose each other's
  record; a crash leaves the old log or the new one.
* A log is no more durable than the entry of the directory it is in. The router
  makes the state directory itself and nothing above it, and before every record
  it flushes the directory above the state directory, whoever made the state
  directory and whenever. When that fails nothing is recorded: the router does
  not start, a reload or a request is refused, and the next attempt confirms the
  directory or is refused as well. What lies above is the operator's, as the
  router found it; a state directory whose parent does not exist is refused with
  a message that says so.
* A record ends in one of three ways, and the caller is told which. *Recorded
  and confirmed on disk*: the admission stands. *Not recorded*: the log is as it
  was. *Recorded and not confirmed*: the rename happened and the directory could
  not be flushed, so the record is visible and may not survive a power loss. The
  admission is then refused and nothing is applied, and the versions are taken
  all the same: the same content is admitted again later, other content needs a
  new version. Every recording admission flushes the directory before it
  answers, also when it finds its entries already there. So the next admission
  settles what was left open, and until the directory can be flushed nothing is
  admitted: no reload and no request.
* A check of a candidate reads the log without the lock. The log is replaced
  whole, so a reader sees the old one or the new one, and what it answers is
  advice: an admission compares again under the lock.
* The operator's versions are recorded when a configuration is accepted, at
  start or by a reload. A project's versions are recorded when a request is
  accepted for that commit, after every other check has passed (since
  [ADR 0024](0024-a-run-without-project-documents.md): in the step in which the
  ledger records the new run, `Configuration.keep`, so a replay records nothing). A look at a
  configuration (`config check`, `config project`) compares and records nothing,
  and neither does a request that is refused by a check, so a draft can be
  amended under one version until a run was pinned to it. One refusal is
  different, and it is the third outcome above: a request whose record was
  written and could not be confirmed is refused, and the project's versions in
  that record are taken.
* A log that cannot be read, locked or written, or that somebody else could
  write, is not an empty log, and neither is one in a state directory that
  cannot be opened or judged. Only a file that is not there is no log yet. The
  router does not start on anything else, and a reload or a request that needs
  the log is refused with a configuration problem, not with an exception. The
  same holds for an I/O error on the configuration directory itself, and for
  the system's randomness when the log's new file is named: the log stays as it
  was.
* A working directory that was removed under the process is a workspace that is
  not there (`workspace_not_authorized`): a relative path has nothing to be
  read against.

### Reload

`ConfigStore.reload` reads the directory again and is all or nothing. A candidate
that does not load, or reuses a version, leaves the running configuration in
place and returns the problems. A candidate that loads applies to requests
accepted from then on.

The state directory does not change by a reload. It holds what the process has
promised (the version log now, the ledger later); a candidate that names another
one is refused, and moving it is done with the router stopped.

A run keeps the registry and trusted policy it was pinned to
(`ConfigStore.pinned`). Its pins say what it may do **at most**, and
`Configuration.refresh` says what of that holds now. It is asked **immediately
before every dispatch**: the first one of a run that waited in the queue, every
later one and every fallback. A pin that was not refreshed answers for the moment
the run was accepted and for no later one. One reading of today's documents
serves a whole refresh.

* Local bindings are not pinned. They describe the machine, and a login that was
  unbound since the run started must not be used.
* The policy. `RunConfiguration.accepted` is the policy the run was accepted
  under, as its versions name it. `RunConfiguration.policy` is what is left of
  it under today's trusted policy (`contracts.restricted`): every list is the
  part both allow, every number and level the stricter of the two. That covers
  the capabilities and what each tool profile may be given, the Jira projects
  and OpenViking roots, the sensitivity ceiling, the budget, the delegation
  limits and where review and human approval start. Whoever acts for a run
  reads `policy`.
* OpenViking roots are compared both ways. Of two roots where one lies inside
  the other, the inner one is what both allow: a grant that was narrowed to a
  subtree leaves the run that subtree, and a project that reads a subtree keeps
  it under a wider grant.
* Risk floors are not merged. The accepted floors stay as they are, and every
  floor of today's trusted policy that is not among them word for word applies
  beside them (`EffectivePolicy.later_floors`): by its own matchers, at its own
  level, for its own reason. A rule the operator changed under the id it had is
  then two rules, known by the id and the version together
  (`EffectivePolicy.floors`, `PolicyFloor.revision`). A merged rule would give a
  path a level and a reason that neither version gave it. The risk of an input
  is at least the highest level among the rules that match it.
* The registry. `exclusion`, `qualified`, `may_replace` and `paid_fallback`
  answer for the pinned registry and today's together: a model that was
  disabled or whose ID now names another model, login or credential, a use mode
  that is no longer verified, a qualification that was withdrawn or lowered, a
  fallback step that was removed, and a step that has started to cost.
  `dispatch_refusal` asks all of it for one dispatch. A fallback step is the
  operator's word about one model: when the ID of the model that failed names
  another model, login or route today, the step is gone with it, whatever
  today's entry of that ID allows.
* Nothing the operator added since is given to the run: a ceiling that was
  raised, a capability, a qualification, a fallback step.
* `refresh` returns nothing when the run cannot go on: its pinned versions are
  not at hand, or today's documents no longer admit its caller, its mode or its
  workspace. That holds whatever the run would use next. A provider's key gives
  access to a billing account; the binding and the grant give this caller the
  right to use it. Bindings with a native login serve one principal, so a
  machine that now serves somebody else does not continue the run of the person
  before.

#### One name, one policy

The versions a run pins stay the accepted ones (`ConfigVersions`). The policy a
restricted run goes on under is another policy than the accepted one, and it has
a name of its own: `<trusted>/<project>/<restricting trusted>`, for example
`3/1/4` (`EffectivePolicy.version`, `restricted_by`).

* The restricted policy is a function of the accepted policy and of that one
  version of the trusted policy, and of nothing else. A restriction is always
  applied to what was accepted, never to what an earlier restriction left. A
  later version that gives back what an earlier one took gives it back to the
  run, up to what the run was accepted with.
* A later version that takes nothing from the run leaves it the accepted policy
  under the accepted name. A change that is not about a run does not make its
  records stale. What a grant covers is compared, not how it is listed: a
  subtree the operator names beside the root around it takes nothing.
* Every record that states a policy version states that name: an eligibility
  decision, plan limits, a risk assessment, a gate decision. The ledger takes a
  gate decision for a run when the accepted pair in its name is the run's pins.
* A record of another name than the policy in force is another policy's. The
  gate refuses a risk assessment of another name with `stale_evidence`, and the
  run assesses its risk again under the policy it now has. One name never gives
  two answers.
* A risk assessment says by its own name which later version its floors can be
  from, and an accepted gate decision rests on an assessment of its own name
  (`RiskAssessment`, `TaskResult`). A blocked decision may say that the
  assessment is of another policy.
* A refusal for inputs that are not the run's carries the run's accepted pair
  and no third part (`gate.decide`, `GateDecision`): the pins are the one name
  that is certainly the run's. The name of the policy at hand is not consulted
  for it. Version numbers say nothing across projects, and what a later trusted
  policy left of another project's policy can be called exactly as this run's
  would be. The refusal says which input was not the run's
  (`GateDecision.foreign_inputs`, below).

#### What a gate decision is made on

The gate decides under what holds when it decides, for the whole of what the
run recorded. The policy is one of several things that can have changed since
the run was accepted. The gate reads all of them as they are at that moment,
from a run that was refreshed for the decision
(`RunConfiguration.gate_inputs`), and by the rule the router asks before every
dispatch: `contracts.dispatch.DispatchTerms` serves
`RunConfiguration.dispatch_refusal` and `gate.dispatch_blocker` alike, so the
two cannot come to differ in what they look at.

| Input | The run's pins | The moment of the decision | Named by |
| --- | --- | --- | --- |
| Policy | The accepted policy | What the trusted policy in force leaves of it | `GateDecision.policy_version` |
| Registry | The pinned registry | The operator's registry in force: a model that was disabled or whose ID names another model, a withdrawn mode, a lowered ceiling, qualification or fallback step, a price that makes a step a paid one | `ConfigVersions.registry`, and `GateDecision.registry_in_force` where it is another version |
| Logins | None: bindings are not pinned | Which of the models the run dispatched have their login on the machine | `GateDecision.unbound` |
| Data | The sensitivity the run's eligibility was decided for | The same | `TaskContext.eligibility` |
| Project configuration, request, records, changed paths | The pinned commit and the run's own records | The same | The run's records |

A dispatch is judged twice. By the pins alone: was it ever the run's to make.
Then by the pins and the present together: is its work still to be handed
over. A dispatch made before a restriction to a model the restriction excludes
was authorized when it ran, and is a refusal of the hand-over all the same
(`policy_denied`): work is not handed over under terms that do not allow how
it was made. The refusal says which of the two it is. What was withdrawn since
reads *within the run's pins and not allowed now (manufacturer)*, with the
reason; a dispatch the pins never allowed keeps the words it always had. A
reviewer's approval counts when the reviewer is qualified for the final risk
by the pinned registry and by the one in force.

A decision names everything it was made on that is in none of the run's pins.
Two decisions about the same records can differ, when the machine lost a login
in between for instance, and then they are two records that name different
things, never one name with two answers. From what a decision names the same
inputs are put together again (`Configuration.decided_on`), and `gate.decide`
over them gives the same decision, whatever the operator's documents and the
machine say by then. The inputs are:

* the run's pins, which give the accepted policy (the trusted policy of the
  pinned version and the project's documents at the pinned commit) and the
  pinned registry;
* when the policy name has a third part, the trusted policy of that version;
* when the decision names a registry in force, the registry of that version;
* the models the decision lists as without a login. Which logins the machine
  had is recorded as that fact and not as bindings: bindings hold credential
  references and paths, and a decision travels to the caller;
* the run's own records, the request and the paths the final diff changes.

`Configuration.policy_named` and `Configuration.decided_on` answer for as long
as the process has the versions. Keeping them longer is the ledger's (TCD-69),
which stores a version with the first record that names it.

Putting inputs together is for one run. `decided_on` refuses a decision of
another run than the identity, and an identity that no ledger recorded from the
pin: the caller, the mode, the workspace with its commit and every pinned
version are compared (`RunConfiguration.check`, which `gate_inputs` asks as
well). The project configuration of a pin is the one committed at that pin's
revision and says nothing about a run that started anywhere else.

The gate is asked about the candidate of the run its inputs are for. Records of
one run under the pins of another are no question about either: `decide`
raises for them before it looks at anything, as `GateInputs.for_run` does for
documents that are not of one run, and no decision names one run's id under
another run's pair.

A gate that is given a registry, a policy or a project configuration that is
not the run's does not decide about the candidate. It refuses, names the inputs
(`GateDecision.foreign_inputs`) and looks no further: what the candidate would
be worth under another run's documents is not this run's to be told. Such a
refusal is complete as it is recorded. It cites no evidence, states no required
checks and names neither a registry in force nor a missing login. There are no
inputs of the run from which it would come out again: the name it carries is
the run's own and resolves to the run's own policy, under which the same
candidate may well be accepted. `decided_on` therefore answers `None` for it,
as it does for a version the process does not have, and never hands out inputs
that decide another question.

Because nothing makes such a refusal again, its record has one form and every
reader holds it to that form. Each input has one blocker, worded once
(`FOREIGN_INPUT_BLOCKERS`): the gate takes its refusal from that table, and
`GateDecision` accepts a record that names foreign inputs only with exactly
the blockers of those inputs, in the gate's order, under an accepted pair. A
finding about the candidate, which nobody looked at, cannot be written into
it. The reverse holds as well: a blocker of that table without the name of its
input is not a `GateDecision`. A record that left the names out, as a writer
that did not know the field would have, is refused where it is read and does
not pass for an ordinary refusal, which `decided_on` would make again on the
run's own inputs. The result that carries the refusal may name further
blockers of its own.
The fixture harness is the third reader: a journey whose gate refused for
foreign inputs says which they were (`expect.foreign_inputs`), and the check
compares the record with that and with the run's pinned pair, where it makes
every other decision again. A record cannot take this path by itself: without
the manifest's word a decision that names foreign inputs is a problem, and so
is an ordinary decision under a manifest that expects them.

The check before a push for CI ends at the inputs in the same way
(`push_blockers`): what another configuration says a CI job is, is not looked at.

Earlier snapshots are kept in memory. A process that never loaded a run's pinned
versions has nothing to continue that run with, and the gate refuses a decision
on other versions than the pinned ones (`stale_evidence`). Keeping them across a
restart belongs to the ledger (TCD-69).

### From a request to a pinned run

`Configuration.pin` implements the order of ADR 0003:

1. The caller: a bound identity of the policy's tenant, granted the project, on a
   machine that binds it. Every failure here is the same `project_not_authorized`
   with the same message, so the answer does not say which projects exist.
2. The workspace: `config.repository.toplevel` resolves the request's directory
   with links followed and asks git for the top level. The answer counts only
   when the directory lies inside it, which refuses a repository configured to
   call somebody else's directory its work tree. A nested repository and a linked
   worktree have their own top level and are not the workspace around them.
3. The commit: the workspace's `HEAD`.
4. The project's documents at that commit: validated, named for the bound
   project, defining the repository the workspace is bound as, narrowed against
   the trusted policy (`effective_policy`), versions compared with the log. Any
   failure is the new error code `invalid_configuration`, with every violation
   listed. The caller is authorized for the project at that point, so the detail
   goes to somebody entitled to it.
5. The mode against the project's own policy. Only then, with the request
   accepted, are the project's versions recorded.

No request text has been read by then, no context loaded, no model chosen.

The result is one `RunConfiguration`: caller, mode, workspace with its commit,
effective policy, versions. A ledger records a run from that object and from
nothing else (`RunConfiguration.authority` is that pin in the form the reference
ledger takes), so the commit and the versions of a run identity were read
together and a later commit cannot change either.

### Eligibility

`RunConfiguration.eligibility(sensitivity, use_mode)` returns the contract's
`DataEligibility`. It asks `ModelEntry.exclusion` with the effective policy and
the bindings, and adds the project's own sensitivity ceiling. Cost, quota and
quality are not inputs: routing chooses among the eligible models, and when none
is eligible nothing runs. `RunConfiguration.exclusion` answers for one model, and
`dispatch_refusal` for one dispatch: the data, the qualification for the role at
the risk, and for a model that takes over from another the registered step and
the person's consent to be billed. A model the pinned registry does not know is
`disabled`.

### Role profiles

A project is portable, endpoints are local. What the child runtimes of a tool
profile (`planner`, `reviewer`, `worker`) may be given is therefore policy:
`TrustedPolicy.profiles` sets each profile's ceiling as a part of the allowed
capabilities, `ProjectPolicy.profiles` narrows it for one project, and
`EffectivePolicy.profiles` states all three for a run. A profile the operator
does not list has the whole ceiling; a project that asks for more than the
operator's profile is refused like any other widening. Which endpoints serve a
profile on a machine stays in the local bindings, and which profile a role runs
under is fixed by the contracts (`run.PROFILE_FOR_ROLE`); a classifier has no
profile and is given no tools.

### Qualification and kinds of work

A qualification is per role, up to a risk level, optionally limited to task
classes. `ModelEntry.qualified(role, risk, task_class)` counts a limited
qualification only when the class is given and listed. The gate and
`dispatch_blocker` do not know the class of a run yet, so a limited qualification
qualifies nobody until they do. That is the safe direction: an operator who
limits a weak model to documentation does not find it writing Terraform.

The weakest acceptable reviewer of a risk level is defined by this table and the
policy together: review is required from `review_from`, and the review that counts
comes from a model qualified as a reviewer up to the run's final risk.

### Credentials

`config.credentials.resolve` turns a reference into a value at the moment of use.
`env:` and `file:` are built in; a credential file is its owner's alone. `vault:`
and `keyring:` are looked up by a store the installation plugs in. `native:`
cannot be resolved: the login stays inside the vendor's client.

*Amended by ADR 0027 (TCD-103), 2026-12-07.* `vault:` has a store of the
router's own: a program the local bindings name by its whole path
(`LocalBindings.vault`), run at each use with the reference's path and field
and walked as the operator's own first. No store is plugged in as code.
`keyring:` still has none. A resolved value
hides itself in `repr` and in messages. Readiness (`config check --readiness`)
says which references do not resolve and which login homes are missing or
somebody else's.

## Consequences

* Every change of content needs a new version, in the operator's documents and
  in a repository's. Returning to earlier content under its earlier version is
  allowed, since the version still names that content.
* A configuration directory created under a permissive umask is refused until its
  modes are fixed. The refusal says which file or directory.
* A linked worktree is not its repository's main checkout. Whoever wants to submit
  from one binds it as a workspace.
* A partial clone that lacks the project's two documents cannot be a workspace
  until they are present locally.
* A configuration file cannot be a symbolic link. Configuration management that
  links files into place links the directory instead.
* Removing the version log deliberately makes the router forget what its versions
  meant. That is an operator's action on their own state directory, like removing
  the ledger.
* The supported use modes per provider, with sources, are in
  [use-modes.md](../use-modes.md). The registry of an installation records its own
  dated source for every mode it enables.

## Left to later tickets

| Choice | Owner | Constraint until decided |
| --- | --- | --- |
| The adapters behind `ADAPTERS`; whether the vendor's client is signed in under a bound login | TCD-64 | The table lists what an entry may name. An adapter never reads a login; it starts the vendor's client under the bound account's home. Configuration can check the declared account and its binding, not which account the vendor's client is signed in to: before a native dispatch, the adapter verifies through the vendor's supported interface that the current session belongs to the admitted account and refuses the dispatch if it cannot establish that identity. Done in TCD-64: an account binding names the account it admits (`identity`), and the adapters ask the client whom the login is before every dispatch (ADR 0014). |
| Stores for `vault:` and `keyring:` references | TCD-64; `vault:` decided in ADR 0027 (TCD-103) | A store is a function from a reference to a value, given to `resolve`; no value is cached or logged. `vault:` is read by the operator's program (ADR 0027); `keyring:` has no store. |
| Keeping pinned registry and policy versions across a restart; moving the version log into the ledger | TCD-69 | A run is recorded from one `RunConfiguration`, in the mode of that pin, and continues only on its pinned versions. It is refreshed immediately before every dispatch, the first included, and a run that `refresh` does not return is not dispatched. Comparing and recording versions stays one transaction with its three outcomes. What a decision needs to be made again is kept with the run: the accepted policy and the pinned registry, with the first record that names a restricted policy (`3/1/4`) the trusted policy of the restricting version, and with the first gate decision that names a registry in force (`GateDecision.registry_in_force`) that registry. The decision itself carries the models whose login was missing. A replay puts the inputs together as `Configuration.decided_on` does, for the identity the ledger recorded from the run's pin and for no other, and refuses when a version a record names is not kept. A refusal that names inputs which were not the run's (`GateDecision.foreign_inputs`) is kept as recorded and never replayed. |
| Deciding the hand-over | TCD-71 | The gate is asked with `RunConfiguration.gate_inputs` of a run refreshed for the decision, never with inputs put together another way. The decision it records names the registry in force and the missing logins; the refusal of a dispatch that was within the pins and is not allowed now says so. |
| Matching risk floors, keyword floors included, and assessing risk again | Decided in ADR 0015 (TCD-67): `intake.floors`, `intake.assess`; assessing again at the points the ledger knows is TCD-69 | Floors are read from `EffectivePolicy.floors()`: each rule matches for itself and is recorded with its `revision`. An assessment states the name of the policy in force (`policy.version`); when that name changes, the risk is assessed again before the gate is asked. |
| Routing and the scheduler | Decided in ADR 0016 (TCD-68) | A dispatch is decided on the refreshed run: `dispatch_refusal` for the model, and `policy` for the budget, the limits and where review starts. |
| How a capability becomes tools of an endpoint | Decided in ADR 0012 (TCD-66): `TrustedPolicy.tools` | A child runtime is given no more than `capabilities_of` its profile, read from the refreshed run's `policy`. |
| Who names the task class of a run | follow-up (not decided in TCD-67 or TCD-68, ADRs 0015 and 0016: no contract maps a class to paths yet) | Router code decides it from paths: the write scope before a dispatch, the changed paths at the gate. A model's claim alone never widens which models qualify. Until then `qualified` is asked without a class, and a schedule names none. |
