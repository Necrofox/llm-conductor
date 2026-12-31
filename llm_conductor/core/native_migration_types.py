"""Verified physical operations and outcomes independent of release conversion."""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from llm_conductor.constants import EXIT_CODE_PRIORITY, EXIT_SUCCESS
from llm_conductor.core.access import (
    Destination,
    ParentStamp,
    inspect_destination,
    verify_parent,
)
from llm_conductor.core.paths import canonical_path
from llm_conductor.exceptions import ProgressError
from llm_conductor.interfaces import EvidenceReaderProtocol

Document = dict[str, Any]
Checkpoint = Callable[[], None]
Action = Literal['create', 'replace', 'remove', 'unchanged', 'archive']


@dataclass(frozen=True)
class FileProof:
    """Identity, bytes and permissions observed by the offline planner."""

    path: str
    destination: Destination | None
    digest: str | None
    parent: ParentStamp

    @classmethod
    def read(cls, path: str, io: EvidenceReaderProtocol) -> FileProof:
        """Capture a regular physical path or a proved absence."""
        absolute = os.path.abspath(path)
        if canonical_path(absolute) != os.path.normcase(absolute):
            raise ProgressError(f'Redirected migration path: {path}')
        parent = verify_parent(absolute)
        before = inspect_destination(absolute)
        digest = io.file_digest(absolute) if before else None
        if before != inspect_destination(absolute) or verify_parent(absolute) != parent:
            raise ProgressError(f'Unstable migration path: {absolute}')
        return cls(absolute, before, digest, parent)

    def verify(self, io: EvidenceReaderProtocol) -> None:
        """Refuse data, identity and permission changes after planning."""
        if self != self.read(self.path, io):
            raise ProgressError(f'external_change: {self.path}')


@dataclass(frozen=True)
class ArchiveRef:
    """A late proof bound to one particular retained object."""

    operation_id: str
    archive_id: str
    digest: str


@dataclass(frozen=True)
class ManifestResources:
    """Effective released resources in row order, including explicit absence."""

    context: str | None
    glossary: str | None


@dataclass(frozen=True)
class ProfileProjection:
    """Ordinary source projection behind a local copy or a work-bound profile."""

    branch: str
    ordinary_digest: str
    primary: str | None = None
    prepared_owner: str | None = None


@dataclass(frozen=True)
class PlannedFile:
    """One physical effect, with moves represented by two independent records.

    Sources and dependencies identify data contributors. Proof-only references
    must never supply payload bytes. A release version retains the source
    for later proofs. A SQLite converter only receives a private connection.
    """

    target: FileProof
    artifact_kind: str
    action: Action
    payload: bytes | None = field(default=None, repr=False)
    sources: tuple[FileProof, ...] = ()
    owner_digest: str | None = None
    source_version: str | None = None
    dependencies: tuple[ArchiveRef, ...] = ()
    convert: Callable[[sqlite3.Connection], None] | None = field(default=None, repr=False)
    proof_dependencies: tuple[ArchiveRef, ...] = ()
    manifest_resources: tuple[ManifestResources, ...] = ()
    projection: ProfileProjection | None = None
    pending_prompts: tuple[tuple[str, str], ...] = ()

    @property
    def retained_sources(self) -> tuple[FileProof, ...]:
        """Return original documents to snapshot and bind for this release."""
        if self.source_version is None:
            return ()
        return self.sources or (self.target,)

    @property
    def references(self) -> tuple[ArchiveRef, ...]:
        """Return both data contributors and evidence used only for verification."""
        return tuple(dict.fromkeys((*self.dependencies, *self.proof_dependencies)))


@dataclass(frozen=True)
class VerifiedMigrationPlan:
    """Entire selected operation, with no implicit profile or work discovery."""

    base: str
    files: tuple[PlannedFile, ...]
    locks: tuple[str, ...] = ()
    inputs: tuple[FileProof, ...] = ()
    owners: tuple[tuple[str, str], ...] = ()
    notices: tuple[str, ...] = ()


@dataclass
class MigrationResult:
    """Confirmed effects and all causes retained for final reporting."""

    journals: list[Document] = field(default_factory=list, repr=False)
    paths: list[str] = field(default_factory=list)
    private_paths: list[str] = field(default_factory=list)
    problems: list[tuple[int, str]] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    stopped: bool = False
    recovered: bool = False

    @property
    def code(self) -> int:
        """Select the highest priority without forgetting earlier causes."""
        return min((code for code, _ in self.problems), key=EXIT_CODE_PRIORITY.index, default=EXIT_SUCCESS)
