"""The documents cite fixtures as proof. A citation of a file that is gone proves nothing."""

from __future__ import annotations

import re

import pytest
from conftest import ROOT

FIXTURES = ROOT / "fixtures/v1"
DOCS = sorted((ROOT / "docs").rglob("*.md")) + [ROOT / "README.md"]
KINDS = ("valid", "invalid", "scenarios", "journeys", "gate", "rollout")
CODE = re.compile(r"`([^`\n]+)`")


def _citations() -> list[tuple[str, str]]:
    """Every backticked fixture path, with a bare file name resolved against the one before."""
    found: list[tuple[str, str]] = []
    for doc in DOCS:
        directory = ""
        for text in CODE.findall(doc.read_text(encoding="utf-8")):
            text = text.removeprefix("fixtures/v1/")
            if text.startswith(tuple(f"{kind}/" for kind in KINDS)) and "<" not in text:
                directory = text.rsplit("/", 1)[0]
                found.append((doc.name, text))
            elif directory and re.fullmatch(r"[a-z0-9*-]+\.(json|yaml)", text):
                found.append((doc.name, f"{directory}/{text}"))
            elif not text.endswith((".json", ".yaml")):
                directory = ""
    return found


CITATIONS = _citations()


def test_the_documents_cite_fixtures() -> None:
    assert len(CITATIONS) > 40


@pytest.mark.parametrize(("doc", "path"), CITATIONS, ids=[f"{d}:{p}" for d, p in CITATIONS])
def test_cited_fixture_exists(doc: str, path: str) -> None:
    target = path.rstrip("/")
    assert list(FIXTURES.glob(target)), f"{doc} cites fixtures/v1/{path}, which does not exist"
