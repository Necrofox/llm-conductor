"""Recovery of a single verified physical operation, before conversion planning."""
import os
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from typing import Iterator

from llm_conductor.constants import (
    ARCHIVE_RECOVERY,
    CACHE_LOCK_FILENAME,
    EXIT_INTERNAL_ERROR,
    EXIT_INTERRUPTED,
    EXIT_MANDATORY_WRITE,
    EXIT_TARGET_LOCKED,
    EXIT_USAGE_ERROR,
    MIGRATION_DIRECTORY,
    MIGRATION_GUARD_SUFFIX,
    MIGRATION_PHASE_APPLYING,
    MIGRATION_PHASE_RESTORED,
    MIGRATION_PHASE_RESTORING,
)
from llm_conductor.core.access import (
    inspect_destination,
    require_account_owner,
    require_private,
)
from llm_conductor.core.locking import FileLock
from llm_conductor.core.migration_archive import (
    sqlite_quiet,
    verify_archive,
    verify_database,
)
from llm_conductor.core.migration_journal import (
    TERMINAL,
    EvidenceError,
    check_guard,
    journals,
    physical,
    read_document,
    require,
    save,
)
from llm_conductor.core.native_migration_types import (
    Checkpoint,
    Document,
    FileProof,
    MigrationResult,
)
from llm_conductor.exceptions import (
    FileDurabilityError,
    FileOperationError,
    LockUnavailableError,
    ProgressError,
    RunInterrupted,
)
from llm_conductor.interfaces import ProtectedFileProtocol


@contextmanager
def hold_locks(paths: list[str]) -> Iterator[dict[str, FileLock]]:
    """Acquire validated cooperative locks in the same order for apply and recovery."""
    unique: dict[str, str] = {}
    identities: set[tuple[int, int]] = set()
    for path in paths:
        key = physical(path)
        if key in unique:
            continue
        before = inspect_destination(path)
        if before:
            identity = before.identity[:2]
            require(identity not in identities and os.stat(path).st_nlink == 1, path)
            identities.add(identity)
        unique[key] = path
    with ExitStack() as stack:
        handles: dict[str, FileLock] = {}
        for key in sorted(unique):
            lock = unique[key]
            directory_lock = os.path.basename(key) == CACHE_LOCK_FILENAME
            handle = stack.enter_context(FileLock(lock, create=directory_lock))
            if not directory_lock:
                handles[key] = handle
        yield handles


def release_guarded_files(handles: dict[str, FileLock], journal: Document, path: str,
                          io: ProtectedFileProtocol) -> None:
    """Hand mutable files over to verified guards, retaining directory and input locks."""
    for item in journal['artifacts']:
        if item['action'] in ('replace', 'remove'):
            target = item['old_path']
            handle = handles.get(physical(target))
            if handle:
                require(check_guard(target, path, io), target)
                handle.release()


def _targets(journal: Document) -> list[str]:
    return [g if isinstance(g, str) else g['path'] for g in journal['guards']]


def _owned_guard(target: str, path: str, io: ProtectedFileProtocol) -> bool:
    try:
        return check_guard(target, path, io)
    except ProgressError:
        return False


def cleanup(path: str, journal: Document, io: ProtectedFileProtocol) -> None:
    """Remove only matching guards of a confirmed terminal operation."""
    require(journal['state'] in TERMINAL and read_document(path, io) == journal, path)
    for target in _targets(journal):
        try:
            owned = check_guard(target, path, io, legacy='version' in journal)
        except ProgressError:
            continue
        if owned:
            require('version' in journal or journal['artifacts'], path)
            io.remove_regular(target + MIGRATION_GUARD_SUFFIX)


def _restore_one(item: Document, path: str, journal: Document, io: ProtectedFileProtocol,
                 *, verify_only: bool, preview: bool = False) -> None:
    legacy = 'version' in journal
    target = item['path'] if legacy else item['new_path'] or item['old_path']
    before = item['before'] if legacy else item['before_digest']
    after = item['after'] if legacy else item['after_digest']
    current = FileProof.read(target, io)
    if legacy:
        from llm_conductor.source_contracts.recovery import fingerprint
        require(fingerprint(target, io) == current.digest, target)
    access = current.destination.access if current.destination else None
    if not legacy and item['artifact_kind'] == 'progress':
        sqlite_quiet(target)
    backup = item['backup']
    snapshot = item['backup_digest'] if legacy else backup['digest'] if backup else None
    if (current.digest == before or (snapshot is not None and current.digest == snapshot)):
        if legacy and current.digest == snapshot and current.digest != before:
            require_private(target)
        if not legacy and access != item['original_access']:
            raise EvidenceError(target, 'Original permissions changed')
        return
    require(journal['state'] in (MIGRATION_PHASE_APPLYING, MIGRATION_PHASE_RESTORING)
            and current.digest == after and check_guard(target, path, io, legacy=legacy), target)
    if not legacy:
        if access != item['installed_access']:
            raise EvidenceError(target, 'Installed permissions changed')
        receipt = item['receipt']
        if not receipt or receipt['effect'] == 'not_started':
            raise EvidenceError(target, 'External change before installation')
        if item['action'] == 'create' and receipt['effect'] != 'replaced':
            raise EvidenceError(target, 'Ownership of new file is unconfirmed')
        require(item['action'] in ('create', 'replace', 'remove'), target)
    folder = os.path.dirname(path)
    source = None
    if before is not None:
        require(backup and snapshot, target)
        if legacy:
            source = backup
            physical(source)
            require(os.path.dirname(source) == folder, source)
            require_account_owner(source)
            require(fingerprint(source, io) == snapshot, source)
        else:
            source = verify_archive(folder, journal, backup, ARCHIVE_RECOVERY, io)
            if item['artifact_kind'] == 'progress':
                sqlite_quiet(source)
                if not preview:
                    with closing(io.open_sqlite(source, readonly=True)) as db:
                        verify_database(db, source)
            else:
                require(snapshot == before, target)
    if legacy and current.destination is not None:
        require_account_owner(target)
    if verify_only:
        return

    def recheck() -> None:
        current.verify(io)
        require(check_guard(target, path, io, legacy=legacy), target)
        require(read_document(path, io) == journal, path)
        if source:
            require(FileProof.read(source, io).digest == snapshot, source)

    recheck()
    if source:
        io.protected_copy(source, target, None if legacy else item['original_access'], recheck,
                          exclusive=current.destination is None)
        if legacy:
            require_private(target)
    else:
        io.remove_regular(target)
    restored = FileProof.read(target, io)
    require(restored.digest == snapshot, target)
    if not legacy:
        require((restored.destination.access if restored.destination else None) == item['original_access'], target)


def _verify_restoration(path: str, journal: Document, io: ProtectedFileProtocol, *, preview: bool = False) -> None:
    legacy = 'version' in journal
    require(journal['state'] not in TERMINAL, path)
    for target in _targets(journal):
        exists = check_guard(target, path, io, legacy=legacy)
        if journal['state'] == MIGRATION_PHASE_APPLYING:
            require(exists, target)
        if exists and not legacy:
            require(journal['artifacts'], path)
    for item in journal['artifacts']:
        _restore_one(item, path, journal, io, verify_only=True, preview=preview)


def _record_restoration(path: str, journal: Document, state: str, io: ProtectedFileProtocol,
                        *, expected_disk: Document | None = None) -> None:
    """Expose the new state only after acknowledgement or verified read-back."""
    candidate = dict(journal, state=state)
    legacy = 'version' in journal
    if not legacy:
        candidate['commit_receipt'] = dict(journal['commit_receipt'], commit='not_committed',
                                           rollback='restored' if state == MIGRATION_PHASE_RESTORED else 'pending',
                                           error_code=None, reason_code=None)
    try:
        if legacy:
            io.write_json_atomic(path, candidate, use_timeout=False)
        else:
            save(path, candidate, io)
    except (FileOperationError, OSError, ProgressError, RunInterrupted) as error:
        if isinstance(error, RunInterrupted) and error.forced:
            raise
        try:
            actual = read_document(path, io)
            if actual == candidate:
                journal.update(candidate)
            elif expected_disk is not None and actual == expected_disk:
                # An abort may have staged a new cause or receipt only in memory.
                journal.update(actual)
            elif actual != journal:
                raise EvidenceError(path)
        except (FileOperationError, OSError, ProgressError):
            if not legacy and journal['state'] in (MIGRATION_PHASE_APPLYING, MIGRATION_PHASE_RESTORING):
                journal['commit_receipt'] = dict(journal['commit_receipt'], rollback='unknown',
                                                 error_code='rollback_failed', reason_code='rollback_failed')
            raise EvidenceError(path, 'Restoration checkpoint unconfirmed') from None
        raise
    journal.update(candidate)


def restore(path: str, journal: Document, io: ProtectedFileProtocol, checkpoint: Checkpoint,
            *, expected_disk: Document | None = None) -> None:
    """Verify the complete original set before undoing the first confirmed effect."""
    legacy = 'version' in journal
    _verify_restoration(path, journal, io)
    require(read_document(path, io) == (expected_disk if expected_disk is not None else journal), path)
    _record_restoration(path, journal, MIGRATION_PHASE_RESTORING, io, expected_disk=expected_disk)
    for item in reversed(journal['artifacts']):
        checkpoint()
        _restore_one(item, path, journal, io, verify_only=False)
    for item in journal['artifacts']:
        target = item['path'] if legacy else item['new_path'] or item['old_path']
        proof = FileProof.read(target, io)
        before = item['before'] if legacy else item['before_digest']
        backup = item['backup_digest'] if legacy else item['backup']['digest'] if item['backup'] else None
        require(proof.digest == before or (backup is not None and proof.digest == backup), target)
        if not legacy:
            require((proof.destination.access if proof.destination else None) == item['original_access'], target)
    require(read_document(path, io) == journal, path)
    _record_restoration(path, journal, MIGRATION_PHASE_RESTORED, io)
    cleanup(path, journal, io)


def problem(result: MigrationResult, error: BaseException, *, writing: bool = False) -> None:
    """Record only safe diagnostics, preserving interruption independently."""
    if isinstance(error, RunInterrupted):
        result.stopped = True
        result.problems.append((EXIT_INTERRUPTED, 'Migration interrupted.'))
    elif isinstance(error, LockUnavailableError):
        result.problems.append((EXIT_TARGET_LOCKED, f'Lock unavailable: {error.path}'))
    elif isinstance(error, EvidenceError):
        if error.path not in result.paths:
            result.paths.append(error.path)
        code = EXIT_MANDATORY_WRITE if writing else EXIT_USAGE_ERROR
        result.problems.append((code, f'{error.reason}: {error.path}'))
    elif isinstance(error, (FileOperationError, OSError, sqlite3.Error, ProgressError)):
        code = EXIT_MANDATORY_WRITE if writing else EXIT_USAGE_ERROR
        reason = 'durability_failed' if isinstance(error, FileDurabilityError) else type(error).__name__
        if isinstance(error, OSError) and isinstance(error.filename, str) and error.filename not in result.paths:
            result.paths.append(error.filename)
        result.problems.append((code, f'Migration IO failed ({reason}).'))
    else:
        result.problems.append((EXIT_INTERNAL_ERROR, 'Internal migration failure.'))


def recover(base: str, io: ProtectedFileProtocol, *, dry_run: bool = False,
            checkpoint: Checkpoint = lambda: None) -> MigrationResult:
    """Inspect pending operations before invoking the conversion planner.

    Args:
        base: Absolute configuration directory, even if the profile is missing.
        io: Protected file operations for evidence, restoration and cleanup.
        dry_run: Inspect evidence without entering locks or changing files.
        checkpoint: Cooperative stop check before each restoration step.

    Returns:
        Confirmed journal states, safe diagnostics and exit priority. A successful
        restoration ends this invocation and requires a fresh migration call.
    """
    result = MigrationResult()
    writing = False
    try:
        available = journals(base, io)
        pending = [(p, j) for p, j in available if j['state'] not in TERMINAL]
        require(len(pending) <= 1, base)
        for path, journal in available:
            terminal = journal['state'] in TERMINAL
            legacy = 'version' in journal
            targets = _targets(journal)
            if terminal and not any(inspect_destination(t + MIGRATION_GUARD_SUFFIX) for t in targets):
                continue
            result.paths.append(path)
            result.journals.append(journal)
            if dry_run:
                if not terminal:
                    result.problems.append((EXIT_USAGE_ERROR, f'Recovery required: {path}'))
                    _verify_restoration(path, journal, io, preview=True)
                result.notices.append('Access at installation is unverified. No files were changed.')
                continue
            if legacy:
                result.notices.append('Original permissions are unknown for the old journal. Check restored files.')
            permitted = {physical(os.path.join(base, MIGRATION_DIRECTORY, CACHE_LOCK_FILENAME))}
            permitted.update(physical(os.path.join(os.path.dirname(t), CACHE_LOCK_FILENAME)) for t in targets)
            files = {physical(t) for t in targets}
            for lock in journal['locks']:
                key = physical(lock)
                require(os.path.isdir(os.path.dirname(lock)), path)
                if legacy:
                    require(key in permitted, path)
                else:
                    require(key in files or os.path.basename(key) == CACHE_LOCK_FILENAME, path)
            for target in targets:
                require(os.path.basename(physical(target)) != CACHE_LOCK_FILENAME, path)
            if not legacy:
                require(permitted.issubset(set(map(physical, journal['locks']))), path)
                if terminal and not any(_owned_guard(t, path, io) for t in targets):
                    continue
            elif not terminal:
                for target in targets:
                    guard = target + MIGRATION_GUARD_SUFFIX
                    if os.path.lexists(guard):
                        require_account_owner(guard)
            removed = set()
            if not legacy and (terminal or journal['state'] in (MIGRATION_PHASE_APPLYING, MIGRATION_PHASE_RESTORING)):
                removed = {physical(a['old_path']) for a in journal['artifacts'] if a['action'] == 'remove'}
            locks = [lock for lock in journal['locks'] if physical(lock) not in removed or os.path.lexists(lock)]
            with hold_locks(locks) as handles:
                require(read_document(path, io) == journal, path)
                writing = True
                if terminal:
                    cleanup(path, journal, io)
                else:
                    if not legacy and journal['state'] in (MIGRATION_PHASE_APPLYING, MIGRATION_PHASE_RESTORING):
                        release_guarded_files(handles, journal, path, io)
                    restore(path, journal, io, checkpoint)
                    result.recovered = True
                    result.problems.append((EXIT_USAGE_ERROR, 'Original files restored. Run migrate again.'))
                writing = False
    except (OSError, FileOperationError, ProgressError, sqlite3.Error, LockUnavailableError, RunInterrupted) as exc:
        problem(result, exc, writing=writing)
        if writing:
            result.notices.append('Recovery or cleanup requires intervention. Keep the journal and guards.')
            result.paths.extend(targets)
    return result
