"""Closed v10 journal documents and paths shared by apply and recovery."""
import hashlib
import json
import os
import re
from typing import Any

from llm_conductor.constants import (
    ARCHIVE_PREPARED,
    ARCHIVE_RECOVERY,
    ARCHIVE_SOURCE,
    EXIT_CODE_PRIORITY,
    JOURNAL_FIELDS,
    MIGRATION_BRANCHES,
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
    MIGRATION_PROFILE_SOURCE_KINDS,
    MIGRATION_READ_ONLY_KINDS,
    MIGRATION_REMOVABLE_KINDS,
    MIGRATION_WRITABLE_KINDS,
    NATIVE_ARTIFACT_KINDS,
    NATIVE_ERROR_CODES,
    NATIVE_GUARD_KIND,
    NATIVE_JOURNAL_KIND,
    NATIVE_JOURNAL_VERSION,
    NATIVE_REASON_CODES,
    NATIVE_SOURCE_VERSIONS,
    NATIVE_STAGES,
)
from llm_conductor.core.access import (
    inspect_destination,
    require_account_owner,
    require_private,
)
from llm_conductor.core.io import parse_json_with_duplicate_count
from llm_conductor.core.native_migration_types import Document
from llm_conductor.core.paths import canonical_path, valid_native_relative_path
from llm_conductor.exceptions import ProgressError
from llm_conductor.interfaces import EvidenceReaderProtocol, ProtectedFileProtocol

TERMINAL = (MIGRATION_PHASE_COMMITTED, MIGRATION_PHASE_RESTORED)
_STATES = {
    MIGRATION_PHASE_PLANNED: (('not_committed',), ('not_required',)),
    MIGRATION_PHASE_PREPARED: (('not_committed',), ('not_required',)),
    MIGRATION_PHASE_APPLYING: (('not_committed', 'unknown'), ('not_required', 'pending', 'unknown')),
    MIGRATION_PHASE_RESTORING: (('not_committed', 'unknown'), ('pending', 'unknown')),
    MIGRATION_PHASE_COMMITTED: (('committed',), ('not_required',)),
    MIGRATION_PHASE_RESTORED: (('not_committed',), ('restored',)),
}


class EvidenceError(ProgressError):
    """A controlled diagnostic with a location supplied by the caller."""

    def __init__(self, path: str, reason: str = 'Invalid migration evidence or ownership'):
        self.path = path
        self.reason = reason
        super().__init__(reason)


def valid_action(kind: str, action: str) -> bool:
    """Limit the writer to actions allowed by the artifact inventory."""
    if action in ('archive', 'unchanged'):
        return kind in MIGRATION_WRITABLE_KINDS or kind in MIGRATION_READ_ONLY_KINDS
    if action == 'remove':
        return kind in MIGRATION_REMOVABLE_KINDS
    return action in ('replace', 'create') and kind in MIGRATION_WRITABLE_KINDS


def valid_profile_contribution(source_kind: str, target_kind: str, action: str) -> bool:
    """Limit reuse of a replaced document to its original profile or validation settings."""
    return (source_kind in MIGRATION_PROFILE_SOURCE_KINDS and target_kind == 'profile'
            and action in ('create', 'replace', 'unchanged'))


def artifact_ids(journal: Document) -> list[str]:
    """Bind every ID to the complete ordered selection, including read-only guards.

    Receipts, causes and state change independently. This consistency check
    detects lost entries, while the private directory protects authorship.
    """
    immutable = {key: journal[key] for key in ('operation_id', 'guards', 'locks', 'source_bindings',
                                               'archives', 'prior_archives')}
    immutable['artifacts'] = [{k: v for k, v in record.items() if k not in ('artifact_id', 'receipt')}
                              for record in journal['artifacts']]
    encoded = json.dumps(immutable, sort_keys=True, separators=(',', ':'), allow_nan=False)
    digest = hashlib.sha256(encoded.encode('ascii')).hexdigest()
    return [f'{digest}-{index}' for index in range(len(journal['artifacts']))]


def require(condition: object, path: str) -> None:
    """Reject ambiguous evidence without printing its contents."""
    if not condition:
        raise EvidenceError(path)


def physical(path: str) -> str:
    """Validate an absolute local name before any side effects."""
    require(isinstance(path, str), 'path')
    require(os.path.isabs(path) and '\x00' not in path
            and os.path.normpath(path) == path and canonical_path(path) == os.path.normcase(path), path)
    return os.path.normcase(path)


def read_document(path: str, io: EvidenceReaderProtocol) -> Document:
    """Read a single plain UTF-8 document and reject duplicate keys."""
    physical(path)
    before = inspect_destination(path)
    require(before, path)
    raw, identity = io.read_regular_bytes(path)
    try:
        doc, repeats = parse_json_with_duplicate_count(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        raise EvidenceError(path, 'Invalid migration document') from None
    require(before and before == inspect_destination(path)
            and (identity is None or before.identity[:2] == identity)
            and not repeats and isinstance(doc, dict), path)
    return doc


def guard_document(path: str, journal: str, operation: str) -> Document:
    """Bind the guard to exactly one operation and physical address."""
    return {'kind': NATIVE_GUARD_KIND, 'schema_version': NATIVE_JOURNAL_VERSION,
            'path': path, 'journal_path': journal, 'operation_id': operation}


def _digest(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def _fields(item: Any, name: str, path: str) -> None:
    optional = {'manifest_resources', 'projection'} if name == 'migration_artifact' else set()
    require(isinstance(item, dict) and item.keys() - optional == JOURNAL_FIELDS[name], path)
    for key, value in item.items():
        if key.endswith('digest') and value is not None:
            require(_digest(value), path)
        if key.endswith('_id'):
            require(isinstance(value, str) and value, path)
    if item.get('error_code') is not None:
        require(item['error_code'] in NATIVE_ERROR_CODES, path)
    if item.get('reason_code') is not None:
        require(item['reason_code'] in NATIVE_REASON_CODES, path)


def _access(value: Document, path: str) -> None:
    if value['platform'] == 'posix':
        _fields(value, 'posix_access', path)
        require(all(type(value[k]) is int and value[k] >= 0 for k in ('uid', 'gid', 'mode'))
                and value['mode'] <= 0o7777
                and all(value[k] is None or isinstance(value[k], str) for k in ('access_acl', 'default_acl')), path)
    else:
        _fields(value, 'windows_access', path)
        require(value['platform'] == 'windows' and isinstance(value['owner_sid'], str)
                and isinstance(value['dacl_sddl'], str) and value['dacl_sddl'].startswith('D:')
                and isinstance(value['group_sid'], (str, type(None)))
                and type(value['dacl_protected']) is bool and type(value['dacl_auto_inherited']) is bool
                and type(value['file_attributes']) is int and value['file_attributes'] >= 0, path)


def _ref(item: Document, path: str) -> None:
    _fields(item, 'archive_reference', path)
    require(_digest(item['digest']) and valid_native_relative_path(item['operation_id'])
            and '/' not in item['operation_id'], path)


def _configuration_evidence(item: Document, guards: dict[str, str], path: str) -> None:
    """Keep selection metadata closed and tied to the guarded operation."""
    if 'manifest_resources' in item:
        rows = item['manifest_resources']
        require(item['artifact_kind'] == 'manifest' and item['action'] == 'replace'
                and isinstance(rows, list) and rows, path)
        for row in rows:
            require(isinstance(row, dict) and row.keys() == {'context', 'glossary'}, path)
            for resource in row.values():
                if resource is not None:
                    require(guards.get(physical(resource)) == resource, path)
    if 'projection' in item:
        data = item['projection']
        require(item['artifact_kind'] == 'profile' and item['action'] in ('create', 'replace', 'unchanged')
                and isinstance(data, dict)
                and data.keys() == {'branch', 'ordinary_digest', 'primary', 'prepared_owner'}
                and data['branch'] in MIGRATION_BRANCHES and _digest(data['ordinary_digest']), path)
        primary = data['primary']
        if primary is not None:
            require(guards.get(physical(primary)) == primary and primary != item['new_path']
                    and item['dependencies'], path)
        require(_digest(data['prepared_owner']) or (data['prepared_owner'] is None and primary is not None), path)


def _validate(path: str, journal: Document) -> None:
    _fields(journal, 'migration_journal', path)
    operation = os.path.basename(os.path.dirname(path))
    require(journal['kind'] == NATIVE_JOURNAL_KIND and type(journal['schema_version']) is int
            and journal['schema_version'] == NATIVE_JOURNAL_VERSION
            and journal['operation_id'] == operation, path)
    commit = journal['commit_receipt']
    _fields(commit, 'commit_receipt', path)
    commits, rollbacks = _STATES[journal['state']]
    require(commit['operation_id'] == operation and commit['commit'] in commits
            and commit['rollback'] in rollbacks, path)
    if commit['commit'] == 'unknown':
        require(commit['error_code'] and commit['reason_code'], path)
    for field in ('causes', 'locks', 'archives', 'artifacts', 'guards', 'source_bindings', 'prior_archives'):
        require(isinstance(journal[field], list), path)
    if journal['state'] in (MIGRATION_PHASE_PREPARED, MIGRATION_PHASE_APPLYING, MIGRATION_PHASE_COMMITTED):
        require(journal['artifacts'], path)
    for cause in journal['causes']:
        _fields(cause, 'cause', path)
        keys = cause['key_path']
        require(type(cause['exit_code']) is int and cause['exit_code'] in EXIT_CODE_PRIORITY
                and cause['error_code'] and isinstance(cause['message'], str)
                and cause['stage'] in (None, *NATIVE_STAGES)
                and (cause['relative_path'] is None or valid_native_relative_path(cause['relative_path']))
                and (keys is None or isinstance(keys, list) and all(
                    isinstance(key, str) or type(key) is int and key >= 0 for key in keys)), path)
    if journal['artifacts']:
        require([a['artifact_id'] for a in journal['artifacts']] == artifact_ids(journal), path)
    else:
        require(not journal['archives'] and not journal['source_bindings'] and not journal['prior_archives'], path)
    for ref in journal['prior_archives']:
        _ref(ref, path)
    require(len(set(map(physical, journal['locks']))) == len(journal['locks']), path)
    guards: dict[str, str] = {}
    for guard in journal['guards']:
        _fields(guard, 'guard', path)
        key = physical(guard['path'])
        require(key not in guards and guard['journal_path'] == path and guard['operation_id'] == operation, path)
        guards[key] = guard['path']
    for field, name, identifier in (('archives', 'archive_entry', 'archive_id'),
                                    ('artifacts', 'migration_artifact', 'artifact_id'),
                                    ('source_bindings', 'source_binding', 'binding_id')):
        seen: set[str] = set()
        for entry in journal[field]:
            _fields(entry, name, path)
            require(entry[identifier] not in seen, path)
            seen.add(entry[identifier])
    archive_paths: set[str] = set()
    for entry in journal['archives']:
        roles = entry['roles']
        relative = entry['relative_path']
        require(isinstance(roles, list) and roles and len(set(roles)) == len(roles)
                and set(roles) <= {ARCHIVE_SOURCE, ARCHIVE_RECOVERY, ARCHIVE_PREPARED}
                and (ARCHIVE_PREPARED not in roles or len(roles) == 1), path)
        root = ARCHIVE_SOURCE if ARCHIVE_SOURCE in roles else ARCHIVE_RECOVERY
        require(valid_native_relative_path(relative) and relative.startswith(root + '/')
                and os.path.normcase(relative) not in archive_paths and _digest(entry['digest'])
                and type(entry['size_bytes']) is int and entry['size_bytes'] >= 0, path)
        archive_paths.add(os.path.normcase(relative))
        _access(entry['access'], path)
        if entry['source_path'] is not None:
            physical(entry['source_path'])
        require(entry['source_version'] in (None, *NATIVE_SOURCE_VERSIONS, '1.2.0'), path)
        if ARCHIVE_SOURCE in roles:
            require(entry['source_path'] and entry['source_version'], path)
    indexed = {entry['archive_id']: entry for entry in journal['archives']}
    effects = {item['new_path'] or item['old_path']: item for item in journal['artifacts']}
    in_place = {b['original_path']: b['source_ref'] for b in journal['source_bindings']
                if b['original_path'] == b['target_path']}
    used: set[str] = set()
    for binding in journal['source_bindings']:
        # Bindings and effects must use the same spelling as the guard, even
        # on case-insensitive filesystems. Their journal links use exact paths.
        require(guards.get(physical(binding['original_path'])) == binding['original_path'], path)
        physical(binding['target_path'])
        require(binding['source_version'] in NATIVE_SOURCE_VERSIONS and binding['artifact_kind'] in NATIVE_ARTIFACT_KINDS
                and _digest(binding['source_digest']), path)
        _ref(binding['source_ref'], path)
        target = effects[binding['target_path']]
        origin = effects.get(binding['original_path'])
        if origin is not None and origin is not target and origin['action'] in ('create', 'replace'):
            require(origin['action'] == 'replace'
                    and valid_profile_contribution(origin['artifact_kind'], target['artifact_kind'], target['action'])
                    and binding['source_ref'] == origin['backup'] == in_place.get(binding['original_path'])
                    and binding['source_digest'] == origin['before_digest']
                    and binding['owner_digest'] == origin['owner_digest'], path)
        require(binding['target_digest'] == target['after_digest']
                and binding['artifact_kind'] == target['artifact_kind']
                and binding['owner_digest'] == target['owner_digest']
                and binding['dependencies'] == target['dependencies'], path)
        require(isinstance(binding['dependencies'], list) and binding['source_ref']['operation_id'] == operation, path)
        if binding['artifact_kind'] == 'progress' and binding['original_path'] == binding['target_path']:
            require(binding['source_digest'] == target['before_digest'], path)
            if target['backup']:
                require(binding['source_ref'] == target['backup'], path)
        else:
            require(binding['source_ref']['digest'] == binding['source_digest'], path)
        if binding['source_ref']['operation_id'] == operation:
            retained = indexed[binding['source_ref']['archive_id']]
            used.add(retained['archive_id'])
            require(ARCHIVE_SOURCE in retained['roles'] and retained['digest'] == binding['source_ref']['digest']
                    and retained['source_path'] == binding['original_path']
                    and retained['owner_digest'] == binding['owner_digest']
                    and retained['source_version'] == binding['source_version'], path)
        for ref in binding['dependencies']:
            _ref(ref, path)
    targets: set[str] = set()
    for item in journal['artifacts']:
        _configuration_evidence(item, guards, path)
        action = item['action']
        address = item['new_path'] or item['old_path']
        key = physical(address)
        require(guards.get(key) == address and key not in targets
                and item['artifact_kind'] in NATIVE_ARTIFACT_KINDS, path)
        targets.add(key)
        require(valid_action(item['artifact_kind'], action)
                and item['old_path'] == (None if action == 'create' else address)
                and item['new_path'] == (None if action == 'remove' else address), path)
        require(isinstance(item['dependencies'], list), path)
        for ref in item['dependencies']:
            _ref(ref, path)
            require(ref in journal['prior_archives'] and ref['operation_id'] != operation, path)
        for name in ('prepared', 'backup'):
            if item[name] is not None:
                _ref(item[name], path)
                linked = indexed[item[name]['archive_id']]
                role = ARCHIVE_RECOVERY if name == 'backup' else ARCHIVE_PREPARED
                used.add(linked['archive_id'])
                require(item[name]['operation_id'] == operation and role in linked['roles']
                        and linked['digest'] == item[name]['digest'], path)
                if name == 'backup':
                    require(linked['source_path'] == address and (item['artifact_kind'] == 'progress'
                            or linked['digest'] == item['before_digest']), path)
        for key_name in ('original_access', 'installed_access'):
            if item[key_name] is not None:
                _access(item[key_name], path)
        require((item['before_digest'] is None) == (action == 'create')
                and (item['original_access'] is None) == (action == 'create')
                and (item['after_digest'] is None) == (action == 'remove')
                and (item['installed_access'] is None) == (action == 'remove'), path)
        if action in ('replace', 'remove'):
            require(item['backup'], path)
        else:
            require(item['backup'] is None, path)
        if action in ('create', 'replace'):
            require(item['prepared'] and item['prepared']['digest'] == item['after_digest'], path)
        else:
            require(item['prepared'] is None, path)
        if action in ('archive', 'unchanged'):
            require(item['before_digest'] == item['after_digest']
                    and item['original_access'] == item['installed_access'], path)
        if action == 'replace':
            require(item['original_access'] == item['installed_access'], path)
        if action == 'archive':
            require(any(b['target_path'] == address for b in journal['source_bindings']), path)
        receipt = item['receipt']
        if journal['state'] in (MIGRATION_PHASE_PLANNED, MIGRATION_PHASE_PREPARED):
            require(receipt is None, path)
        if journal['state'] == MIGRATION_PHASE_COMMITTED:
            require(receipt is not None, path)
        if receipt is not None:
            _fields(receipt, 'receipt', path)
            effects = {'replaced': True, 'removed': False, 'not_started': False,
                       'unchanged': False, 'unknown': None}
            effect = receipt['effect']
            require(receipt['written'] is effects[effect] and receipt['before_digest'] == item['before_digest']
                    and receipt['after_digest'] == item['after_digest'], path)
            if effect in ('unchanged', 'not_started'):
                require(receipt['durability'] == 'not_applicable', path)
            else:
                require(receipt['durability'] in ('confirmed', 'failed', 'unknown'), path)
            if effect == 'unknown':
                require(receipt['durability'] == 'unknown', path)
            if receipt['durability'] in ('failed', 'unknown'):
                require(receipt['error_code'] and receipt['reason_code'], path)
            expected = {'replace': 'replaced', 'create': 'replaced', 'remove': 'removed',
                        'unchanged': 'unchanged', 'archive': 'not_started'}
            if action in ('archive', 'unchanged'):
                require(effect == expected[action], path)
            else:
                require(effect in (expected[action], 'unknown', 'not_started'), path)
            if receipt['durability'] == 'failed':
                require(receipt['error_code'] == receipt['reason_code'] == 'durability_failed', path)
            if journal['state'] == MIGRATION_PHASE_COMMITTED:
                require(effect == expected[action] and receipt['durability'] in ('confirmed', 'not_applicable'), path)
            require(receipt['operation_id'] == operation and receipt['path'] == address
                    and receipt['action'] == ('skip' if action == 'archive' else action), path)

    require(used == indexed.keys(), path)


def _validate_legacy(path: str, journal: Document) -> None:
    from llm_conductor.source_contracts.recovery import validate_journal

    require(type(journal['version']) is int and journal['version'] == MIGRATION_FORMAT_VERSION
            and not set(journal).difference({'version', 'state', 'locks', 'guards', 'artifacts', 'installed'}), path)
    validate_journal(path, journal)
    guards = {physical(target) for target in journal['guards']}
    require(len(guards) == len(journal['guards']), path)
    locks = {physical(lock) for lock in journal['locks']}
    require(len(locks) == len(journal['locks']) and not guards.intersection(locks), path)
    originals: set[str] = set()
    reserved = guards | locks | {physical(path)} | {g + MIGRATION_GUARD_SUFFIX for g in guards}
    for item in journal['artifacts']:
        key = physical(item['path'])
        require(key not in originals and _digest(item['after']), path)
        originals.add(key)
        present = item['before'] is not None
        require(present == (item['backup'] is not None) == (item['backup_digest'] is not None), path)
        if present:
            require(_digest(item['before']) and _digest(item['backup_digest']), path)
        for field in ('backup', 'prepared'):
            if item[field] is not None:
                address = physical(item[field])
                require(address not in reserved, path)
                reserved.add(address)
    if 'installed' in journal:
        require(physical(journal['installed']) in originals, path)


def validate(path: str, journal: Document) -> None:
    """Check closed shapes, path ownership and operation cross-references."""
    try:
        if 'version' in journal:
            _validate_legacy(path, journal)
        else:
            _validate(path, journal)
    except (ProgressError, KeyError, TypeError, ValueError, AttributeError, RecursionError, OSError):
        # A malformed field may contain arbitrary content. Only the independently
        # discovered journal name is safe to include in a diagnostic here.
        raise EvidenceError(path, 'Invalid migration journal') from None


def save(path: str, journal: Document, io: ProtectedFileProtocol) -> None:
    """Persist one protected checkpoint on the owning thread."""
    validate(path, journal)
    require_private(os.path.dirname(path))
    if inspect_destination(path):
        require_private(path)
    io.write_json_atomic(path, journal, use_timeout=False)


def journals(base: str, io: EvidenceReaderProtocol) -> list[tuple[str, Document]]:
    """Read every operation before attempting a recovery or new plan."""
    directory = os.path.join(base, MIGRATION_DIRECTORY)
    physical(directory)
    try:
        os.lstat(directory)
    except FileNotFoundError:
        return []
    result = []
    for name in sorted(os.listdir(directory)):
        folder = os.path.join(directory, name)
        if not os.path.isdir(folder):
            require(not os.path.islink(folder), folder)
            continue
        physical(folder)
        path = os.path.join(folder, MIGRATION_JOURNAL_FILENAME)
        if not os.path.lexists(path) and not os.listdir(folder):
            continue
        journal = read_document(path, io)
        validate(path, journal)
        if 'schema_version' in journal:
            require_private(folder)
            require_private(path)
        else:
            require_account_owner(path)
        result.append((path, journal))
    return result


def check_guard(target: str, path: str, io: EvidenceReaderProtocol, *, legacy: bool = False) -> bool:
    """Return absence or verify exact ownership without following links."""
    guard = target + MIGRATION_GUARD_SUFFIX
    if not inspect_destination(guard):
        return False
    expected = {'journal': path} if legacy else guard_document(target, path, os.path.basename(os.path.dirname(path)))
    require(read_document(guard, io) == expected, guard)
    return True
