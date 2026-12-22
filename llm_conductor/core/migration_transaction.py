"""Recoverable per-file publication shared by configuration and accepted state."""
from __future__ import annotations

import os
import sqlite3
import uuid
from contextlib import ExitStack
from dataclasses import asdict
from typing import Any, Callable, Mapping

from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    MIGRATION_DIRECTORY,
    MIGRATION_FORMAT_VERSION,
    MIGRATION_GUARD_SUFFIX,
    MIGRATION_JOURNAL_FILENAME,
    MIGRATION_PHASE_APPLYING,
    MIGRATION_PHASE_COMMITTED,
    MIGRATION_PHASE_PLANNED,
    MIGRATION_PHASE_PREPARED,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_DB_FILENAME,
)
from llm_conductor.core.locking import FileLock
from llm_conductor.core.migration_types import (
    PreparedArtifact,
    PreparedStateMigration,
    StateMigrationPlan,
)
from llm_conductor.core.progress import prepare_migrated_progress
from llm_conductor.exceptions import FileOperationError, ProgressError, RunInterrupted
from llm_conductor.interfaces import FileOperationsProtocol, Logger
from llm_conductor.source_contracts.cache import cache_filename as source_cache_filename
from llm_conductor.source_contracts.recovery import (
    _finish_guards,
    _read,
    _restore,
    pending_migration,
    recover_migrations,
)

__all__ = ['apply_migration', 'assert_inputs', 'fingerprint', 'pending_migration', 'recover_migrations']


def fingerprint(path: str, file_ops: FileOperationsProtocol) -> str | None:
    """Fingerprint a present regular file, retaining absence as a precondition."""
    if not os.path.lexists(path):
        return None
    if not os.path.isfile(path) or os.path.islink(path):
        raise ProgressError(f'Unsupported migration artifact: {path}')
    return file_ops.file_digest(path)


def assert_inputs(inputs: tuple[tuple[str, str | None], ...], file_ops: FileOperationsProtocol) -> None:
    """Reject input changes since planning, including newly appeared files."""
    for path, digest in inputs:
        if fingerprint(path, file_ops) != digest:
            raise ProgressError(f'Migration input changed after planning: {path}')


def apply_migration(plan: StateMigrationPlan, texts: Mapping[str, str], base_dir: str,
                    file_ops: FileOperationsProtocol, logger: Logger,
                    checkpoint: Callable[[], None] = lambda: None) -> PreparedStateMigration:
    """Prepare every original and target, then publish with recoverable evidence.

    Args:
        plan: Read-only accepted-state proof, with all input preconditions.
        texts: Configuration and manifest replacements from the same plan.
        base_dir: Coordinator directory containing the operation archive.
        file_ops: Owning filesystem boundary.
        logger: Path-only operation diagnostics.
        checkpoint: Raises on an accepted operator stop.

    Returns:
        The retained originals and installed prepared artifacts.
    """
    if not plan.compatible:
        raise ProgressError('Migration is incompatible; no selected artifacts were changed')
    if not texts and not plan.databases and not any(cache.changed for cache in plan.caches):
        return PreparedStateMigration(())
    lock_paths = {os.path.join(work.root, CACHE_LOCK_FILENAME) for work in plan.selection.works}
    lock_paths.update(os.path.join(work.cache_dir, CACHE_LOCK_FILENAME)
                      for work in plan.selection.works if work.cache_dir is not None)
    lock_paths.add(os.path.join(base_dir, MIGRATION_DIRECTORY, CACHE_LOCK_FILENAME))
    lock_paths = {os.path.normcase(os.path.realpath(path)) for path in lock_paths}
    with ExitStack() as locks:
        for path in sorted(lock_paths):
            locks.enter_context(FileLock(path, create=True))
        pending = pending_migration(base_dir, file_ops, logger)
        if pending is not None:
            raise ProgressError(f'Recovery required before another migration: {pending}')
        assert_inputs(plan.selection.inputs, file_ops)
        checkpoint()
        directory = os.path.abspath(os.path.join(base_dir, MIGRATION_DIRECTORY, uuid.uuid4().hex))
        file_ops.create_directory(directory)
        journal_path = os.path.join(directory, MIGRATION_JOURNAL_FILENAME)
        paths = set(texts) | {cache.path for cache in plan.caches if cache.changed}
        paths.update(os.path.join(item.root, PROGRESS_DB_FILENAME) for item in plan.databases)
        guards = paths | {os.path.join(work.root, PROGRESS_DB_FILENAME) for work in plan.selection.works}
        guards.update(os.path.join(work.cache_dir, source_cache_filename(operation))
                      for work in plan.selection.works if work.cache_dir is not None
                      for operation in (OPERATION_TRANSLATION, OPERATION_VERIFICATION))
        journal: dict[str, Any] = {'version': MIGRATION_FORMAT_VERSION, 'state': MIGRATION_PHASE_PLANNED,
                                   'guards': sorted(guards), 'locks': sorted(lock_paths), 'artifacts': []}
        file_ops.write_json_atomic(journal_path, journal)
        artifacts: list[PreparedArtifact] = []
        logger.info(f'Migration recovery journal and snapshots: {journal_path}')

        try:
            expected = dict(plan.selection.inputs)
            for index, path in enumerate(sorted(paths)):
                checkpoint()
                before = fingerprint(path, file_ops)
                if path not in expected or before != expected[path]:
                    raise ProgressError(f'Migration destination changed after planning: {path}')
                backup = os.path.join(directory, f'{index}.original') if before is not None else None
                prepared = os.path.join(directory, f'{index}.prepared')
                database = next((item for item in plan.databases
                                 if os.path.join(item.root, PROGRESS_DB_FILENAME) == path), None)
                if database is not None:
                    if backup is None:
                        raise ProgressError('Progress disappeared before its snapshot')
                    prepare_migrated_progress(database, backup, prepared, file_ops)
                else:
                    if backup is not None:
                        file_ops.copy_file(path, backup)
                        if fingerprint(backup, file_ops) != before:
                            raise ProgressError(f'Original backup verification failed: {path}')
                    text = texts.get(path)
                    if text is None:
                        text = next(cache.document for cache in plan.caches if cache.path == path)
                    file_ops.write_text_atomic(prepared, text)
                artifact = PreparedArtifact(path, before, backup,
                    fingerprint(backup, file_ops) if backup else None, prepared, file_ops.file_digest(prepared))
                artifacts.append(artifact)
                logger.info(f'Prepared migration artifact: {path}; backup: {backup or "originally absent"}')
                journal['artifacts'].append(asdict(artifact))
                file_ops.write_json_atomic(journal_path, journal)
            assert_inputs(plan.selection.inputs, file_ops)
            journal['state'] = MIGRATION_PHASE_PREPARED
            file_ops.write_json_atomic(journal_path, journal)
            for path in sorted(guards):
                guard = path + MIGRATION_GUARD_SUFFIX
                if os.path.exists(guard):
                    raise ProgressError(f'Another migration protects {path}')
                file_ops.create_directory(os.path.dirname(path))
                file_ops.write_json_atomic(guard, {'journal': journal_path})
            journal['state'] = MIGRATION_PHASE_APPLYING
            file_ops.write_json_atomic(journal_path, journal)
            remaining_inputs = dict(plan.selection.inputs)
            for artifact in artifacts:
                checkpoint()
                assert_inputs(tuple(remaining_inputs.items()), file_ops)
                if fingerprint(artifact.path, file_ops) != artifact.before:
                    raise ProgressError(f'Migration destination changed before replacement: {artifact.path}')
                if file_ops.file_digest(artifact.prepared) != artifact.after:
                    raise ProgressError('Prepared migration copy was changed')
                file_ops.copy_file(artifact.prepared, artifact.path)
                if fingerprint(artifact.path, file_ops) != artifact.after:
                    raise ProgressError(f'Migration publication verification failed: {artifact.path}')
                remaining_inputs[artifact.path] = artifact.after
                logger.info(f'Replaced migration artifact: {artifact.path}; '
                            f'backup: {artifact.backup or "originally absent"}')
                journal['installed'] = artifact.path
                file_ops.write_json_atomic(journal_path, journal)
            checkpoint()
            journal['state'] = MIGRATION_PHASE_COMMITTED
            file_ops.write_json_atomic(journal_path, journal)
            _finish_guards(journal_path, journal, file_ops, logger)
        except (OSError, sqlite3.Error, FileOperationError, ProgressError, RunInterrupted) as exc:
            if isinstance(exc, RunInterrupted) and exc.forced:
                raise
            if _read(journal_path, file_ops, logger).get('state') != MIGRATION_PHASE_COMMITTED:
                # Restoration completes on a soft stop; repeated signals raise directly.
                _restore(journal_path, journal, file_ops, logger, lambda: None)
            checkpoint()
            raise
        logger.info(f'Migration originals retained: {directory}')
        return PreparedStateMigration(tuple(artifacts))
