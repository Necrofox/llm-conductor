# Frozen from released source; see doc/contracts/source-releases.md.
"""Immutable records shared by progress storage and stage sessions."""
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional, Tuple

from llm_conductor.source_contracts.constants_115 import INPUT_UNKNOWN

StageIdentity = Tuple[str, str]
LeafIdentity = Tuple[str, str, str]


@dataclass(frozen=True)
class StoredLeaf:
    """An accepted answer with request identity, revision, and provenance."""

    cache_key: str
    value: str
    revision: int
    origin: str
    input_digest: Optional[str]
    fingerprints_json: Optional[str]
    input_kind: str = INPUT_UNKNOWN


@dataclass(frozen=True)
class FileStageHeader:
    """Identity of one input file and stage within a result root."""

    relative_path: str
    stage: str
    operation: str
    run_fingerprint: str
    source_digest: Optional[str]
    components_json: Optional[str]


@dataclass(frozen=True)
class WorkLeaf:
    """One accepted leaf joined with its file/stage header."""

    relative_path: str
    stage: str
    leaf_path: str
    cache_key: str
    value: str
    revision: int
    origin: str
    input_digest: Optional[str]
    fingerprints_json: Optional[str]
    run_fingerprint: str
    operation: str
    input_kind: str = INPUT_UNKNOWN


@dataclass(frozen=True)
class ResumeAuditStage:
    """Accepted header and leaves visible to a read-only resume audit."""

    header: Optional[FileStageHeader]
    leaves: Mapping[str, StoredLeaf]


@dataclass(frozen=True)
class LeafUpdate:
    """One accepted row whose value changes. Identity columns stay put."""

    relative_path: str
    stage: str
    leaf_path: str
    cache_key: str
    value: str
    revision: int
    origin: str
    expected_revision: int


@dataclass(frozen=True)
class LeafDelete:
    """One dependent verification row removed in the same transaction."""

    relative_path: str
    stage: str
    leaf_path: str


@dataclass(frozen=True)
class ApplyPlan:
    """Writes for one successful import. Empty means the package had no edits."""

    updates: Tuple[LeafUpdate, ...] = ()
    deletes: Tuple[LeafDelete, ...] = ()
    expected_leaves: Tuple[WorkLeaf, ...] = ()
    affected_keys: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CacheWriteObligation:
    """One durable cache write intention and its cleanup state."""

    operation_id: str
    directory: str
    operation: str
    cache_key: str
    confirmed: bool
    revoked: bool


@dataclass(frozen=True)
class ImportJournal:
    """Typed restoration boundary for the last nonempty import."""

    operation_id: str
    keys: Tuple[str, ...]
    points: Tuple[LeafIdentity, ...]
    before: Tuple[WorkLeaf, ...]
    expected: Tuple[WorkLeaf, ...]
    generations: Mapping[StageIdentity, int]
    stale: Tuple[StageIdentity, ...]
    cache_answers: Tuple[LeafUpdate, ...]
    headers: Mapping[StageIdentity, Optional[FileStageHeader]]

    def __post_init__(self) -> None:
        object.__setattr__(self, 'generations', MappingProxyType(dict(self.generations)))
        object.__setattr__(self, 'headers', MappingProxyType(dict(self.headers)))


@dataclass(frozen=True)
class ReviewSnapshot:
    """Materialized review state from one database read transaction."""

    leaves: Tuple[WorkLeaf, ...]
    headers: Mapping[StageIdentity, FileStageHeader]
    generations: Mapping[StageIdentity, int]
    journal: Optional[ImportJournal] = None
    stale: Tuple[StageIdentity, ...] = ()
    cache_writes: Tuple[CacheWriteObligation, ...] = ()
    revisions: Mapping[LeafIdentity, int] = field(default_factory=dict)
    metadata: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'revisions', MappingProxyType(dict(self.revisions)))
        object.__setattr__(self, 'metadata', MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class UndoPlan:
    """Validated restoration of the last import."""

    operation_id: str
    restores: Tuple[WorkLeaf, ...]
    keys: Tuple[str, ...]
    stale: Tuple[StageIdentity, ...]
