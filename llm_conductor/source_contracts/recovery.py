"""Released v1.1.5 migration journal reader and recovery semantics, isolated for explicit migration."""

import os
from contextlib import ExitStack
from typing import Any, Callable, Mapping

from llm_conductor.core.io import safe_read_file
from llm_conductor.core.locking import FileLock
from llm_conductor.exceptions import FileOperationError, ProgressError
from llm_conductor.interfaces import FileOperationsProtocol, Logger
from llm_conductor.source_contracts.constants_115 import (
    MIGRATION_DIRECTORY,
    MIGRATION_FORMAT_VERSION,
    MIGRATION_GUARD_SUFFIX,
    MIGRATION_JOURNAL_FILENAME,
    MIGRATION_PHASE_APPLYING,
    MIGRATION_PHASE_COMMITTED,
    MIGRATION_PHASE_PLANNED,
    MIGRATION_PHASE_PREPARED,
    MIGRATION_PHASE_RESTORED,
    MIGRATION_PHASE_RESTORING,
)


def fingerprint(path: str, file_ops: FileOperationsProtocol) -> str | None:
    """Fingerprint a present regular file, retaining absence as a precondition."""
    if not os.path.lexists(path):
        return None
    if not os.path.isfile(path) or os.path.islink(path):
        raise ProgressError(f'Unsupported migration artifact: {path}')
    return file_ops.file_digest(path)


def _read(path: str, file_ops: FileOperationsProtocol, logger: Logger) -> dict[str, Any]:
    raw = safe_read_file(path, 'migration journal', file_ops, logger, critical=True, as_text=False)
    if not isinstance(raw, dict):
        raise ProgressError(f'Invalid migration journal: {path}')
    return raw


def _guards(journal: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(journal['guards'])


def pending_migration(base_dir: str, file_ops: FileOperationsProtocol, logger: Logger) -> str | None:
    """Find an unfinished journal without repairing or creating any artifact."""
    directory = os.path.join(base_dir, MIGRATION_DIRECTORY)
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name, MIGRATION_JOURNAL_FILENAME)
            if os.path.isfile(path) and _read(path, file_ops, logger).get('state') not in (MIGRATION_PHASE_COMMITTED, MIGRATION_PHASE_RESTORED):
                return path
    return None


def _finish_guards(journal_path: str, journal: Mapping[str, Any],
                   file_ops: FileOperationsProtocol, logger: Logger, *, ignore_foreign: bool = False) -> None:
    for path in _guards(journal):
        guard = path + MIGRATION_GUARD_SUFFIX
        if os.path.exists(guard):
            if _read(guard, file_ops, logger).get('journal') != journal_path:
                if ignore_foreign:
                    continue
                raise ProgressError(f'Migration guard ownership changed: {path}')
            file_ops.remove_path(guard)


def _restore(journal_path: str, journal: dict[str, Any], file_ops: FileOperationsProtocol,
             logger: Logger, checkpoint: Callable[[], None]) -> None:
    logger.warning(f'Migration recovery journal: {journal_path}')
    journal['state'] = MIGRATION_PHASE_RESTORING
    file_ops.write_json_atomic(journal_path, journal)
    failures = []
    for item in reversed(journal['artifacts']):
        checkpoint()
        path = item['path']
        try:
            actual = fingerprint(path, file_ops)
            if actual == item['before'] or actual == item['backup_digest']:
                continue
            if actual != item['after']:
                raise ProgressError('destination was changed externally')
            if item['backup'] is None:
                file_ops.remove_path(path)
            else:
                if fingerprint(item['backup'], file_ops) != item['backup_digest']:
                    raise ProgressError('original snapshot is unavailable or changed')
                file_ops.copy_file(item['backup'], path)
            logger.info(f'Restored migration artifact: {path}; backup: {item["backup"] or "originally absent"}')
        except (OSError, FileOperationError, ProgressError) as exc:
            failures.append(f'{path}: {type(exc).__name__}')
            logger.warning(f'Migration restoration failed: {path}; backup: '
                           f'{item["backup"] or "originally absent"}; journal: {journal_path}')
    if failures:
        raise ProgressError(f'Recovery requires intervention; retained journal {journal_path}; '
                            f'failed paths: {", ".join(failures)}')
    journal['state'] = MIGRATION_PHASE_RESTORED
    file_ops.write_json_atomic(journal_path, journal)
    _finish_guards(journal_path, journal, file_ops, logger)


def validate_journal(path: str, journal: Mapping[str, Any]) -> None:
    """Validate a single released journal without scanning adjacent versions."""
    operation_dir = os.path.dirname(path)
    if (journal.get('version') != MIGRATION_FORMAT_VERSION
            or journal.get('state') not in (MIGRATION_PHASE_PLANNED, MIGRATION_PHASE_PREPARED, MIGRATION_PHASE_APPLYING, MIGRATION_PHASE_COMMITTED, MIGRATION_PHASE_RESTORING, MIGRATION_PHASE_RESTORED)
            or not isinstance(journal.get('guards'), list)
            or not isinstance(journal.get('artifacts'), list)
            or not isinstance(journal.get('locks'), list)):
        raise ProgressError(f'Unsupported migration journal: {path}')
    if any(not isinstance(item, str) or not os.path.isabs(item)
           for item in [*journal['guards'], *journal['locks']]):
        raise ProgressError(f'Invalid migration path ownership: {path}')
    # Prepared files and backups must belong to this operation, never an arbitrary path.
    for item in journal['artifacts']:
        required = {'path', 'before', 'backup', 'backup_digest', 'prepared', 'after'}
        if (not isinstance(item, dict) or set(item) != required
                or item['path'] not in journal['guards']
                or not isinstance(item['after'], str)
                or any(item[key] is not None and not isinstance(item[key], str)
                       for key in ('before', 'backup_digest', 'backup'))
                or not isinstance(item['prepared'], str)):
            raise ProgressError(f'Invalid migration artifact record: {path}')
        for key in ('prepared', 'backup'):
            candidate = item[key]
            if candidate is not None and os.path.dirname(os.path.abspath(candidate)) != os.path.abspath(operation_dir):
                raise ProgressError(f'Invalid migration snapshot ownership: {path}')


def recover_migrations(base_dir: str, file_ops: FileOperationsProtocol, logger: Logger,
                       checkpoint: Callable[[], None] = lambda: None) -> bool:
    """Recover pending operations and require a fresh migration invocation afterward."""
    directory = os.path.join(base_dir, MIGRATION_DIRECTORY)
    if not os.path.isdir(directory):
        return False
    recovered = False
    for name in sorted(os.listdir(directory)):
        operation_dir = os.path.join(directory, name)
        path = os.path.join(operation_dir, MIGRATION_JOURNAL_FILENAME)
        if not os.path.isfile(path):
            continue
        journal = _read(path, file_ops, logger)
        validate_journal(path, journal)
        with ExitStack() as locks:
            for lock in journal['locks']:
                locks.enter_context(FileLock(lock, create=True))
            if journal['state'] in (MIGRATION_PHASE_COMMITTED, MIGRATION_PHASE_RESTORED):
                _finish_guards(path, journal, file_ops, logger, ignore_foreign=True)
            else:
                _restore(path, journal, file_ops, logger, checkpoint)
                recovered = True
                logger.warning(f'Recovered original migration set; run migrate again: {path}')
    return recovered
