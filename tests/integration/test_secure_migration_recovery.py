"""Recovery must remain conservative when evidence or publication changes."""
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.cli.work_layout import NativeWorkLayout
from llm_conductor.cli.work_lock import hold_native_work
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
    RunInterrupted,
)

ROOT = Path(__file__).resolve().parents[2]
SECRET = 'test-only-private-source-value'


@pytest.fixture
def io():
    return FileOperations()


def _item(path, io, action='replace', data=b'new', kind='profile', **kwargs):
    return PlannedFile(FileProof.read(str(path), io), kind, action, data, **kwargs)


def _shared(path):
    path.write_bytes(b'old')
    if os.name != 'nt':
        path.chmod(0o640)
    access = platform.capture(str(path))
    assert not platform.private(access)
    return access


def _snapshot(root):
    return {p.relative_to(root): (p.stat().st_ino, platform.capture(str(p)), p.read_bytes() if p.is_file() else None)
            for p in root.rglob('*')}


def _pending(root, io, inputs=()):
    profile = root / 'profile'
    io.write_text_atomic(str(profile), 'old')
    files = (_item(profile, io, source_version='1.1.5'), _item(root / 'new', io, 'create'),
             _item(root / 'second', io, 'create'))

    def stop():
        if (root / 'second').exists():
            raise RunInterrupted('SIGINT', forced=True)

    result = apply(VerifiedMigrationPlan(str(root), files, inputs=inputs), io, checkpoint=stop)
    assert result.code == 130 and profile.read_bytes() == b'new'
    path = result.paths[0]
    return path, io.read_json(path)


@pytest.mark.parametrize('defect', ['profile', 'new', 'cause', 'binding', 'guard', 'permissions', 'archive_id'])
def test_incomplete_selection_never_releases_guards(tmp_path, io, defect, capsys, caplog):
    path, doc = _pending(tmp_path, io)
    if defect in ('profile', 'new'):
        doc['artifacts'].pop(0 if defect == 'profile' else 1)
    elif defect == 'cause':
        doc['causes'].append({'exit_code': True, 'error_code': 'invalid_input', 'reason_code': None,
                              'message': SECRET, 'relative_path': None, 'stage': 'invalid', 'key_path': None})
    elif defect == 'archive_id':
        doc['archives'][0]['archive_id'] = SECRET
    elif defect == 'binding':
        doc['source_bindings'][0]['target_digest'] = '0' * 64
    elif defect == 'guard':
        doc['guards'].pop()
    else:
        doc['locks'] = [SECRET]
    io.write_json_atomic(path, doc)
    before = _snapshot(tmp_path)
    for args in (['--dry-run'], []):
        assert _dispatch_native(['--config', str(tmp_path / 'conductor.toml'), 'migrate', *args]) == 2
        out = capsys.readouterr()
        assert SECRET not in out.err + out.out + caplog.text
        assert path in out.err and 'restored' not in out.err.lower()
        assert _snapshot(tmp_path) == before


@pytest.mark.parametrize('order', [0, 1])
def test_external_creation_with_expected_bytes_survives(tmp_path, io, monkeypatch, order):
    targets = [tmp_path / 'first', tmp_path / 'second']
    files = tuple(_item(p, io, 'create') for p in targets)
    original = io.write_json_atomic
    external = targets[order]
    observed = []

    def inject(path, doc, **kwargs):
        original(path, doc, **kwargs)
        if doc['state'] == 'APPLYING' and not observed and (not order or targets[0].exists()):
            io.write_text_atomic(str(external), 'new')
            observed.append(FileProof.read(str(external), io))

    monkeypatch.setattr(io, 'write_json_atomic', inject)
    result = apply(VerifiedMigrationPlan(str(tmp_path), files), io)
    assert result.code == 8 and observed
    assert io.read_json(result.paths[0])['artifacts'][order]['receipt'] is None
    assert recover(str(tmp_path), io).code == 8
    observed[0].verify(io)
    assert Path(str(external) + '.migration.json').exists()


def test_crash_between_create_and_acknowledgement(tmp_path, io):
    script = """
import os, sys
from llm_conductor.core.io import FileOperations
from llm_conductor.core.native_migration import apply
from llm_conductor.core.native_migration_types import FileProof, PlannedFile, VerifiedMigrationPlan

target = os.path.join(sys.argv[1], 'created')
class Crash(FileOperations):
    def protected_copy(self, source, path, *args, **kwargs):
        super().protected_copy(source, path, *args, **kwargs)
        if path == target:
            os._exit(95)

io = Crash()
file = PlannedFile(FileProof.read(target, io), 'profile', 'create', b'new')
apply(VerifiedMigrationPlan(sys.argv[1], (file,)), io)
"""
    run = subprocess.run([sys.executable, '-c', script, str(tmp_path)], cwd=ROOT, timeout=60, check=False)
    assert run.returncode == 95
    before = _snapshot(tmp_path)
    result = recover(str(tmp_path), io)
    assert result.code == 8 and not result.recovered
    assert result.journals[0]['artifacts'][0]['receipt']['effect'] == 'unknown'
    assert (tmp_path / 'created').read_bytes() == b'new'
    assert before == _snapshot(tmp_path)


def _legacy(root, io):
    fixture = io.read_json(str(ROOT / 'tests/fixtures/migration/v1_1_5/accepted/recovery.json'))['recovery']['pending']

    def expand(obj):
        if isinstance(obj, list):
            return [expand(entry) for entry in obj]
        if isinstance(obj, dict):
            return {key: expand(entry) for key, entry in obj.items()}
        if isinstance(obj, str) and obj.startswith('$WORK/'):
            return str(root / obj.removeprefix('$WORK/'))
        return obj

    for rel, data in fixture['bytes'].items():
        io.create_directory(str((root / rel).parent))
        io.write_private_bytes(str(root / rel), bytes.fromhex(data))
    for rel, data in fixture['guards'].items():
        io.write_json_atomic(str(root / rel), expand(data))
    path = str(root / fixture['journal_path'])
    doc = expand(fixture['journal'])
    io.write_json_atomic(path, doc)
    return path, doc


@pytest.mark.parametrize('field', ['before', 'backup', 'backup_digest', 'duplicate', 'alias'])
def test_invalid_legacy_instructions_rejected_before_restoring(tmp_path, io, field):
    path, doc = _legacy(tmp_path, io)
    entry = doc['artifacts'][0]
    if field == 'duplicate':
        doc['artifacts'].append(entry)
    elif field == 'alias':
        entry['backup'] = entry['prepared']
    else:
        entry[field] = None
    io.write_json_atomic(path, doc)
    before = _snapshot(tmp_path)
    result = recover(str(tmp_path), io)
    assert result.code == 2 and not result.recovered
    assert before == _snapshot(tmp_path)


@pytest.mark.parametrize('mode', ['private', 'shared', 'proof_only'])
def test_archive_contributor_access(tmp_path, io, mode):
    source, dest = tmp_path / 'source', tmp_path / 'dest'
    access = _shared(dest)
    if mode == 'shared':
        assert _shared(source) == access
    else:
        io.write_text_atomic(str(source), SECRET)
    retained = _item(source, io, 'archive', None, source_version='1.1.5')
    original = apply(VerifiedMigrationPlan(str(tmp_path), (retained,)), io)
    ref = ArchiveRef(**original.journals[0]['source_bindings'][0]['source_ref'])
    data = Path(resolve_source(str(tmp_path), ref, io)).read_bytes()
    target = (_item(dest, io, proof_dependencies=(ref,)) if mode == 'proof_only'
              else _item(dest, io, data=data, dependencies=(ref,)))
    plan = VerifiedMigrationPlan(str(tmp_path), (target,))
    before = _snapshot(tmp_path)
    expected = 2 if mode == 'private' else 0
    assert apply(plan, io, dry_run=True).code == expected
    assert _snapshot(tmp_path) == before
    result = apply(plan, io)
    assert result.code == expected
    if expected:
        assert before == _snapshot(tmp_path)
    else:
        assert dest.read_bytes() == target.payload and platform.capture(str(dest)) == access
        assert result.journals[0]['prior_archives'][0]['digest'] == ref.digest


@pytest.mark.parametrize('kind', ['source', 'draft', 'glossary', 'progress_backup', 'progress_quarantine',
                                  'migration_guard', 'migration_journal', 'temporary', 'cache_lock', 'run_report'])
@pytest.mark.parametrize('action', ['remove', 'replace'])
def test_inventory_blocks_unselected_writes(tmp_path, io, kind, action):
    target = tmp_path / 'original'
    io.write_text_atomic(str(target), 'old')
    file = _item(target, io, action, None if action == 'remove' else b'new', kind)
    before = _snapshot(tmp_path)
    for preview in (True, False):
        assert apply(VerifiedMigrationPlan(str(tmp_path), (file,)), io, dry_run=preview).code == 2
        assert before == _snapshot(tmp_path)


@pytest.mark.parametrize('role', ['source', 'recovery', 'prepared'])
def test_loss_of_a_required_copy_after_preparation(tmp_path, io, monkeypatch, role):
    dest = tmp_path / 'profile'
    io.write_text_atomic(str(dest), 'old')
    source = tmp_path / 'source'
    io.write_text_atomic(str(source), 'source')
    files = (_item(dest, io), _item(source, io, 'archive', None, source_version='1.1.5'))
    original = io.write_json_atomic

    def lose_copy(path, doc, **kwargs):
        original(path, doc, **kwargs)
        if doc['state'] == 'PREPARED':
            entry = next(a for a in doc['archives'] if role in a['roles'])
            io.remove_regular(str(Path(path).parent / entry['relative_path']))

    monkeypatch.setattr(io, 'write_json_atomic', lose_copy)
    result = apply(VerifiedMigrationPlan(str(tmp_path), files), io)
    assert result.code == 8 and io.read_json(result.paths[0])['state'] == 'RESTORED'
    assert dest.read_bytes() == b'old' and source.read_bytes() == b'source'


@pytest.mark.parametrize('role', ['manifest', 'input', 'work', 'cache'])
def test_cooperating_locks_are_held_before_preparation(tmp_path, io, role):
    manifest = tmp_path / 'job.toml'
    io.write_text_atomic(str(manifest), 'old')
    file = _item(manifest, io, kind='manifest')
    locks = tuple(str(tmp_path / name / '.llmc.lock') for name in ('work', 'cache'))
    if role == 'input':
        plan = VerifiedMigrationPlan(str(tmp_path), (_item(tmp_path / 'owner', io, 'create', kind='work_owner'),),
                                     inputs=(file.target,))
    else:
        plan = VerifiedMigrationPlan(str(tmp_path), (file,), locks=locks)
    address = str(manifest if role in ('manifest', 'input') else tmp_path / role / '.llmc.lock')
    script = """
import sys
from llm_conductor.core.locking import FileLock
with FileLock(sys.argv[1], create=sys.argv[2]=='directory'):
    print('ready', flush=True)
    sys.stdin.readline()
"""
    kind = 'file' if address == str(manifest) else 'directory'
    with subprocess.Popen([sys.executable, '-c', script, address, kind], cwd=ROOT, text=True,
                          stdout=subprocess.PIPE, stdin=subprocess.PIPE) as child:
        try:
            assert child.stdout.readline().strip() == 'ready'
            result = apply(plan, io)
            assert result.code == 7 and not result.journals
            assert manifest.read_bytes() == b'old'
        finally:
            child.communicate(input='done\n', timeout=30)
    assert apply(plan, io).code == 0


def test_new_target_pins_nearest_parent(tmp_path, io):
    folder = tmp_path / 'work'
    io.closed_directory(str(folder))
    file = _item(folder / 'deeper' / 'owner', io, 'create', kind='work_owner')
    folder.rename(tmp_path / 'previous')
    io.closed_directory(str(folder))
    before = _snapshot(tmp_path)
    assert apply(VerifiedMigrationPlan(str(tmp_path), (file,)), io).code == 2
    assert _snapshot(tmp_path) == before


def test_shared_source_cannot_lose_directory_restrictions(tmp_path, io):
    folder = tmp_path / 'closed'
    io.closed_directory(str(folder))
    source = folder / 'source'
    _shared(source)
    file = _item(tmp_path / 'moved', io, 'create', sources=(FileProof.read(str(source), io),))
    result = apply(VerifiedMigrationPlan(str(tmp_path), (file,)), io)
    assert result.code == 0 and result.private_paths == [file.target.path]
    require_private(file.target.path)


@pytest.mark.parametrize('data', ['new', {'key': 'value'}])
@pytest.mark.parametrize('exists', [False, True])
def test_retry_rejects_change_at_worker_entry(tmp_path, io, monkeypatch, data, exists):
    path = str(tmp_path / 'output')
    if exists:
        io.write_text_atomic(path, 'old')
    shared = _shared(tmp_path / 'other')
    method = 'write_text_atomic' if isinstance(data, str) else 'write_json_atomic'
    writer = getattr(io, method)
    calls = []

    def attempt(target, *args, **kwargs):
        calls.append(target)
        if len(calls) == 1:
            raise PermissionError('transient')
        if not exists:
            Path(target).write_bytes(b'external')
        platform.apply(target, shared)
        writer(target, *args, **kwargs)

    monkeypatch.setattr(io, method, attempt)
    with pytest.raises(FileOperationError, match='external_change'):
        safe_write_file(path, data, 'output', io, retry_delay=0)
    assert calls == [path, path]
    assert Path(path).read_bytes() == (b'old' if exists else b'external')
    assert platform.capture(path) == shared
    assert not list(tmp_path.glob('*.fallback_*'))


@pytest.mark.parametrize('version', ['legacy', 'native'])
@pytest.mark.parametrize('phase', ['RESTORING', 'RESTORED'])
@pytest.mark.parametrize('failure', ['before', 'after', 'sync'])
def test_restoration_only_reports_confirmed_state(tmp_path, io, monkeypatch, phase, failure, version):
    path, _ = (_legacy if version == 'legacy' else _pending)(tmp_path, io)
    original = io.write_json_atomic

    def fail(p, doc, **kwargs):
        if doc['state'] == phase:
            if failure != 'before':
                original(p, doc, **kwargs)
            if failure == 'sync':
                raise FileDurabilityError(SECRET)
            raise OSError(SECRET)
        original(p, doc, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(io, 'write_json_atomic', fail)
        result = recover(str(tmp_path), io)
    assert result.code == 8 and not result.recovered
    assert result.journals[0] == io.read_json(path)
    assert SECRET not in repr(result)
    assert list(tmp_path.glob('*.migration.json'))
    assert recover(str(tmp_path), io).code == (0 if result.journals[0]['state'] == 'RESTORED' else 2)
    assert io.read_json(path)['state'] == 'RESTORED'


def _database(tmp_path, io, converter):
    db = str(tmp_path / 'progress.sqlite')
    with closing(io.open_sqlite(db)) as conn:
        conn.execute('CREATE TABLE work (value INTEGER)')
        conn.execute('INSERT INTO work VALUES (1)')
        conn.execute('INSERT INTO work VALUES (2)')
    return _item(db, io, 'replace', None, 'progress', source_version='1.1.5', convert=converter)


def test_database_binding_distinguishes_original_and_snapshot(tmp_path, io):
    file = _database(tmp_path, io, lambda db: db.execute('UPDATE work SET value=3'))
    result = apply(VerifiedMigrationPlan(str(tmp_path), (file,)), io)
    assert result.code == 0
    doc = io.read_json(result.paths[0])
    validate(result.paths[0], doc)
    binding, = doc['source_bindings']
    assert binding['source_digest'] == file.target.digest
    assert binding['source_ref'] == doc['artifacts'][0]['backup']
    snapshot = resolve_source(str(tmp_path), ArchiveRef(**binding['source_ref']), io)
    assert io.file_digest(snapshot) == binding['source_ref']['digest'] != binding['source_digest']
    with closing(io.open_sqlite(snapshot, readonly=True)) as db:
        assert db.execute('SELECT value FROM work ORDER BY value').fetchall() == [(1,), (2,)]


def test_acl_refusal_names_exact_file_in_preview_and_recovery(tmp_path, io):
    path, _ = _pending(tmp_path, io)
    target = str(tmp_path / 'profile')
    platform.apply(target, _shared(tmp_path / 'external'))
    before = _snapshot(tmp_path)
    for preview, expected in ((True, 2), (False, 8)):
        result = recover(str(tmp_path), io, dry_run=preview)
        assert result.code == expected and path in result.paths
        assert any('permissions' in msg and target in msg for _, msg in result.problems)
        assert before == _snapshot(tmp_path)


@pytest.mark.parametrize('error,code', [(KeyError(SECRET), 1), (sqlite3.DatabaseError(SECRET), 8),
                                        (RunInterrupted('SIGINT'), 130)])
def test_converter_failures_are_bounded(tmp_path, io, error, code, capsys, caplog):
    def fail(db):
        db.execute('DELETE FROM work')
        raise error

    file = _database(tmp_path, io, fail)
    result = apply(VerifiedMigrationPlan(str(tmp_path), (file,)), io)
    assert result.code == code and result.stopped == (code == 130)
    doc = io.read_json(result.paths[0])
    assert doc['state'] == 'RESTORED' and doc['causes'][0]['exit_code'] == code
    assert SECRET not in repr(result) + json.dumps(doc) + str(capsys.readouterr()) + caplog.text
    file.target.verify(io)


def test_missing_guard_only_input_keeps_entire_operation_pending(tmp_path, io):
    source = str(tmp_path / 'input')
    io.write_text_atomic(source, 'source')
    path, doc = _pending(tmp_path, io, (FileProof.read(source, io),))
    doc['guards'] = [guard for guard in doc['guards'] if guard['path'] != source]
    doc['locks'].remove(source)
    io.write_json_atomic(path, doc)
    before = _snapshot(tmp_path)
    assert recover(str(tmp_path), io).code == 2
    assert _snapshot(tmp_path) == before


def test_unreadable_restoration_acknowledgement_is_unknown(tmp_path, io, monkeypatch):
    path, _ = _pending(tmp_path, io)
    original = io.write_json_atomic

    def unreadable(*args, **kwargs):
        raise OSError(SECRET)

    def fail(p, doc, **kwargs):
        original(p, doc, **kwargs)
        if doc['state'] == 'RESTORED':
            monkeypatch.setattr(io, 'read_regular_bytes', unreadable)
            raise OSError(SECRET)

    monkeypatch.setattr(io, 'write_json_atomic', fail)
    result = recover(str(tmp_path), io)
    monkeypatch.undo()
    assert result.code == 8 and not result.recovered and SECRET not in repr(result)
    assert result.journals[0]['state'] == 'RESTORING'
    assert result.journals[0]['commit_receipt']['rollback'] == 'unknown'
    assert io.read_json(path)['state'] == 'RESTORED'
    assert list(tmp_path.glob('*.migration.json'))
    assert recover(str(tmp_path), io).code == 0
    assert not list(tmp_path.glob('*.migration.json'))


def test_loss_of_backup_after_first_effect_prevents_commit(tmp_path, io, monkeypatch):
    dest = tmp_path / 'profile'
    io.write_text_atomic(str(dest), 'old')
    files = (_item(dest, io), _item(tmp_path / 'next', io, 'create'))
    original = io.write_json_atomic

    def lose_copy(path, doc, **kwargs):
        original(path, doc, **kwargs)
        if doc['state'] == 'APPLYING' and (doc['artifacts'][0]['receipt'] or {}).get('effect') == 'replaced':
            entry = next(a for a in doc['archives'] if 'recovery' in a['roles'])
            io.remove_regular(str(Path(path).parent / entry['relative_path']))

    monkeypatch.setattr(io, 'write_json_atomic', lose_copy)
    result = apply(VerifiedMigrationPlan(str(tmp_path), files), io)
    assert result.code == 8 and io.read_json(result.paths[0])['state'] == 'APPLYING'
    assert not (tmp_path / 'next').exists() and (tmp_path / 'profile.migration.json').exists()
    assert recover(str(tmp_path), io).code == 8
    assert dest.read_bytes() == b'new'


@pytest.mark.parametrize('action', ['replace', 'remove'])
def test_guard_handoff_blocks_native_writer_and_allows_recovery(tmp_path, io, action):
    manifest = tmp_path / 'job.toml'
    io.write_text_atomic(str(manifest), 'old')
    file = _item(manifest, io, action, None if action == 'remove' else b'new', kind='manifest')
    layout = NativeWorkLayout.resolve(str(manifest), 'manifest', str(tmp_path / 'work'), str(tmp_path / 'cache'))
    locks = tuple(layout.lock_paths(include_cache=True))
    plan = VerifiedMigrationPlan(str(tmp_path), (file,), locks=locks)

    def stop():
        if not manifest.exists() or manifest.read_bytes() == b'new':
            raise RunInterrupted('SIGINT', forced=True)

    result = apply(plan, io, checkpoint=stop)
    assert result.code == 130
    assert io.read_json(result.paths[0])['state'] == 'APPLYING'
    if action == 'replace':
        with (pytest.raises(FileOperationError, match='Incomplete migration'),
              hold_native_work(layout, (), (), io, Mock(), include_cache=True)):
            pytest.fail('writer entered guarded operation')
        locks += (str(manifest),)
    for lock in locks:
        with FileLock(lock):
            assert recover(str(tmp_path), io).code == 7
        assert io.read_json(result.paths[0])['state'] == 'APPLYING'
    assert recover(str(tmp_path), io).recovered
    assert manifest.read_bytes() == b'old'
    assert not list(tmp_path.glob('*.migration.json'))


def test_new_target_rejects_parent_permission_change(tmp_path, io):
    parent = tmp_path / 'parent'
    parent.mkdir()
    if os.name != 'nt':
        parent.chmod(0o750)
    file = _item(parent / 'dest', io, 'create')
    private = tmp_path / 'private'
    io.closed_directory(str(private))
    platform.apply(str(parent), platform.capture(str(private)))
    assert platform.capture(str(parent)) != file.target.parent.access
    before = _snapshot(tmp_path)
    assert apply(VerifiedMigrationPlan(str(tmp_path), (file,)), io).code == 2
    assert before == _snapshot(tmp_path)


def test_forced_stop_in_converter_defers_recovery(tmp_path, io):
    def stop(db):
        db.execute('DELETE FROM work')
        raise RunInterrupted('SIGINT', forced=True)

    file = _database(tmp_path, io, stop)
    result = apply(VerifiedMigrationPlan(str(tmp_path), (file,)), io)
    assert result.code == 130 and result.stopped
    assert io.read_json(result.paths[0])['state'] == 'PLANNED'
    file.target.verify(io)
    assert recover(str(tmp_path), io).recovered
    file.target.verify(io)


def test_empty_terminal_record_cannot_authorize_guard_removal(tmp_path, io):
    path, doc = _pending(tmp_path, io)
    for field in ('artifacts', 'archives', 'source_bindings'):
        doc[field].clear()
    doc['state'] = 'RESTORED'
    doc['commit_receipt']['rollback'] = 'restored'
    io.write_json_atomic(path, doc)
    before = _snapshot(tmp_path)
    assert recover(str(tmp_path), io).code == 8
    assert before == _snapshot(tmp_path)


def test_failed_abort_checkpoint_retains_verified_disk_state(tmp_path, io, monkeypatch):
    profile = tmp_path / 'profile'
    io.write_text_atomic(str(profile), 'old')
    plan = VerifiedMigrationPlan(str(tmp_path), (_item(profile, io),))
    original = io.write_json_atomic

    def stop():
        if profile.read_bytes() == b'new':
            raise RunInterrupted('SIGINT')

    def fail(path, doc, **kwargs):
        if doc['state'] == 'RESTORING':
            raise OSError(SECRET)
        original(path, doc, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(io, 'write_json_atomic', fail)
        result = apply(plan, io, checkpoint=stop)
    assert result.code == 8 and result.stopped
    assert result.journals[0] == io.read_json(result.paths[0])
    assert result.journals[0]['state'] == 'APPLYING'
    assert recover(str(tmp_path), io).recovered
    assert profile.read_bytes() == b'old'


def test_unchanged_profile_keeps_its_identity_and_original_contributor(tmp_path, io):
    conductor = tmp_path / 'conductor.toml'
    profile = tmp_path / 'profile.toml'
    io.write_text_atomic(str(conductor), 'original')
    io.write_text_atomic(str(profile), 'existing')
    origin = _item(conductor, io, kind='conductor', source_version='1.1.5')
    unchanged = _item(profile, io, 'unchanged', b'existing', sources=(origin.target,),
                      source_version='1.1.5')
    plan = VerifiedMigrationPlan(str(tmp_path), (origin, unchanged))
    before = _snapshot(tmp_path)
    assert apply(plan, io, dry_run=True).code == 0
    assert _snapshot(tmp_path) == before
    result = apply(plan, io)
    assert result.code == 0
    unchanged.target.verify(io)
    journal, = result.journals
    original, current = journal['artifacts']
    assert current['receipt']['effect'] == 'unchanged'
    assert not current['prepared'] and not current['backup']
    binding, = [b for b in journal['source_bindings'] if b['target_path'] == str(profile)]
    assert binding['source_ref'] == original['backup']
    path = resolve_source(str(tmp_path), ArchiveRef(**binding['source_ref']), io)
    assert io.read_regular_bytes(path)[0] == b'original'


def test_archived_contributor_without_access_proof_requires_private_target(tmp_path, io):
    source = tmp_path / 'source'
    shared = tmp_path / 'shared'
    _shared(source)
    _shared(shared)
    retained = _item(tmp_path / 'copy', io, 'create', sources=(FileProof.read(str(source), io),),
                     source_version='1.1.5')
    result = apply(VerifiedMigrationPlan(str(tmp_path), (retained,)), io)
    assert result.code == 0
    ref = ArchiveRef(**result.journals[0]['source_bindings'][0]['source_ref'])
    contributor = FileProof.read(str(shared), io)
    target = _item(shared, io, kind='prefix_catalog', dependencies=(ref,))
    before = _snapshot(tmp_path)
    assert apply(VerifiedMigrationPlan(str(tmp_path), (target,)), io).code == 2
    assert _snapshot(tmp_path) == before
    composite = _item(tmp_path / 'composite', io, 'create', kind='prefix_catalog',
                      dependencies=(ref,), sources=(contributor,))
    assert apply(VerifiedMigrationPlan(str(tmp_path), (composite,)), io).code == 0
    require_private(composite.target.path)
