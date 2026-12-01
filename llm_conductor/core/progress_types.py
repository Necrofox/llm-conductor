"""Immutable records shared by progress storage and stage sessions."""
from dataclasses import dataclass
from typing import Mapping, Optional, Tuple


@dataclass(frozen=True)
class StoredLeaf:
    """An accepted answer with request identity, revision, and provenance."""

    cache_key: str
    value: str
    revision: int
    origin: str
    input_digest: Optional[str]
    fingerprints_json: Optional[str]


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
