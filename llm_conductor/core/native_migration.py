"""One recoverable installation of a previously verified v10 selection."""
import hashlib
import json
import os
import sqlite3
import uuid
from copy import deepcopy
from dataclasses import replace

from llm_conductor.constants import (
    ARCHIVE_PREPARED,
    CACHE_LOCK_FILENAME,
    EXIT_INTERNAL_ERROR,
    EXIT_INTERRUPTED,
    EXIT_MANDATORY_WRITE,
    EXIT_USAGE_ERROR,
    MIGRATION_DIRECTORY,
    MIGRATION_GUARD_SUFFIX,
    MIGRATION_JOURNAL_FILENAME,
    MIGRATION_PHASE_APPLYING,
    MIGRATION_PHASE_COMMITTED,
    MIGRATION_PHASE_PLANNED,
    MIGRATION_PHASE_PREPARED,
    NATIVE_JOURNAL_KIND,
    NATIVE_JOURNAL_VERSION,
    NATIVE_SOURCE_VERSIONS,
)
from llm_conductor.core.access import (
    ParentStamp,
    inspect_destination,
    platform,
    require_private,
    verify_parent,
)
from llm_conductor.core.locking import FileLock
from llm_conductor.core.migration_archive import (
    Archive,
    intended_access,
    resolve_source,
    sqlite_quiet,
    verify_archive,
    verify_retained,
)
from llm_conductor.core.migration_journal import (
    TERMINAL,
    artifact_ids,
    check_guard,
    guard_document,
    journals,
    physical,
    read_document,
    require,
    save,
    valid_action,
    valid_profile_contribution,
    validate,
)
from llm_conductor.core.migration_recovery import (
    cleanup,
    hold_locks,
    problem,
    release_guarded_files,
    restore,
)
from llm_conductor.core.native_migration_types import (
    Checkpoint,
    Document,
    FileProof,
    MigrationResult,
    PlannedFile,
    VerifiedMigrationPlan,
)
from llm_conductor.exceptions import (
    FileDurabilityError,
    FileOperationError,
    LockUnavailableError,
    ProgressError,
    RunInterrupted,
)
from llm_conductor.interfaces import ProtectedFileProtocol

_ERRORS = (OSError, FileOperationError, ProgressError, sqlite3.Error, LockUnavailableError, RunInterrupted,
           ValueError, RuntimeError, TypeError)


def _verify_dependencies(plan: VerifiedMigrationPlan, io: ProtectedFileProtocol) -> None:
    for item in plan.files:
        target = item.target
        shared = (item.action == 'replace' and target.destination is not None
                  and not platform.private(target.destination.access))
        for ref in item.references:
            resolve_source(plan.base, ref, io, shared_target=target if shared and ref in item.dependencies else None)


def _create_parents(plan: VerifiedMigrationPlan, locks: list[str],
                    io: ProtectedFileProtocol) -> VerifiedMigrationPlan:
    """Rebind absence only through directories exclusively made by this call."""
    created: dict[str, ParentStamp] = {}
    for lock in locks:
        parent = os.path.dirname(lock)
        missing = []
        while not os.path.lexists(parent):
            require(os.path.dirname(parent) != parent, parent)
            missing.append(parent)
            parent = os.path.dirname(parent)
        for directory in reversed(missing):
            io.closed_directory(directory, exclusive=True)
            created[directory] = verify_parent(os.path.join(directory, CACHE_LOCK_FILENAME))

    def rebind(proof: FileProof) -> FileProof:
        original = proof.parent
        require(verify_parent(os.path.join(original.path, CACHE_LOCK_FILENAME)) == original, proof.path)
        parent = os.path.dirname(proof.path)
        if parent == original.path:
            return proof
        while parent != original.path:
            require(parent in created and verify_parent(os.path.join(parent, CACHE_LOCK_FILENAME)) == created[parent],
                    proof.path)
            parent = os.path.dirname(parent)
        return replace(proof, parent=created[os.path.dirname(proof.path)])

    return replace(plan, inputs=tuple(map(rebind, plan.inputs)),
                   files=tuple(replace(f, target=rebind(f.target), sources=tuple(map(rebind, f.sources)))
                               for f in plan.files))


def _check_contributors(files: tuple[PlannedFile, ...]) -> None:
    """Check contributions against the original selection, independent of installation order."""
    writes = {f.target.path: f for f in files if f.action in ('create', 'replace')}
    retained: dict[str, tuple[str, str | None]] = {}
    for item in files:
        if item.source_version:
            identity = (item.source_version, item.owner_digest)
            for proof in item.retained_sources:
                require(retained.setdefault(proof.path, identity) == identity, proof.path)
        for source in item.sources:
            require(source.destination, source.path)
            origin = writes.get(source.path)
            if origin is None or origin is item:
                continue
            # The source must also retain its own pre-installation bytes. This
            # lets the profile binding and recovery share one protected copy.
            require(origin.action == 'replace' and source == origin.target
                    and valid_profile_contribution(origin.artifact_kind, item.artifact_kind, item.action)
                    and item.source_version is not None and source in origin.retained_sources, source.path)


def _selection(plan: VerifiedMigrationPlan, io: ProtectedFileProtocol) -> tuple[list[str], list[str]]:
    root = os.path.join(plan.base, MIGRATION_DIRECTORY)
    archive_root = physical(root)
    require(os.path.isdir(plan.base), plan.base)
    verify_parent(root)
    proofs = list(plan.inputs)
    targets: set[str] = set()
    owners = dict(plan.owners)
    require(len(owners) == len(plan.owners), plan.base)
    for item in plan.files:
        target = item.target
        key = physical(target.path)
        require(key not in targets and valid_action(item.artifact_kind, item.action), target.path)
        targets.add(key)
        require((item.action == 'create') == (target.destination is None), target.path)
        if item.action in ('create', 'replace'):
            require((item.payload is None) != (item.convert is None), target.path)
        elif item.payload is not None:
            require(item.action == 'unchanged' and hashlib.sha256(item.payload).hexdigest() == target.digest, target.path)
        if item.artifact_kind == 'progress':
            sqlite_quiet(target.path)
            require(item.action != 'replace' or item.convert is not None, target.path)
        require(item.convert is None or item.artifact_kind == 'progress' and item.action == 'replace', target.path)
        require(item.source_version in (None, *NATIVE_SOURCE_VERSIONS), target.path)
        require(not item.source_version or item.sources or target.destination, target.path)
        require(item.action != 'archive' or item.source_version, target.path)
        require(owners.get(target.path, item.owner_digest) == item.owner_digest, target.path)
        intended_access(item)
        proofs.extend((target, *item.sources))
    _verify_dependencies(plan, io)
    _check_contributors(plan.files)
    for proof in plan.inputs:
        require(physical(proof.path) not in targets, proof.path)
    protected: dict[str, FileProof] = {}
    identities: dict[tuple[int, int], str] = {}
    locks = {os.path.join(root, CACHE_LOCK_FILENAME)}
    for proof in proofs:
        path = proof.path
        key = physical(path)
        verify_parent(path)
        require(key != archive_root and not key.startswith(archive_root + os.sep)
                and os.path.basename(key) != CACHE_LOCK_FILENAME
                and not key.endswith(MIGRATION_GUARD_SUFFIX), path)
        require(protected.setdefault(key, proof) == proof, path)
        proof.verify(io)
        if proof.destination:
            identity = proof.destination.identity[:2]
            require(identities.setdefault(identity, key) == key and os.stat(path).st_nlink == 1, path)
        require(inspect_destination(path + MIGRATION_GUARD_SUFFIX) is None, path)
        locks.add(os.path.join(os.path.dirname(path), CACHE_LOCK_FILENAME))
    reserved = set(protected) | {key + MIGRATION_GUARD_SUFFIX for key in protected}
    for key in protected:
        parent = os.path.dirname(key)
        while parent != os.path.dirname(parent):
            require(parent not in reserved and os.path.basename(parent) != CACHE_LOCK_FILENAME, key)
            parent = os.path.dirname(parent)
    # The ordinary job writer locks the manifest itself as well as directory locks.
    locks.update(p.path for p in plan.inputs if p.destination)
    locks.update(f.target.path for f in plan.files if f.artifact_kind == 'manifest' and f.target.destination)
    for path in plan.locks:
        key = physical(path)
        verify_parent(path)
        require(os.path.basename(key) == CACHE_LOCK_FILENAME or
                (key in protected and protected[key].destination), path)
        require(not key.startswith(archive_root + os.sep) or path in locks, path)
        locks.add(path)
    unique = {physical(lock): lock for lock in locks}
    return [unique[key] for key in sorted(unique)], [proof.path for proof in protected.values()]


def _initial(path: str, locks: list[str], targets: list[str]) -> Document:
    operation = os.path.basename(os.path.dirname(path))
    return {'kind': NATIVE_JOURNAL_KIND, 'schema_version': NATIVE_JOURNAL_VERSION,
            'operation_id': operation, 'state': MIGRATION_PHASE_PLANNED,
            'commit_receipt': {'operation_id': operation, 'commit': 'not_committed',
                               'rollback': 'not_required', 'error_code': None, 'reason_code': None},
            'guards': [{'path': t, 'journal_path': path, 'operation_id': operation} for t in targets],
            'locks': locks, 'causes': [], 'artifacts': [], 'archives': [], 'source_bindings': [],
            'prior_archives': []}


def _receipt(operation: str, record: Document, effect: str, durability: str,
             error: str | None = None) -> Document:
    action = record['action']
    return {'operation_id': operation, 'path': record['new_path'] or record['old_path'],
            'action': 'skip' if action == 'archive' else action,
            'effect': effect, 'durability': durability,
            'written': None if effect == 'unknown' else effect == 'replaced',
            'before_digest': record['before_digest'], 'after_digest': record['after_digest'],
            'error_code': error, 'reason_code': error}


def _install(path: str, journal: Document, item: PlannedFile, record: Document,
             io: ProtectedFileProtocol, check: Checkpoint) -> None:
    target = item.target.path
    operation = journal['operation_id']
    if item.action in ('unchanged', 'archive'):
        check()
        record['receipt'] = _receipt(operation, record, 'unchanged' if item.action == 'unchanged'
                                     else 'not_started', 'not_applicable')
        return
    effect = 'removed' if item.action == 'remove' else 'replaced'

    publishing = False

    def begin_effect() -> None:
        nonlocal publishing
        check()
        record['receipt'] = _receipt(operation, record, 'unknown', 'unknown', 'replace_failed')
        save(path, journal, io)
        check()
        publishing = True

    try:
        if item.action == 'remove':
            begin_effect()
            io.remove_regular(target)
        else:
            source = verify_archive(os.path.dirname(path), journal, record['prepared'], ARCHIVE_PREPARED, io)
            io.protected_copy(source, target, record['installed_access'], begin_effect,
                              exclusive=item.action == 'create')
    except FileDurabilityError:
        if publishing:
            record['receipt'] = _receipt(operation, record, effect, 'failed', 'durability_failed')
        raise
    record['receipt'] = _receipt(operation, record, effect, 'confirmed')


def _publish(plan: VerifiedMigrationPlan, path: str, journal: Document, io: ProtectedFileProtocol,
             result: MigrationResult, checkpoint: Checkpoint, handles: dict[str, FileLock]) -> None:
    folder = os.path.dirname(path)
    archive = Archive(folder, journal, io)
    for item in plan.files:
        checkpoint()
        archive.retain_sources(item)
    for item in plan.files:
        checkpoint()
        record = archive.prepare(item)
        journal['artifacts'].append(record)
    for record, identifier in zip(journal['artifacts'], artifact_ids(journal), strict=True):
        record['artifact_id'] = identifier
    save(path, journal, io)
    _selection(plan, io)
    verify_retained(folder, journal, io)
    for record in journal['artifacts']:
        if record['action'] in ('create', 'replace'):
            io.check_publication_access(record['new_path'], record['installed_access'])
    for guard in journal['guards']:
        checkpoint()
        address = guard['path'] + MIGRATION_GUARD_SUFFIX
        doc = guard_document(guard['path'], path, journal['operation_id'])
        require(io.create_text_if_absent(address, json.dumps(doc, ensure_ascii=False)), address)
        require_private(address)
    for expected in journal['guards']:
        require(check_guard(expected['path'], path, io), expected['path'])
    journal['state'] = MIGRATION_PHASE_PREPARED
    save(path, journal, io)
    release_guarded_files(handles, journal, path, io)
    checkpoint()
    journal['state'] = MIGRATION_PHASE_APPLYING
    save(path, journal, io)
    remaining = {p.path: p for p in plan.inputs}
    for item in plan.files:
        remaining.update({p.path: p for p in (item.target, *item.sources)})

    def verify_set() -> None:
        require(read_document(path, io) == journal, path)
        verify_retained(folder, journal, io)
        _verify_dependencies(plan, io)
        for proof in remaining.values():
            proof.verify(io)
            require(check_guard(proof.path, path, io), proof.path)
        for selected in plan.files:
            if selected.artifact_kind == 'progress':
                sqlite_quiet(selected.target.path)

    for item, record in zip(plan.files, journal['artifacts']):
        checkpoint()
        _install(path, journal, item, record, io, verify_set)
        installed = FileProof.read(item.target.path, io)
        access = installed.destination.access if installed.destination else None
        require(installed.digest == record['after_digest'] and access == record['installed_access'], installed.path)
        remaining[installed.path] = installed
        if item.action == 'create' and access and platform.private(access):
            result.private_paths.append(installed.path)
        save(path, journal, io)
    checkpoint()
    verify_set()
    committed = dict(journal, state=MIGRATION_PHASE_COMMITTED,
                     commit_receipt=dict(journal['commit_receipt'], commit='committed'))
    try:
        save(path, committed, io)
    except _ERRORS:
        # Only a verified read-back may turn a lost acknowledgement into success.
        journal['commit_receipt'].update(commit='unknown', rollback='unknown',
                                         error_code='commit_unknown', reason_code='commit_unknown')
        raise
    journal.update(committed)
    cleanup(path, journal, io)


def _abort(path: str, journal: Document, io: ProtectedFileProtocol, result: MigrationResult,
           error: BaseException) -> None:
    if isinstance(error, RunInterrupted) and error.forced:
        return
    if not os.path.lexists(path):
        raise FileOperationError(f'Migration journal disappeared: {path}')
    disk = read_document(path, io)
    validate(path, disk)
    require(disk['operation_id'] == journal['operation_id'] and disk['guards'] == journal['guards']
            and disk['locks'] == journal['locks'], path)
    if disk['artifacts']:
        require(artifact_ids(disk) == artifact_ids(journal), path)
    if disk['state'] in TERMINAL:
        if isinstance(error, FileDurabilityError) and journal['commit_receipt']['commit'] == 'unknown':
            result.notices.append('Commit durability unknown. Keep the journal and guards.')
        result.journals[-1] = disk
        return
    expected_disk = deepcopy(disk)
    if disk['state'] == MIGRATION_PHASE_APPLYING:
        require(disk['archives'] == journal['archives'] and len(disk['artifacts']) == len(journal['artifacts']), path)
        for actual, memory in zip(disk['artifacts'], journal['artifacts']):
            require(dict(actual, receipt=None) == dict(memory, receipt=None), path)
            if memory['receipt']:
                actual['receipt'] = memory['receipt']
    code = result.code
    kind = {EXIT_INTERRUPTED: 'interrupted', EXIT_MANDATORY_WRITE: 'mandatory_write_failed',
            EXIT_INTERNAL_ERROR: 'internal_error'}.get(code, 'invalid_input')
    disk['causes'].append({'exit_code': code, 'error_code': kind, 'reason_code': None,
                           'message': 'Migration stopped before commit.', 'relative_path': None,
                           'stage': None, 'key_path': None})
    result.journals[-1] = disk
    restore(path, disk, io, lambda: None, expected_disk=expected_disk)
    result.private_paths.clear()


def apply(plan: VerifiedMigrationPlan, io: ProtectedFileProtocol, *, dry_run: bool = False,
          checkpoint: Checkpoint = lambda: None) -> MigrationResult:
    """Apply one verified selection after any pending recovery has finished.

    Args:
        plan: Physical effects, contributors, owners and all work and cache locks.
        io: Protected file operations for preparation, installation and rollback.
        dry_run: Check the selection without locks, write probes or conversion.
        checkpoint: Cooperative stop check. A forced stop leaves recovery pending.

    Returns:
        Confirmed effects, diagnostics and exit priority. Precommit failures
        attempt restoration only when the recorded evidence permits it.
    """
    result = MigrationResult(notices=list(plan.notices))
    root = os.path.join(plan.base, MIGRATION_DIRECTORY)
    writing = False
    try:
        for old_path, previous in journals(plan.base, io):
            require(previous['state'] in TERMINAL, old_path)
        locks, targets = _selection(plan, io)
        if dry_run:
            result.notices.append('Private file creation and inheritance remain unverified in dry-run.')
            return result
        if any(item.pending_prompts for item in plan.files):
            result.problems.append((EXIT_USAGE_ERROR, 'Missing work proof for a provisional profile.'))
            return result
        if all(item.action == 'unchanged' for item in plan.files):
            result.notices.append('No changes required.')
            return result
        writing = True
        if not os.path.exists(root):
            io.closed_directory(root, exclusive=True)
        else:
            verify_parent(os.path.join(root, CACHE_LOCK_FILENAME))
        plan = _create_parents(plan, locks, io)
        with hold_locks(locks) as handles:
            for old_path, previous in journals(plan.base, io):
                require(previous['state'] in TERMINAL, old_path)
            require(_selection(plan, io) == (locks, targets), plan.base)
            checkpoint()
            folder = os.path.join(root, uuid.uuid4().hex)
            io.closed_directory(folder, exclusive=True)
            path = os.path.join(folder, MIGRATION_JOURNAL_FILENAME)
            journal = _initial(path, locks, targets)
            result.paths.append(path)
            result.journals.append(journal)
            save(path, journal, io)
            try:
                _publish(plan, path, journal, io, result, checkpoint, handles)
            except _ERRORS as error:
                problem(result, error, writing=not isinstance(error, ProgressError))
                try:
                    _abort(path, journal, io, result, error)
                except _ERRORS as recovery_error:
                    problem(result, recovery_error, writing=True)
                    result.paths.extend(targets)
                    result.notices.append('Recovery incomplete. Keep the journal and guards.')
                if result.journals[-1]['commit_receipt']['commit'] == 'unknown':
                    result.problems.append((EXIT_MANDATORY_WRITE, 'Commit unknown. Keep the journal and guards.'))
    except _ERRORS as error:
        problem(result, error, writing=writing and not isinstance(error, ProgressError))
    return result
