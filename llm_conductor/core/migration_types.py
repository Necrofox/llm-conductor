"""Immutable state boundaries for the explicit request-identity upgrade."""
from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from llm_conductor.constants import MIGRATION_CURRENT_PROFILE, RUN_STAGE_ALL
from llm_conductor.core.progress_types import FileStageHeader, StoredLeaf
from llm_conductor.interfaces import ResumeAuditConfigProtocol
from llm_conductor.l10n.context import ContextRule
from llm_conductor.source_contracts.context import ContextRule as SourceContextRule
from llm_conductor.source_contracts.glossary_cache import (
    GlossaryPatternCache as SourceGlossaryPatternCache,
)


def freeze(value: Any) -> Any:
    """Detach nested mappings and sequences from their mutable input owners."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(freeze(item) for item in value)
    return value


def thaw(value: Any) -> Any:
    """Return ordinary JSON containers from a frozen tree."""
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw(item) for item in value]
    return value


@dataclass(frozen=True)
class MigrationProfile:
    """Effective source and destination requests for one legacy branch."""

    branch: str
    old: Mapping[str, Mapping[str, Any]]
    new: Mapping[str, Mapping[str, Any]]
    config: ResumeAuditConfigProtocol
    source_glossary_cache: SourceGlossaryPatternCache = field(default_factory=SourceGlossaryPatternCache,
                                                             init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'old', freeze(self.old))
        object.__setattr__(self, 'new', freeze(self.new))


@dataclass(frozen=True)
class MigrationFile:
    """Known trees and request resources for a result-relative file."""

    relative_path: str
    source: Any
    profiles: tuple[MigrationProfile, ...]
    glossary: Mapping[str, str]
    context: tuple[ContextRule, ...] = ()
    draft: Any = None
    translated: Any = None
    selected_branch: str | None = None
    stage: str = RUN_STAGE_ALL
    source_context: tuple[SourceContextRule, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, 'glossary', freeze(self.glossary))
        for name in ('source', 'draft', 'translated'):
            object.__setattr__(self, name, freeze(getattr(self, name)))

    @property
    def is_current(self) -> bool:
        """Whether every nonempty profile binding describes current requests."""
        return bool(self.profiles) and all(profile.branch == MIGRATION_CURRENT_PROFILE for profile in self.profiles)


@dataclass(frozen=True)
class MigrationWork:
    """One authoritative database and its selected request bindings."""

    root: str
    files: tuple[MigrationFile, ...]
    cache_dir: str | None = None
    cache_expiry_days: int = 0


@dataclass(frozen=True)
class StateMigrationSelection:
    """Complete selected works and input fingerprints, including absent paths."""

    works: tuple[MigrationWork, ...]
    inputs: tuple[tuple[str, str | None], ...]


@dataclass(frozen=True)
class MigratedLeaf:
    """One proved replacement that keeps accepted text and provenance."""

    relative_path: str
    stage: str
    leaf_path: str
    before: StoredLeaf
    after: StoredLeaf


@dataclass(frozen=True)
class DatabaseMigration:
    """Prepared SQL transformations for one complete work."""

    root: str
    headers: tuple[FileStageHeader, ...]
    leaves: tuple[MigratedLeaf, ...]
    reset_undo: bool


@dataclass(frozen=True)
class CacheMigration:
    """A complete cache document retaining unselected source entries."""

    path: str
    document: str
    converted: int
    unavailable: int
    changed: bool = True


@dataclass(frozen=True)
class ProfileProof:
    """Value-free comparison of effective settings for one output profile/stage."""

    path: str
    branch: str
    operation: str
    differences: tuple[str, ...] = ()


@dataclass(frozen=True)
class RequestProofSummary:
    """Coverage for one work/file/profile/stage, without texts or payloads.

    Accepted and selected scopes are separate; their counts are not added as
    a prediction of requests or cache hits in a future run.
    """

    root: str
    relative_path: str
    branch: str
    operation: str
    scope: str
    identical: int = 0
    different: int = 0
    not_checked: int = 0
    reasons: tuple[str, ...] = ()
    differences: tuple[str, ...] = ()


@dataclass(frozen=True)
class StateMigrationPlan:
    """Pure planning result; issues prohibit preparing or publishing any copy."""

    selection: StateMigrationSelection
    databases: tuple[DatabaseMigration, ...] = ()
    caches: tuple[CacheMigration, ...] = ()
    issues: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    request_proofs: tuple[RequestProofSummary, ...] = ()

    @property
    def compatible(self) -> bool:
        """Whether every selected accepted state has a proved conversion."""
        return not self.issues


@dataclass(frozen=True)
class PreparedArtifact:
    """One individually replaceable file and its recovery evidence."""

    path: str
    before: str | None
    backup: str | None
    backup_digest: str | None
    prepared: str
    after: str


@dataclass(frozen=True)
class PreparedStateMigration:
    """Verified original snapshots and target copies owned by the coordinator."""

    artifacts: tuple[PreparedArtifact, ...]
