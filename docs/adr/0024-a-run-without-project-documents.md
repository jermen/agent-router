# ADR 0024: A run without project documents

Status: accepted (TCD-89). Amended by ADR 0023 (TCD-88): no branch is handed
over, the store's included; until TCD-93 writes into the directory, a
directory run's result is its patch and the patch's file, and nothing is
begun to write. Amended by TCD-96 (2026-12-06): where the operator says so
(`LocalBindings.private_groups`), a directory on the way that its group may
write to is the router's user's when nobody else is in the group
([A group of the person's own](#a-group-of-the-persons-own)).

## Context

A request names a project, the project must be bound to the workspace on this
machine, and its documents come from the repository's commit or from the
operator's directory ([ADR 0003](0003-identity-authority-and-policy-precedence.md),
[ADR 0009](0009-configuration-loading-versions-and-reload.md),
[ADR 0019](0019-a-project-the-operator-holds.md)). A repository that says
nothing has not opted in, and a directory in no repository is never a
workspace. ADR 0019 let the operator opt in every repository below a directory,
but a person still needs a binding before `autoroute` works anywhere new.

TCD-89 asks for the router to work on any task without `.agent-router/`,
without a binding and without an operator project. The defaults are every
model the operator's registry allows, no required checks, and the review rule
of TCD-87. A project's documents, when there are any, only narrow these:
allowed models, required checks, context sources, budget and the review by
risk. A directory in no repository is admitted too: text answers everywhere,
edits only in one step. How a run's result reaches the person is TCD-88's.

## Decision

### The operator names a default project

The trusted policy may name one of its grants as `default_project`
(`fixtures/v1/valid/TrustedPolicy/acme-with-default.yaml`). It is an explicit
opt-in and there is no built-in default: without the key nothing changes, and
an upgrade widens nothing. A name that is no grant does not validate
(`fixtures/v1/invalid/TrustedPolicy/default-names-no-grant.json`).

The grant is the whole of what the default gives:

* its `principals` are who may route under it, as for any project;
* its `jira_projects` and `openviking_roots` are the run's context sources, and
  its `source_sensitivity` labels them (ADR 0015);
* the trusted policy is the run's policy as it is: every manufacturer and
  provider it allows, its sensitivity ceiling, budget, limits, risk floors and
  approval rule. Every model of the registry that this allows is eligible, as
  for a project that narrows nothing.

The default project has no documents. The router makes them from the trusted
policy (`config.resolve.default_definition`): a project with one repository,
`workspace`, no checks and the grant's context sources, and a policy that
narrows nothing and sets only `review_from` (below). Both have the version
`default`. They are a function of the trusted policy alone, whose version the
run pins, so nothing of them is written to the version log, and a queued run is
restored by making them again from the trusted policy it was accepted under.
The default project may not be bound to a workspace (a cross-check of the
bindings): a binding would give its name documents of a repository or of the
operator's, and the version `default` two contents.

### A request may name no project

`TaskRequest.project` may be left out
(`fixtures/v1/valid/TaskRequest/execute-text-no-project.json`). The hook leaves
it out when no `.agent-router/project.yaml` lies at or above the working
directory's real path ([clients.md](../clients.md)). The router then chooses:

1. the project that binds the workspace, by the same rule as when it is named
   (ADR 0019's `_bound`). More than one is refused
   (`workspace_not_authorized`): the person names the project;
2. otherwise the default project, when the trusted policy names one and grants
   it to the caller;
3. otherwise `project_not_authorized`, saying that the directory is in no
   project set up for routing and the default project is not available.

Naming the default project selects it too. A request that names a project this
installation does not grant to anybody is routed under the default only in a
checkout whose own documents name that project (below): the hook names the
project it finds in `.agent-router/project.yaml`. Anywhere else it is refused
as before. A request that names any other project is decided as before. The
caller is judged against the operator's
documents before anything of the directory is looked at: a named project must
be granted to the caller and the mode allowed, and a request that names none is
looked at only for a caller some project is granted to here
(`_eligible`). A workspace a project binds stays that project's for a caller
the project is not granted to: it is refused, not taken by the default.

The ledger selects, for a request that names no project, the one grant the pin
gave it (`ReferenceLedger._grant`). A request repeated with its idempotency key
is answered with the earlier run only while it selects the run's project and
workspace today: a grant taken away or a workspace bound to another project
since is `project_not_authorized`, as ADR 0004 asks of a replay.

### Where the default applies

One rule decides it for the pin, the restore and every refresh
(`config.resolve._defaulted`). The default never replaces a project:

* a checkout that a project binds by its path is that project's: it is
  selected when no project is named, and refused when the default is named. A
  repository that lies in such a checkout is refused too;
* a checkout whose commits are kept in the repository of a checkout bound by
  its path is refused, wherever it lies: a linked worktree of a bound checkout,
  or the main checkout of a bound worktree. Its run's branch would be handed to
  the bound project's repository;
* nothing that is, lies in or holds a directory a project is bound by, as a
  path or `under`, is the default's, and no checkout whose repository is kept
  in or below an `under` directory. A directory around a binding would take the
  operator's documents and the bound checkouts' files with it;
* a directory in no repository that is, holds or lies in the repository of a
  checkout bound by its path is refused: a bound checkout may keep its git
  directory apart from its work tree;
* a checkout that commits anything at `.agent-router/project.yaml` or
  `.agent-router/policy.yaml` at the commit the run starts from is the
  default's under those documents, which narrow it (below). A directory or a
  link at either name is documents that cannot be read, never none.
  Uncommitted documents are not the commit's and change nothing;
* a checkout without documents, and a directory, are the repository
  `workspace`; the request may name no other.

Nothing that is, holds or lies in one of the router's own places is a workspace
of the default: the configuration directory, the state directory, every
account's home, every endpoint's working directory, every file a credential is
read from (`file:` in the bindings and the registry), and the directory of the
router's sockets and the hook's notes (`~/.local/state/agent-router/run`). Each
is taken as the kernel reaches it, links first and then each `..` from where
they led (never shortened by its text), together with every link on the way,
where that link lies: a snapshot keeps a link as a link. Nothing of these is
read to decide it: the paths alone. A place that cannot be resolved refuses
every default run. A credential file has no path in a hard link to it: a
snapshot that meets one of them, by device and inode, is refused
(`config.directory.pin`), and so is a snapshot during which a credential file
was replaced (its identities are taken again after the read).

Every child the supervisor starts in its sandbox, Claude Code and the router's
checks, is shown the machine's system read-only (`/usr`, `/etc`, ...,
`runtime.sandbox.exposed`) and the places it is given (its working directory,
its private directory, its home, a program or certificate). A place of the
router's own it would see in either, a token under `/etc/agent-router` for
instance, is hidden from it: `/dev/null`, which the box lets no child open, or
an empty directory in its place
(`Sandbox.hidden`, `Sandbox.masks`, `Configuration.hidden`), whatever the
workspace. The masks are laid after the places are bound, so that no bind
uncovers one; a hidden directory of the system that a place given lies in is
hidden before, and the place bound over it. What the child is given, and what
lies in its own home (its login), stays as given. A file of the router's own
with a second name (a hard link) is not masked but refused: no child is
started, since the other name may be anywhere it sees. Codex runs in its own
boundary (ADR 0014), which this does not change.

### A checkout's own documents narrow the default

The ticket's rule is that a project's documents, when present, only narrow. A
checkout that no project binds and that commits both documents is routed under
the default's grant, narrowed by them (`Configuration._own_terms`):

1. They narrow the default's terms and never widen them: they go through
   `effective_policy` as any project's documents do, against the default's
   grant, and a widening is refused. Their versions are recorded in the version
   log as usual, and a queued run is restored only from a commit whose
   documents are the recorded content. Any checkout may write any version, so
   under the one default grant a version is named by its content too:
   `<version>+<20 hex digits of the document's digest>` (`resolve._named`), in
   the pin, the identity and every record that names the policy. The policy's
   is the digest of both documents (`resolve._both`): what a policy allows
   depends on the configuration beside it (its context sources). Two
   checkouts whose documents say the same project and version are two policies
   to the budget's guard, to the gate and to the assessment's. They are kept apart from any project
   of the operator's, under `<default project>/<project>:<file>`
   (`resolve._history`): a project of that name the operator binds later is
   held to nothing of them. They are recorded only for a run that is made, in
   the step that records it (`Configuration.keep`): a replay, a refusal and a
   preview record nothing. A step that fails after them leaves an entry that
   names its own content and holds nobody to anything.
   The run is the default project's: its records, budget and grant are the
   default's. The project the documents name is kept with the pin and the run
   (`RunConfiguration.documents_of`, `RunIdentity.documents_of`, an optional
   field of contract version 1), so a request that names it selects the run
   (`RunIdentity.selected_by`). The version `default` is the default's own terms
   and is refused in them.
2. Documents that name a project this installation grants on its own, other
   than the default, are refused (`workspace_not_authorized`), and the person
   is told to bind the checkout to that project. That grant's terms are the
   checkout's: its principals, sources and sensitivity may be narrower than the
   default's, and routing the checkout under the default would give a run
   wider terms than the operator gave that project. Binding it is one line of
   the bindings. A grant made since stops the run at the next refresh and
   refuses its restore. Documents that name the default project, or a project
   this installation does not know, are applied under the default's grant.
3. Documents that cannot be read or do not validate are refused
   (`invalid_configuration`), never passed over: one document without the
   other, one that does not parse, two that name different projects, or a
   directory or link at either name. They define the one repository the
   checkout is: of several, which one a checkout is only a binding says. The
   request's word would choose the checks required of it.

Their checks are run by the trusted runner as a bound project's are: they come
from the commit, which the caller could run themselves, in a sandbox that hides
the router's own files (above).

A request that names a project this installation does not know is answered as
one naming any project not available to the caller (`project_not_authorized`),
whatever else is wrong (a mode not allowed, documents that cannot be read, a
workspace that is not the default's), until the checkout's own documents are
shown to name it. A name granted to somebody else and a name nobody has get the
same answer. From there on, the errors are about the caller's own project.

### What grants a directory with no binding

Nothing about the directory grants anything. The default grant of the trusted
policy is the authority, and the directory is only where the run starts from.
The reason: the supervisor serves one local principal. Its socket admits only
the router's own user (ADR 0017), so the caller can already read and change
every file the router's user can. Routing a task in a directory gives the caller
nothing they do not have, except what the router holds that a session does not:
the model accounts, the gateway's credentials and the router's own
configuration and state. Those are the places the default refuses.

The answer, attacked:

* *A run reads files that should not go to a model.* It can only go to the
  models the trusted policy allows for its ceiling, and only when the operator
  named a default project. A repository with stricter terms commits them or is
  bound; nothing below the bound places is the default's. What remains is
  every other directory of the router's user: the operator who sets
  `default_project` accepts that.
* *A run changes the router's configuration to widen its own terms.* The
  configuration and state directories, and every directory that holds them,
  are refused. A writer writes only in its own worktree, and the hand-over only
  a branch in the repository recorded at the pin (ADR 0017).
* *A repository with narrower documents is routed under the wider default by
  naming no project.* Its documents narrow the default; documents of a project
  granted here on its own are refused; a bound checkout is its project's.
* *A run reads the router's secrets.* Every file a credential is read from, as
  the kernel reaches it and by every link on the way, and the directory of the
  router's sockets and the hook's notes are among the router's places; nothing
  that holds one is a workspace, and no snapshot holds a credential file under
  another name. One that lies in the system every sandbox shows is hidden from
  every child. The usage database is in the state directory.
* *Two checkouts write the same project and version.* The versions a default
  run is held to name the content too, so the budget's guard and the gate tell
  the two policies apart.
* *A checkout takes the versions of a project the operator binds later.* Its
  versions are kept apart, under the default project, and only for runs made.
* *A request chooses which repository of a checkout's documents it is, and so
  its checks.* Documents of more than one repository are refused unbound.
* *The answer tells which project names exist.* A name nobody has is answered
  as a name granted to somebody else, until the checkout's documents name it.
* *A worktree publishes into a bound project's repository.* A checkout whose
  commits are kept in a bound checkout's repository is refused, wherever it
  lies.
* *A directory around a binding takes the operator's files.* A directory or
  checkout that holds a bound place is refused.
* *A caller learns about a directory, or makes git run on it, without being
  granted anything.* The caller is judged first; git runs only for a caller who
  may route somewhere.
* *A replay is answered after the operator moved the workspace.* The earlier
  run is the answer only while the request selects its project and workspace
  today, and leads where it led: the repository its commits went to (the
  ledger's `REPOSITORY_NOTE`, the store or the checkout's git directory) must
  be today's, or the answer is `project_not_authorized`
  (`SqliteLedger.submit`). A request whose key names a run
  (`SqliteLedger.names`) is authorized as it is now, the directory is not read
  again (`pin(capture=False)`), and the run is the answer whatever the
  directory holds now; a new request is held to the bounds. A pin of that kind
  makes no run of any workspace (`Configuration.keep`): if the run the key
  named is not there when the request is recorded, the task is submitted again.
* *The grant changes between the pin and the record.* The supervisor reads the
  documents once for a request, before the pin; the ledger records it under
  that pin's grant. A change after is a change after the run was made: the
  executor refreshes the run before every dispatch.
* *A refused request gives a project's versions their meaning.* No pin
  records: a bound project's versions are compared at the pin and recorded,
  with the operator's documents kept, only in the step that records a run
  (`Configuration.keep`), as a checkout's own are.
* *The directory is swapped between the check and the read.* It is opened from
  the root one name at a time without following a link, and git is given the
  directory that was opened (`/proc/self/fd/<n>`). The run never reads it again:
  it works on the snapshot.
* *Somebody else can write to the directory.* Every directory on the way must
  be owned by the router's user or root and be writable by no other account
  unless sticky, as for the operator's documents (ADR 0019). Amended by TCD-96
  (2026-12-06): a directory of the router's user that its group may write to is
  taken when the group is the router's user's alone, as a home made with umask
  002 and a group of the user's own has it
  ([A group of the person's own](#a-group-of-the-persons-own)); before, every
  such directory was refused.
* *The directory is in a repository git does not report.* A `.git` of any kind
  on the way, including one git cannot use, refuses it; that git does not
  answer is no showing that there is none. A work tree attached from elsewhere
  (`GIT_DIR`) is not found, as git's own discovery does not find it: it is read
  as a directory and nothing of it is written.
* *The directory is too large, or grows while it is read.* More than 5,000
  names or 50 MiB of files is refused before git lists any of it, and again
  while it is read: git's list is counted as it comes, every name and every
  directory above one, and stopped past the bound; the router reads every file
  itself, counting what it reads, and gives git only that. A file that grows
  or names that arrive between the passes count against the same bounds.
* *Part of the directory cannot be read.* A directory git cannot open refuses
  the snapshot: what is left out is left out by the person's ignore rules,
  never by an error.
* *A repository below the directory is read as files.* A directory that is the
  top of a work tree or a git directory itself, by whatever name (a bare
  repository, the router's store, a preview's), is left out in every pass.
* *The store is replaced between the pin and the step that keeps the
  snapshot.* The store is used through a descriptor of the directory it was
  found as; another one under its name, a copy too, is refused, and no run is
  made.
* *The person's git configuration runs a program.* The snapshot's git reads no
  global or system configuration, no hooks, no attributes file and no excludes
  file of the person's; a `.gitattributes` in the directory may name a filter,
  but none is defined. A `.gitignore` in it is honoured: what it ignores is not
  in the snapshot and reaches no model.

### A group of the person's own

Added by TCD-96 (2026-12-06). Many systems give every user a group of their
own and a umask of 002, so every directory the person makes is writable by
that group (`drwxrwxr-x person:person`). Nobody else is in the group, so
nobody else can write there, but the rule above refused every such directory
that is not a checkout.

The walk from the root (`config.repository._walked`, for a directory in no
repository and on the way to an operator's directory, ADR 0019) now judges
each directory on the way that is not sticky by who else may write to it
(`_written_by_others`):

* Write by others refuses it, as before.
* Write by its group refuses a directory of root's, as before, also when the
  router runs as root: root keeps its rule.
* Write by its group is the owner's own for a directory of the router's user
  only where the operator said so, when the group is the router's user's alone
  (`config.accounts.Accounts`) and nothing but the mode decides who writes
  (`_mode_decides`). Without the operator's word it refuses, as before.

Whether the machine's account files answer for every account that can write
to a directory is not something the router can see from inside: a service run
with another root (systemd's `RootDirectory=`, a chroot) and the person's
directories bound into it (`BindPaths=`) has account files of its own, the
machine's ID maps and no container's marker; and another mount of the same
directory, one that maps IDs among them, gives its own owners. So the
exception holds only on the operator's word, `private_groups: true` in the
local bindings (`LocalBindings`, the machine's document, never committed): that
`/etc/passwd` and `/etc/group` as the router reads them list every account
that can write to a directory on the way to a workspace or an operator's
directory, and that no other view of one lets another account write. Absent
or false, any group's write refuses, with nothing read. It covers the walk of
a directory in no repository (admission and pin) and the walk to an
operator's `under` directory alike (`config.resolve._private_groups`). A
project's documents cannot give it: they only narrow, and the walk happens
before they are read. The router's native installation qualifies: the
gateway the person's clients start runs as the person, on the machine itself,
with its root and its account files, and the person's directories are not
shared with other accounts through other mounts. Every check below still
applies on the operator's word.

A group is the router's user's alone when the router's user is in it and no
other account is. Who is in a group is every user whose primary group it is
(`/etc/passwd`) and every name each entry of the group lists (`/etc/group`;
two entries may share an ID, and all of them count). The groups of the two
users `nss-systemd` makes up where the files lack them, `root`'s (0) and
`nobody`'s (65534), are refused before anything is looked up, whoever the
router's user is: the router running as `nobody` does not make that group its
own. Users are told apart by
their ID, so a second name of the router's user is that user. A name the
group lists that is no account counts as somebody else. A group the router's
user is not in is refused: whoever holds it was given it otherwise, as a
service is given its groups. A group whose password field holds a password
lets in whoever knows it, and is refused.

The files show who is in a group only for the accounts of the machine the
router sees, only where nothing else serves accounts to it, and only when they
are read whole and together:

* The router must run in the machine's own user namespace
  (`/proc/self/uid_map` and `gid_map` map every ID to itself) and in no
  container (`/run/systemd/container`, `/run/.containerenv`, `/.dockerenv`).
  A container's or a user namespace's account files need not list the
  accounts of the machine that can write to a directory shared into it, and
  there an ID the kernel cannot map shows as the overflow ID, which is no
  account's word. Elsewhere the group-write rule is kept as it was. A
  container that hides that it is one, with no user namespace of its own and
  none of these files, is the operator's to rule out.
* `/etc/nsswitch.conf` must declare `passwd` and `group`, and may declare
  `initgroups`, each at most once, by its name in small letters with a colon
  right after it, with the files among its sources and no source but `files`
  and `systemd`; an action in brackets must be a well-formed one. Anything the
  C library could read otherwise (another spelling, a second declaration, a
  name without its colon, an action it may not take as written) is refused as
  not surely read. A directory service (`sss`, `ldap`, `nis`, `winbind`,
  `compat`) answers for the account it is asked about and need not list the
  others, so where one serves the machine the directory is refused with that
  reason: the router does not guess.
* systemd's `nss-systemd` serves the records of the services whose sockets are
  in `/run/systemd/userdb/` and the drop-in records in `/etc/userdb`,
  `/run/userdb`, `/run/host/userdb`, `/usr/local/lib/userdb` and
  `/usr/lib/userdb`. Such a service need not list every record it would answer
  for, and a record can make anybody a member of any group. Where `systemd` is
  a source, the only services taken are the service manager's dynamic users
  (each in a group of its own, given others only by a unit's configuration,
  which is root's), the user database service's multiplexer and its bridge
  back to the files; another service (`systemd-homed`, `systemd-machined`),
  any drop-in record, or a place that cannot be listed refuses. These places
  are read only where `nsswitch.conf` names `systemd`: with the files alone,
  what lies there is not looked at.
* `/etc/passwd` and `/etc/group` are read by the router to their end and judged
  whole, as the `files` source reads them: a line ends at a newline byte and
  nothing else (no other separator Python knows of), a blank line or one that
  begins with `#` after spaces is skipped, and every other line must be an
  entry with all its fields, a name without blanks around it and IDs in
  decimal. A file that fails while it is read, is larger than 16 MiB, is not
  UTF-8, holds any other control byte (a NUL ends a name for the library, a
  tab or a carriage return is a blank to it) or holds a line the library could
  read otherwise is refused whole, never taken for a shorter list. UTF-8 in a
  description is read. `/etc/nsswitch.conf` is framed the same way, by
  newline bytes, with the C library's blanks; a NUL in it refuses. The C
  library's listing (`getpwall`, `getgrall`) is not used: it ends a list where
  a read fails and says nothing of it.
* All of it is read twice, and taken only when both readings are the same:
  `nsswitch.conf` first (it says whether systemd's places are read), then
  those places where it does, then the two files. Each file and directory is
  read through one descriptor, and once it is read its name must still name
  what was read (device, inode, size, times of change): a file swapped for the
  reading, or written while it is read, is a change. The bytes and the
  listings are compared, not what the files' names say of them, so a file
  written in place with the same size and times is a change too. A reading
  that is not the same as the next is read again, three times at most, and
  then refused: half of one list and half of the next, each whole, can miss an
  account that is in the group in both, moved from one file to the other.
  This holds for the writers the system has: its tools write a new file and
  rename it into place (`useradd`, `usermod`, `groupadd`, `gpasswd`,
  `vipw`). A writer that changes a file and puts it back between the two
  readings is not seen; a reader cannot see it, only a lock the writers keep,
  which only root may take.

Nothing but the mode decides who writes on a local file system whose
permissions the kernel takes from the mode and, where there is one, a POSIX
access control list, and that lies over no other: `ext2`, `ext3`, `ext4`,
`xfs`, `btrfs` and `tmpfs`, as the kernel names the directory's mount
(`/proc/self/fdinfo/<n>`, then the mount's line in `/proc/self/mountinfo`,
framed by newline bytes and read by its documented fields: the ID first, the
options sixth, then after the lone `-` the type, the source and the super
options, no more; only whole lines within the 16 MiB read, so a line cut by
the bound is no answer). Another file system (a network's
such as NFS or CIFS, a program's such as FUSE, one with access control lists
of its own such as ZFS, an `overlay`, whose lower layers another view can
write to whoever its own mode admits) or one that cannot be told refuses: it
may decide who writes by more than the mode shows. A mount that maps IDs
(`idmapped` among its options) refuses too: the owner and group it shows are
not those the directory has through another mount of it. On a local one the
directory must have no POSIX access control list (`system.posix_acl_access`,
read from the directory as opened; one that cannot be told refuses): with one
the group's bits are the list's mask, and every user and group the list names
writes by it, whoever is in the owning group. Before, the group's bit refused
such a directory; without this, a group of the person's own would have let it
in.

The files are read for a walk once (twice, to compare, and again only when
the two differ), the first time it meets a directory its group may write to; a walk that meets none reads nothing. Nothing is kept
between walks: a run's admission and its pin each read them, and a change in
who is in a group is seen by the next walk. A run already pinned keeps its
snapshot, which no later change of the directory reaches.

What the files do not show is left to the operator, who must rule it out for
a group of the person's own wherever the router admits directories:

* Processes keep the groups they were started with, so an account taken out
  of the group keeps writing through the processes it already runs until they
  end.
* Root can give a group to what it starts (a service's supplementary groups, a
  program set to run with the group), as it can write anywhere itself; so can
  a process with a capability that overrides permissions.
* The shadow group file (`/etc/gshadow`), which only root reads, can hold a
  password and its own list of members and administrators, which `newgrp` and
  `sg` honour and an administrator can change; the router sees none of it.
* A login service can grant groups at login (`pam_group` and
  `/etc/security/group.conf`).
* A range of subordinate group IDs delegated to another account
  (`/etc/subgid`) that holds the group's ID lets that account's user
  namespaces act as the group.

A directory that inherits its group from a parent (set-group-ID) gives the
group to no process.

The same kind of rule elsewhere is kept as it is:

* The operator's documents, `.agent-router/` of an operator's directory (the
  directory itself included), the state directory and the stores
  (`config.documents.ownership_problem`, ADR 0009, ADR 0019). They are made for
  the router, by the router with mode 0700 or by the operator once; they are
  the ceiling, and keeping them strict costs nothing and keeps the router's
  trust from resting on the account databases.
* The directory of the router's sockets (`interface.wire`): the router makes
  it with mode 0700, and every client judges it before it connects; reading
  the account databases there would add a lookup to every hook for nothing.
* The way to a program a check runs (`validation.runner._trusted`, ADR 0020):
  the router's `PATH` is root's, and a program named by its whole path is an
  installation of the operator's, which can be put where nobody else writes.
* A credential file (`config.credentials`) must not be readable by its group:
  that guards against reading, not writing, and the files are made with mode
  0600.

### A directory in no repository is pinned as a commit of the router's own

A run starts from one content. A directory in no repository has no commits, so
the router makes one (`config.directory.pin`): git lists the names it would add
(`git ls-files --others --exclude-standard`, so ignored files stay out); the
router reads each of them itself, below the directory it opened, through no
link, within the bounds; and `git fast-import` commits what was read in a bare
repository of the router's state, `<state_dir>/directories`. A repository
nested in the directory, the top of a work tree or a git directory by whatever
name, a linked worktree's git directory too, is a workspace of its own and is
left out (`repository.is_repository`): git is told not to list the ones the
measuring walk found (an exclude file of the command line, which the person's
ignore rules cannot take back), so what they hold neither counts against the
bounds nor refuses for being unreadable; git's list drops what lies in one
found since, and the reads one made since git listed it. So is every store of
snapshots, wherever it lies. A directory git cannot read, or an ignore file it
cannot follow, refuses the snapshot.
The commit has a fixed author, dates and message, so the same content is the
same commit. Nothing of the person's directory is written.

The commit is kept by its own ref, `refs/directories/<commit>`, only when a run
is accepted on it: in the transaction that records the run
(`Configuration.keep`, `SqliteLedger.submit(accepted=...)`). A request answered
with an earlier run, or refused, keeps nothing; what it wrote is unreferenced.
The store is made beside its place and renamed into it, so callers that make it
at once share one; a store that cannot be made is a refusal. Git is given the
store by a descriptor of the directory it was found as (`directory._opened`),
so the ref is kept in the store the run is recorded with, or the run is not
made.

Two windows are left, for the follow-up that removes snapshots. The ref is
written before the ledger's transaction commits: a failure of a later write of
that transaction leaves a snapshot kept by a ref and no run, which retention
and recovery must count, together with the unreferenced objects of requests
that made no run (several runs can share a ref). And the store's rename, its
objects and its refs are not synced to disk before the ledger commits: after a
power loss a run may name a snapshot the store lost. Its restore then refuses
it (`holds`), and the task is submitted again; the crash guarantee is to be
stated and tested on the supported file system. While the store cannot be
opened (lost, or moved for maintenance), a request with a directory run's key
is refused rather than answered: telling the receipt apart from the evidence
is the same follow-up.

* The workspace is the directory named, links resolved: it has no top level, so
  each directory is a workspace of its own. Its `base_revision` is the snapshot.
* The repository the run's commits go to (`RunConfiguration.repository`, the
  ledger's `REPOSITORY_NOTE`) is the store. The executor reads the run's commits
  from it (`Executor._kept_in`) and hands the run's branch to it, where nobody
  looks: until TCD-88 delivers, a directory run leaves its result in the patch
  and the store.
* Showing what a run would be pinned to (`agent-router config project`) makes
  the snapshot in a store of its own, removed afterwards: nothing is written to
  the state directory. No store is counted or read, this one or another
  preview's, wherever it lies, so the snapshot shown is the one a run gets.
* A queued run is restored, and every refresh holds, only while the directory
  is still in no repository by the same walk, and the store still keeps the
  snapshot by its ref. A directory that became a repository is not the
  directory the run was accepted for.

### Edits in a directory happen in one step

A run in a directory has no history for the work of several writers to be
brought together in, nor for a later delivery to merge with. A plan for it is
turned down when it has more than one writer, a writer and any other step than
a review, or a review that does not depend on the writer, directly or through
another review (`routing.planning._split_edits`). A plan of readers alone, a
text answer, may be split as anywhere. The reviews the policy demands are added
after the one writer as anywhere.

### What TCD-88 connects

TCD-89 admits the run and records what delivery needs. TCD-88 builds the
delivery:

* for a directory run, the change from `base_revision` (the snapshot in the
  store) to the run's head, applied to the directory at `workspace.root`, with
  the snapshot as the base of a three-way merge. `RunConfiguration.directory`
  says that a run is one, and the store is its recorded repository. The
  directory is the run's root. The pin records its path and the snapshot only;
  the device and inode in the ledger's note are the store's. Before delivering
  to a directory, TCD-88 records the directory's device and inode from the
  descriptor `config.directory.pin` opened and checks them at delivery, so that
  the directory delivered to is the one that was read. Its decision of where it
  may write takes the router's own places as this ADR does, and the runtime and
  stdio endpoint programs besides;
* the text answer of a plan or of readers alone, everywhere;
* when snapshots and their refs are removed. Nothing removes them yet.

### Project documents only narrow

A project's policy narrows the trusted policy and never widens it (ADR 0003).
This ADR adds the one narrowing the ticket names that was missing:
`ProjectPolicy.allowed_models`, a list of registry ids
(`fixtures/v1/valid/ProjectPolicy/infra-models.yaml`). A model not on it is
excluded with the reason `model`, wherever eligibility is asked and at every
dispatch. An id the registry does not have selects nothing, and no model the
trusted policy or the registry excludes is added. The list is not empty and
names a model once (`fixtures/v1/invalid/ProjectPolicy/no-models.json`,
`model-listed-twice.json`). Required checks, context sources, the budget and
`review_from` were already narrowings.

### The review default is TCD-87's

The default project's `review_from` is `config.resolve.DEFAULT_REVIEW_FROM`,
one named place. It stays `None`: the operator's trusted `review_from` holds as
a floor that a project's documents can only lower, as for a project that sets
none. Whether a split plan is reviewed is not a risk level: TCD-87 decides it
from the plan, where the plan and the trusted floor are both at hand
(`routing.planning._validated`, `_with_review`).

### `under` and the operator's project are deprecated

A machine that names a default project needs neither the `under` binding nor
an operator's project ([ADR 0019](0019-a-project-the-operator-holds.md)). Both
keep working exactly as before, and contract version 1 keeps them. They are
deprecated: no new installation needs them, and removing them is a change of
the contract's version. Where they are kept, the repositories they bind are
theirs, never the default's.

## Consequences

* Nothing changes until the operator names a default project. Then a person can
  route in every directory and checkout of the machine, except the router's own
  places, the bound workspaces and what overlaps them, and repositories whose
  documents name a project granted here on its own.
* The default's runs share one project id and the repository id `workspace` in
  records and usage; the workspace root tells them apart.
* The fields this ADR adds to contract version 1 (`TrustedPolicy.default_project`,
  `ProjectPolicy.allowed_models`, `EffectivePolicy.allowed_models`,
  `RunIdentity.documents_of`) are not written while empty
  (`contracts.base.absent`): a record made before the upgrade has the digest it
  had, and the usage store's format stays.
* An unbound repository that commits project documents is routed under the
  default narrowed by them. Their versions, named by their content too, are in
  the version log apart from the operator's projects; a project of that name
  the operator binds later is held to nothing of them.
* A file of the router's own under `/etc` or `/usr`, or in a place a child is
  given, cannot be read by any child the supervisor sandboxes, in every
  project.
* A replay with the key of a directory run is answered without reading the
  directory again, and only while its commits would go where they went.
* A bound project's versions are recorded, and the operator's documents kept,
  in the step that records a run, not at the pin: ADR 0009's "when a request is
  accepted" is when the ledger records a new run for it.
* The hook looks for a project file in the checkout the directory is in and,
  above its top, only in directories in no repository (an operator's, ADR
  0019): a checkout inside another repository is not that repository's
  project. A project file, or its directory, that is a link leading nowhere is
  refused, not taken for none.
* Runs pinned by builds of this branch before its merge (labels and history
  keys of a checkout's own documents changed between its review rounds) are
  not restored; nothing of it was released.
* Left for follow-ups: the recovery command and a redelivered hook event make
  the request again from the project file as it is then, so a project file
  that appeared or changed since makes it another request (refused as an
  idempotency conflict, never another run): the note is to keep the original
  selector. An unknown name is answered like a name granted to somebody else,
  but after more work (git, documents): whether timing must not tell them
  apart is not decided.
* A directory's snapshots stay in `<state_dir>/directories`, each at most the
  bounds above. Nothing removes them yet, nor the unreferenced objects of
  requests that made no run.
* A directory run's edits stay in the router's store until TCD-88 delivers them.
* Journey checks (`contracts/harness.py`) for workspaces bound by `under`
  (TCD-85) are no longer needed; the same checks for a default run are a later
  ticket.

## Tests

In `tests/test_default.py` unless named otherwise.

| What | Where |
| --- | --- |
| Without a default project nothing outside a project is routed, and the message says where to look; a bound checkout is its project's, named or not | `test_without_a_default_project_nothing_outside_a_project_is_routed` |
| An unbound checkout is the default project's under the trusted policy as it is, with nothing in the version log | `test_a_checkout_no_project_binds_is_the_default_project_s` |
| The review rule is the one named constant | `test_the_default_review_rule_is_one_named_place` |
| The default is only for the principals of its grant, named or not | `test_the_default_is_only_for_those_it_is_granted_to` |
| A binding of the default project is refused | `test_the_default_project_is_bound_to_no_workspace` |
| A bound checkout, and a repository nested in it, are never the default's | `test_a_bound_checkout_is_its_project_s_and_never_the_default_s` |
| Rule 1: a checkout's own documents narrow the default (models, modes), are recorded apart under versions named by their content, restored only as recorded and never widen; `default` is not their version; uncommitted ones change nothing | `test_a_checkout_s_own_documents_narrow_the_default_and_are_recorded` |
| Two checkouts' documents of one project and version, or one policy beside two configurations, are two policies to the budget's guard and the gate | `test_two_checkouts_documents_are_two_policies_to_every_guard` |
| A project the operator binds later is held to nothing of a checkout's versions | `test_a_checkout_s_history_binds_no_project_of_the_operator_s` |
| A name nobody has gets the answer of a name somebody else has, whatever else is wrong | `test_a_name_nobody_has_is_answered_as_one_somebody_else_has` |
| Versions are recorded only for a run that is made: not for a replay, a refused replay or a failed step, and a failed step holds nobody | `test_versions_are_kept_only_for_a_run_that_is_made` |
| Rule 2: documents of another grant are refused, the default's or an unknown project's are applied; a grant made since stops the run | `test_documents_naming_another_grant_are_that_grant_s_not_the_default_s` |
| Rule 3: one document alone, one that does not parse, two naming different projects, or a directory or link at a document's name are refused; documents of two repositories are refused whatever the request names | `test_documents_that_cannot_be_read_are_refused_never_passed_over` |
| A directory or checkout that holds a bound place is refused | `test_nothing_that_holds_what_a_project_is_bound_by_is_the_default_s` |
| A worktree of a bound checkout, and the main checkout of a bound worktree, are refused | `test_a_worktree_of_a_bound_repository_is_not_the_default_s` |
| Credential files, as written and resolved, and the sockets' directory are refused | `test_the_router_s_credentials_and_sockets_are_no_workspace_of_the_default` |
| A credential is protected where the kernel finds it, by every link on the way, and by device and inode in a snapshot, also one replaced during it | `test_a_credential_is_protected_where_the_kernel_finds_it` |
| The router's files in the system are hidden from every sandboxed child | `test_the_router_s_files_in_the_system_are_hidden_from_every_child`, `tests/test_sandbox.py::test_the_router_s_files_among_the_system_s_are_hidden` |
| Nothing below an operator's directory, nor a worktree of a repository kept there, is the default's | `test_nothing_below_an_operator_s_directory_is_the_default_s` |
| The state directory, a directory holding the configuration and an account's home are refused | `test_the_router_s_own_directories_are_no_workspace_of_the_default` |
| The default names no other repository | `test_the_default_names_no_other_repository` |
| Two projects binding one checkout ask for the project to be named | `test_more_than_one_project_binding_a_checkout_is_a_question_for_the_person` |
| A directory is pinned as a deterministic commit of the store, and nothing of it is written; a subdirectory is a workspace of its own | `test_a_directory_in_no_repository_is_pinned_as_a_commit_of_the_router_s_own` |
| Showing a directory's run writes nothing of the state | `test_showing_a_directory_s_run_writes_nothing_of_the_state` |
| A directory over the bounds is refused | `test_a_directory_larger_than_a_run_is_given_is_not_read` |
| A directory that grows while it is read is held to the bounds, and what is kept is what was read | `test_a_directory_that_grows_while_it_is_read_is_held_to_the_bounds` |
| A preview counts and reads no store, its own or another's, also at the bound | `test_a_preview_does_not_read_its_own_store` |
| A bare repository, a checkout or a linked worktree's git directory in a directory is left out; a directory holding a bound checkout's git directory is refused | `test_a_snapshot_leaves_out_every_nested_repository` |
| A directory that becomes a repository after git listed it is left out too | `test_a_repository_made_while_the_directory_is_read_is_left_out` |
| Git's list is counted with its directories | `test_git_s_list_is_counted_with_its_directories` |
| A directory git cannot read is refused; an ignored one stays out | `test_a_directory_git_cannot_read_is_no_snapshot` |
| A store put in place of the pinned one keeps nothing | `test_a_store_put_in_place_of_the_pinned_one_keeps_nothing` |
| A replay is answered whatever the directory holds now; a new request is held to the bounds; a revoked default refuses it | `test_a_replay_is_answered_whatever_the_directory_holds_now` |
| A pin that did not read its workspace (a directory, a checkout, a bound checkout) makes no run | `test_a_pin_that_did_not_read_its_directory_makes_no_run` |
| A replay is not answered where its commits would go elsewhere now; a checkout's commits since change nothing | `test_a_replay_is_not_answered_where_the_request_leads_elsewhere_now` |
| The documents are read once for a request, before the pin | `test_a_request_is_recorded_under_the_documents_it_was_authorized_by` |
| A bound project's versions are recorded only by a run made | `test_a_bound_project_s_versions_are_given_their_meaning_only_by_a_run_made` |
| What lies in a nested repository, by any name, is neither counted nor read; one unreadable inside does not refuse | `test_what_lies_in_a_nested_repository_counts_for_nothing` |
| A router file in a place a child is given is masked after the bind; its own home is its own; a router file with a second name starts no child | `tests/test_sandbox.py::test_the_router_s_files_in_a_place_given_are_hidden_after_it_is_bound` |
| A place given in a hidden directory of the system is bound over its mask | `tests/test_sandbox.py::test_a_place_given_in_a_hidden_directory_of_the_system_is_bound_over_its_mask` |
| The hook does not take an enclosing repository's project file; an operator's directory above a checkout still names its project | `tests/test_hook.py::test_a_checkout_in_another_one_is_not_the_other_s_project` |
| A project file or its directory that is a link leading nowhere is refused | `tests/test_hook.py::test_a_project_file_that_leads_nowhere_is_not_taken_for_none` |
| A store made by many at once is one store; one that cannot be made is a refusal | `test_a_store_made_by_many_at_once_is_one_store`, `test_a_store_that_cannot_be_made_is_a_refusal` |
| A `.git` git cannot use, and a directory others may write to, are refused | `test_a_directory_git_does_not_answer_for_is_not_taken_for_one_in_no_repository` |
| A directory only the person's own group may write to is a workspace; another account in the group, or a source that need not list every account, refuses it; root's keep root's rule (TCD-96) | `test_a_directory_only_the_person_s_own_group_may_write_to_is_a_workspace` |
| Only another account's write refuses a directory on the way; root's directories keep root's rule; a group's members, read once for a walk and again by the next | `tests/test_accounts.py::test_only_another_account_s_write_refuses_a_directory_on_the_way`, `tests/test_accounts.py::test_a_way_only_the_person_s_own_group_may_write_to_is_walked` |
| A directory with a POSIX access control list is not the owner's group's alone | `tests/test_accounts.py::test_a_directory_whose_access_control_list_names_another_account_is_not_the_owner_s` |
| Only a local file system without an access control list, through a mount that maps no IDs, leaves the mode to decide: an overlay, a network's, a program's or one that cannot be told refuses with the same answers about lists, and so does `ext4` mapped; a list, or one that cannot be told, refuses | `tests/test_accounts.py::test_only_a_local_file_system_without_an_access_control_list_leaves_the_mode_to_decide` |
| The mount of a directory is the kernel's word: the descriptor's mount, its whole line within the bound framed by newline bytes, its type, source and super options after the separator, and its options | `tests/test_accounts.py::test_the_mount_of_a_directory_is_the_kernel_s_word` |
| The account files are taken only when a second reading reads the same bytes (a change between the two files of one reading, a file written in place with the same identity); read again three times at most, then refused | `tests/test_accounts.py::test_the_accounts_are_read_whole_or_read_again` |
| A file or a directory read through a descriptor its name no longer names (another file opened for the passwd file, another directory for a place of records) is no answer | `tests/test_accounts.py::test_what_is_read_is_what_the_names_name` |
| systemd's places are read only where `nsswitch.conf` names systemd: an unlistable one is not looked at with the files alone, and refuses with systemd | `tests/test_accounts.py::test_systemd_s_places_are_read_only_where_systemd_is_a_source` |
| Only on the operator's word (`private_groups`), for a directory in no repository and the way to an operator's directory alike; without it any group's write refuses and nothing is read | `tests/test_accounts.py::test_a_way_only_the_person_s_own_group_may_write_to_is_walked`, `tests/test_accounts.py::test_the_way_to_an_operator_s_directory_is_walked_on_the_operator_s_word`, `tests/test_default.py::test_a_directory_only_the_person_s_own_group_may_write_to_is_a_workspace` |
| In a user namespace or a container of its own the account files are no answer | `tests/test_accounts.py::test_the_account_files_answer_only_for_the_machine_the_router_runs_on` |
| A group is the owner's alone only when no other account, by primary group, by any entry's list or by a name of no account, is in it, the owner is, and no password lets anybody in; root's and nobody's groups (0, 65534) are refused unread, the router's user being `nobody` too; read once for a check | `tests/test_accounts.py::test_a_group_is_its_owner_s_alone_only_when_no_other_account_is_in_it`, `tests/test_accounts.py::test_the_accounts_are_read_once_for_one_check` |
| An account file that fails after an entry, is too large, is not UTF-8 (in a comment too), holds a control byte or a line read otherwise (another line separator, a blank but a space before a comment) is no answer, never a shorter one | `tests/test_accounts.py::test_account_files_read_wrong_are_no_answer` |
| A source but the files and systemd's, a declaration the library could read otherwise (framed by newline bytes, with the C library's blanks), a database the file does not place, and a file that cannot be read or holds a NUL are no answer | `tests/test_accounts.py::test_a_group_is_nobody_s_alone_where_the_sources_are_not_surely_the_files`, `tests/test_accounts.py::test_an_unreadable_list_of_sources_is_no_answer` |
| systemd serves no records but its dynamic users': another service, a drop-in record or a place that cannot be listed refuses | `tests/test_accounts.py::test_systemd_serves_no_records_but_its_dynamic_users` |
| A link pins the directory it leads to | `test_a_link_to_a_directory_pins_the_directory_it_leads_to` |
| Default runs are restored and refreshed by the rule they were pinned by, and only to the recorded repository | `test_a_default_run_is_restored_and_refreshed_by_the_rule_it_was_pinned_by` |
| Taking the default away, or its grant, stops the run | `test_a_default_run_stops_when_the_operator_takes_the_default_away` |
| A checkout bound since, or a snapshot no longer kept, stops the run | `test_a_default_run_stops_when_its_workspace_is_no_longer_the_default_s` |
| A directory that became a repository is not the directory it was | `test_a_directory_that_became_a_repository_is_not_the_directory_it_was` |
| A project's run is not restored as the default's | `test_a_run_of_a_project_does_not_become_the_default_s` |
| A default run is restored only under the default's versions and at the root it was pinned at | `test_a_default_run_is_restored_only_under_the_terms_it_was_accepted_under` |
| A router's directory that cannot be resolved refuses the pin and stops the run | `test_a_default_run_stops_when_the_router_s_directories_cannot_be_told` |
| A directory found in a repository since is not the run's | `test_a_directory_found_in_a_repository_since_is_not_the_run_s_any_more` |
| `allowed_models` narrows eligibility and dispatch and adds nothing | `test_a_project_s_allowed_models_narrow_and_add_nothing` |
| `default_project` names a grant | `test_a_default_project_names_one_of_the_grants` |
| The fields added are not written when empty: digests of receipts, decisions and logged versions made before stay | `test_the_fields_added_change_no_digest_of_a_record_without_them`, `tests/test_budget.py::test_the_format_covers_what_the_receipts_are_digests_of` |
| A request without a project selects the pin's one grant and no other | `test_a_request_without_a_project_selects_the_one_grant_of_its_pin` |
| A request naming the documents' project selects the default run under them, from the hook through the executor | `test_a_checkout_s_own_project_is_routed_under_the_default_from_end_to_end` |
| The caller is judged before git runs; a bound workspace stays its project's; a caller whose one grant is the default is routed | `test_a_caller_is_judged_before_the_directory_is_looked_at` |
| A replay answers only for the run the request still selects | `test_a_replay_answers_only_for_the_run_the_request_still_selects` |
| Only a run the request makes keeps a snapshot, also with many at once | `test_only_a_run_the_request_makes_keeps_a_snapshot`, `test_a_directory_s_snapshot_is_kept_once_its_run_is_accepted` |
| The command line shows a default run without writing the state | `test_the_command_line_shows_a_default_run` |
| The snapshot's git runs no filter of the person's and leaves ignored files out | `test_the_git_of_a_snapshot_reads_nothing_of_the_person_s` |
| A run in a directory is carried out on the snapshot, returns its patch and the patch's file with no branch, and the directory is untouched | `test_a_run_in_a_directory_is_carried_out_on_the_router_s_snapshot` |
| A plan that splits a directory's edits, or reviews before the writer, is turned down; in a checkout it is taken | `test_a_plan_that_splits_the_edits_of_a_directory_is_turned_down` |
| The hook sends no project where it finds none, and refuses where it cannot read one | `tests/test_hook.py::test_what_the_router_refuses_stops_the_prompt_with_the_blocker`, `tests/test_hook.py::test_a_project_is_the_nearest_definition_above_the_directory` |
| The new fields in the model and in the exported schema | `fixtures/v1/valid/TrustedPolicy/acme-with-default.yaml`, `fixtures/v1/valid/TaskRequest/execute-text-no-project.json`, `fixtures/v1/valid/ProjectPolicy/infra-models.yaml`, `fixtures/v1/invalid/ProjectPolicy/no-models.json` |
