"""Configuration of a router installation: loading, reloading and what a run is pinned to.

Three documents belong to the operator (model registry, trusted policy, local
bindings) and are read from the router's configuration directory. Two belong to
a repository (project configuration and policy) and are read from the commit a
run starts from. ``Configuration.pin`` turns an authenticated caller and a
request into the configuration of one run, or refuses.
"""

from __future__ import annotations

from .credentials import CredentialError, Secret, readiness_problems
from .credentials import resolve as resolve_credential
from .documents import ConfigError, Problem
from .repository import POLICY_FILE, PROJECT_FILE, ProjectDefinition, read_definition
from .resolve import Configuration, Refused, RunConfiguration
from .snapshot import (
    ADAPTERS,
    BINDINGS_FILE,
    REGISTRY_FILE,
    TRUSTED_POLICY_FILE,
    Snapshot,
    installed_directory,
    load,
)
from .store import ConfigStore, FileVersionLog, MemoryVersionLog, Reload, VersionLog

__all__ = [
    "ADAPTERS",
    "BINDINGS_FILE",
    "POLICY_FILE",
    "PROJECT_FILE",
    "REGISTRY_FILE",
    "TRUSTED_POLICY_FILE",
    "ConfigError",
    "ConfigStore",
    "Configuration",
    "CredentialError",
    "FileVersionLog",
    "MemoryVersionLog",
    "Problem",
    "ProjectDefinition",
    "Refused",
    "Reload",
    "RunConfiguration",
    "Secret",
    "Snapshot",
    "VersionLog",
    "installed_directory",
    "load",
    "read_definition",
    "readiness_problems",
    "resolve_credential",
]
