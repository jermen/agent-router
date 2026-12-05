from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def root() -> Path:
    return ROOT


@pytest.fixture(autouse=True)
def _a_home_of_its_own(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """No test writes below the home of whoever runs it: a supervisor's socket is kept there.

    A patch of its own, so that a test that undoes its own patches keeps the home.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
        # A front end in a test starts no supervisor unless the test says so.
        patch.setenv("AGENT_ROUTER_START", "0")
        yield
