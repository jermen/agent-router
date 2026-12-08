"""The context of a run: what a model may be shown, read through the broker, bounded and labelled.

Everything is read as the router, through the broker (ADR 0012): each call is
decided by the project's grant, made with the endpoint's own credential and
recorded, and what comes back is data. Nothing read here is followed as an
instruction: a ticket that names another project's issue gets that issue read
only when the grant reaches it, and an OpenViking skill is shown as a
document, never run.

The order is the order of what a run cannot do without:

1. **What the person wrote** (``request``), a requirement. It must fit the
   budget whole, or there is no context.
2. **The issue the request names**, a requirement, and its comments, a
   reference without their authors. An issue the grant does not reach refuses
   the request; one that cannot be read, or whose answer is no issue, cut
   short or another issue, leaves the context incomplete, which the
   assessment takes as high risk.
3. **The issues the person's words name**, requirements too: what the
   person points at is part of what is asked, and one that cannot be read
   leaves the context incomplete.
4. **The issues it is linked to** by its own fields (links, parent,
   subtasks), references. Together with 3, at most ``Readers.links`` issues,
   each held to the grant before it is asked for. Each is an item of its own,
   under its own source, that says how the issue named it: nothing of another
   issue is in the text of the one that names it, so withdrawing one Jira
   project withdraws all that was read from it.
5. **OpenViking documents and skills** found under the roots the project was
   granted: at most ``Readers.searches`` searches and ``Readers.resources``
   reads, each held to the grant. A search is asked with words already made
   safe to show, never with what was read before it was.

What does not fit the budget, or past the number of reads, is left out and
said to be; so is an answer that was cut short or holds part of what it says
there is.

What is read from Jira and OpenViking holds, in the operator's word, nothing
more sensitive than the grant says (``ProjectGrant.source_sensitivity``, or
the tenant's ceiling): granting a project a Jira project or an OpenViking root
is saying so (ADR 0015). A project's own ceiling, which its repository sets,
narrows what it may read, never what the data is: a project whose ceiling is
below that label reads nothing from those sources (``ineligible_data``).
Every item is labelled with the project's ceiling, which is then no lower
than what it holds. No source here says that its text is less sensitive, so
none is treated as less. Which models may see the context follows from that
label, before any model sees a word of it.

Jira is read on sites (``JiraSite``), each through one endpoint, and a key on
the one site that reads its project (ADR 0028): a key names one issue only on
one site, and is never asked of another in turn. The issues an issue links to
are read on its site.

A plan or a diff the run made is admitted the same way before a classifier
is shown it (``admit``): made safe, labelled, counted against what is left of
the budget, and named by the run and the digest of its bytes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Protocol

from ..config.resolve import Refused, RunConfiguration
from ..contracts import ErrorCode
from ..contracts.base import UseMode, sensitivity_rank, text_digest
from ..contracts.identity import RunIdentity
from ..contracts.project import (
    EVERY,
    ContextReaders,
    ToolProfile,
    listed,
    shared_project,
    source_allowed,
)
from ..contracts.redaction import redact, tokens
from ..contracts.task import ContextItem, ContextSource, OmittedItem, TaskContext, TaskRequest
from ..tools.admission import Terms
from ..tools.broker import Caller, Result
from ..tools.rules import Classified

#: How the broker's refusals are said of an item that was not read.
_REFUSED = frozenset({"not_granted", "out_of_scope", "unclassified"})
_JIRA_KEY = re.compile(r"\b[A-Z][A-Z0-9]{1,15}-[1-9][0-9]{0,8}\b")
_VIKING = r"viking://[^\s\"'<>()\[\]{},]+"
#: A search result as a line: the URI first, after a list mark if any, then what it says.
_RECORD = re.compile(
    rf"^[ \t]*(?:[-*][ \t]+|\d{{1,3}}[.)][ \t]+|\[\d{{1,3}}\][ \t]*)?({_VIKING})", re.M
)
#: How much of the request and the issue an OpenViking search is asked with.
QUERY_CHARS = 500


@dataclass(frozen=True)
class JiraSite:
    """One Jira site: the tool its issues are read with, how, and which projects it holds.

    ``tool`` is named as the broker knows it (``<server>__<tool>``) and called
    on ``endpoint`` alone, which may be left out only when the router is bound
    to one endpoint. ``arguments`` are fixed arguments of every read (the
    site's ``cloudId``, say); they cannot name the key. ``projects``: the Jira
    projects whose issues are read here, or ``EVERY`` for those no other site
    lists (ADR 0028).
    """

    tool: str = "jira__getJiraIssue"
    endpoint: str | None = None
    key: str = "issueIdOrKey"
    arguments: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    projects: tuple[str, ...] = (EVERY,)

    def through(self, bound: tuple[str, ...]) -> str:
        """The one endpoint this site is read through, of those the router is bound to.

        Raises ``Refused`` when it is not one: two endpoints may serve the same
        tool for two sites, and the same key would then name two issues; with
        none, there is nothing to read Jira through.
        """
        if self.endpoint is not None:
            if self.endpoint not in bound:
                raise Refused(
                    ErrorCode.INVALID_CONFIGURATION,
                    f"context readers: Jira endpoint '{self.endpoint}' is not bound for the router",
                )
            return self.endpoint
        if len(bound) > 1:
            raise Refused(
                ErrorCode.INVALID_CONFIGURATION,
                "context readers: the router is bound to more than one endpoint; name the one "
                "Jira is read through",
            )
        if not bound:
            raise Refused(
                ErrorCode.INVALID_CONFIGURATION,
                "context readers: the router is bound to no endpoint to read Jira through",
            )
        return bound[0]


@dataclass(frozen=True)
class Readers:
    """Which tools read context, and how they are asked. The operator's, by the tools' rules.

    Each tool is named as the broker knows it (``<server>__<tool>``) and must
    be classified by a read rule whose scope is of the source's kind and
    names the very argument the reader selects with, so that every call is
    held against the grant (``check``). ``jira`` are the sites issues are read
    on, each key on one of them (``site_of``). ``search`` ``None``: OpenViking
    is not read.
    """

    jira: tuple[JiraSite, ...] = (JiraSite(),)
    search: str | None = "openviking__find"
    search_query: str = "query"
    search_root: str = "target_uri"
    read: str = "openviking__read"
    read_uri: str = "uri"
    #: At most this many other issues are read, this many searches made and documents read.
    links: int = 8
    searches: int = 4
    resources: int = 4

    @classmethod
    def of(cls, named: ContextReaders) -> Readers:
        """The readers the local bindings name (ADR 0028)."""
        sites = tuple(
            JiraSite(
                tool=reader.tool,
                endpoint=reader.endpoint,
                key=reader.key,
                arguments=MappingProxyType(dict(reader.arguments)),
                projects=reader.projects,
            )
            for reader in named.jira
        )
        viking = named.openviking
        if viking is None:
            return cls(jira=sites, search=None, links=named.links, searches=0, resources=0)
        return cls(
            jira=sites,
            search=viking.search,
            search_query=viking.query,
            search_root=viking.root,
            read=viking.read,
            read_uri=viking.uri,
            links=named.links,
            searches=viking.searches,
            resources=viking.resources,
        )

    def check(
        self, rules: Mapping[str, Classified], *, jira: Sequence[JiraSite] | None = None
    ) -> str | None:
        """Why these readers cannot be used under these tool rules, or ``None``.

        ``jira``: the sites a context is read on, when not every one of them; a context
        depends on the rules of no other (ADR 0028). OpenViking is asked of the rules when
        it may be searched and read (``searches`` and ``resources`` above 0)."""
        sites = self.jira if jira is None else jira
        wanted = [(site.tool, "jira", site.key) for site in sites]
        if self.search is not None and self.resources > 0 and self.searches > 0:
            wanted += [(self.search, "openviking", self.search_root)]
            wanted += [(self.read, "openviking", self.read_uri)]
        for tool, kind, argument in wanted:
            rule = rules.get(tool)
            if rule is None or rule.effect != "read":
                return f"'{tool}' is not classified as a read"
            if rule.scope is None or (rule.scope.kind, rule.scope.argument) != (kind, argument):
                return f"'{tool}' is not held to the {kind} grant by its argument '{argument}'"
        if any(site.key in site.arguments for site in self.jira):
            return "the fixed arguments of a Jira read cannot name the issue"
        if self.search is not None and self.search_query == self.search_root:
            return "OpenViking's search cannot take its query and root in one argument"
        held = shared_project(tuple(site.projects for site in self.jira))
        if held is not None:
            return f"Jira project '{held}' is read on two sites, and a key is asked of one only"
        return None

    def site_of(self, key: str) -> JiraSite | None:
        """The site a key's issue is read on: the one that lists its project, or else the one
        that reads every other. ``None``: no site reads it, and it is read nowhere."""
        project = key.split("-")[0]
        listed = [site for site in self.jira if project in site.projects]
        every = [site for site in self.jira if EVERY in site.projects]
        found = listed or every
        return found[0] if found else None


class Reads(Protocol):
    """What a context is read through: a run's broker (``tools.broker.Broker``), or the
    supervisor's, which makes one at the first read (ADR 0028)."""

    def terms(self) -> Terms: ...

    def bound(self, profile: ToolProfile) -> tuple[str, ...]: ...

    async def call(
        self,
        caller: Caller,
        tool: str,
        arguments: Mapping[str, Any],
        *,
        endpoint: str | None = None,
    ) -> Result: ...


class _Assembly:
    """The items of one context as they are read, in the order they are kept."""

    def __init__(self, run: RunConfiguration, budget: int, clock: Callable[[], datetime]) -> None:
        self.run = run
        self.tenant = run.principal.tenant
        self.sensitivity = run.policy.max_sensitivity
        #: Whether Jira and OpenViking may be read: their label fits the project's ceiling.
        self.sources = admitted_sources(run)
        self.budget = budget
        self.clock = clock
        self.items: list[ContextItem] = []
        self.omitted: list[OmittedItem] = []
        self.used = 0

    def left_out(self, source: ContextSource, reason: Any) -> None:
        self.omitted.append(OmittedItem(source=source, reason=reason))

    def keep(self, item_id: str, purpose: Any, source: ContextSource, text: str) -> bool:
        """Keep a text as an item, unless it adds nothing or does not fit. Whether it was kept."""
        clean, redactions = redact(text)
        return self.keep_clean(item_id, purpose, source, clean, redactions)

    def keep_clean(
        self, item_id: str, purpose: Any, source: ContextSource, clean: str, redactions: int
    ) -> bool:
        digest = text_digest(clean)
        if any(item.digest == digest for item in self.items):
            self.left_out(source, "duplicate")
            return False
        size = tokens(clean)
        if self.used + size > self.budget:
            self.left_out(source, "token_budget")
            return False
        self.items.append(
            ContextItem(
                id=item_id,
                purpose=purpose,
                source=source,
                retrieved_at=self.clock(),
                digest=digest,
                tenant=self.tenant,
                sensitivity=self.sensitivity,
                trust="untrusted",
                tokens=size,
                redactions=redactions,
                text=clean,
            )
        )
        self.used += size
        return True


def _server(tool: str) -> str | None:
    server, separator, _ = tool.partition("__")
    return server if separator and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", server) else None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", text.lower()).strip("-")[:56] or "item"


def bound(
    run: RunConfiguration,
    identity: RunIdentity,
    request: TaskRequest,
    context: TaskContext | None = None,
) -> None:
    """Raise ``ValueError`` unless the pin, identity, request and context are of one run.

    The pin is the identity's (caller, mode, project, workspace and its
    commit, every version: ``RunConfiguration.check``); the request is the one
    the identity was made for; the context was assembled for that run, that
    request and that tenant. Asked by everything that reads a context or shows
    it to a model, as the gate asks it of its own inputs (``GateInputs.for_run``).
    """
    run.check(identity)
    if (
        identity.request_fingerprint != request.fingerprint()
        or request.mode != identity.mode
        or not identity.selected_by(request.project)
    ):
        raise ValueError("the request is not the one the run was accepted for")
    if context is not None and (
        context.run_id != identity.run_id
        or context.request_fingerprint != identity.request_fingerprint
        or context.tenant != identity.principal.tenant
    ):
        raise ValueError("the context is not of this run")


async def assemble(
    run: RunConfiguration,
    identity: RunIdentity,
    request: TaskRequest,
    *,
    broker: Reads,
    use_mode: UseMode,
    clock: Callable[[], datetime],
    readers: Readers | None = None,
) -> TaskContext:
    """The context of a run, read under its policy as it is now.

    Raises ``ValueError`` when the pin, the identity and the request are not
    of one run (``bound``). Raises ``Refused`` when the readers are not held to
    the grant by the tool rules in force, when the request names an issue the
    project was not granted, no site reads or the broker refuses to read, or
    when what the person wrote does not fit the budget on its own. A source
    that cannot be read is left out and said to be. No refusal says anything
    the issue says (ADR 0028).
    """
    bound(run, identity, request)
    readers = readers or Readers()
    policy = run.policy
    found = _Assembly(run, run.definition.config.context.token_budget, clock)
    caller = Caller(identity.run_id, "router")

    #: The endpoint of each site, by the site's identity in ``readers``.
    through: dict[int, str] = {}

    def recorded(result: Result) -> Result:
        if result.unrecorded:
            # Nothing is read that is not on record (ADR 0026, ADR 0028).
            raise Refused(
                ErrorCode.INVALID_CONFIGURATION,
                "the context cannot be read: a read could not be put on record, and nothing "
                "is read that is not on record",
            )
        return result

    async def ask(tool: str, arguments: Mapping[str, Any]) -> Result:
        return recorded(await broker.call(caller, tool, arguments))

    async def ask_jira(site: JiraSite, key: str) -> Result:
        # Chosen when the site is first read, and only then: a task that reads no Jira does
        # not depend on how it would be read. Every read of a site goes through that one.
        if id(site) not in through:
            through[id(site)] = site.through(broker.bound("router"))
        arguments = {**site.arguments, site.key: key}
        return recorded(await broker.call(caller, site.tool, arguments, endpoint=through[id(site)]))

    text = request.task.text
    if text is not None:
        # The item names the words it was made from: a reviewer is given the
        # words as they were made safe to show, and they are bound to the request.
        own = ContextSource(kind="user", uri="request:text", revision=text_digest(text))
        if not found.keep("request", "requirement", own, text):
            raise Refused(
                ErrorCode.INVALID_REQUEST,
                "the request does not fit the project's context budget on its own",
            )

    # The issues the request names: the one it names, then those its words name. The first
    # is the request's issue, whichever way it was named: read with its comments and the
    # issues it links to, and not counted against the read limit (ADR 0028).
    named = list(named_issues(request))
    key = named[0] if named else None
    # Every issue the request names is held to the grant before anything is asked, whatever
    # the sources hold: one of a project not granted is refused. Within the project's
    # ceiling (above it nothing is read: ``ineligible_data``, below), so is one no site
    # reads, rather than read nowhere silently or guessed at (ADR 0028).
    for each in named:
        project = each.split("-")[0]
        if not listed(project, policy.jira_projects):
            raise Refused(
                ErrorCode.PROJECT_NOT_AUTHORIZED,
                f"the request names an issue of Jira project {project}, which this project "
                "was not granted",
            )
        if found.sources and readers.site_of(each) is None:
            raise Refused(
                ErrorCode.INVALID_CONFIGURATION,
                f"the request names an issue of Jira project {project}, and no Jira reader "
                "of this installation reads that project's issues",
            )
    if found.sources:
        # A project whose ceiling is below what the sources hold reads none of them, and a
        # request that names no issue reads no Jira: neither depends on those rules.
        read_on = {id(site): site for site in map(readers.site_of, named) if site is not None}
        unusable = readers.check(broker.terms().rules, jira=tuple(read_on.values()))
        if unusable is not None:
            raise Refused(ErrorCode.INVALID_CONFIGURATION, f"context readers: {unusable}")
    summary = ""
    linked: list[str] = []
    home: JiraSite | None = None
    #: Why the issue the request names is not in the context, when it is not.
    missing = ""
    if key is not None:
        uri = f"jira:{key}"
        home = readers.site_of(key)
        issue = (
            await _issue(ask_jira, home, key)
            if found.sources and home is not None
            else "ineligible_data"
        )
        if isinstance(issue, _Refusal):
            raise Refused(ErrorCode.PROJECT_NOT_AUTHORIZED, _refused(key, issue))
        server = _server(home.tool) if home is not None else None
        source = ContextSource(kind="jira", server=server, uri=uri)
        if isinstance(issue, _Issue):
            source = source.model_copy(update={"revision": issue.revision})
            if found.keep(f"jira-{_slug(key)}", "requirement", source, issue.text):
                summary = redact(issue.summary)[0]
            else:
                missing = found.omitted[-1].reason
            _comments(found, source, key, issue)
            linked = list(issue.linked)
        else:
            found.left_out(source, issue)
            missing = issue
    # The other issues the person names are part of what is asked: each read on the site
    # that reads its project, and missed when it cannot be read. Linked issues come after,
    # each on the site of the issue that links it, and one not granted is left out.
    others = named[1:]
    wanted: dict[str, JiraSite] = {}
    for other in others:
        site = readers.site_of(other)
        if not found.sources or site is None:
            found.left_out(ContextSource(kind="jira", uri=f"jira:{other}"), "ineligible_data")
        else:
            wanted[other] = site
    if home is not None:
        for other in linked:
            if wanted.get(other, home) is not home:
                # The person names that key, and it is read on its project's site: the issue
                # this one links to by it is another site's, and one key is one read.
                where = ContextSource(kind="jira", server=_server(home.tool), uri=f"jira:{other}")
                found.left_out(where, "duplicate")
            wanted.setdefault(other, home)
    asked = 0
    for other, site in wanted.items():
        if other == key:
            continue
        source = ContextSource(kind="jira", server=_server(site.tool), uri=f"jira:{other}")
        if not source_allowed(policy, "jira", source.uri):
            found.left_out(source, "not_authorized")
        elif asked >= readers.links:
            found.left_out(source, "read_limit")
        else:
            asked += 1
            await _linked(ask_jira, site, found, other, required=other in others)

    if readers.search is not None and found.sources:
        # Only words already made safe to show, and only those of the requirements kept.
        words = next((item.text for item in found.items if item.source.kind == "user"), "")

        def query() -> str:
            # The issue's summary goes into a search only while its project is granted, as
            # the policy is at that search: once withdrawn, the person's words go alone,
            # wherever the search would go (ADR 0028).
            said = summary
            if key is not None and not source_allowed(broker.terms().policy, "jira", f"jira:{key}"):
                said = ""
            return " ".join(filter(None, (words, said)))

        await _documents(ask, readers, found, query=query)

    # The person's words ask something of their own when they say more than the keys they
    # name: "OPS-7" is the key alone, written as words.
    says = not named or any(
        item.source.kind == "user" and _says(_JIRA_KEY.sub(" ", item.text)) for item in found.items
    )
    if not any(
        item.purpose == "requirement" and (item.source.kind != "user" or says)
        for item in found.items
    ):
        # Only an issue was asked for, and it could not be read or did not fit: nothing
        # says what the run is to do.
        raise Refused(
            ErrorCode.NOT_FOUND,
            "the issue the request names could not be put in the context "
            f"({missing}), and the request says nothing else",
        )
    return TaskContext(
        contract_version="1",
        run_id=identity.run_id,
        tenant=found.tenant,
        request_fingerprint=request.fingerprint(),
        eligibility=run.eligibility(found.sensitivity, use_mode),
        items=tuple(found.items),
        omitted=tuple(found.omitted),
        token_budget=found.budget,
        tokens_used=found.used,
        assembled_at=clock(),
    )


def words_only(
    run: RunConfiguration,
    identity: RunIdentity,
    request: TaskRequest,
    *,
    use_mode: UseMode,
    clock: Callable[[], datetime],
) -> TaskContext:
    """The context of a run that reads nothing: the person's words, made safe to show.

    For an installation without context readers (the local bindings name none,
    or the supervisor has no tools). A request that names an issue,
    or words that name one, needs a reader: ``Refused``, never a context
    that leaves it out without saying so. Raises ``ValueError`` as ``assemble``.
    """
    bound(run, identity, request)
    if request.task.jira_key is not None or named_issues(request):
        raise Refused(
            ErrorCode.INVALID_CONFIGURATION,
            "the request names an issue, and this installation has no context readers to "
            "read it with: name a Jira reader under `context` in the local bindings "
            "(docs/configuration.md)",
        )
    text = request.task.text
    found = _Assembly(run, run.definition.config.context.token_budget, clock)
    own = ContextSource(kind="user", uri="request:text", revision=text_digest(text or ""))
    if text is None or not found.keep("request", "requirement", own, text):
        raise Refused(
            ErrorCode.INVALID_REQUEST,
            "the request does not fit the project's context budget on its own",
        )
    return TaskContext(
        contract_version="1",
        run_id=identity.run_id,
        tenant=found.tenant,
        request_fingerprint=request.fingerprint(),
        eligibility=run.eligibility(found.sensitivity, use_mode),
        items=tuple(found.items),
        omitted=tuple(found.omitted),
        token_budget=found.budget,
        tokens_used=found.used,
        assembled_at=clock(),
    )


def named_issues(request: TaskRequest) -> tuple[str, ...]:
    """The issues the request is about: the one it names, and those its words name.

    The words as they are made safe to show (``redact``): a key inside what was
    taken out of them is neither read nor said to be missing.
    """
    keys = [request.task.jira_key] if request.task.jira_key is not None else []
    keys += _JIRA_KEY.findall(redact(request.task.text or "")[0])
    return tuple(dict.fromkeys(keys))


def admitted_sources(run: RunConfiguration) -> bool:
    """Whether Jira and OpenViking may be read: the operator's label fits the project's ceiling."""
    policy = run.policy
    return sensitivity_rank(policy.source_sensitivity) <= sensitivity_rank(policy.max_sensitivity)


def withheld(run: RunConfiguration, context: TaskContext) -> tuple[ContextItem, ...]:
    """Items the run's policy as it is now does not let anyone be shown.

    Those whose source it no longer grants, and everything read from Jira and
    OpenViking when the project's ceiling is now below the operator's label.
    """
    sources = admitted_sources(run)
    return tuple(
        item
        for item in context.items
        if not source_allowed(run.policy, item.source.kind, item.source.uri)
        or (not sources and item.source.kind in ("jira", "openviking"))
    )


def incomplete(
    context: TaskContext, request: TaskRequest, run: RunConfiguration | None = None
) -> bool:
    """Whether a context lacks what the request asks for.

    Its own words, the issue it names and every issue its words name must be
    in the context; with ``run``, each still granted under the policy in force.
    """
    gone = {item.id for item in withheld(run, context)} if run is not None else set()
    sources = {(item.source.kind, item.source.uri) for item in context.items if item.id not in gone}
    if any(("jira", f"jira:{key}") not in sources for key in named_issues(request)):
        return True
    return request.task.text is not None and ("user", "request:text") not in sources


def _subject_text(content: bytes) -> str:
    return content.decode("utf-8", "replace")


def subject_shown(content: bytes) -> str:
    """The text an admitted subject of these bytes shows: what ``admit`` makes of them."""
    return redact(_subject_text(content))[0]


class NotAdmitted(ValueError):
    """A subject that cannot be shown to a classifier: it does not fit what is left."""


def subject_uri(run_id: str, kind: str, content: bytes) -> str:
    """What an admitted subject is named by: its kind, its run and the digest of its bytes."""
    return f"{kind}:{run_id}:{hashlib.sha256(content).hexdigest()}"


def subject_of(context: TaskContext, item: ContextItem) -> str | None:
    """The kind of subject an item was admitted as for this context's run, or ``None``."""
    kind, _, rest = item.source.uri.partition(":")
    run_id, _, _ = rest.partition(":")
    if (
        kind not in ("plan", "diff")
        or item.id != f"subject-{kind}"
        or run_id != context.run_id
        or item.tenant != context.tenant
    ):
        return None
    return kind


def admit(
    run: RunConfiguration,
    context: TaskContext,
    *,
    kind: str,
    content: bytes,
    clock: Callable[[], datetime],
) -> ContextItem:
    """A plan, a diff or an infrastructure plan of the run as a context item. Raises
    ``NotAdmitted`` when it does not fit.

    Made safe to show, labelled with the project's ceiling, as everything the
    run read, and counted against what the context left of its budget: it is
    shown to a classifier together with the context, and the two are bounded
    together. A subject that does not fit is not shown in part, and nothing
    else is classified in its place. The item is named by the context's run
    and the digest of ``content`` (``subject_uri``), which is what a
    classifier's word on it is held to (``classify.judge``).
    """
    if kind not in ("plan", "diff", "iac_plan"):
        raise ValueError("a subject is a plan, a diff or an infrastructure plan")
    clean, redactions = redact(_subject_text(content))
    size = tokens(clean)
    if context.tokens_used + size > context.token_budget:
        raise NotAdmitted(f"the {kind} does not fit what is left of the context's budget")
    source = ContextSource(
        kind="repository" if kind == "diff" else "other",
        uri=subject_uri(context.run_id, kind, content),
    )
    return ContextItem(
        id=f"subject-{kind}",
        purpose="observation",
        source=source,
        retrieved_at=clock(),
        digest=text_digest(clean),
        tenant=context.tenant,
        sensitivity=run.policy.max_sensitivity,
        trust="untrusted",
        tokens=size,
        redactions=redactions,
        text=clean,
    )


def reported(
    run: RunConfiguration,
    context: TaskContext,
    reports: Sequence[tuple[str, str, str]],
    *,
    revision: str,
    clock: Callable[[], datetime],
) -> TaskContext:
    """The context with what an investigation's readers reported as items of it (ADR 0025).
    Raises ``NotAdmitted`` when they do not fit.

    ``reports`` are each a dispatch, the title of its node and what it reported, in the
    plan's order. Each becomes an observation of the run's repository at ``revision``, the
    revision the readers read (``found:<run>:<dispatch>``): its title and report made safe
    again, labelled with the project's ceiling, as everything the run read, and counted
    against what the context left of its budget. A question shows it as material a model
    wrote (``tool_output``), never as the request. They are shown whole or not at all: none
    is added when all of them do not fit.
    """
    items: list[ContextItem] = []
    used = context.tokens_used
    taken = {item.id for item in context.items}
    for dispatch, title, text in reports:
        clean, redactions = redact(f"## {title}\n\n{text}")
        size = tokens(clean)
        used += size
        number = len(items) + 1
        while f"found-{number}" in taken:
            number += 1
        taken.add(f"found-{number}")
        items.append(
            ContextItem(
                id=f"found-{number}",
                purpose="observation",
                source=ContextSource(
                    kind="repository",
                    uri=f"found:{context.run_id}:{dispatch}",
                    revision=revision,
                ),
                retrieved_at=clock(),
                digest=text_digest(clean),
                tenant=context.tenant,
                sensitivity=run.policy.max_sensitivity,
                trust="untrusted",
                tokens=size,
                redactions=redactions,
                text=clean,
            )
        )
    if used > context.token_budget:
        raise NotAdmitted(
            "what the investigation reported does not fit what is left of the context's budget"
        )
    return TaskContext.model_validate(
        {
            **context.model_dump(mode="python"),
            "items": (*context.items, *items),
            "tokens_used": used,
        }
    )


# --- Jira ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Refusal:
    """The broker's refusal to read an issue: the outcome and why, in the router's own words."""

    outcome: str
    why: str


def _refused(key: str, refusal: _Refusal) -> str:
    """The refusal of a run whose request names an issue the broker refused to read: the key
    the person gave and the broker's reason, nothing the issue says."""
    return f"the request names {key}, which is not this project's to read: {refusal.why}"


@dataclass(frozen=True)
class _Issue:
    text: str
    summary: str
    revision: str | None
    comments: str
    #: The issues its fields name (parent, links, subtasks), by key.
    linked: tuple[str, ...]
    #: Comments the issue says it has and the answer did not hold.
    comments_missing: bool = False


async def _issue(ask: Any, site: JiraSite, key: str) -> _Issue | _Refusal | Any:
    """An issue as it was read on its site, or why it was not (an ``OmittedItem`` reason, or
    the broker's refusal).

    Only an issue document that is this very issue counts: an answer that is
    no JSON object, names another issue or none, has no fields object, or has
    neither a summary nor a description (nothing it asks) is ``unavailable``;
    one the broker cut short is ``truncated``. A server's words never stand in
    for the issue.
    """
    result = await ask(site, key)
    if result.outcome != "ok" or result.content is None:
        if result.outcome in _REFUSED:
            return _Refusal(str(result.outcome), result.message)
        return "unavailable"
    if result.truncated:
        return "truncated"
    try:
        document = json.loads(result.content)
    except ValueError:
        return "unavailable"
    if not isinstance(document, dict):
        return "unavailable"
    if document.get("key") != key:
        # Moved, another issue, or none named: not the issue asked, under any form of the
        # grant. One of a project not granted was refused by the broker already, under a
        # grant that lists projects; under '*' every project is granted (ADR 0028).
        return "unavailable"
    fields = document.get("fields")
    if not isinstance(fields, dict):
        return "unavailable"
    if not _says(_string(fields.get("summary"))) and not _says(_prose(fields.get("description"))):
        # An issue whose summary and description hold no word (a heading, an empty
        # list a rich-text editor left) asks nothing: it is not the task.
        return "unavailable"
    return _rendered(key, fields)


def _comments(found: _Assembly, source: ContextSource, key: str, issue: _Issue) -> None:
    comments = source.model_copy(update={"uri": f"jira:{key}#comments"})
    if issue.comments:
        found.keep(f"jira-{_slug(key)}-comments", "reference", comments, issue.comments)
    if issue.comments_missing:
        found.left_out(comments, "truncated")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _name(value: Any) -> str | None:
    if isinstance(value, dict) and isinstance(value.get("name"), str):
        return str(value["name"])
    return None


def _brief(issue: Any) -> tuple[str, str] | None:
    """The key of an issue named in another's fields, and its summary."""
    if not isinstance(issue, dict) or not isinstance(issue.get("key"), str):
        return None
    if not _JIRA_KEY.fullmatch(issue["key"]):
        return None
    fields = _mapping(issue.get("fields"))
    summary = _string(fields.get("summary"))
    return str(issue["key"]), summary


def _rendered(key: str, fields: Mapping[str, Any]) -> _Issue:
    summary = _string(fields.get("summary"))
    lines = [f"Jira issue {key}: {summary}".rstrip(": ")]
    facts = [
        f"{label}: {value}."
        for label, value in (
            ("Type", _name(fields.get("issuetype"))),
            ("Status", _name(fields.get("status"))),
            ("Priority", _name(fields.get("priority"))),
        )
        if value
    ]
    if facts:
        lines.append(" ".join(facts))
    labels = [label for label in _list(fields.get("labels")) if isinstance(label, str)]
    if labels:
        lines.append("Labels: " + ", ".join(labels))
    # Another issue is named here by key only, to be read as an item of its own: what it
    # is called is its own project's to say, and goes when that project is withdrawn. How
    # the two are related is said by neither: it would be the words of both.
    linked: list[str] = []

    def named(issue: Any) -> None:
        found = _brief(issue)
        if found is not None:
            linked.append(found[0])

    named(fields.get("parent"))
    for link in _list(fields.get("issuelinks")):
        if isinstance(link, dict):
            named(link.get("outwardIssue"))
            named(link.get("inwardIssue"))
    for task in _list(fields.get("subtasks")):
        named(task)
    description = _prose(fields.get("description")).strip()
    if description:
        lines += ["", description]
    updated = fields.get("updated")
    comments = []
    holder = _mapping(fields.get("comment"))
    listed = _list(holder.get("comments"))
    for comment in listed:
        if isinstance(comment, dict):
            body = _prose(comment.get("body")).strip()
            when = comment.get("created")
            if body:
                comments.append(f"[{when}] {body}" if isinstance(when, str) else body)
    total = holder.get("total")
    return _Issue(
        text="\n".join(lines),
        summary=summary,
        revision=updated[:500] if isinstance(updated, str) and updated else None,
        comments=(
            f"Comments on Jira issue {key}, oldest first, without their authors:\n\n"
            + "\n\n".join(comments)
            if comments
            else ""
        ),
        linked=tuple(dict.fromkeys(linked)),
        comments_missing=isinstance(total, int) and total > len(listed),
    )


_BLOCKS = frozenset(
    {"paragraph", "heading", "blockquote", "codeBlock", "rule", "panel", "table", "tableRow"}
)


def _says(text: str) -> bool:
    """Whether a text holds a word: punctuation and layout alone ask nothing."""
    return re.search(r"\w", text) is not None


def _prose(value: Any) -> str:
    """Text of a field: as it is, or out of Atlassian's document format."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_prose(one) for one in value)
    if not isinstance(value, dict):
        return ""
    kind = value.get("type")
    if kind == "text":
        return str(value.get("text", ""))
    if kind == "hardBreak":
        return "\n"
    attrs = _mapping(value.get("attrs"))
    if kind == "mention":
        return str(attrs.get("text", ""))
    if kind in ("inlineCard", "blockCard"):
        return str(attrs.get("url", ""))
    inner = _prose(value.get("content", []))
    if kind == "listItem":
        return "- " + inner.strip() + "\n" if _says(inner) else ""
    if kind == "tableCell" or kind == "tableHeader":
        return inner.strip() + " | " if _says(inner) else ""
    if kind in _BLOCKS:
        return inner.rstrip() + "\n\n"
    return inner


async def _linked(
    ask: Any,
    site: JiraSite,
    found: _Assembly,
    key: str,
    *,
    required: bool,
) -> None:
    """Another issue, on ``site``, held to the grant before it is asked for (by the caller).

    ``required``: the person's words name it, so it is a requirement; one only
    the issue links to is a reference.
    """
    source = ContextSource(kind="jira", server=_server(site.tool), uri=f"jira:{key}")
    issue = await _issue(ask, site, key)
    if isinstance(issue, _Refusal):
        if required:
            # The person asks about it: the broker's refusal is the owner's, and is said.
            raise Refused(ErrorCode.PROJECT_NOT_AUTHORIZED, _refused(key, issue))
        found.left_out(source, "not_authorized")
        return
    if not isinstance(issue, _Issue):
        found.left_out(source, issue)
        return
    source = source.model_copy(update={"revision": issue.revision})
    purpose = "requirement" if required else "reference"
    found.keep(f"jira-{'named' if required else 'link'}-{_slug(key)}", purpose, source, issue.text)
    if required:
        _comments(found, source, key, issue)


# --- OpenViking ------------------------------------------------------------------------------


def _records(content: str) -> tuple[str, ...]:
    """The documents a search answered with: each record's own URI.

    A structured answer (JSON) gives its records' ``uri`` fields; a textual
    one gives the URI a line starts with. A URI inside what a record says (a
    link in an abstract) is no result and is not read. A revision a result
    states is not kept: the document is read afterwards, and may have changed
    since; what was shown is named by its digest.
    """
    try:
        document: Any = json.loads(content)
    except ValueError:
        document = None
    found: dict[str, None] = {}
    if isinstance(document, (dict, list)):
        lists = document.values() if isinstance(document, dict) else [document]
        for records in lists:
            for record in records if isinstance(records, list) else ():
                uri = record.get("uri") if isinstance(record, dict) else None
                if isinstance(uri, str) and re.fullmatch(_VIKING, uri):
                    found.setdefault(uri, None)
        return tuple(found)
    for match in _RECORD.finditer(content):
        found.setdefault(match.group(1).rstrip(".:;"), None)
    return tuple(found)


async def _documents(
    ask: Any, readers: Readers, found: _Assembly, *, query: Callable[[], str]
) -> None:
    """Documents and skills under the granted roots that the request is about.

    At most ``Readers.searches`` searches and ``Readers.resources`` reads; no
    search when no document may be read. A search or a document that comes
    back cut short is left out as ``truncated``: a part is not shown as the
    whole, and a result list that was cut is said to be. ``query`` is made for
    each search, under the policy as it is then.
    """
    policy = found.run.policy
    if not query().strip() or readers.search is None or readers.resources <= 0:
        return
    wanted: dict[str, None] = {}
    for place, root in enumerate(policy.openviking_roots):
        # A grant of every root is a search of everything: no root is named to it.
        every = root == EVERY
        source = ContextSource(
            kind="openviking", server=_server(readers.search), uri="viking://" if every else root
        )
        if place >= readers.searches:
            found.left_out(source, "read_limit")
            continue
        words = query()
        if not words.strip():
            # What it would have been searched with is withdrawn, and the person said nothing.
            found.left_out(source, "not_authorized")
            continue
        asked = {readers.search_query: words[:QUERY_CHARS]}
        if not every:
            asked[readers.search_root] = root
        result = await ask(readers.search, asked)
        if result.outcome != "ok" or result.content is None:
            found.left_out(
                source, "not_authorized" if result.outcome in _REFUSED else "unavailable"
            )
            continue
        if result.truncated:
            found.left_out(source, "truncated")
        for uri in _records(result.content):
            wanted.setdefault(uri, None)
    read = 0
    for uri in wanted:
        source = ContextSource(kind="openviking", server=_server(readers.read), uri=uri[:2000])
        if not source_allowed(policy, "openviking", uri):
            # A search may name what it has no business with; nothing of it is asked for.
            found.left_out(source, "not_authorized")
            continue
        if read >= readers.resources:
            found.left_out(source, "read_limit")
            continue
        result = await ask(readers.read, {readers.read_uri: uri})
        read += 1
        if result.outcome != "ok" or not result.content:
            found.left_out(
                source, "not_authorized" if result.outcome in _REFUSED else "unavailable"
            )
            continue
        if result.truncated:
            found.left_out(source, "truncated")
            continue
        purpose = "skill" if "/skills/" in uri else "reference"
        heading = f"OpenViking {'skill' if purpose == 'skill' else 'document'} {uri}"
        found.keep(f"viking-{read}", purpose, source, f"{heading}\n\n{result.content}")
