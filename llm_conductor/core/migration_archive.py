"""Protected source retention, backup and target preparation."""
import os
import sqlite3
import uuid
from contextlib import closing
from dataclasses import asdict

from llm_conductor.constants import (
    ARCHIVE_PREPARED,
    ARCHIVE_RECOVERY,
    ARCHIVE_SOURCE,
    MIGRATION_DIRECTORY,
    MIGRATION_JOURNAL_FILENAME,
    MIGRATION_PHASE_COMMITTED,
    SQLITE_SIDE_SUFFIXES,
)
from llm_conductor.core.access import Access, platform, require_private
from llm_conductor.core.migration_journal import (
    EvidenceError,
    physical,
    read_document,
    require,
    validate,
)
from llm_conductor.core.native_migration_types import (
    ArchiveRef,
    Document,
    FileProof,
    PlannedFile,
)
from llm_conductor.core.paths import valid_native_relative_path
from llm_conductor.exceptions import ProgressError
from llm_conductor.interfaces import EvidenceReaderProtocol, ProtectedFileProtocol


def verify_database(connection: sqlite3.Connection, path: str) -> None:
    """Check the entire snapshot including its relational constraints."""
    require(connection.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            and not connection.execute('PRAGMA foreign_key_check').fetchall(), path)


def sqlite_quiet(path: str) -> None:
    """Refuse a physical swap while a SQLite side file can change its meaning."""
    for suffix in SQLITE_SIDE_SUFFIXES:
        require(not os.path.lexists(path + suffix), path + suffix)


def verify_archive(folder: str, journal: Document, ref: Document, role: str,
                   io: EvidenceReaderProtocol) -> str:
    """Resolve a retained object by ID and check actual bytes and access."""
    require(ref['operation_id'] == journal['operation_id'], folder)
    entry = next((a for a in journal['archives'] if a['archive_id'] == ref['archive_id']), None)
    if not entry:
        raise EvidenceError(folder, 'Missing archive record')
    path = os.path.join(folder, *entry['relative_path'].split('/'))
    physical(path)
    require_private(os.path.dirname(path))
    require_private(path)
    proof = FileProof.read(path, io)
    require(role in entry['roles'] and entry['digest'] == ref['digest'] == proof.digest
            and proof.destination and proof.destination.access == entry['access']
            and os.stat(path).st_size == entry['size_bytes'], path)
    return path


def verify_retained(folder: str, journal: Document, io: EvidenceReaderProtocol) -> None:
    """Check every physical copy, including sources without a recovery role."""
    for entry in journal['archives']:
        ref = {'operation_id': journal['operation_id'], 'archive_id': entry['archive_id'],
               'digest': entry['digest']}
        verify_archive(folder, journal, ref, entry['roles'][0], io)


def resolve_source(base: str, reference: ArchiveRef, io: EvidenceReaderProtocol, *,
                   optional_cache: bool = False, shared_target: FileProof | None = None) -> str | None:
    """Verify a retained source and its dependencies without writing files.

    Args:
        base: Absolute configuration directory containing the operations.
        reference: Exact operation, archive ID and retained digest.
        io: Physical file reader.
        optional_cache: Allow absent evidence for an optional cache entry.
        shared_target: Destination whose readers must be allowed by every contributor.

    Returns:
        The retained path, or None for missing optional cache evidence.

    Raises:
        ProgressError: The reference, binding or shared access is inconsistent.
        FileOperationError: The file cannot be verified safely.
        OSError: Required evidence is unavailable.
    """
    def resolve(ref: Document, parents: frozenset[str]) -> str:
        operation = ref['operation_id']
        require(valid_native_relative_path(operation) and '/' not in operation and operation not in parents, base)
        folder = os.path.join(base, MIGRATION_DIRECTORY, operation)
        path = os.path.join(folder, MIGRATION_JOURNAL_FILENAME)
        require_private(folder)
        require_private(path)
        journal = read_document(path, io)
        validate(path, journal)
        require(journal.get('operation_id') == operation and journal['state'] == MIGRATION_PHASE_COMMITTED, path)
        source = verify_archive(folder, journal, ref, ARCHIVE_SOURCE, io)
        bindings = [b for b in journal['source_bindings'] if b['source_ref'] == ref]
        require(bindings, source)
        for binding in bindings:
            if shared_target is not None:
                original = next((item for item in journal['artifacts']
                                 if item['old_path'] == binding['original_path']), None)
                require(original and shared_target.destination
                        and original['original_access'] == shared_target.destination.access
                        and _within_source_parent(binding['original_path'], shared_target.path), shared_target.path)
            for dependency in binding['dependencies']:
                resolve(dependency, parents | {operation})
        return source

    try:
        return resolve(asdict(reference), frozenset())
    except FileNotFoundError:
        if optional_cache:
            return None
        raise


def _within_source_parent(source: str, target: str) -> bool:
    """Preserve every original directory traversal restriction on a shared copy."""
    parent = os.path.normcase(os.path.dirname(source))
    try:
        return os.path.commonpath((parent, os.path.normcase(target))) == parent
    except ValueError:
        return False


def intended_access(item: PlannedFile) -> Access | None:
    """Preserve existing permissions, or choose a source or private default."""
    target = item.target.destination
    if target:
        if not platform.private(target.access):
            for source in item.sources:
                require(source.destination and source.destination.access == target.access
                        and _within_source_parent(source.path, item.target.path), item.target.path)
        return target.access
    if len(item.sources) == 1 and not item.dependencies and item.artifact_kind != 'prefix_catalog':
        source_access = item.sources[0].destination
        if source_access and (platform.private(source_access.access)
                              or _within_source_parent(item.sources[0].path, item.target.path)):
            return source_access.access
    return None


class ConversionError(RuntimeError):
    """Unexpected failure of a converter without its potentially sensitive payload."""


class Archive:
    """Prepare a single operation, sharing one retained copy for dual roles."""

    def __init__(self, folder: str, journal: Document, io: ProtectedFileProtocol):
        self.folder = folder
        self.journal = journal
        self.io = io
        self._saved: dict[str, Document] = {}

    def _record(self, path: str, roles: list[str], item: PlannedFile,
                source: FileProof | None = None) -> Document:
        require_private(path)
        entry = {'archive_id': os.path.basename(path),
                 'relative_path': os.path.relpath(path, self.folder).replace(os.sep, '/'),
                 'roles': roles, 'digest': self.io.file_digest(path), 'size_bytes': os.stat(path).st_size,
                 'source_version': item.source_version if source else None,
                 'source_path': source.path if source else None,
                 'owner_digest': item.owner_digest, 'access': platform.capture(path)}
        self.journal['archives'].append(entry)
        return {'operation_id': self.journal['operation_id'], 'archive_id': entry['archive_id'],
                'digest': entry['digest']}

    def _path(self, role: str) -> str:
        directory = os.path.join(self.folder, role)
        self.io.closed_directory(directory)
        return os.path.join(directory, uuid.uuid4().hex)

    def _snapshot(self, proof: FileProof, path: str) -> None:
        sqlite_quiet(proof.path)
        with closing(self.io.open_sqlite(proof.path, readonly=True)) as source:
            def backup(temporary: str) -> None:
                with closing(self.io.open_sqlite(temporary)) as target:
                    source.backup(target)
                    verify_database(target, temporary)

            self.io.write_binary_atomic(path, backup)
        proof.verify(self.io)
        sqlite_quiet(path)

    def _retain(self, proof: FileProof, item: PlannedFile, role: str) -> Document:
        if proof.path in self._saved:
            ref = self._saved[proof.path]
            entry = next(a for a in self.journal['archives'] if a['archive_id'] == ref['archive_id'])
            if role not in entry['roles']:
                require(role == ARCHIVE_RECOVERY, proof.path)
                entry['roles'].append(role)
            return ref
        path = self._path(role)
        proof.verify(self.io)
        if item.artifact_kind == 'progress' and proof == item.target:
            self._snapshot(proof, path)
        else:
            self.io.protected_copy(proof.path, path, None, lambda: proof.verify(self.io), exclusive=True)
            require(self.io.file_digest(path) == proof.digest, path)
        ref = self._record(path, [role], item, proof)
        self._saved[proof.path] = ref
        return ref

    def retain_sources(self, item: PlannedFile) -> None:
        """Materialize selected immutable sources before recovery-only copies."""
        for proof in item.retained_sources:
            self._retain(proof, item, ARCHIVE_SOURCE)

    def _prepare(self, item: PlannedFile, backup: Document | None) -> Document:
        path = self._path(ARCHIVE_RECOVERY)
        if item.convert:
            if not backup:
                raise ProgressError(f'Missing database snapshot: {item.target.path}')
            source = verify_archive(self.folder, self.journal, backup, ARCHIVE_RECOVERY, self.io)
            self.io.protected_copy(source, path, None, lambda: None, exclusive=True)
            with closing(self.io.open_sqlite(path)) as db:
                db.execute('PRAGMA foreign_keys=ON')
                db.execute('BEGIN IMMEDIATE')
                try:
                    item.convert(db)
                except ProgressError:
                    raise EvidenceError(item.target.path, 'Database conversion rejected') from None
                except sqlite3.Error:
                    raise sqlite3.DatabaseError('Database conversion failed') from None
                except Exception:  # noqa: BLE001 - isolate the external converter, never RunInterrupted
                    raise ConversionError('Internal database converter failure') from None
                require(db.in_transaction, path)
                verify_database(db, path)
                db.commit()
            sqlite_quiet(path)
        elif item.payload is not None:
            self.io.write_private_bytes(path, item.payload)
            if item.artifact_kind == 'progress':
                require(item.payload, path)
                with closing(self.io.open_sqlite(path, readonly=True)) as db:
                    verify_database(db, path)
                sqlite_quiet(path)
        else:
            raise ProgressError(f'Missing prepared data: {item.target.path}')
        return self._record(path, [ARCHIVE_PREPARED], item)

    def prepare(self, item: PlannedFile) -> Document:
        """Build the installation record without changing any active file."""
        target, action = item.target, item.action
        backup = self._retain(target, item, ARCHIVE_RECOVERY) if action in ('replace', 'remove') else None
        prepared = self._prepare(item, backup) if action in ('create', 'replace') else None
        before = target.destination.access if target.destination else None
        installed = intended_access(item) if action != 'remove' else None
        if prepared and installed is None:
            installed = self.journal['archives'][-1]['access']
        after = prepared['digest'] if prepared else (None if action == 'remove' else target.digest)
        deps = [asdict(dep) for dep in item.references]
        for dep in deps:
            if dep not in self.journal['prior_archives']:
                self.journal['prior_archives'].append(dep)
        for proof in item.retained_sources:
            ref = self._saved[proof.path]
            self.journal['source_bindings'].append({
                'binding_id': uuid.uuid4().hex, 'source_version': item.source_version,
                'original_path': proof.path, 'artifact_kind': item.artifact_kind,
                'source_digest': proof.digest, 'source_ref': ref, 'target_path': target.path,
                'target_digest': after, 'owner_digest': item.owner_digest, 'dependencies': deps})
        evidence: Document = {}
        if item.manifest_resources:
            evidence['manifest_resources'] = [asdict(row) for row in item.manifest_resources]
        if item.projection:
            evidence['projection'] = asdict(item.projection)
        return {**evidence, 'artifact_id': None, 'artifact_kind': item.artifact_kind,
                'action': action, 'owner_digest': item.owner_digest,
                'old_path': None if action == 'create' else target.path,
                'new_path': None if action == 'remove' else target.path,
                'before_digest': target.digest, 'after_digest': after, 'backup': backup,
                'prepared': prepared, 'original_access': before, 'installed_access': installed,
                'dependencies': deps, 'receipt': None}
