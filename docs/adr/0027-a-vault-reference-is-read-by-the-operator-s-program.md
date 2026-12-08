# ADR 0027: A `vault:` reference is read by a program of the operator's

Status: accepted (TCD-103). Amends ADR 0009 (`vault:` references have a store
of the router's own: a program the local bindings name) and ADR 0026 (an
endpoint the supervisor reads is bound with a reference the supervisor can
resolve, not one of a front end's environment). Amended by ADR 0028
(TCD-102): every stdio endpoint's standard error is dropped, not only a
credentialed one's.

## Context

A credential reference `vault:path#key` was accepted in the configuration,
but no installation could resolve it. `config.credentials.resolve` took
`vault:` and `keyring:` only from a store the installation plugged in
(ADR 0009), and nothing plugged one in. Only `env:` and `file:` worked.

The person's OpenViking key is in Vault, and the router could not use it
without a copy on disk. `env:` does not help either: the supervisor is
started on demand by whichever front end calls first (ADR 0017), so its
environment is that front end's, not the operator's.

The person's machine already has a program that reads one field of a Vault
secret: it logs in to Vault by itself and prints the field.

## Decision

### A program, not a Vault client

The local bindings name a program by its whole path. The router runs it for
each use of a `vault:` reference, with the reference's path and field, and
its standard output is the value:

```yaml
vault:
  program: /home/alice/bin/vault-field
  timeout_seconds: 10   # optional, 1 to 60; 10 when left out
```

(`LocalBindings.vault`, `valid/LocalBindings/laptop-own-sources.yaml`.)

* **Vault's login stays outside the router.** The program finds its own
  AppRole or token, in its own files. The router holds no Vault address, no
  role ID, no secret ID and no token, and reads none of them.
* **A rotation applies from the next use.** Nothing is cached: the value
  Vault holds when a credential is used is the value used.
* **Vault's audit log shows each read**, under the program's login.
* **One way for any store.** A program can read Vault's KV version 1 or 2,
  a namespace, or another store with a command-line client. The router
  knows none of them.

Rejected:

* **A Vault client in the router** (address, AppRole login, KV version 2).
  Its login is itself a credential: a secret ID would be referred to by
  `env:` or `file:`, which is the copy on disk this was to avoid, or the
  router would keep a token and renew it. It would also hold Vault's API,
  its versions and its namespaces in the router's code.
* **A store a deployment plugs in as a Python function** (ADR 0009 until
  now). That is code in the router's process, which no operator writes.

### Only the operator names it

`vault` is a field of `LocalBindings`, the machine's own document, which is
never committed and never sent to a model. No project document can name a
program, and no request can.

### Which program is run

The program is named by a canonical absolute path and is never looked up on
a `PATH`. It is held to the walk of the operator's own places at each use,
before it is started (`config.repository.walk_program`):

* It is walked from the root one name at a time, and **no name on the way
  is a link**: the bindings name the file itself.
* **Every directory on the way belongs to the router's user or root and no
  other account may write to it.** A sticky directory (`/tmp`) counts as no
  other account's, because nobody can replace a name in it that is not
  theirs. With `private_groups` (the operator's word, ADR 0024) a directory
  that only a group of the router's user's alone may write to counts as
  that user's. That is the rule the walk to a workspace follows. The
  difference is that a directory on the way may be in a repository.
* **The program is a regular file of the router's user or root that no
  other account may write**, by the same rule.
* **It has one name.** A file with another (a hard link, a link count above
  one) is not run: no check of a workspace by its path could find that
  name, in a checkout, in the repository its commits go to, or made after a
  run was admitted.
* **No workspace is, holds or lies in it, by any name.** The program is
  one of the router's own places (`config.resolve._places`), as a
  credential file is: a run would otherwise edit the program that reads the
  router's credentials, with the router's login to its store. This holds
  for a workspace a project binds by its path as well (`_bound`): neither
  the checkout nor the repository its commits go to may hold it. A
  directory snapshot of the default project holds no file that is the
  program by another name either (by device and inode).

The program is then started by that path. Nobody else can change it, or the
directories on the way to it, between the walk and the start.

### How it is run

* **Arguments:** `<program> <path> <field>`, as two arguments. There is no
  shell, and nothing is put into a string.
* **Environment:** `PATH` is the router's fixed one (`/usr/local/bin:/usr/bin:/bin`).
  `HOME`, `USER` and `LOGNAME` are the router's user's home and name from
  the account database, not from the environment: the supervisor has the
  environment of whichever front end started it, and a `HOME` of that
  front end's would send the program to look for its login somewhere else.
  A user the account database does not list, or lists without an absolute
  home, has its `vault:` references refused, and the program is not run.
  `LANG` is `C.UTF-8`. Nothing else is given: not the environment
  of the front end that started the supervisor, no `VAULT_*` variable of it,
  no proxy, and nothing of a run. A program that needs an address, a proxy
  or a login finds it in its own files, under its home.
* **Standard input** is `/dev/null`. **Standard error** is read and
  dropped, because it may hold anything, the value included. **The working
  directory** is `/`.
* **Everything it starts ends with it.** The program runs under the
  runtimes' supervisor (`runtime.process`, ADR 0014): a process between the
  router and the program that is a child subreaper, so every process the
  program starts comes to it, whatever session or process group it made
  for itself. When the program has ended, or is ended, the supervisor ends
  all of them and says whether any is left. The supervisor first sets
  `SIGCHLD` back to its default: a router started with it ignored would
  otherwise lose the program's status, and take a failure for status 0. It
  waits on the router's word with `poll`, so a router that holds a thousand
  files by then still starts it.
* **Bounds:**
  * The program has `timeout_seconds` to finish, counted from the start
    of its supervisor: starting the supervisor (a Python interpreter, some
    tens of milliseconds) is counted, so a supervisor slow to start leaves
    the program less, and the refusal says the time is counted from there.
    Then it is killed with everything it started. The walk and the account
    lookup come before and are not counted.
  * Ending it takes some more time, usually well under a second, and at
    most about 25 s: the supervisor's sweep (5 s), the router's patience
    with the supervisor (10 s, then it is killed, and 5 s), and its reap
    (5 s, then killed, and 5 s). A supervisor not reaped by then is left to
    a thread of its own, or, when no thread can be started, to the next run,
    which reaps it once it has ended; its pipes are closed either way.
    Nothing of how the program ended is taken for known: the reading is
    refused. The caller is never held without a deadline.
  * It may print at most 16 KiB, the limit of a credential file. Beyond
    that it is killed too.
* **The value** is what the program printed, without one trailing line end
  (`\n`). The program must exit by itself with status 0, and nothing it
  started may be left. What it printed must be UTF-8 text of one line, with
  no control character and no line or paragraph separator (U+2028,
  U+2029), and not empty.

A failure says which way the reading failed (`CredentialError`), and never
the output:

* there is no program, or a link, another account or another account's
  write is on its way, or it has another name;
* it is not a regular file;
* it could not be started, or its supervisor refused to start it;
* it did not finish in time, or exited with a status or a signal;
* how it ended, or whether all it started has ended, is not known (its
  supervisor said nothing, or was not reaped in time), or something it
  started could not be ended;
* it printed nothing, too much, something that is not UTF-8 text, or more
  than one line.

The message names no reference, because some of these messages reach a
model (a dispatch's error). The surface that reports it names the reference
to the operator:

* readiness names where in the documents the reference is;
* `tools check` and `tools draft` name the endpoint;
* the supervisor's log names the endpoint and its reference.

### The reference

`vault:<path>#<field>`:

* **The path** is one or more names joined by single `/`, with no `/` at
  either end. Each name begins with a letter, a digit or `_`, followed by
  letters, digits and `_ . @ : -`.
* **The field** is one such name.

So neither part can begin with `-` and be read as an option, and neither
holds a line break, a space or a `#`. **A reference without `#field` is
refused.** The field is not guessed: a secret holds several, and a default
would read whichever one has the default's name.

The form is checked when the reference is used, and so by readiness, not
when the document is loaded. The contract accepted `vault:` references
before and still accepts them (contracts stay additive, ADR 0008). A
malformed reference is a credential that is not read, as an unset variable
is.

### When it is run

At every use, never when the configuration is loaded or reloaded, and never
from a cache. The value is held for the one decision or call it was read
for, and is not written to the ledger, the audit, a log, a message, an error
or a child's environment.

For an endpoint bound through the router (ADR 0026), a use is one decision
of a run's broker. A decision reads the bindings once and the credential of
every bound endpoint once (`Admission.look`), because the check that no two
endpoints are opened by the same value needs them all. Every credential of
one decision is read with the bindings its endpoints came from: a reload in
between is the next decision's, whole (`Tools.of_state`). So the program
runs once for each of these, for each `vault:` reference it may read:

* a listing the child's client asks for;
* a call of a tool.

A dispatch whose child asks for no tool reads no credential.

**No connection carries a credential beyond the use it was read for.** A
call opens its own connection and closes it when the call ends
(`endpoint.use`). An inventory is read through a connection of its own. An
inventory is kept for a few minutes, by a mark of the value it was read with
(ADR 0012): a rotated value has another mark, and the endpoint is asked
again.

The program blocks the decision it reads for, at most for its timeout and
the time its end takes (above). It blocks nothing else: each session of a dispatch's desk has its own thread
(ADR 0026). With the person's helper, each use is a Vault login and a read,
some hundreds of milliseconds. A helper that keeps its own Vault token, and
not the value, makes that cheaper. That is the program's business.

### Where it is run

In the supervisor, for its runs' desks (`Admission.look`), and in the front
ends that read endpoints' credentials:

* `config check --readiness`;
* `tools check` and `tools list`, which ask every bound endpoint;
* `tools draft`, which asks one.

Each runs it the same way, so readiness says what the supervisor will find.
It is never run in a child's box.

### Who is given the value

Nobody but the endpoint it is for. A `vault:` value goes into one place:
the `Authorization` header of the router's own HTTP connection to an
endpoint reached through the router (ADR 0026). Every other use would give
it to another program on this machine, and is refused without running the
program (`GIVEN_AWAY`):

* **A model's API key** is given to the model's client, in its environment
  (ADR 0014). A `vault:` key is refused at a dispatch, by `runtime check`
  and by readiness.
* **An endpoint started on standard input** is given its credential in its
  process's environment, and **an endpoint handed to a client whole** is
  given it in the client's configuration (ADR 0012). Either with a `vault:`
  credential is not used (`surface.misbound`), and its credential is not
  read (`vault_held_back`), so it holds up no other endpoint. Readiness,
  `tools check` and `tools draft` say so.
* **An identity's credential** is a caller's, not an endpoint's: the router
  sends it nowhere. A `vault:` one is read by nothing, and readiness says
  so.

`env:` and `file:` keep every use they had.

**Before it is sent**, a credential is held to what a header can carry:
visible ASCII, with no space (`endpoint._headers`). The HTTP library that
refuses another value says the whole value in its error, and its debug log
writes that down: the value is judged first, and nothing is made with it.

**What comes back** is a model's to read. An answer to a call that holds
the credential the endpoint was called with (as it is, as JSON writes it,
or as Python shows it), in what the server sent or in the text that would
be handed on, is withheld: the call is recorded as unavailable, with no
digest of the answer (`Broker`). What the server sent is its answer
without the fields the SDK fills in by its defaults, whose names are no
server's words. The text handed on is checked as it is handed on: a read
of one Jira issue hands on the issue the router writes again from the
answer, and that text is checked too. An endpoint whose listing holds it (a tool's name,
description or schema, or the name the server gives itself) is not used
(`inventory.read`), and nothing of that listing is kept. A value a server
changes before it says it (encoded, cut in two) is not found: the server
is one of the person's own sources (ADR 0026).

**What is logged** while a connection is open is held to the same: the
MCP SDK logs what a server sends before the router reads it (each SSE
message at debug level, a Streamable HTTP session's ID at info level).
Every handler of Python's logging writes through `logging.Handler.handle`,
whoever made it and whenever, so that is where the router holds a record to
the credentials of the connections open at that moment (`endpoint._Unsaid`):
as the handler would write it (its format, with any field a caller added)
and as it is (its message, its arguments, every attribute). A record that
holds one is written as a record that says it was withheld, with its time,
level and logger, and its added fields empty, so the event is not lost; if
even that would hold it, nothing is written. A connection that ends, or
whose start failed, holds its value no longer, and one still open holds
its own. A record of another thread that happens to hold a value of an open
connection is withheld too, for as long as that connection is open.

The sinks this covers are those of Python's logging: the supervisor's log
(its handler writes to standard error, which is that log), a front end's
standard error, and any handler a library adds. A handler class that
replaces `handle` itself (none of the standard library's but `NullHandler`,
which writes nothing), a `print` or a warning is not a record and is not
held to this; none of the libraries the router asks an endpoint with writes
a server's data that way. **An endpoint started on standard input with a
credential** has its standard error sent to `/dev/null`: it would otherwise
go straight to the router's own, the supervisor's log, with whatever the
server says there of its credential. One without a credential writes there
as before.

*Amended by ADR 0028 (TCD-102), 2026-12-07.* Every stdio endpoint, with a
credential or without one, has its standard error sent to `/dev/null`: what a
server says there of what it was asked and answered (the person's issues and
documents) would otherwise reach the supervisor's log past every check of a
log record. What the router says of an endpoint (that it failed, how long it
took) is its own log record, and is kept.

These hold for every scheme, not only `vault:`.

### Readiness

`config check --readiness` resolves every reference of these, as before:

* an enabled model's key;
* an endpoint's credential;
* an identity's credential.

A `vault:` reference is read by running the program only for an endpoint
reached through the router over HTTP that a run would use. The credential
of an endpoint that is not used (`surface.misbound`: a plain connection to
another machine, a group endpoint of a gateway) is not read, by readiness,
by `tools check` and `tools draft`, or by a desk's admission, whatever its
scheme: readiness reports it at its place, with the reason. A reference that does not resolve is a
problem at its place in the documents, with the way it failed and without
the value. A credential of an endpoint reached over HTTP that a header
cannot carry is a problem too, as the connection would find it, and without
a connection. Any other `vault:` reference (a model's key, an endpoint
started on standard input or handed to a client whole, an identity's) is a
problem at its place, and the program is not run for it.

### `keyring:`

`keyring:` stays unresolved. A program per scheme would need a reference
form, arguments and a contract of its own, and no machine of the person's
uses a keyring. A `keyring:` reference is refused as before: the
installation has no store for it.

## Consequences

* The person's OpenViking key is bound as
  `vault:kv/data/<path>#api_key`, beside the `vault` binding of their helper.
  This is a live change after the merge.
* Each use of a `vault:` credential costs two processes (the supervisor
  and the program) and the program's round trip to its store.
* A model's key, and the credential of an endpoint started on standard
  input or handed to a client whole, cannot be a `vault:` reference. They
  stay `env:` or `file:`.
* A failing program leaves the endpoint unused for that decision, as a
  missing credential file does (ADR 0012). The supervisor's log says which
  endpoint, which reference and why.
* An endpoint the supervisor reads with an `env:` reference is read from
  the environment of whichever front end started the supervisor. The
  examples bind OpenViking's key with `vault:` (ADR 0026, amended).
* What the program does with its own login is outside the router. Its
  files are protected only by their modes, as every file of the person's
  home is. The router does not hide them from a client's own sandbox
  (threat model T81).

## What was checked

* Stand-in programs only, in temporary directories. Each failure listed
  above is refused with its reason and without the output.
* What the program leaves running, also in a session of its own and also
  when it succeeds, is ended. With `SIGCHLD` ignored by the router, a
  program that failed is still refused.
* The program gets the account database's home, whatever `HOME` the
  launcher had.
* A stand-in program resolves the credential of a through-router endpoint.
  A call through the broker carries `Authorization: Bearer <value>` to a
  stand-in MCP server.
* A marker value appears in no ledger row, audit record, log line, progress
  message, error, file of the state directory, or child's environment or
  files. A stand-in that echoes it in an answer or a listing has it
  withheld. A value a header cannot carry is refused with debug logging on,
  and is not in the log.
* A model's `vault:` key, a `vault:` credential of an endpoint started on
  standard input or handed whole, and an identity's, are refused and the
  program is not run.
* A program with a hard link, in a checkout or in the repository its
  commits go to, made after the run was admitted, is not run.
* With debug logging on, no record of two connections open at once, over
  either HTTP transport, holds either credential. An answer of a Jira read
  that holds it only once the router writes the issue again is withheld; a
  credential equal to a field name the SDK fills in is not taken for an
  echo.
* A supervisor handed descriptors above 1023 starts its program; one not
  reaped in time does not hold its caller, and the reading is refused.
* `config check --readiness` reports a failing `vault:` reference, and an
  endpoint's value no header can carry. Neither it, `tools draft` nor a
  desk runs the program for an endpoint that is not used (a plain
  connection to another machine).
* A connection whose start failed or was interrupted holds its value no
  longer. A logger with a handler of its own made while a connection is
  open, and a field only a handler's format writes, write the record as
  withheld. A stdio endpoint with a credential has `/dev/null` as its
  standard error.
* A supervisor with no thread to reap it is reaped by the next run, and the
  run's pipes are closed.
* Nothing was run against Vault, OpenViking or the person's gateway, and the
  person's helper was not run.
