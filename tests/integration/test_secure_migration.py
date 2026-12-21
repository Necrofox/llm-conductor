"""Real-file acceptance of the protected v10 coordinator, without a converter."""
import os
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.constants import (
    JOURNAL_FIELDS,
    NATIVE_ARTIFACT_KINDS,
    NATIVE_ERROR_CODES,
    NATIVE_REASON_CODES,
)
from llm_conductor.core.access import platform, require_private
from llm_conductor.core.io import FileOperations, safe_write_file
from llm_conductor.core.locking import FileLock
from llm_conductor.core.migration_archive import resolve_source
from llm_conductor.core.migration_journal import validate
from llm_conductor.core.migration_recovery import recover
from llm_conductor.core.native_migration import apply
from llm_conductor.core.native_migration_types import (
    ArchiveRef,
    FileProof,
    PlannedFile,
    VerifiedMigrationPlan,
)
from llm_conductor.exceptions import (
    FileDurabilityError,
    FileOperationError,
    ProgressError,
    RunInterrupted,
)

ROOT = Path(__file__).resolve().parents[2]
IO = FileOperations()
SECRET = 'private-prompt-answer-кадр'
SCHEMA = IO.read_json(str(ROOT / 'doc/contracts/managed-v10.schema.json'))


def _journal(result):
    path = result.paths[0]
    journal = IO.read_json(path)
    validate(path, journal)
    Draft202012Validator(SCHEMA).validate(journal)
    return journal


def _plan(root, *, db=False):
    profile = root / 'profile.toml'
    IO.write_text_atomic(str(profile), SECRET)
    first = PlannedFile(FileProof.read(str(profile), IO), 'profile', 'replace', b'converted',
                        source_version='1.1.5')
    catalog = PlannedFile(FileProof.read(str(root / 'request_prefixes.jsonl'), IO), 'prefix_catalog',
                          'create', SECRET.encode())
    files = [first, catalog]
    if db:
        database = str(root / 'progress.sqlite')
        with closing(IO.open_sqlite(database)) as conn:
            conn.execute('CREATE TABLE data(value TEXT)')
            conn.execute("INSERT INTO data VALUES('old')")

        def convert(connection):
            connection.execute("UPDATE data SET value='new'")

        files.insert(0, PlannedFile(FileProof.read(database, IO), 'progress', 'replace', convert=convert))
    return VerifiedMigrationPlan(str(root), tuple(files))


def _tree(root):
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob('*')}


def _stop(root, plan, *, forced=True):
    def checkpoint():
        if (root / 'profile.toml').read_bytes() == b'converted':
            raise RunInterrupted('SIGINT', forced=forced)

    result = apply(plan, IO, checkpoint=checkpoint)
    assert result.stopped and result.code == 130
    return result


def test_schema_projection():
    definitions = SCHEMA['$defs']
    for field, keys in JOURNAL_FIELDS.items():
        assert keys == set(definitions[field]['required'])
    for name, allowed in (('artifact_kind', NATIVE_ARTIFACT_KINDS), ('error_code', NATIVE_ERROR_CODES),
                          ('reason_code', NATIVE_REASON_CODES)):
        assert set(definitions[name]['enum']) == allowed


def test_install_late_proof_and_permitted_cleanup(tmp_path):
    plan = _plan(tmp_path, db=True)
    original = _tree(tmp_path)
    preview = apply(plan, IO, dry_run=True)
    assert preview.code == 0 and preview.notices
    assert _tree(tmp_path) == original
    result = apply(plan, IO)
    assert result.code == 0, result
    journal = _journal(result)
    assert journal['state'] == 'COMMITTED'
    assert len(journal['artifacts']) == 3
    for record in journal['artifacts']:
        assert record['receipt']['written'] is True
        assert record['receipt']['durability'] == 'confirmed'
    with closing(IO.open_sqlite(str(tmp_path / 'progress.sqlite'), readonly=True)) as db:
        assert db.execute('SELECT value FROM data').fetchall() == [('new',)]
    assert result.private_paths == [str(tmp_path / 'request_prefixes.jsonl')]
    folder = Path(result.paths[0]).parent
    for entry in journal['archives']:
        require_private(str(folder / entry['relative_path']))
    source, = [entry for entry in journal['archives'] if 'source' in entry['roles']]
    assert source['roles'] == ['source', 'recovery']
    ref = ArchiveRef(**journal['source_bindings'][0]['source_ref'])
    IO.remove_path(str(folder / 'recovery'))
    proof = resolve_source(str(tmp_path), ref, IO)
    assert Path(proof).read_text(encoding='utf-8') == SECRET
    late = PlannedFile(FileProof.read(str(tmp_path / 'other.json'), IO), 'cache', 'create',
                       b'{}', dependencies=(ref,))
    late_result = apply(VerifiedMigrationPlan(str(tmp_path), (late,)), IO)
    assert late_result.code == 0 and _journal(late_result)['prior_archives'] == [journal['source_bindings'][0]['source_ref']]
    with pytest.raises(ProgressError):
        resolve_source(str(tmp_path), replace(ref, digest='a' * 64), IO)
    Path(proof).write_bytes(b'x' * Path(proof).stat().st_size)
    with pytest.raises(ProgressError):
        resolve_source(str(tmp_path), ref, IO)
    Path(proof).unlink()
    assert resolve_source(str(tmp_path), ref, IO, optional_cache=True) is None
    with pytest.raises(FileNotFoundError):
        resolve_source(str(tmp_path), ref, IO)
    unchanged = PlannedFile(FileProof.read(str(tmp_path / 'profile.toml'), IO), 'profile', 'unchanged', b'converted')
    before = _tree(tmp_path)
    assert apply(VerifiedMigrationPlan(str(tmp_path), (unchanged,)), IO).code == 0
    assert _tree(tmp_path) == before


@pytest.mark.parametrize('forced', [False, True])
def test_interrupt_and_recovery_cli(tmp_path, forced, capsys):
    result = _stop(tmp_path, _plan(tmp_path, db=True), forced=forced)
    args = ['--config', str(tmp_path / 'conductor.toml'), 'migrate']
    if forced:
        assert _journal(result)['state'] == 'APPLYING'
        before = _tree(tmp_path)
        assert _dispatch_native([*args, '--dry-run']) == 2
        assert _tree(tmp_path) == before
        assert _dispatch_native(args) == 2
        assert 'Run migrate again' in capsys.readouterr().err
    assert _journal(result)['state'] == 'RESTORED'
    assert (tmp_path / 'profile.toml').read_text(encoding='utf-8') == SECRET
    assert not (tmp_path / 'request_prefixes.jsonl').exists()
    assert not list(tmp_path.glob('*.migration.json'))
    with closing(IO.open_sqlite(str(tmp_path / 'progress.sqlite'), readonly=True)) as db:
        assert db.execute('SELECT value FROM data').fetchall() == [('old',)]
    assert recover(str(tmp_path), IO).code == 0
    assert _dispatch_native(args) == 1
    assert SECRET not in str(capsys.readouterr())


@pytest.mark.parametrize('case', ['alias', 'owner', 'external', 'duplicate', 'foreign', 'protected', 'different'])
def test_refusal_before_writes(tmp_path, case):
    plan = _plan(tmp_path)
    first = plan.files[0]
    if case == 'alias':
        os.link(first.target.path, tmp_path / 'other')
    if case == 'owner':
        plan = replace(plan, owners=((first.target.path, 'b' * 64),))
    if case == 'external':
        Path(first.target.path).write_bytes(b'other')
    if case == 'duplicate':
        plan = replace(plan, files=(*plan.files, first))
    if case == 'foreign':
        IO.write_json_atomic(first.target.path + '.migration.json', {'other': True})
    if case == 'protected':
        plan = replace(plan, inputs=(first.target,))
    if case == 'different':
        plan = replace(plan, files=(replace(first, action='unchanged'),))
    before = _tree(tmp_path)
    assert apply(plan, IO).code == 2
    assert _tree(tmp_path) == before


def test_busy_lock(tmp_path):
    plan = _plan(tmp_path)
    with FileLock(str(tmp_path / '.llmc.lock'), create=True):
        assert apply(plan, IO).code == 7
    assert apply(plan, IO).code == 0


@pytest.mark.parametrize('case', ['foreign', 'missing', 'data', 'rights', 'malformed', 'version'])
def test_conflict_retains_evidence(tmp_path, case):
    result = _stop(tmp_path, _plan(tmp_path))
    journal = _journal(result)
    path = Path(result.paths[0])
    target = tmp_path / 'profile.toml'
    guard = str(target) + '.migration.json'
    if case == 'foreign':
        doc = IO.read_json(guard)
        doc['operation_id'] = 'other'
        IO.write_json_atomic(guard, doc)
    if case == 'missing':
        (path.parent / journal['archives'][0]['relative_path']).unlink()
    if case == 'data':
        target.write_bytes(b'external')
    if case == 'rights':
        external = tmp_path / 'external'
        external.write_bytes(b'converted')
        if os.name != 'nt':
            external.chmod(0o640)
        assert platform.capture(str(external)) != platform.capture(str(target))
        platform.apply(str(target), platform.capture(str(external)))
    if case == 'malformed':
        journal['artifacts'].append(journal['artifacts'][0])
        IO.write_json_atomic(str(path), journal)
    if case == 'version':
        journal['schema_version'] = 99
        IO.write_json_atomic(str(path), journal)
    original = _tree(tmp_path)
    assert recover(str(tmp_path), IO).code == (2 if case in ('malformed', 'version') else 8)
    assert _tree(tmp_path) == original and Path(guard).exists()


@pytest.mark.parametrize('phase', ['prepare', 'guard', 'prepared', 'applying', 'replace', 'durability', 'cleanup'])
def test_boundary_failures(tmp_path, phase, monkeypatch):
    plan = _plan(tmp_path)
    ops = FileOperations()
    original_save = ops.write_json_atomic
    copy = ops.protected_copy

    def save(path, doc, **kwargs):
        if doc['state'] == phase.upper():
            raise OSError(SECRET)
        if doc['state'] == 'PREPARED':
            assert all(Path(g['path'] + '.migration.json').is_file() for g in doc['guards'])
        original_save(path, doc, **kwargs)

    def broken(*args, **kwargs):
        raise OSError(SECRET)

    def publish(source, path, *args, **kwargs):
        copy(source, path, *args, **kwargs)
        if path == plan.files[0].target.path and Path(path).read_bytes() == b'converted':
            if phase == 'durability':
                raise FileDurabilityError(SECRET)
            if phase == 'replace':
                raise OSError(SECRET)

    monkeypatch.setattr(ops, 'write_json_atomic', save)
    monkeypatch.setattr(ops, 'protected_copy', publish)
    if phase == 'guard':
        monkeypatch.setattr(ops, 'create_text_if_absent', broken)
    if phase == 'prepare':
        monkeypatch.setattr(ops, 'write_private_bytes', broken)
    if phase == 'cleanup':
        monkeypatch.setattr(ops, 'remove_regular', broken)
    result = apply(plan, ops)
    assert result.code == 8 and SECRET not in repr(result)
    journal = _journal(result)
    if phase == 'cleanup':
        assert journal['state'] == 'COMMITTED'
        assert not result.notices
        assert recover(str(tmp_path), IO).code == 0
        assert (tmp_path / 'profile.toml').read_bytes() == b'converted'
    else:
        assert journal['state'] == 'RESTORED'
        assert (tmp_path / 'profile.toml').read_text(encoding='utf-8') == SECRET
    if phase in ('durability', 'replace'):
        receipt = journal['artifacts'][0]['receipt']
        assert receipt['written'] is (True if phase == 'durability' else None)
        assert receipt['durability'] == ('failed' if phase == 'durability' else 'unknown')


def test_abrupt_process_exit(tmp_path):
    script = """
import os, sys
from pathlib import Path
from tests.integration.test_secure_migration import _plan, apply, IO
root = Path(sys.argv[1])
def stop():
    if (root/'profile.toml').read_bytes() == b'converted':
        os._exit(91)
apply(_plan(root), IO, checkpoint=stop)
"""
    run = subprocess.run([sys.executable, '-c', script, str(tmp_path)], cwd=ROOT, timeout=45, check=False)
    assert run.returncode == 91
    assert recover(str(tmp_path), IO).code == 2
    assert (tmp_path / 'profile.toml').read_text(encoding='utf-8') == SECRET


def test_ordinary_replacement_and_private_fallback(tmp_path, monkeypatch):
    path = tmp_path / 'external'
    path.write_bytes(b'old')
    if os.name != 'nt':
        path.chmod(0o640)
    before = platform.capture(str(path))
    IO.write_text_atomic(str(path), 'new')
    assert platform.capture(str(path)) == before

    def writer(temp):
        require_private(temp)
        Path(temp).write_bytes(b'binary')

    IO.write_binary_atomic(str(path), writer)
    assert platform.capture(str(path)) == before
    monkeypatch.setattr(IO, 'write_text_with_retry', lambda *a, **kw: False)
    monkeypatch.setattr('llm_conductor.core.io.time.time', lambda: 123456)
    with pytest.raises(FileOperationError, match='saved to'):
        safe_write_file(str(path), SECRET, 'result', IO)
    fallback, = tmp_path.glob('*.fallback_*')
    require_private(str(fallback))
    with pytest.raises(FileOperationError, match='Complete failure'):
        safe_write_file(str(path), 'second', 'result', IO)
    assert fallback.read_text(encoding='utf-8') == SECRET


def test_mixed_released_and_native_operations(tmp_path, capsys):
    evidence = IO.read_json(str(ROOT / 'tests/fixtures/migration/v1_1_5/accepted/recovery.json'))
    scenario = evidence['recovery']['pending']
    current = apply(_plan(tmp_path), IO)
    assert current.code == 0

    def expand(obj):
        if isinstance(obj, list):
            return [expand(entry) for entry in obj]
        if isinstance(obj, dict):
            return {name: expand(entry) for name, entry in obj.items()}
        if isinstance(obj, str) and obj.startswith('$WORK/'):
            return str(tmp_path / obj.removeprefix('$WORK/'))
        return obj

    for relative, encoded in scenario['bytes'].items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bytes.fromhex(encoded))
    for relative, doc in scenario['guards'].items():
        IO.write_json_atomic(str(tmp_path / relative), expand(doc))
    old = tmp_path / scenario['journal_path']
    IO.write_json_atomic(str(old), expand(scenario['journal']))
    args = ['--config', str(tmp_path / 'conductor.toml'), 'migrate']
    before = _tree(tmp_path)
    assert _dispatch_native([*args, '--dry-run']) == 2
    assert _tree(tmp_path) == before
    assert _dispatch_native(args) == 2
    assert 'permissions are unknown' in capsys.readouterr().err
    restored = IO.read_json(str(old))
    assert restored['version'] == 1 and restored['state'] == 'RESTORED'
    for item in restored['artifacts']:
        if item['before']:
            assert IO.file_digest(item['path']) == item['backup_digest']
        else:
            assert not Path(item['path']).exists()
    assert _journal(current)['state'] == 'COMMITTED'


def test_interruption_while_publishing_guards(tmp_path):
    plan = _plan(tmp_path)

    def stop():
        if len(list(tmp_path.glob('*.migration.json'))) == 1:
            raise RunInterrupted('SIGINT', forced=True)

    result = apply(plan, IO, checkpoint=stop)
    assert result.code == 130 and _journal(result)['state'] == 'PLANNED'
    assert recover(str(tmp_path), IO).recovered
    assert not list(tmp_path.glob('*.migration.json'))
    assert (tmp_path / 'profile.toml').read_text(encoding='utf-8') == SECRET


def test_second_stop_during_recovery(tmp_path):
    result = _stop(tmp_path, _plan(tmp_path, db=True))

    def stop():
        raise RunInterrupted('SIGINT', forced=True)

    assert recover(str(tmp_path), IO, checkpoint=stop).code == 130
    assert _journal(result)['state'] == 'RESTORING'
    assert recover(str(tmp_path), IO).recovered
    assert _journal(result)['state'] == 'RESTORED'


def test_owner_move_and_remove_recovery(tmp_path):
    old, new = tmp_path / '.llmc.target', tmp_path / '.llmc.owner'
    IO.write_text_atomic(str(old), 'original')
    plan = VerifiedMigrationPlan(str(tmp_path), (
        PlannedFile(FileProof.read(str(new), IO), 'work_owner', 'create', b'owner'),
        PlannedFile(FileProof.read(str(old), IO), 'work_owner', 'remove')))

    def stop():
        if not old.exists():
            raise RunInterrupted('SIGINT', forced=True)

    result = apply(plan, IO, checkpoint=stop)
    first, second = _journal(result)['artifacts']
    assert first['receipt']['effect'] == 'replaced' and first['receipt']['written']
    assert second['receipt']['effect'] == 'removed' and second['receipt']['written'] is False
    assert recover(str(tmp_path), IO).recovered
    assert not new.exists() and old.read_bytes() == b'original'


def test_shared_destination_rejects_private_source(tmp_path):
    shared = tmp_path / 'output.json'
    shared.write_bytes(b'old')
    if os.name != 'nt':
        shared.chmod(0o640)
    selection = _plan(tmp_path)
    conflict = PlannedFile(FileProof.read(str(shared), IO), 'prefix_catalog', 'replace',
                           SECRET.encode(), sources=(selection.files[0].target,))
    plan = replace(selection, files=(*selection.files, conflict))
    before = _tree(tmp_path)
    assert apply(plan, IO, dry_run=True).code == 2
    assert apply(plan, IO).code == 2 and before == _tree(tmp_path)


def test_terminal_foreign_guard_survives(tmp_path):
    result = apply(_plan(tmp_path), IO)
    guard = _journal(result)['guards'][0]['path'] + '.migration.json'
    IO.write_json_atomic(guard, {'operation_id': 'other'})
    recover(str(tmp_path), IO)
    assert IO.read_json(guard) == {'operation_id': 'other'}


def test_soft_stop_and_failed_rollback_keep_both_causes(tmp_path, monkeypatch):
    plan = _plan(tmp_path)
    ops = FileOperations()
    copy = ops.protected_copy

    def fail_restore(source, target, *args, **kwargs):
        if target == plan.files[0].target.path and Path(target).read_bytes() == b'converted':
            raise PermissionError(SECRET)
        copy(source, target, *args, **kwargs)

    def stop():
        if Path(plan.files[0].target.path).read_bytes() == b'converted':
            raise RunInterrupted('SIGINT')

    monkeypatch.setattr(ops, 'protected_copy', fail_restore)
    result = apply(plan, ops, checkpoint=stop)
    assert result.code == 8 and result.stopped
    assert {code for code, _ in result.problems} == {130, 8}
    assert _journal(result)['state'] == 'RESTORING'
    assert recover(str(tmp_path), IO).recovered


def test_access_change_between_preparation_and_replace(tmp_path):
    target = tmp_path / 'user-output'
    IO.write_text_atomic(str(target), 'original')
    external = tmp_path / 'different-access'
    external.write_bytes(b'external')
    if os.name != 'nt':
        external.chmod(0o640)
    access = platform.capture(str(external))

    def change():
        platform.apply(str(target), access)

    with pytest.raises(FileOperationError, match='external_change'):
        IO.write_guarded_text_atomic(str(target), 'output', lambda _: None, before_commit=change)
    assert target.read_bytes() == b'original'
    assert platform.capture(str(target)) == access


@pytest.mark.parametrize('published', [False, True])
def test_lost_commit_acknowledgement(tmp_path, monkeypatch, published):
    ops = FileOperations()
    write = ops.write_json_atomic

    def lose_acknowledgement(path, doc, **kwargs):
        if doc['state'] != 'COMMITTED':
            return write(path, doc, **kwargs)
        if published:
            write(path, doc, **kwargs)
        monkeypatch.setattr(ops, 'read_regular_bytes', unreadable)
        raise OSError(SECRET)

    def unreadable(*args, **kwargs):
        raise PermissionError(SECRET)

    monkeypatch.setattr(ops, 'write_json_atomic', lose_acknowledgement)
    result = apply(_plan(tmp_path), ops)
    assert result.code == 8 and SECRET not in repr(result)
    receipt = result.journals[0]['commit_receipt']
    assert receipt['commit'] == receipt['rollback'] == 'unknown'
    assert receipt['error_code'] == receipt['reason_code'] == 'commit_unknown'
    validate(result.paths[0], result.journals[0])
    Draft202012Validator(SCHEMA).validate(result.journals[0])
    assert list(tmp_path.glob('*.migration.json'))
    assert _journal(result)['state'] == ('COMMITTED' if published else 'APPLYING')
    assert recover(str(tmp_path), IO).code == (0 if published else 2)
    assert (tmp_path / 'profile.toml').read_bytes() == (b'converted' if published else SECRET.encode())


def test_remove_sync_failure_is_confirmed(tmp_path, monkeypatch):
    target = tmp_path / 'owner'
    target.write_bytes(b'old')

    def fail_sync(directory):
        raise OSError(SECRET)

    monkeypatch.setattr(IO, '_sync_parent_directory', fail_sync)
    with pytest.raises(FileDurabilityError):
        IO.remove_regular(str(target))
    assert not target.exists()


def test_converter_diagnostics_are_private(tmp_path):
    plan = _plan(tmp_path, db=True)

    def fail(connection):
        raise ProgressError(SECRET)

    result = apply(replace(plan, files=(replace(plan.files[0], convert=fail),)), IO)
    assert result.code == 2 and SECRET not in repr(result)
    assert _journal(result)['state'] == 'RESTORED'


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux access and default POSIX ACLs')
def test_linux_named_acl_and_inherited_defaults(tmp_path):
    import struct

    other = os.geteuid() + 1
    entries = [(1, 7, 0xFFFFFFFF), (2, 4, other), (4, 0, 0xFFFFFFFF),
               (16, 4, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF)]
    default = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)
    os.setxattr(tmp_path, 'system.posix_acl_default', default)
    shared = tmp_path / 'shared'
    shared.write_bytes(b'original')
    before = os.getxattr(shared, 'system.posix_acl_access')
    assert f'user:{other}:r--' in platform.capture(str(shared))['access_acl']
    destination = tmp_path / 'copied'
    plan = VerifiedMigrationPlan(str(tmp_path), (
        PlannedFile(FileProof.read(str(destination), IO), 'profile', 'create', b'copy',
                    sources=(FileProof.read(str(shared), IO),)),
    ))
    result = apply(plan, IO)
    assert result.code == 0, result
    require_private(result.paths[0])
    require_private(str(Path(result.paths[0]).parent))
    assert os.getxattr(destination, 'system.posix_acl_access') == before
    IO.write_text_atomic(str(destination), 'updated')
    assert os.getxattr(destination, 'system.posix_acl_access') == before


@pytest.mark.parametrize('address', ['child', 'guard', 'root', 'lock'])
def test_reserved_paths_cannot_become_directories(tmp_path, address):
    target = tmp_path / 'new'
    other = {'child': target / 'file', 'guard': tmp_path / 'new.migration.json' / 'file',
             'root': tmp_path / '.conductor-migrations', 'lock': tmp_path / '.llmc.lock' / 'file'}[address]
    files = tuple(PlannedFile(FileProof.read(str(path), IO), 'cache', 'create', b'{}')
                  for path in (target, other))
    assert apply(VerifiedMigrationPlan(str(tmp_path), files), IO).code == 2
    assert not list(tmp_path.iterdir())


def test_archive_only_and_cross_directory_move(tmp_path):
    old = tmp_path / 'old.profile'
    old.write_bytes(b'original')
    if os.name != 'nt':
        old.chmod(0o640)
    original = FileProof.read(str(old), IO)
    new = tmp_path / 'work' / 'profile.toml'
    source = tmp_path / 'manifest'
    IO.write_text_atomic(str(source), 'manifest')
    plan = VerifiedMigrationPlan(str(tmp_path), (
        PlannedFile(FileProof.read(str(source), IO), 'manifest', 'archive', source_version='1.1.5'),
        PlannedFile(FileProof.read(str(new), IO), 'profile', 'create', b'new',
                    sources=(original,), source_version='1.1.5'),
        PlannedFile(original, 'profile', 'remove'),
    ))
    result = apply(plan, IO)
    assert result.code == 0, result
    journal = _journal(result)
    assert source.read_bytes() == b'manifest'
    assert journal['artifacts'][0]['receipt']['action'] == 'skip'
    assert journal['artifacts'][0]['receipt']['written'] is False
    assert platform.capture(str(new)) == original.destination.access
    assert not old.exists() and new.read_bytes() == b'new'
    assert journal['artifacts'][2]['backup'] == journal['source_bindings'][1]['source_ref']


@pytest.mark.parametrize('location', ['environment', 'default'])
def test_recovery_location_without_parsing_config(tmp_path, monkeypatch, location):
    result = _stop(tmp_path, _plan(tmp_path))
    config = tmp_path / 'conductor.toml'
    config.write_bytes(b'not TOML')
    if location == 'environment':
        monkeypatch.setenv('LLMC_CONFIG', str(config))
    else:
        monkeypatch.delenv('LLMC_CONFIG', raising=False)
        monkeypatch.setattr(sys, 'argv', [str(config)])

    def forbidden(*args, **kwargs):
        pytest.fail('Recovery preview attempted mutation')

    with monkeypatch.context() as preview:
        for method in ('write_json_atomic', 'create_directory', 'closed_directory', 'remove_regular',
                       'check_publication_access', 'protected_copy', 'create_text_if_absent', 'open_sqlite'):
            preview.setattr(FileOperations, method, forbidden)
        preview.setattr(FileLock, 'acquire', forbidden)
        assert _dispatch_native(['migrate', '--dry-run']) == 2
    assert _journal(result)['state'] == 'APPLYING'
    assert _dispatch_native(['migrate']) == 2
    assert _journal(result)['state'] == 'RESTORED'


@pytest.mark.parametrize('case', ['effect', 'durability', 'binding', 'duplicate_key', 'commit_state'])
def test_invalid_receipts_and_bindings_block_new_work(tmp_path, case):
    result = apply(_plan(tmp_path), IO)
    journal = _journal(result)
    path = result.paths[0]
    if case == 'duplicate_key':
        raw = Path(path).read_text(encoding='utf-8')
        IO.write_text_atomic(path, '{"kind": "migration_journal",' + raw[1:])
    else:
        journal['state'] = 'APPLYING'
        if case != 'commit_state':
            journal['commit_receipt']['commit'] = 'not_committed'
        receipt = journal['artifacts'][0]['receipt']
        if case == 'effect':
            receipt.update(effect='removed', written=False)
        if case == 'durability':
            receipt.update(durability='failed', error_code='replace_failed', reason_code='replace_failed')
        if case == 'binding':
            journal['source_bindings'][0]['owner_digest'] = 'c' * 64
        IO.write_json_atomic(path, journal)
    before = _tree(tmp_path)
    assert recover(str(tmp_path), IO).code == 2
    assert _tree(tmp_path) == before
