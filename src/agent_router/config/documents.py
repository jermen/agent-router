"""Reading configuration documents: plain YAML from files the operator owns.

A configuration document is data and nothing else. The reader accepts mappings,
lists and scalars; it does not accept anchors, aliases, explicit tags, duplicate
keys or anything above a megabyte, and it leaves a date as the text that was
written. What it reports never repeats the document: a file can be wrong because
someone pasted a secret into it, as a value or as a key.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from typing import Any, cast

import yaml
from pydantic import ValidationError

from ..contracts import Contract

#: Nothing the router reads as configuration is larger than this.
MAX_BYTES = 1 << 20


@dataclass(frozen=True)
class Problem:
    """One reason a configuration is refused: which document, where in it, and why."""

    document: str
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.document}: {self.where}: {self.message}"


class ConfigError(Exception):
    """A configuration that is not used. It carries every problem found, not the first."""

    def __init__(self, problems: list[Problem] | tuple[Problem, ...]) -> None:
        self.problems = tuple(problems)
        super().__init__("; ".join(str(problem) for problem in self.problems))


class _Refused(yaml.constructor.ConstructorError):
    """Well-formed YAML that is not plain data. Its message is one of ours, never the parser's."""


class _Plain(yaml.SafeLoader):
    """YAML as a notation for JSON: no references, no tags, no repeated keys, no dates."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        event = self.peek_event()  # type: ignore[no-untyped-call]
        reason = None
        if isinstance(event, yaml.AliasEvent):
            reason = "an alias; write the value out"
        elif getattr(event, "anchor", None) is not None:
            reason = "an anchor; write the value out"
        elif getattr(event, "tag", None) is not None:
            reason = "an explicit tag"
        if reason is not None:
            raise _Refused(None, None, reason, cast("yaml.error.Mark", event.start_mark))
        return super().compose_node(parent, index)


def _mapping(loader: _Plain, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _value in node.value:
        if not isinstance(key_node, yaml.ScalarNode) or key_node.tag.endswith(":merge"):
            raise _Refused(None, None, "a key that is not a scalar", key_node.start_mark)
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise _Refused(None, None, "a key written twice", key_node.start_mark)
        seen.add(key)
    return loader.construct_mapping(node, deep=True)


_Plain.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)
# `2026-12-02` stays the text the operator wrote; the contracts parse dates themselves.
_Plain.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def decode(data: bytes, document: str) -> Any:
    """The value a document holds. Raises ``ConfigError`` when it is not plain YAML.

    The parser's own words are not passed on: they can quote the document.
    """
    if len(data) > MAX_BYTES:
        raise ConfigError([Problem(document, "(document)", f"larger than {MAX_BYTES} bytes")])
    try:
        return yaml.load(data.decode("utf-8"), Loader=_Plain)  # noqa: S506 - a SafeLoader subclass
    except UnicodeDecodeError:
        raise ConfigError([Problem(document, "(document)", "not UTF-8 text")]) from None
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        line = f"line {mark.line + 1}" if mark is not None else "(document)"
        reason = str(error.problem) if isinstance(error, _Refused) else "not well-formed YAML"
        raise ConfigError([Problem(document, line, reason)]) from None
    except ValueError:
        # What the YAML library raises for a scalar it resolves and cannot build.
        raise ConfigError([Problem(document, "(document)", "not well-formed YAML")]) from None


def ownership_problem(status: os.stat_result) -> str | None:
    """Why an opened file or directory is not the operator's own, if it is not.

    It belongs to the user the router runs as or to root, and nobody else can
    write to it. Policy that another account can edit is not a ceiling.
    """
    if status.st_uid not in (0, os.geteuid()):
        return "owned by another user than the router's or root"
    if status.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return "writable by group or others"
    return None


def open_directory(path: str | os.PathLike[str]) -> int:
    """A descriptor of a directory. Raises ``OSError``. The caller checks and closes it."""
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)


def close(handle: int) -> None:
    """Give a descriptor back. What was read or flushed through it is not undone by a failure."""
    with contextlib.suppress(OSError):
        os.close(handle)


def read_descriptor(handle: int, limit: int) -> bytes:
    """At most ``limit`` + 1 bytes of an opened file. Raises ``OSError``."""
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining > 0:
        chunk = os.read(handle, min(remaining, 1 << 16))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_at(
    directory: int, name: str, document: str, limit: int = MAX_BYTES, *, optional: bool = False
) -> bytes:
    """The bytes of an operator's file, read from the object whose ownership was checked.

    The file is opened inside an already checked directory, without following a
    link. The descriptor itself is judged before anything is made of it, so a
    directory or a device in the file's place is refused like any other wrong
    file, and it is that descriptor that is read. Raises ``ConfigError``. At
    most ``limit`` + 1 bytes are returned.

    With ``optional`` a file that is not there raises ``FileNotFoundError``:
    absent is then told apart from unreadable.
    """

    def refuse(message: str) -> ConfigError:
        return ConfigError([Problem(document, "(file)", message)])

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        handle = os.open(name, flags, dir_fd=directory)
    except FileNotFoundError:
        if optional:
            raise
        raise refuse("missing or unreadable") from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise refuse("a symbolic link, not a file of the directory") from None
        raise refuse("missing or unreadable") from None
    try:
        status = os.fstat(handle)
        if not stat.S_ISREG(status.st_mode):
            raise refuse("not a regular file")
        reason = ownership_problem(status)
        if reason is not None:
            raise refuse(reason)
        return read_descriptor(handle, limit)
    except OSError:
        raise refuse("missing or unreadable") from None
    finally:
        close(handle)


@cache
def _schema_words(contract: type[Contract]) -> frozenset[str]:
    """Every field name and fixed value a contract's schema knows: safe to show in a location."""
    words: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            words.update(str(name) for name in node.get("properties", {}))
            if isinstance(node.get("const"), str):
                words.add(node["const"])
            words.update(value for value in node.get("enum", ()) if isinstance(value, str))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(contract.model_json_schema())
    return frozenset(words)


def _where(contract: type[Contract], issue: Any) -> str:
    """Where a violation is, in words of the schema. A key of the document is not repeated."""
    known = _schema_words(contract)
    parts = [
        str(part) if isinstance(part, int) or part in known else "(key)" for part in issue["loc"]
    ]
    if issue["type"] == "extra_forbidden" and parts:
        parts[-1] = "(unknown field)"
    return "/".join(parts) or "(document)"


#: Messages of the validation library that quote what was read.
_REWORDED = {"union_tag_invalid": "not one of the kinds this field can be"}


def _texts(value: Any) -> Iterator[str]:
    """Every key and every text of a decoded document."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)
    elif isinstance(value, str):
        yield value


def parse[C: Contract](contract: type[C], value: Any, document: str, *, foreign: bool = False) -> C:
    """Validate a decoded document. Every violation becomes a problem with its place.

    Neither the rejected value nor an unknown key is repeated. A message of one
    of the contracts' own rules may name an identifier of an operator's
    document, once it passed its pattern.

    ``foreign`` is for a document somebody else wrote: a repository's. Nothing
    of it is repeated at all, identifiers included. The rules of the project
    contracts name places and no values, and that is not left to their
    discipline alone: a message that contains a text of the document which is
    not a word of the schema is replaced by one that says only that a rule is
    not met.
    """
    try:
        return contract.parse(value)
    except ValidationError as error:
        issues = error.errors(include_url=False, include_input=False, include_context=False)
        known = _schema_words(contract)
        own = {text for text in _texts(value) if len(text) > 2 and text not in known}

        def message(issue: Any) -> str:
            said = str(_REWORDED.get(issue["type"], issue["msg"]))
            if foreign and any(text in said for text in own):
                return "a rule of the contract is not met"
            return said

        raise ConfigError(
            [Problem(document, _where(contract, issue), message(issue)) for issue in issues]
        ) from None


def content_digest(model: Contract) -> str:
    """What a version of a document stands for: its content, not its spelling.

    Comments, key order and quoting can change without a new version. Anything
    the router would read differently cannot.

    A field that has its default value is left out, written or not. A later
    router that knows one more optional field therefore reads the same digest
    for every document that does not use the field, and an installation's
    version log stays valid across the upgrade. The price is a rule for the
    contracts: within a major version a default never changes.
    """
    canonical = json.dumps(
        model.model_dump(mode="json", exclude_defaults=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()
