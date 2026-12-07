"""Recover cache-write intentions and reconcile revoked review answers."""
from __future__ import annotations

import os
from collections import defaultdict
from typing import Optional

from llm_conductor.constants import (
    CACHE_FILENAME_TEMPLATE,
    CACHE_LOCK_FILENAME,
    CACHE_REVIEW_OPERATION,
)
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.locking import FileLock
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.progress_types import CacheWriteObligation
from llm_conductor.exceptions import (
    FileOperationError,
    LockUnavailableError,
    ProgressError,
)
from llm_conductor.interfaces import (
    CacheCleanupStoreProtocol,
    FileOperationsProtocol,
    Logger,
)


def _canonical_directory(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def reconcile_caches(store: CacheCleanupStoreProtocol, file_ops: FileOperationsProtocol,
                     logger: Logger, *, selected: Optional[str] = None,
                     held_directories: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Reconcile independently locked directories, requiring the selected one.

    Raises:
        ProgressError: The selected cache cannot be reconciled safely.
        LockUnavailableError: The selected cache is locked by another process.
    """
    selected = _canonical_directory(selected) if selected else None
    held = {_canonical_directory(path) for path in held_directories}
    grouped: dict[str, list[CacheWriteObligation]] = defaultdict(list)
    for row in store.cache_obligations():
        if not row.confirmed or row.revoked:
            grouped[_canonical_directory(row.directory)].append(row)
    deferred = []
    for directory, rows in sorted(grouped.items()):
        lock = None
        try:
            if not os.path.isdir(directory):
                raise ProgressError(f'Cache directory is unavailable: {directory}')
            if directory not in held:
                lock = FileLock(os.path.join(directory, CACHE_LOCK_FILENAME), create=True)
                lock.acquire()
            by_operation: dict[str, list[CacheWriteObligation]] = defaultdict(list)
            for row in rows:
                by_operation[row.operation].append(row)
            for operation in by_operation:
                require_no_migration(os.path.join(directory, CACHE_FILENAME_TEMPLATE.format(operation=operation)))
            for operation, obligations in by_operation.items():
                path = os.path.join(directory, CACHE_FILENAME_TEMPLATE.format(operation=operation))
                data = safe_read_file(path, 'cache reconciliation', file_ops, logger,
                                      critical=True, as_text=False) if os.path.isfile(path) else {}
                if not isinstance(data, dict):
                    raise ProgressError(f'Invalid cache document: {path}')
                removed = []
                for obligation in obligations:
                    entry = data.get(obligation.cache_key)
                    written = bool(obligation.confirmed or isinstance(entry, dict)
                                   and entry.get(CACHE_REVIEW_OPERATION) == obligation.operation_id)
                    if obligation.revoked and written:
                        data.pop(obligation.cache_key, None)
                        removed.append(obligation)
                    elif not written:
                        store.finish_cache_obligation(obligation)
                    elif not obligation.confirmed:
                        store.finish_cache_obligation(obligation, written=True)
                if removed:
                    file_ops.write_json_atomic(path, data)
                    for obligation in removed:
                        store.finish_cache_obligation(obligation)
        except (OSError, FileOperationError, ProgressError, LockUnavailableError) as exc:
            if directory == selected:
                if isinstance(exc, LockUnavailableError):
                    raise
                raise ProgressError(f'Required cache cleanup failed for {directory}: {exc}') from exc
            logger.warning(f'Cache cleanup deferred for {directory}: {exc}')
            deferred.append(directory)
        finally:
            if lock is not None:
                lock.release()
    return tuple(deferred)
