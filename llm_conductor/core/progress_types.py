"""Immutable records shared by progress storage and stage sessions."""
from dataclasses import dataclass
from typing import Optional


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
