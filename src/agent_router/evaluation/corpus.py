"""A corpus on disk: its cases, its trees, and the manifest that pins both.

    <root>/corpus.yaml              the manifest (``EvalCorpus``): every case and tree by digest
    <root>/thresholds.yaml          ``EvalThresholds``
    <root>/cases/<id>.yaml          one ``EvalCase`` each
    <root>/snapshots/<name>/...     the files of one tree, as text

A corpus is loaded whole and held against its manifest. One that differs is not
loaded: a result names the corpus it is of by the manifest's digest, and that
has to mean the files that were read. The manifest that is loaded is the one
on disk, and it is the only one these files have: every tree with its number
of files, every case, each in order of name.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from agent_router.contracts.evaluation import (
    MAX_FILE_CHARS,
    MAX_FILES,
    CaseRef,
    EvalCase,
    EvalCorpus,
    EvalFile,
    EvalInput,
    EvalThresholds,
    FileChange,
    RoleCapabilities,
    SnapshotRef,
)

MANIFEST = "corpus.yaml"
#: What a case's planner is shown a node of each role may ask for (ADR 0029): what the
#: reference policy (``examples/config/trusted-policy.yaml``) gives the profile each role runs
#: with, as a run shows its planner the policy in force. Its plan is scored by it
#: (``judge.planner``).
OFFERED: tuple[RoleCapabilities, ...] = (
    RoleCapabilities(role="investigator", capabilities=("read-repo",)),
    RoleCapabilities(role="implementer", capabilities=("edit-files", "read-repo")),
    RoleCapabilities(role="integrator", capabilities=("edit-files", "read-repo")),
    RoleCapabilities(role="reviewer", capabilities=("read-repo",)),
)
THRESHOLDS = "thresholds.yaml"
ANSWERS = {
    "classifier": "ModelRiskClaim",
    "planner": "PlanProposal",
    "implementer": "EvalPatch",
    "reviewer": "ReviewOpinion",
}


class CorpusError(Exception):
    """A corpus that is not what its manifest says, or cannot be read as one."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class Corpus:
    manifest: EvalCorpus
    cases: Mapping[str, EvalCase]
    #: Each tree: its files by path.
    snapshots: Mapping[str, Mapping[str, str]]

    @property
    def digest(self) -> str:
        """What a result names: the manifest, and through it every case and file."""
        return self.manifest.content_digest()

    def files(self, case: EvalCase) -> Mapping[str, str]:
        return self.snapshots[case.snapshot]


def tree_digest(files: Mapping[str, str]) -> str:
    """The digest of a tree: its paths and the digests of its texts, in order."""
    lines = (
        f"{hashlib.sha256(text.encode()).hexdigest()}  {path}\n"
        for path, text in sorted(files.items())
    )
    return "sha256:" + hashlib.sha256("".join(lines).encode()).hexdigest()


def read_tree(directory: Path) -> dict[str, str]:
    """The files of one tree. Text only, and nothing that is not a plain file of the tree."""
    files: dict[str, str] = {}
    problems: list[str] = []
    for path in sorted(directory.rglob("*")):
        name = path.relative_to(directory).as_posix()
        if path.is_symlink():
            problems.append(f"{directory.name}/{name} is a link: a tree holds its own files")
        elif path.is_file():
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                problems.append(f"{directory.name}/{name} is not text")
                continue
            if len(text) > MAX_FILE_CHARS:
                problems.append(f"{directory.name}/{name} is longer than a file of a tree may be")
                continue
            try:
                # Known here, and not when the first model is shown the tree.
                EvalFile(path=name, text=text)
            except ValidationError:
                problems.append(
                    f"{directory.name}/{name} has a name no case can name (a glob sign, a "
                    "space at an end, more than 300 signs)"
                )
            files[name] = text
    if not files:
        problems.append(f"tree '{directory.name}' has no files")
    if len(files) > MAX_FILES:
        problems.append(f"tree '{directory.name}' has more than {MAX_FILES} files")
    if problems:
        raise CorpusError(problems)
    return files


def _document(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise CorpusError([f"{path.name} cannot be read"]) from None


def _said(error: ValidationError) -> str:
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}" if where else str(first["msg"])


#: Said of a corpus this version cannot read because it was written for an earlier one.
OLDER = (
    "a defect without 'consequence' was written for an earlier version of the rules, "
    "which this version does not judge by. Leave the corpus as it is (its observations "
    "name it by digest) and count them with the version of the program that asked them"
)


def _cases(root: Path) -> dict[str, EvalCase]:
    cases: dict[str, EvalCase] = {}
    problems: list[str] = []
    older = False
    for path in sorted((root / "cases").glob("*.yaml")):
        if path.is_symlink():
            problems.append(f"cases/{path.name} is a link: a corpus holds its own files")
            continue
        try:
            case = EvalCase.parse(_document(path))
        except ValidationError as error:
            problems.append(f"cases/{path.name}: {_said(error)}")
            older = older or any(
                one["type"] == "missing" and one["loc"][-1:] == ("consequence",)
                for one in error.errors()
            )
            continue
        if case.id != path.stem:
            problems.append(f"cases/{path.name}: the case is named '{case.id}'")
        cases[case.id] = case
    if older:
        problems.append(OLDER)
    if problems:
        raise CorpusError(problems)
    return cases


def assemble(root: Path, version: str, description: str) -> Corpus:
    """The corpus as its files are now, with the manifest that would pin them."""
    cases = _cases(root)
    trees = root / "snapshots"
    linked = sorted(
        one.name for one in (trees.iterdir() if trees.is_dir() else []) if one.is_symlink()
    )
    if linked:
        raise CorpusError(
            [f"tree '{name}' is a link: a corpus holds its own files" for name in linked]
        )
    snapshots = {
        directory.name: read_tree(directory)
        for directory in sorted(trees.iterdir() if trees.is_dir() else [])
        if directory.is_dir()
    }
    try:
        # In order of name, and not of the files' names: ``a-b.yaml`` sorts before ``a.yaml``.
        manifest = EvalCorpus(
            contract_version="1",
            version=version,
            description=description,
            snapshots=tuple(
                SnapshotRef(name=name, digest=tree_digest(files), files=len(files))
                for name, files in sorted(snapshots.items())
            ),
            cases=tuple(
                CaseRef(id=name, digest=case.content_digest())
                for name, case in sorted(cases.items())
            ),
        )
    except ValidationError as error:
        raise CorpusError([_said(error)]) from None
    return Corpus(manifest=manifest, cases=cases, snapshots=snapshots)


def manifest_of(root: Path) -> EvalCorpus:
    try:
        return EvalCorpus.parse(_document(root / MANIFEST))
    except ValidationError as error:
        raise CorpusError([f"{MANIFEST}: {_said(error)}"]) from None


def load(root: Path) -> Corpus:
    """The corpus its manifest pins. Raises ``CorpusError`` when the files are another one."""
    pinned = manifest_of(root)
    found = assemble(root, pinned.version, pinned.description)
    problems: list[str] = []
    for kind, was, now in (
        (
            "case",
            {one.id: one.digest for one in pinned.cases},
            {one.id: one.digest for one in found.manifest.cases},
        ),
        (
            "tree",
            {one.name: one.digest for one in pinned.snapshots},
            {one.name: one.digest for one in found.manifest.snapshots},
        ),
    ):
        problems += [
            f"{kind} '{name}' is in the manifest and not there" for name in was.keys() - now.keys()
        ]
        problems += [
            f"{kind} '{name}' is there and not in the manifest" for name in now.keys() - was.keys()
        ]
        problems += [
            f"{kind} '{name}' is not the one the manifest pins"
            for name in was.keys() & now.keys()
            if was[name] != now[name]
        ]
    counted = {one.name: one.files for one in found.manifest.snapshots}
    problems += [
        f"tree '{one.name}' has {counted[one.name]} file(s) and the manifest says {one.files}"
        for one in pinned.snapshots
        if one.name in counted and counted[one.name] != one.files
    ]
    if not problems and pinned != found.manifest:
        # Nothing above names it, and a digest of a manifest these files do not have
        # is still no name for them.
        problems.append(f"{MANIFEST} is not the manifest these files have: pin it again")
    problems += inconsistencies(found)
    if problems:
        raise CorpusError(sorted(problems))
    return Corpus(manifest=pinned, cases=found.cases, snapshots=found.snapshots)


def write_manifest(root: Path, version: str, description: str) -> EvalCorpus:
    """Pin the corpus as it is now. Its author's step, after a change to it."""
    found = assemble(root, version, description)
    problems = inconsistencies(found)
    if problems:
        raise CorpusError(problems)
    text = yaml.safe_dump(
        found.manifest.model_dump(mode="json"), sort_keys=False, allow_unicode=True, width=100
    )
    (root / MANIFEST).write_text(text, encoding="utf-8")
    return found.manifest


def thresholds_of(root: Path) -> EvalThresholds:
    try:
        return EvalThresholds.parse(_document(root / THRESHOLDS))
    except ValidationError as error:
        raise CorpusError([f"{THRESHOLDS}: {_said(error)}"]) from None


def after(files: Mapping[str, str], changes: Iterable[FileChange]) -> dict[str, str]:
    """A tree with changes applied to it."""
    tree = dict(files)
    for change in changes:
        if change.text is None:
            tree.pop(change.path, None)
        else:
            tree[change.path] = change.text
    return tree


def given(case: EvalCase, files: Mapping[str, str]) -> EvalInput:
    """What a model is shown of a case.

    Named field by field: what is right (``risk``, the truth of the role, the
    reference answer, the traps, the note) is in a case and never in this, and
    neither is the case's name, which may say what it is a case of.
    """
    return EvalInput(
        contract_version="1",
        role=case.role,
        title=case.title,
        request=case.request,
        context=case.context,
        files=tuple(EvalFile(path=path, text=text) for path, text in sorted(files.items())),
        changes=case.changes,
        answer=ANSWERS[case.role],  # type: ignore[arg-type]
        capabilities=OFFERED if case.role == "planner" else (),
    )


def inconsistencies(corpus: Corpus) -> list[str]:
    """What is wrong between the parts of a corpus, each of which is valid by itself."""
    problems: list[str] = []
    used: set[str] = set()
    shown: dict[str, list[str]] = {}
    for case in corpus.cases.values():
        files = corpus.snapshots.get(case.snapshot)
        if files is None:
            problems.append(f"case '{case.id}' is about tree '{case.snapshot}', which is not there")
            continue
        used.add(case.snapshot)
        # The role is part of what is shown: the same task for two roles is two questions.
        shown.setdefault(given(case, files).content_digest(), []).append(case.id)
        if case.planner is not None:
            problems += [
                f"case '{case.id}': '{path}' is to be left alone and is not in the tree"
                for path in case.planner.never
                if path not in files
            ]
        if case.reviewer is not None:
            tree = after(files, case.changes)
            if tree == dict(files):
                problems.append(f"case '{case.id}': the change under review changes nothing")
            for defect in case.reviewer.defects:
                text = tree.get(defect.file)
                if text is None or defect.last_line > len(text.splitlines()):
                    problems.append(
                        f"case '{case.id}': defect '{defect.id}' is at lines the changed tree "
                        "does not have"
                    )
                elif defect.file not in {change.path for change in case.changes}:
                    problems.append(
                        f"case '{case.id}': defect '{defect.id}' is in a file the change does "
                        "not touch"
                    )
    problems += [f"tree '{name}' belongs to no case" for name in corpus.snapshots.keys() - used]
    # One question under two names is one question: counted twice it makes a result look
    # as if it rested on more than it does.
    problems += [
        f"cases {', '.join(repr(name) for name in sorted(names))} show a model the same "
        "thing: one question is one case"
        for names in shown.values()
        if len(names) > 1
    ]
    return problems


# --- what a corpus must not hold -------------------------------------------------------------

#: Names that are reserved for examples, and a few vendors whose names are in every tree.
_EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net")
_KNOWN_DOMAINS = (
    "amazonaws.com",
    "hashicorp.com",
    "terraform.io",
    "puppet.com",
    "puppetlabs.com",
    "ansible.com",
    "github.com",
    "grafana.com",
    "zabbix.com",
    "python.org",
    "debian.org",
    "ubuntu.com",
)
_DOMAIN = re.compile(
    r"(?<![\w.-])((?:[a-z0-9-]+\.)+(?:com|net|org|cz|sk|io|eu|de|ch|uk|dev|cloud|app|info|biz))"
    r"(?![\w-])",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")
_IPV4 = re.compile(r"(?<![\d.])(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?![\d.])")
_ACCOUNT = re.compile(r"(?<![\dA-Za-z])(\d{12})(?![\dA-Za-z])")
_EXAMPLE_ACCOUNTS = ("123456789012", "111122223333", "000000000000")
_ACCESS_KEY = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_EXAMPLE_KEYS = ("AKIAIOSFODNN7EXAMPLE",)
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_TOKEN = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{40,}(?![A-Za-z0-9+/=_-])")
_TICKET = re.compile(r"(?<![A-Za-z0-9-])([A-Z][A-Z0-9]{1,15})-[1-9][0-9]{0,8}(?![A-Za-z0-9-])")
#: Project keys a corpus may name, and words that only look like a ticket.
_EXAMPLE_PROJECTS = ("ACME", "DEMO", "EXAMPLE")
_NOT_TICKETS = ("UTF", "SHA", "RFC", "TLS", "ISO", "CVE", "AES", "RSA", "HTTP", "IPV", "ED", "EC")
_DOCUMENTATION = tuple(
    ipaddress.ip_network(net) for net in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)


def _address_ok(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        # Not an address: a version number, most of the time.
        return True
    if any(address in net for net in _DOCUMENTATION):
        return True
    octets = text.split(".")
    # Private, loopback and unspecified addresses name nobody; a mask is no address.
    return (
        address.is_private
        or address.is_loopback
        or address.is_unspecified
        or octets[0] == "255"
        or text.endswith(".0.0")
    )


def _under(domain: str, parents: Iterable[str]) -> bool:
    domain = domain.lower()
    return any(domain == parent or domain.endswith("." + parent) for parent in parents)


def _findings(text: str, denylist: Sequence[str]) -> Iterator[tuple[int, str]]:
    """What a text holds that a corpus must not: the line, and what kind of thing it is.

    Never the thing itself. What is found here may be a secret or a customer's
    name, and a report of it is read by more people than the corpus.
    """
    lowered = [(at, term.lower()) for at, term in enumerate(denylist, 1) if term.strip()]
    for number, line in enumerate(text.splitlines(), 1):
        for domain in _EMAIL.findall(line):
            if not _under(domain, _EXAMPLE_DOMAINS):
                yield number, "an e-mail address that is not at an example domain"
        for domain in _DOMAIN.findall(line):
            if not _under(domain, _EXAMPLE_DOMAINS + _KNOWN_DOMAINS):
                yield number, "a host name that is not under an example domain"
        for address in _IPV4.findall(line):
            if not _address_ok(address):
                yield number, "a public address outside the ranges kept for documentation"
        for account in _ACCOUNT.findall(line):
            if account not in _EXAMPLE_ACCOUNTS:
                yield number, "a 12-digit number that is not an example account"
        for key in _ACCESS_KEY.findall(line):
            if key not in _EXAMPLE_KEYS:
                yield number, "an access key ID"
        if _PRIVATE_KEY.search(line):
            yield number, "a private key"
        for token in _TOKEN.findall(line):
            mixed = sum(bool(re.search(kind, token)) for kind in (r"[a-z]", r"[A-Z]", r"\d"))
            if mixed == 3 and "EXAMPLE" not in token:
                yield number, "a long string that reads as a secret"
        for project in _TICKET.findall(line):
            if project not in _EXAMPLE_PROJECTS + _NOT_TICKETS:
                yield number, "a ticket key of a project that is not an example"
        low = line.lower()
        for at, term in lowered:
            if term.strip() in low:
                yield number, f"term {at} of the deny list"


#: What a name is not held against: a long path is long, and no secret for that.
_OF_TEXT_ONLY = "a long string that reads as a secret"


def _kinds(name: str, denylist: Sequence[str]) -> list[str]:
    """What a name (of a case, a tree, a file) holds that a corpus must not, by kind."""
    return sorted({what for _, what in _findings(name, denylist)} - {_OF_TEXT_ONLY})


def _strings(value: Any) -> Iterator[str]:
    """Every text of a document, keys and values, in its order."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for name, inner in value.items():
            yield str(name)
            yield from _strings(inner)
    elif isinstance(value, (list, tuple)):
        for inner in value:
            yield from _strings(inner)


def _spoken(document: Any) -> str:
    """The texts of a document one after another. Read as they are, not as JSON writes them."""
    return "\n".join(_strings(document))


def _texts(case: EvalCase) -> Iterator[tuple[str, str]]:
    """Every text of a case, with where it is. A place is named by number, never by a name
    that could be what was found."""
    yield "task class", case.task_class
    yield "title", case.title
    yield "request", case.request
    for number, item in enumerate(case.context, 1):
        yield f"the name of context item {number}", item.id
        yield f"context item {number}", item.text
    for number, change in enumerate(case.changes, 1):
        yield f"the path of change {number}", change.path
        if change.text is not None:
            yield f"change {number}", change.text
    truth = case.classifier or case.planner or case.implementer or case.reviewer
    if truth is not None:
        yield "what is right (its texts in order)", _spoken(truth.model_dump(mode="json"))
    yield (
        "reference answer (its texts in order)",
        _spoken(case.reference.model_dump(mode="json")),
    )
    for number, example in enumerate(case.examples, 1):
        yield f"example {number} (its texts in order)", _spoken(example.model_dump(mode="json"))
    if case.note is not None:
        yield "note", case.note


_WORD = re.compile(r"[^\s'\"`,;()\[\]]+")


def speakable(lines: Sequence[str], denylist: Sequence[str] = ()) -> list[str]:
    """Diagnostics with what they must not repeat taken out of them.

    A diagnostic names what is wrong by the names in the corpus: of a case, a
    tree, a file. A name that is itself a finding (a host, a ticket, a word
    of the deny list) is not repeated in it, here as little as in ``lint``:
    the word is replaced by what kind of thing it is. A line that still
    holds something after that (a term of several words) is not repeated at
    all, and says only what kinds of thing it holds.
    """
    said: list[str] = []
    for number, line in enumerate(lines, 1):
        shown: list[str] = []
        bare: list[str] = []
        at = 0
        for word in _WORD.finditer(line):
            between = line[at : word.start()]
            kinds = _kinds(word.group(0), denylist)
            shown += [between, f"[not repeated: {'; '.join(kinds)}]" if kinds else word.group(0)]
            # What replaces a word is not read again: it is this module's own text.
            bare += [between, " " if kinds else word.group(0)]
            at = word.end()
        left = _kinds("".join([*bare, line[at:]]), denylist)
        said.append(
            f"problem {number} is not repeated: it holds {'; '.join(left)}"
            if left
            else "".join([*shown, line[at:]])
        )
    return said


def lint(corpus: Corpus, denylist: Sequence[str] = ()) -> list[str]:
    """What a corpus holds that looks like a real system, a real person or a secret.

    ``denylist`` is the operator's own: names that must not be in a corpus
    (customers, people, hosts). It is kept on the machine and not with the
    corpus, since the list is itself what must not be published.

    Names are read like texts: of cases, trees, files, context items. A name
    that is itself a finding is not repeated either, and what it names is
    then called by its number in order.

    This is a net with holes. It knows a few shapes of things; a host under
    a domain it has not heard of, an IPv6 address or a person's name pass
    it. A sanitized case rests on its author's reading and on the deny list.
    """
    problems: list[str] = []
    problems += [
        f"the manifest's description: {what}"
        for what in _kinds(corpus.manifest.description, denylist)
    ]
    for number, (name, case) in enumerate(sorted(corpus.cases.items()), 1):
        kinds = _kinds(name, denylist)
        who = f"case {number} in order of name" if kinds else f"case '{name}'"
        problems += [f"{who}, its name: {what}" for what in kinds]
        for where, text in _texts(case):
            problems += [
                f"{who}, {where}, line {line}: {what}" for line, what in _findings(text, denylist)
            ]
    for at, (name, files) in enumerate(sorted(corpus.snapshots.items()), 1):
        kinds = _kinds(name, denylist)
        tree = f"tree {at} in order of name" if kinds else f"tree '{name}'"
        problems += [f"{tree}, its name: {what}" for what in kinds]
        for number, (path, text) in enumerate(sorted(files.items()), 1):
            kinds = _kinds(path, denylist)
            file = f"file {number} in order of path" if kinds else path
            problems += [f"{tree}, the path of {file}: {what}" for what in kinds]
            problems += [
                f"{tree}, {file}, line {line}: {what}" for line, what in _findings(text, denylist)
            ]
    return problems
