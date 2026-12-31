"""Immutable messages shared by the migration planner and the offline work verifier."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

from llm_conductor.constants import MIGRATION_PREPARED_SUFFIX

if TYPE_CHECKING:
    from llm_conductor.cli.migration_jobs import PlannedJob
    from llm_conductor.cli.native_jobs import JobEntry, ResolvedJob
    from llm_conductor.core.native_migration_types import FileProof, PlannedFile
    from llm_conductor.core.request_prefixes import StructuralPath
    from llm_conductor.native_config import NativeProfile


@dataclass(frozen=True)
class WorkEntry:
    """Ordered input and stage binding, with independent source and target settings."""

    original: JobEntry
    target: JobEntry
    branch: str | None
    model: bytes | None = field(repr=False)
    context: bytes | None = field(repr=False)
    active: NativeProfile = field(repr=False)
    paths: tuple[StructuralPath, ...] = field(repr=False)
    pending_prompts: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, eq=False)
class WorkJob:
    """One exact selection. A native-only job supplies no released evidence."""

    selection: PlannedJob = field(repr=False)
    version: str | None
    conductor: bytes | None = field(repr=False)
    entries: tuple[WorkEntry, ...] = field(repr=False)


class RefusalReason(Enum):
    """Safe terminal reasons, independent of the contents of work records."""

    SOURCE = 'missing source evidence'
    OWNER = 'incompatible owner'
    REQUEST = 'incompatible request'
    CACHE = 'conflicting cache'
    CATALOG = 'invalid prefix catalog'


@dataclass(frozen=True)
class WorkRefusal:
    """Refuse the entire selection because a particular job failed verification."""

    job: WorkJob
    reason: RefusalReason


@dataclass(frozen=True)
class PreparedProfile:
    """Job-specific profile bytes for a selected destination with a verified catalog."""

    path: str
    payload: bytes = field(repr=False)
    instead_of: str | None = None


@dataclass(frozen=True)
class WorkEffects:
    """Verified effects for one whole job, including an explicit empty decision."""

    job: WorkJob
    files: tuple[PlannedFile, ...]
    inputs: tuple[FileProof, ...] = ()
    locks: tuple[str, ...] = ()
    prepared: tuple[PreparedProfile, ...] = ()
    verified_prompts: tuple[tuple[str, str], ...] = ()


def prepared_profile_path(job: ResolvedJob, profile: str) -> str:
    """Return the only new work-specific destination accepted for this profile."""
    return os.path.join(os.path.dirname(job.path),
                        os.path.basename(job.path) + '.' + os.path.basename(profile) + MIGRATION_PREPARED_SUFFIX)
