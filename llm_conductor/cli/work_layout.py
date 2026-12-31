"""Native job locations and read-only ownership checks before a writer is opened."""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable

from llm_conductor.cli.paths import is_inside
from llm_conductor.constants import (
    CACHE_FILENAME_TEMPLATE,
    CACHE_LOCK_FILENAME,
    LEAVES_DIR_NAME,
    NATIVE_EXPORT_REPORT_FILENAME,
    NATIVE_HEARTBEAT_FILENAME,
    NATIVE_SCHEMA_VERSION,
    NATIVE_STAGES,
    NATIVE_USAGE_REPORT_FILENAME,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_DB_FILENAME,
    PROGRESS_MIGRATION_SNAPSHOT_FILENAME,
    PROGRESS_SNAPSHOT_FILENAME,
    PROGRESS_STATE_FILENAME,
    PUBLICATION_REPORT_FILENAME,
    REQUEST_PREFIXES_FILENAME,
    RESULT_OWNER_FILENAME,
    RESUME_DIR_NAME,
    RUN_REPORT_FILENAME,
    SQLITE_AUXILIARY_SUFFIXES,
    STAGE_FINAL,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
    USAGE_REPORT_FILENAME,
    WORK_OWNER_FILENAME,
)
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.native_identity import domain_digest
from llm_conductor.core.paths import (
    PathInfo,
    PathInspection,
    canonical_path,
    host_relative_path,
    is_remote_path,
    paths_alias,
)
from llm_conductor.exceptions import FileOperationError, TargetError
from llm_conductor.interfaces import FileOperationsProtocol, Logger

_VIEW_DIRS = (*NATIVE_STAGES, STAGE_FINAL, LEAVES_DIR_NAME)
_WORK_FILES = (PROGRESS_DB_FILENAME, RUN_REPORT_FILENAME, NATIVE_EXPORT_REPORT_FILENAME,
               NATIVE_USAGE_REPORT_FILENAME, NATIVE_HEARTBEAT_FILENAME, REQUEST_PREFIXES_FILENAME)
_WORK_ARTIFACTS = (*_VIEW_DIRS, *_WORK_FILES)
_SOURCE_ARTIFACTS = (RESULT_OWNER_FILENAME, STAGE_TRANSLATED, STAGE_REDACTED, RESUME_DIR_NAME,
                     PUBLICATION_REPORT_FILENAME, USAGE_REPORT_FILENAME, PROGRESS_STATE_FILENAME,
                     PROGRESS_SNAPSHOT_FILENAME, PROGRESS_MIGRATION_SNAPSHOT_FILENAME)


def _parents(path: str) -> Iterable[str]:
    """Yield physical path ancestors, starting at the immediate parent."""
    while (parent := os.path.dirname(path)) != path:
        yield parent
        path = parent


class _PathGuard:
    """One read-only validation pass, with cached filesystem identities."""

    def __init__(self) -> None:
        self.inspection = PathInspection()
        self._guarded: set[str] = set()
        self._owned_roots: dict[str, bool] = {}

    def inspect(self, path: str) -> PathInfo:
        try:
            return self.inspection.inspect(path)
        except (OSError, ValueError) as exc:
            raise TargetError(f'Cannot inspect filesystem path {path!r}: {exc}') from exc

    def require_unguarded(self, info: PathInfo, *, ancestors: bool = False) -> None:
        for path in (info.path, info.physical):
            addresses = (path, *_parents(path)) if ancestors else (path,)
            for address in addresses:
                if address not in self._guarded:
                    require_no_migration(address)
                    self._guarded.add(address)

    def reject_foreign_work(self, info: PathInfo, selected_work: str | None) -> None:
        for path in dict.fromkeys((info.path, info.physical)):
            for directory in (path, *_parents(path)):
                if directory == selected_work:
                    continue
                if directory not in self._owned_roots:
                    self._owned_roots[directory] = any(os.path.lexists(os.path.join(directory, name))
                                                       for name in (WORK_OWNER_FILENAME, RESULT_OWNER_FILENAME,
                                                                    PROGRESS_DB_FILENAME, PROGRESS_SNAPSHOT_FILENAME,
                                                                    PROGRESS_MIGRATION_SNAPSHOT_FILENAME))
                if self._owned_roots[directory]:
                    raise TargetError(f'Path belongs to a different work directory: {directory}')

    def check_role(self, info: PathInfo, *, directory: bool) -> None:
        if info.mode is not None and not (info.directory if directory else info.regular_file):
            kind = 'directory' if directory else 'regular file'
            raise TargetError(f'Expected a {kind}: {info.path}')
        for parent in _parents(info.physical):
            ancestor = self.inspect(parent)
            if ancestor.mode is not None and not ancestor.directory:
                raise TargetError(f'Expected a directory at path ancestor: {parent}')


def _identities(paths: Iterable[PathInfo]) -> tuple[set[str], set[tuple[int, int]]]:
    physical: set[str] = set()
    identities: set[tuple[int, int]] = set()
    for info in paths:
        physical.add(info.physical)
        if info.identity is not None:
            identities.add(info.identity)
    return physical, identities


@dataclass(frozen=True)
class NativeWorkLayout:
    """Canonical physical owner, work root and independent cache root."""

    job_path: str
    job_kind: str
    work_dir: str
    cache_dir: str

    @classmethod
    def resolve(cls, job_path: str, job_kind: str, work_dir: str, cache_dir: str, *,
                include_cache: bool = True) -> NativeWorkLayout:
        """Resolve paths at the layout boundary before guards or locks are evaluated."""
        if job_kind not in ('json', 'manifest'):
            raise ValueError(f'Unknown job kind: {job_kind}')
        cache = canonical_path(cache_dir) if include_cache else os.path.normcase(os.path.abspath(cache_dir))
        return cls(canonical_path(job_path), job_kind, canonical_path(work_dir), cache)

    @property
    def owner_digest(self) -> str:
        """The work-owner SHA-256 digest specified by the native contract."""
        return domain_digest('owner', {'job_kind': self.job_kind, 'job_path': self.job_path, 'work_dir': self.work_dir})

    @property
    def owner_path(self) -> str:
        """Path of the native work owner document."""
        return os.path.join(self.work_dir, WORK_OWNER_FILENAME)

    def owner_document(self) -> dict[str, Any]:
        """Build the native owner document for a selected writer."""
        return {
            'kind': 'work_owner', 'schema_version': NATIVE_SCHEMA_VERSION,
            'job': {'path': self.job_path, 'name': os.path.basename(self.job_path), 'kind': self.job_kind},
            'work_dir': self.work_dir, 'owner_digest': self.owner_digest,
        }

    @property
    def progress_path(self) -> str:
        """Authoritative database location."""
        return os.path.join(self.work_dir, PROGRESS_DB_FILENAME)

    def cache_path(self, stage: str) -> str:
        """Return a cache path for a recorded stage."""
        if stage not in NATIVE_STAGES:
            raise ValueError(f'Unknown stage: {stage}')
        return os.path.join(self.cache_dir, CACHE_FILENAME_TEMPLATE.format(operation=stage))

    def view_path(self, stage: str, relative_path: str) -> str:
        """Resolve a stage, final or leaves view from a portable file identity."""
        if stage not in _VIEW_DIRS:
            raise ValueError(f'Unknown work view: {stage}')
        return os.path.join(self.work_dir, stage, host_relative_path(relative_path))

    def lock_paths(self, *, include_cache: bool) -> tuple[str, ...]:
        """Identify cooperating physical locks in a consistent acquisition order."""
        paths = [os.path.join(self.work_dir, CACHE_LOCK_FILENAME)]
        if include_cache:
            paths.append(os.path.join(self.cache_dir, CACHE_LOCK_FILENAME))
        unique: list[str] = []
        for path in sorted(paths):
            physical = canonical_path(path)
            if physical != os.path.normcase(os.path.abspath(path)):
                raise TargetError(f'Lock path is redirected: {path}')
            if not any(paths_alias(physical, previous) for previous in unique):
                unique.append(physical)
        return tuple(sorted(unique))

    def protected_artifacts(self, *, include_cache: bool = True) -> tuple[str, ...]:
        """Managed artifact paths to guard before opening or claiming native work."""
        return (self.owner_path,
                *(os.path.join(self.work_dir, name) for name in _WORK_ARTIFACTS),
                *(self.cache_path(stage) for stage in NATIVE_STAGES if include_cache),
                *self.lock_paths(include_cache=include_cache))

    def _historical_artifacts(self, guard: _PathGuard, relative_paths: Iterable[str], *,
                              include_cache: bool) -> Iterable[str]:
        """Identify retained work evidence and historic cache files by their known locations."""
        yield from (os.path.join(self.work_dir, name) for name in _SOURCE_ARTIFACTS)
        relatives = tuple(relative_paths)
        for stage in (STAGE_TRANSLATED, STAGE_REDACTED):
            root = os.path.join(self.work_dir, stage)
            if guard.inspect(root).directory:
                yield from (os.path.join(root, host_relative_path(relative)) for relative in relatives)
        if include_cache:
            yield os.path.join(self.cache_dir, PROGRESS_STATE_FILENAME)
            for operation in (OPERATION_TRANSLATION, OPERATION_VERIFICATION):
                yield os.path.join(self.cache_dir, CACHE_FILENAME_TEMPLATE.format(operation=operation))

    def check_paths(self, inputs: Iterable[str], relative_paths: Iterable[str], *, include_cache: bool = True) -> None:
        """Reject collisions with protected inputs and existing path aliases."""
        guard = _PathGuard()
        relatives = tuple(relative_paths)
        roots = tuple(dict.fromkeys((self.work_dir, self.cache_dir) if include_cache else (self.work_dir,)))
        if include_cache and any(is_inside(self.cache_dir, os.path.join(self.work_dir, stage))
                                 for stage in _VIEW_DIRS):
            raise TargetError('Managed output paths collide: cache overlaps a work view.')
        directories = (*roots, *(os.path.join(self.work_dir, stage) for stage in _VIEW_DIRS))
        files = (self.owner_path, *(os.path.join(self.work_dir, name) for name in _WORK_FILES),
                 *(self.cache_path(stage) for stage in NATIVE_STAGES if include_cache),
                 *self.lock_paths(include_cache=include_cache), *(
                     self.view_path(stage, relative) for relative in relatives for stage in _VIEW_DIRS
                 ))
        file_paths = {os.path.normcase(os.path.abspath(path)) for path in files}
        directory_paths = {os.path.normcase(os.path.abspath(path)) for path in directories}
        if len(file_paths) != len(files) or len(directory_paths) != len(directories) or file_paths & directory_paths:
            raise TargetError('Managed output paths collide (file or directory roles).')
        historical = {os.path.join(self.work_dir, name) for name in _SOURCE_ARTIFACTS}
        output_infos: list[PathInfo] = []
        for path in (*directories, *files):
            info = guard.inspect(path)
            if info.physical != info.path:
                raise TargetError(f'Managed output path is redirected: {path}')
            if info.path in historical or any(parent in historical for parent in _parents(info.path)):
                raise TargetError(f'Managed output overlaps a historical work artifact: {path}')
            if any(parent in file_paths for parent in _parents(info.path)):
                raise TargetError(f'Managed output has a planned file as a directory ancestor: {path}')
            guard.check_role(info, directory=info.path in directory_paths)
            guard.reject_foreign_work(info, self.work_dir)
            guard.require_unguarded(info, ancestors=True)
            output_infos.append(info)
        physical, identities = _identities(output_infos)
        if len(physical) != len(output_infos) or len(identities) != sum(info.identity is not None for info in output_infos):
            raise TargetError('Managed output paths alias the same file or directory.')
        retained = self._historical_artifacts(guard, relatives, include_cache=include_cache)
        historical_physical, historical_identities = _identities(guard.inspect(path) for path in retained)
        if physical & historical_physical or identities & historical_identities:
            raise TargetError('Managed output paths alias a historical artifact.')
        for path in inputs:
            info = guard.inspect(path)
            if is_inside(info.physical, self.work_dir) or is_inside(info.path, self.work_dir):
                raise TargetError(f'Protected input lies inside the work directory: {path}')
            if info.physical in physical or (info.identity is not None and info.identity in identities):
                raise TargetError(f'Work or cache output aliases protected input: {path}')
            guard.require_unguarded(info)

    def check_external_file(self, path: str, inputs: Iterable[str], relative_paths: Iterable[str], *, log_dir: str,
                            include_cache: bool, flag: str) -> None:
        """Guard a package or explicitly requested preview outside managed work."""
        guard = _PathGuard()
        info = guard.inspect(path)
        guard.check_role(info, directory=False)
        reserved = (self.work_dir, self.cache_dir, canonical_path(self.cache_dir), canonical_path(log_dir))
        if any(is_inside(address, root) for root in reserved for address in (info.path, info.physical)):
            raise TargetError(f'{flag} must stay outside work, cache and log directories: {path}')
        guard.reject_foreign_work(info, None)
        guard.require_unguarded(info, ancestors=True)
        relatives = tuple(relative_paths)
        views = (self.view_path(stage, relative) for relative in relatives for stage in _VIEW_DIRS)
        retained = self._historical_artifacts(guard, relatives, include_cache=include_cache)
        physical, identities = _identities(guard.inspect(item) for item in
                                           (*inputs, *self.protected_artifacts(include_cache=include_cache),
                                            *views, *retained))
        if info.physical in physical or (info.identity is not None and info.identity in identities):
            raise TargetError(f'{flag} must not overwrite an input or managed artifact: {path}')

    def check_owner(self, file_ops: FileOperationsProtocol, logger: Logger | None = None) -> bool:
        """Inspect ownership without creating, restoring or converting any artifact."""
        if is_remote_path(self.work_dir):
            raise TargetError(f'Progress database must stay on a local disk: {self.work_dir}')
        require_no_migration(self.owner_path)
        require_no_migration(self.progress_path)
        if not os.path.lexists(self.owner_path):
            if any(os.path.lexists(os.path.join(self.work_dir, name))
                   for name in (*_WORK_ARTIFACTS, *_SOURCE_ARTIFACTS)):
                raise TargetError(f'Work {self.work_dir} has unowned or legacy artifacts. Use migrate or another work directory.')
            return False

        try:
            owner = safe_read_file(self.owner_path, 'work owner', file_ops, logger, critical=True, as_text=False)
        except FileOperationError as exc:
            raise TargetError(f'Cannot read work owner {self.owner_path}.') from exc
        if not isinstance(owner, dict) or type(owner.get('schema_version')) is not int or owner != self.owner_document():
            raise TargetError(f'Work owner does not match the selected job: {self.owner_path}')
        if os.path.lexists(os.path.join(self.work_dir, RESULT_OWNER_FILENAME)):
            raise TargetError(f'Work {self.work_dir} also has a legacy owner marker. Use migrate to resolve it.')
        if os.path.lexists(self.progress_path):
            self._check_database_owner(file_ops)
        elif any(os.path.lexists(os.path.join(self.work_dir, stage)) for stage in (*NATIVE_STAGES, STAGE_FINAL, LEAVES_DIR_NAME)):
            raise TargetError(f'Work {self.work_dir} has result views without its accepted-state database.')
        return True

    def _check_database_owner(self, file_ops: FileOperationsProtocol) -> None:
        """Verify version and owner without opening the historical progress store."""
        if any(os.path.lexists(self.progress_path + suffix) for suffix in SQLITE_AUXILIARY_SUFFIXES):
            raise TargetError(f'Progress has pending SQLite auxiliary files: {self.progress_path}.')
        try:
            connection = file_ops.open_sqlite(self.progress_path, readonly=True)
            try:
                version = connection.execute('PRAGMA user_version').fetchone()
                if version != (NATIVE_SCHEMA_VERSION,):
                    raise TargetError(f'Unsupported progress version: {self.progress_path}. Use migrate.')
                if connection.execute("SELECT type FROM sqlite_master WHERE name = 'owner'").fetchone() != ('table',):
                    raise TargetError(f'Progress does not contain a native owner table: {self.progress_path}.')
                rows = connection.execute('SELECT singleton, owner_digest FROM owner').fetchall()
                if rows != [(1, self.owner_digest)]:
                    raise TargetError(f'Progress owner does not match {self.owner_path}.')
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise TargetError(f'Cannot verify native progress owner: {self.progress_path}.') from exc
