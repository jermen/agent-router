from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_router.config import credentials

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
        home = str(tmp_path_factory.mktemp("home"))
        patch.setenv("HOME", home)
        # The account database gives the router's user the same home, here: a container's
        # user may not be listed at all. What a vault program is given (ADR 0027).
        patch.setattr(credentials, "_account", lambda: ("router-user", home))
        # A front end in a test starts no supervisor unless the test says so.
        patch.setenv("AGENT_ROUTER_START", "0")
        yield
