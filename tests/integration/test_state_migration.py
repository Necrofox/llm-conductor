"""Upgrade real released accepted work without invoking a model."""
import copy
import json
import os
import sqlite3
import subprocess
import sys
import time
import tomllib
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
import responses

from llm_conductor.cli import cache_reconcile
from llm_conductor.cli.cache_reconcile import reconcile_caches
from llm_conductor.cli.main import _dispatch
from llm_conductor.cli.migrate import UpgradePlanner, render_document
from llm_conductor.config import Config, ConfigData
from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    EXIT_CONFIG_ERROR,
    MIGRATION_GUARD_SUFFIX,
)
from llm_conductor.core.io import FileOperations
from llm_conductor.core.locking import FileLock
from llm_conductor.core.migration import _proof, legacy_key, plan_state_migration
from llm_conductor.core.migration_transaction import apply_migration, recover_migrations
from llm_conductor.core.progress import ProgressStore, load_review_snapshot
from llm_conductor.exceptions import (
    ConfigValidationError,
    ProgressError,
    RunInterrupted,
)
from llm_conductor.l10n.context import KeyPath, LinguisticContext
from llm_conductor.l10n.request import assemble_leaf_request
from llm_conductor.migration_legacy import (
    convert_legacy_conductor,
    convert_legacy_profile,
    expand_legacy,
    legacy_runtime,
)
from tests.support import RecordingLogger

BASELINE = Path(__file__).resolve().parents[1] / 'fixtures' / 'migration' / 'v1_1_4'
EVIDENCE = json.loads((BASELINE / 'accepted' / 'state.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('heartbeat,seconds,active', [
    ({}, 30, True),
    ({'interval': 0}, 30, False),
    ({'interval': 1}, 30, True),
    ({'interval': 1, 'interval_sec': 0}, 0, True),
    ({'interval': 0, 'interval_sec': 0}, 0, False),
    ({'interval': 1, 'interval_sec': 17}, 17, True),
])
@pytest.mark.parametrize('current_profile', [False, True])
def test_heartbeat_upgrade_uses_source_defaults_and_reports_removal(
        tmp_path, monkeypatch, caplog, heartbeat, seconds, active, current_profile):
    # An explicit old selector identifies the source profile when heartbeat is omitted.
    legacy = {'translation': {'prompts': {'strict': 'Strict: ', 'style': 'Style: '}}}
    profile = convert_legacy_profile(legacy)['style'] if current_profile else legacy
    # With a current profile, absence of the removed key identifies an already-current file.
    if current_profile and 'interval' not in heartbeat:
        heartbeat = dict(heartbeat, interval=100)
    (tmp_path / 'llm.toml').write_text(render_document(profile), encoding='utf-8')
    (tmp_path / 'conductor.toml').write_text(render_document({'heartbeat': heartbeat}), encoding='utf-8')
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    plan = planner(tmp_path).plan(())
    assert contents(tmp_path) == before
    assert f'interval_sec={seconds}' in '\n'.join(plan.notices)
    assert ('removed active leaf' in '\n'.join(plan.notices)) is active
    assert _dispatch(['migrate', '--dry-run']) == 0
    assert contents(tmp_path) == before
    assert 'Heartbeat:' in caplog.text
    assert _dispatch(['migrate']) == 0
    converted = tomllib.loads((tmp_path / 'conductor.toml').read_text(encoding='utf-8'))
    assert converted['heartbeat'] == {'interval_sec': seconds}
    assert ConfigData.from_toml(convert_legacy_profile(legacy)['style'], converted).heartbeat.interval_sec == seconds
    after = contents(tmp_path)
    assert _dispatch(['migrate']) == 0
    assert contents(tmp_path) == after


@pytest.mark.parametrize('heartbeat', [{'interval': -1}, {'interval_sec': -1}, {'interval': True}, {'interval_sec': '5'}])
def test_invalid_legacy_heartbeat_is_rejected_before_removal(heartbeat):
    with pytest.raises(ConfigValidationError):
        convert_legacy_conductor({'heartbeat': heartbeat})


def test_current_heartbeat_default_and_bytes_are_preserved_on_migration(tmp_path, monkeypatch):
    current = convert_legacy_profile({})['style']
    conductor = '# Current configuration with deliberately omitted defaults.\n'
    (tmp_path / 'llm.toml').write_text(render_document(current), encoding='utf-8')
    (tmp_path / 'conductor.toml').write_text(conductor, encoding='utf-8')
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    assert _dispatch(['migrate']) == 0
    assert contents(tmp_path) == before
    assert ConfigData.from_toml(current, {}).heartbeat.interval_sec == 5


def restore(root, scenario='style'):
    files = FileOperations()
    evidence = EVIDENCE['scenarios'][scenario]
    for relative, content in evidence['files'].items():
        path = root / relative
        files.create_directory(str(path.parent))
        files.write_text_atomic(str(path), content)
    db = files.open_sqlite(str(root / 'result' / 'progress.sqlite'))
    try:
        db.executescript(evidence['sql'].replace('$WORK', root.as_posix()))
    finally:
        db.close()
    return files


def planner(root, files=None):
    logger = RecordingLogger()
    files = files or FileOperations()
    return UpgradePlanner(str(root / 'conductor.toml'), str(root / 'llm.toml'),
                          lambda llm, conductor, base: Config(
                              replace(ConfigData.from_toml(llm, conductor, base_dir=base),
                                      cache_enabled=False), logger), files, logger)


def contents(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob('*') if path.is_file()}


@pytest.mark.parametrize('current_profile', [False, True])
@pytest.mark.parametrize('env_value', [None, '', '   '])
def test_offline_migration_preserves_accepted_work_without_credentials(
        tmp_path, monkeypatch, current_profile, env_value):
    restore(tmp_path, 'openai')
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    monkeypatch.setattr(time, 'time', lambda: EVIDENCE['timestamp'])
    target = str(tmp_path / 'job.toml')
    if current_profile:
        assert _dispatch(['migrate', '--target', target]) == 0
    for path in tmp_path.glob('llm*.toml'):
        document = tomllib.loads(path.read_text(encoding='utf-8'))
        for operation in ('translation', 'verification'):
            key_env = f'LLMC_TEST_MIGRATION_{operation.upper()}_KEY'
            document[operation]['api'].update(key='', key_env=key_env)
            if env_value is None:
                monkeypatch.delenv(key_env, raising=False)
            else:
                monkeypatch.setenv(key_env, env_value)
        document['preflight']['check_availability'] = True
        path.write_text(render_document(document), encoding='utf-8')
    old = load_review_snapshot(str(tmp_path / 'result'), FileOperations())
    before = contents(tmp_path)
    with responses.RequestsMock() as http:
        assert _dispatch(['migrate', '--target', target, '--dry-run']) == 0
        assert contents(tmp_path) == before
        assert _dispatch(['migrate', '--target', target]) == 0
        after = contents(tmp_path)
        assert _dispatch(['migrate', '--target', target, '--dry-run']) == 0
        assert _dispatch(['migrate', '--target', target]) == 0
        assert contents(tmp_path) == after
        assert len(http.calls) == 0
    current = load_review_snapshot(str(tmp_path / 'result'), FileOperations())
    assert [(row.stage, row.leaf_path, row.value) for row in current.leaves] == [
        (row.stage, row.leaf_path, row.value) for row in old.leaves]
    assert _dispatch(['check']) == EXIT_CONFIG_ERROR


@pytest.mark.parametrize('name', ['omitted', 'init', 'custom_ollama', 'custom_openai'])
def test_source_projection_preserves_every_frozen_runtime(name):
    inputs = json.loads((BASELINE / 'inputs.json').read_text(encoding='utf-8'))
    expected = json.loads((BASELINE / 'expected.json').read_text(encoding='utf-8'))
    source = inputs['configs'][name]
    document = source.get('llm', {})
    if source.get('use_init_templates'):
        import tomllib
        document = tomllib.loads(expected['schemas']['llm.toml']['template'])
    profiles = convert_legacy_profile(document)
    for branch in ('style', 'strict'):
        config = ConfigData.from_toml(profiles[branch], {}, environ=source['environ'])
        for operation in ('translation', 'verification'):
            runtime = legacy_runtime(document, operation, branch, config.processing, source['environ'])
            reference = copy.deepcopy(expected['configs'][name]['requests'][
                branch if operation == 'translation' else 'verification']['runtime'])
            runtime['processing'] = dict(zip(('required_content_pattern', 'mask_pattern'), config.processing.identity))
            runtime['allowed_scripts'] = list(runtime['allowed_scripts'])
            assert runtime == reference
    assert expand_legacy({}, 'conductor.toml')['heartbeat']['interval_sec'] == 30


@pytest.mark.parametrize('scenario', [name for name in EVIDENCE['scenarios'] if name != 'collapse_conflict'])
def test_complete_upgrade_audit_resume_and_new_review_cycle(tmp_path, monkeypatch, scenario):
    restore(tmp_path, scenario)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    monkeypatch.setattr(time, 'time', lambda: EVIDENCE['timestamp'])
    target = str(tmp_path / 'job.toml')
    old = load_review_snapshot(str(tmp_path / 'result'), FileOperations())
    before = contents(tmp_path)
    plan = planner(tmp_path).plan((target,))
    assert plan.state.compatible, plan.state.issues
    assert contents(tmp_path) == before
    assert _dispatch(['migrate', '--target', target, '--dry-run']) == 0
    assert contents(tmp_path) == before
    assert _dispatch(['migrate', '--target', target]) == 0
    current = load_review_snapshot(str(tmp_path / 'result'), FileOperations())
    assert [(row.relative_path, row.stage, row.leaf_path, row.value, row.origin, row.input_kind)
            for row in current.leaves] == [
        (row.relative_path, row.stage, row.leaf_path, row.value, row.origin, row.input_kind) for row in old.leaves]
    assert current.journal is None
    assert current.cache_writes == old.cache_writes
    assert all(new.revision >= prior.revision for new, prior in zip(current.leaves, old.leaves))
    assert all(new.cache_key != prior.cache_key for new, prior in zip(current.leaves, old.leaves))
    with responses.RequestsMock() as http:
        assert _dispatch(['run', '--target', target, '--dry-run', '--continue']) == 0
        assert _dispatch(['run', '--target', target, '--continue']) == 0
        assert len(http.calls) == 0
    unchanged = contents(tmp_path)
    assert _dispatch(['migrate', '--target', target]) == 0
    # Existing operation evidence is retained; no new archive, locks or rewrites on repeat.
    assert contents(tmp_path) == unchanged
    old_package = str(tmp_path / 'review.json')
    if Path(old_package).is_file():
        assert _dispatch(['import', '--target', target, '--package', old_package]) == 2
    package = tmp_path / 'new-review.json'
    assert _dispatch(['export', '--target', target, '--package', str(package)]) == 0
    document = json.loads(package.read_text(encoding='utf-8'))
    document['records'][0]['answer'] = 'Новое исправление ' + document['records'][0]['baseline']
    FileOperations().write_json_atomic(str(package), document)
    assert _dispatch(['import', '--target', target, '--package', str(package)]) == 0
    before_repeat = (tmp_path / 'result' / 'progress.sqlite').read_bytes()
    # A new import can invalidate verification; current identities still remain current.
    assert _dispatch(['migrate', '--target', target]) == 0
    assert (tmp_path / 'result' / 'progress.sqlite').read_bytes() == before_repeat
    assert _dispatch(['undo-import', '--target', target]) == 0


@pytest.mark.parametrize('damage', ['source', 'leaf_key', 'input_digest', 'missing_file', 'old_schema', 'meta_view'])
def test_unprovable_accepted_work_blocks_the_entire_set(tmp_path, monkeypatch, damage):
    restore(tmp_path)
    if damage == 'source':
        FileOperations().write_json_atomic(str(tmp_path / 'one.json'), {'a': 'Different'})
    elif damage == 'missing_file':
        (tmp_path / 'one.json').unlink()
    else:
        with closing(sqlite3.connect(tmp_path / 'result' / 'progress.sqlite')) as db, db:
            if damage == 'leaf_key':
                db.execute("UPDATE leaf SET cache_key='stale' WHERE stage='translated' AND leaf_path=?", ('["a"]',))
            elif damage == 'input_digest':
                db.execute("UPDATE leaf SET input_digest='stale'")
            elif damage == 'meta_view':
                db.execute('ALTER TABLE meta RENAME TO meta_saved')
                db.execute('CREATE VIEW meta AS SELECT key,value FROM meta_saved')
            else:
                db.execute('PRAGMA user_version=1')
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--target', str(tmp_path / 'job.toml'), '--dry-run']) == 2
    assert contents(tmp_path) == before
    assert _dispatch(['migrate', '--target', str(tmp_path / 'job.toml')]) == 2
    assert contents(tmp_path) == before


@pytest.mark.parametrize('point', ['backup', 'prepared', 'replacement', 'commit_record'])
def test_failure_restores_all_originals_and_keeps_recoverable_backup(tmp_path, point):
    restore(tmp_path)
    files = FileOperations()
    plan = planner(tmp_path, files).plan((str(tmp_path / 'job.toml'),))
    assert plan.state.compatible, plan.state.issues
    before = load_review_snapshot(str(tmp_path / 'result'), files)
    original_copy = files.copy_file
    original_write = files.write_json_atomic
    fired = False

    def copy_file(source, destination):
        nonlocal fired
        match = ((point == 'backup' and destination.endswith('.original'))
                 or (point == 'prepared' and destination.endswith('.prepared'))
                 or (point == 'replacement' and destination == str(tmp_path / 'job.toml')))
        if match and not fired:
            fired = True
            raise OSError('injected')
        return original_copy(source, destination)

    def write_json(path, document, **kwargs):
        nonlocal fired
        if point == 'commit_record' and document.get('state') == 'COMMITTED' and not fired:
            fired = True
            raise OSError('injected')
        return original_write(path, document, **kwargs)

    files.copy_file = copy_file
    files.write_json_atomic = write_json
    with pytest.raises(OSError):
        apply_migration(plan.state, dict(plan.texts), str(tmp_path), files, RecordingLogger())
    assert fired
    after = load_review_snapshot(str(tmp_path / 'result'), FileOperations())
    assert before == after
    assert not list(tmp_path.rglob('*' + MIGRATION_GUARD_SUFFIX))


def test_forced_interruption_recovers_on_next_invocation(tmp_path):
    restore(tmp_path)
    files = FileOperations()
    plan = planner(tmp_path, files).plan((str(tmp_path / 'job.toml'),))
    original_copy = files.copy_file

    def interrupt(source, destination):
        original_copy(source, destination)
        if destination == str(tmp_path / 'job.toml'):
            raise RunInterrupted('SIGINT', forced=True)

    files.copy_file = interrupt
    with pytest.raises(RunInterrupted):
        apply_migration(plan.state, dict(plan.texts), str(tmp_path), files, RecordingLogger())
    assert list(tmp_path.rglob('*' + MIGRATION_GUARD_SUFFIX))
    assert recover_migrations(str(tmp_path), FileOperations(), RecordingLogger())
    assert planner(tmp_path).plan((str(tmp_path / 'job.toml'),)).state.compatible


def test_source_change_after_planning_prevents_backups(tmp_path):
    restore(tmp_path)
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    FileOperations().write_json_atomic(str(tmp_path / 'one.json'), {'a': 'changed'})
    with pytest.raises(ProgressError, match='changed after planning'):
        apply_migration(plan.state, dict(plan.texts), str(tmp_path), FileOperations(), RecordingLogger())
    assert not list(tmp_path.rglob('*.original'))


def test_configuration_disabled_cache_is_never_read_or_rewritten(tmp_path):
    files = restore(tmp_path)
    plan = planner(tmp_path, files).plan((str(tmp_path / 'job.toml'),), no_cache=True)
    assert plan.state.compatible, plan.state.issues
    assert not plan.state.caches
    assert any('not checked' in warning for warning in plan.state.warnings)
    assert all('cache.json' not in path for path, _ in plan.state.selection.inputs)


def test_missing_diagnostic_metadata_is_reconstructed_from_full_keys(tmp_path):
    restore(tmp_path)
    with closing(sqlite3.connect(tmp_path / 'result' / 'progress.sqlite')) as db, db:
        db.execute('UPDATE leaf SET input_digest=NULL, fingerprints_json=NULL')
        db.execute('UPDATE file_stage SET source_digest=NULL, components_json=NULL')
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    assert plan.state.compatible, plan.state.issues


def test_pure_selection_cannot_be_mutated_through_its_source_owner(tmp_path):
    restore(tmp_path)
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    work = plan.state.selection.works[0]
    with pytest.raises(TypeError):
        work.files[0].source['a'] = 'changed'
    bad = replace(work, files=())
    reproved = plan_state_migration(replace(plan.state.selection, works=(bad,)), FileOperations(), RecordingLogger())
    assert not reproved.compatible


@pytest.mark.parametrize('cache_enabled', [False, True])
def test_new_key_collapse_conflict_blocks_every_original(tmp_path, monkeypatch, cache_enabled):
    restore(tmp_path, 'collapse_conflict')
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),), no_cache=not cache_enabled)
    assert not plan.state.compatible
    assert any('conflict' in issue for issue in plan.state.issues)
    options = [] if cache_enabled else ['--no-cache']
    assert _dispatch(['migrate', '--target', str(tmp_path / 'job.toml'), *options]) == 2
    assert contents(tmp_path) == before


@pytest.mark.parametrize('cache', ['cold', 'warm', 'disabled'])
@pytest.mark.parametrize('scenario', ['style', 'strict', 'collapse', 'openai'])
def test_cache_only_work_retains_zero_inference_when_available(tmp_path, monkeypatch, cache, scenario):
    restore(tmp_path, scenario)
    (tmp_path / 'result' / 'progress.sqlite').unlink()
    if cache == 'cold':
        for path in (tmp_path / 'cache').glob('*_cache.json'):
            path.unlink()
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    monkeypatch.setattr(time, 'time', lambda: EVIDENCE['timestamp'])
    args = ['migrate', '--target', str(tmp_path / 'job.toml')]
    if cache == 'disabled':
        args.append('--no-cache')
    assert _dispatch(args) == 0
    assert not (tmp_path / 'result' / 'progress.sqlite').exists()
    if cache == 'warm':
        with responses.RequestsMock() as http:
            assert _dispatch(['run', '--target', str(tmp_path / 'job.toml'), '--continue']) == 0
            assert len(http.calls) == 0


def test_expired_entries_are_reported_without_rewriting_their_timestamps(tmp_path):
    restore(tmp_path)
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    now = EVIDENCE['timestamp'] + 31 * 86400
    expired = plan_state_migration(plan.state.selection, FileOperations(), RecordingLogger(), now=now)
    assert expired.compatible
    assert sum(cache.unavailable for cache in expired.caches) > 0
    assert all(not cache.changed and cache.converted == 0 for cache in expired.caches)


def test_stale_model_cache_cannot_override_canonical_imports(tmp_path):
    restore(tmp_path)
    snapshot = load_review_snapshot(str(tmp_path / 'result'), FileOperations())
    row = next(row for row in snapshot.leaves if row.stage == 'translated' and row.origin == 'import')
    path = tmp_path / 'cache' / 'translation_cache.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    data[row.cache_key]['value'] = 'Stale model value'
    FileOperations().write_json_atomic(str(path), data)
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    assert plan.state.compatible, plan.state.issues
    new_key = next(item.after.cache_key for item in plan.state.databases[0].leaves
                   if item.before.cache_key == row.cache_key)
    converted = json.loads(next(cache.document for cache in plan.state.caches if cache.path == str(path)))
    assert converted[new_key]['value'] == row.value


def test_legacy_model_variants_within_one_old_key_stay_distinct(tmp_path):
    restore(tmp_path)
    with closing(sqlite3.connect(tmp_path / 'result' / 'progress.sqlite')) as db, db:
        db.execute("DELETE FROM leaf WHERE stage='redacted'")
        db.execute("UPDATE leaf SET origin='model', value='First' WHERE stage='translated' AND leaf_path='[\"a\"]'")
        db.execute("UPDATE leaf SET origin='model', value='Second' WHERE stage='translated' AND leaf_path='[\"b\"]'")
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    assert plan.state.compatible, plan.state.issues
    apply_migration(plan.state, dict(plan.texts), str(tmp_path), FileOperations(), RecordingLogger())
    rows = load_review_snapshot(str(tmp_path / 'result'), FileOperations()).leaves
    assert {row.value for row in rows} >= {'First', 'Second'}


@pytest.mark.parametrize('historical', [False, True])
def test_revoked_cache_obligations_cannot_seed_new_keys(tmp_path, historical):
    restore(tmp_path)
    cache_dir = str(tmp_path / ('historical' if historical else 'cache'))
    with closing(sqlite3.connect(tmp_path / 'result' / 'progress.sqlite')) as db, db:
        key = db.execute("SELECT cache_key FROM leaf WHERE stage='translated' LIMIT 1").fetchone()[0]
        db.execute('INSERT OR REPLACE INTO cache_write VALUES (?,?,?,?,?,?)',
                   ('revoked-operation', cache_dir, 'translation', key, 1, 1))
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    assert plan.state.compatible, plan.state.issues
    if not historical:
        document = json.loads(next(cache.document for cache in plan.state.caches if 'translation_' in cache.path))
        assert key not in document
        change = next(row for row in plan.state.databases[0].leaves if row.before.cache_key == key)
        assert change.after.cache_key not in document
    apply_migration(plan.state, dict(plan.texts), str(tmp_path), FileOperations(), RecordingLogger())
    obligations = load_review_snapshot(str(tmp_path / 'result'), FileOperations()).cache_writes
    assert any(row.operation_id == 'revoked-operation' and row.revoked for row in obligations)


@pytest.mark.parametrize('directory', ['cache', 'result'])
def test_competing_writer_excludes_migration(tmp_path, monkeypatch, directory):
    restore(tmp_path)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    with FileLock(str(tmp_path / directory / CACHE_LOCK_FILENAME), create=True):
        before = (tmp_path / 'result' / 'progress.sqlite').read_bytes()
        assert _dispatch(['migrate', '--target', str(tmp_path / 'job.toml')]) == 7
        assert (tmp_path / 'result' / 'progress.sqlite').read_bytes() == before


@pytest.mark.parametrize('command', ['init', 'check', 'run', 'export', 'import', 'undo-import'])
def test_pending_work_blocks_normal_commands(tmp_path, monkeypatch, command):
    restore(tmp_path)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    target = str(tmp_path / 'job.toml')
    assert _dispatch(['migrate', '--target', target]) == 0
    package = str(tmp_path / 'current-review.json')
    assert _dispatch(['export', '--target', target, '--package', package]) == 0
    data = FileOperations().read_json(package)
    data['records'][0]['answer'] = 'Новое исправление'
    FileOperations().write_json_atomic(package, data)
    assert _dispatch(['import', '--target', target, '--package', package]) == 0
    assert _dispatch(['export', '--target', target, '--package', package]) == 0
    # A config guard is discovered before normal configuration loading.
    FileOperations().write_json_atomic(str(tmp_path / 'conductor.toml') + MIGRATION_GUARD_SUFFIX, {'journal': 'pending'})
    args = [command]
    if command not in ('init', 'check'):
        args += ['--target', str(tmp_path / 'job.toml')]
    if command == 'run':
        args += ['--dry-run', '--continue']
    if command in ('import', 'export'):
        args += ['--package', package]
    before = contents(tmp_path)
    assert _dispatch(args) != 0
    assert contents(tmp_path) == before


def test_process_death_after_replacement_recovers_before_replanning(tmp_path, monkeypatch):
    restore(tmp_path)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    code = '''
import os, sys
from llm_conductor.core.io import FileOperations
from llm_conductor.cli import cache_reconcile
from llm_conductor.cli.cache_reconcile import reconcile_caches
from llm_conductor.cli.main import _dispatch
original = FileOperations.copy_file
def copy(self, source, destination):
    original(self, source, destination)
    if destination == sys.argv[1]:
        os._exit(99)
FileOperations.copy_file = copy
_dispatch(['migrate', '--target', sys.argv[1]])
'''
    result = subprocess.run([sys.executable, '-c', code, str(tmp_path / 'job.toml')],
                            capture_output=True, check=False, timeout=30)
    assert result.returncode == 99, result.stderr
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--target', str(tmp_path / 'job.toml'), '--dry-run']) == 2
    assert contents(tmp_path) == before
    assert _dispatch(['migrate', '--target', str(tmp_path / 'job.toml')]) == 2
    assert not list(tmp_path.rglob('*' + MIGRATION_GUARD_SUFFIX))
    assert _dispatch(['migrate', '--target', str(tmp_path / 'job.toml')]) == 0


def test_external_edit_after_interruption_is_never_overwritten(tmp_path):
    restore(tmp_path)
    files = FileOperations()
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    copy = files.copy_file

    def interrupt(source, destination):
        copy(source, destination)
        if destination == str(tmp_path / 'job.toml'):
            raise RunInterrupted('SIGINT', forced=True)
    files.copy_file = interrupt
    with pytest.raises(RunInterrupted):
        apply_migration(plan.state, dict(plan.texts), str(tmp_path), files, RecordingLogger())
    external = '# External edit\n'
    FileOperations().write_text_atomic(str(tmp_path / 'job.toml'), external)
    with pytest.raises(ProgressError, match='intervention'):
        recover_migrations(str(tmp_path), FileOperations(), RecordingLogger())
    assert (tmp_path / 'job.toml').read_text(encoding='utf-8') == external
    assert list(tmp_path.rglob('*' + MIGRATION_GUARD_SUFFIX))


def test_soft_stop_completes_restoration(tmp_path):
    restore(tmp_path)
    files = FileOperations()
    before = load_review_snapshot(str(tmp_path / 'result'), files)
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    original = files.copy_file
    stop = False

    def copy(source, destination):
        nonlocal stop
        original(source, destination)
        if destination == str(tmp_path / 'job.toml'):
            stop = True

    def checkpoint():
        if stop:
            raise RunInterrupted('SIGINT')

    files.copy_file = copy
    with pytest.raises(RunInterrupted):
        apply_migration(plan.state, dict(plan.texts), str(tmp_path), files, RecordingLogger(), checkpoint)
    assert load_review_snapshot(str(tmp_path / 'result'), FileOperations()) == before
    assert not list(tmp_path.rglob('*' + MIGRATION_GUARD_SUFFIX))


@pytest.mark.parametrize('point', ['snapshot', 'sql'])
def test_sqlite_preparation_failure_never_changes_original_state(tmp_path, point):
    restore(tmp_path)
    files = FileOperations()
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    before = load_review_snapshot(str(tmp_path / 'result'), files)
    original_open = files.open_sqlite
    original_write = files.write_binary_atomic
    fired = False

    class BrokenConnection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def execute(self, sql, *args):
            nonlocal fired
            if sql.startswith('UPDATE leaf'):
                fired = True
                raise sqlite3.OperationalError('injected SQL failure')
            return self.connection.execute(sql, *args)

    def open_sqlite(path, *, readonly=False):
        connection = original_open(path, readonly=readonly)
        return BrokenConnection(connection) if point == 'sql' and path.endswith('.prepared') else connection

    def binary(path, writer):
        nonlocal fired
        if point == 'snapshot' and writer.__name__ == 'capture':
            fired = True
            raise OSError('injected snapshot failure')
        original_write(path, writer)

    files.open_sqlite, files.write_binary_atomic = open_sqlite, binary
    with pytest.raises((OSError, sqlite3.Error)):
        apply_migration(plan.state, dict(plan.texts), str(tmp_path), files, RecordingLogger())
    assert fired
    assert load_review_snapshot(str(tmp_path / 'result'), FileOperations()) == before
    assert not list(tmp_path.rglob('*' + MIGRATION_GUARD_SUFFIX))


def test_failed_restoration_is_retried_from_its_retained_journal(tmp_path):
    restore(tmp_path)
    files = FileOperations()
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    before = load_review_snapshot(str(tmp_path / 'result'), files)
    original = files.copy_file

    def copy(source, destination):
        if destination == str(tmp_path / 'job.toml'):
            raise OSError('replacement failed')
        if source.endswith('.original') and destination == str(tmp_path / 'conductor.toml'):
            raise OSError('restoration failed')
        original(source, destination)

    files.copy_file = copy
    with pytest.raises(ProgressError, match='intervention'):
        apply_migration(plan.state, dict(plan.texts), str(tmp_path), files, RecordingLogger())
    assert list(tmp_path.rglob('*' + MIGRATION_GUARD_SUFFIX))
    assert recover_migrations(str(tmp_path), FileOperations(), RecordingLogger())
    assert load_review_snapshot(str(tmp_path / 'result'), FileOperations()) == before


def test_existing_strict_profile_is_not_overwritten(tmp_path, monkeypatch):
    restore(tmp_path)
    FileOperations().write_text_atomic(str(tmp_path / 'llm.strict.toml'), '# Owned elsewhere\n')
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--target', str(tmp_path / 'job.toml')]) == 2
    assert contents(tmp_path) == before


def test_manifest_copies_an_external_default_profile_without_path_escape(tmp_path):
    restore(tmp_path, 'strict')
    nested = tmp_path / 'project'
    nested.mkdir()
    files = FileOperations()
    files.copy_file(str(tmp_path / 'job.toml'), str(nested / 'job.toml'))
    files.copy_file(str(tmp_path / 'one.json'), str(nested / 'one.json'))
    plan = planner(tmp_path).plan((str(nested / 'job.toml'),))
    assert plan.state.compatible, plan.state.issues
    apply_migration(plan.state, dict(plan.texts), str(tmp_path), files, RecordingLogger())
    import tomllib
    manifest = tomllib.loads((nested / 'job.toml').read_text(encoding='utf-8'))
    path = nested / manifest['targets'][0]['llm_config']
    assert path.is_file() and path.parent == nested


def test_one_missing_selected_work_blocks_another_compatible_work(tmp_path, monkeypatch):
    first, second = tmp_path / 'first', tmp_path / 'second'
    restore(first)
    restore(second)
    (second / 'one.json').unlink()
    monkeypatch.setenv('LLMC_CONFIG', str(first / 'conductor.toml'))
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--target', str(first / 'job.toml'), '--target', str(second / 'job.toml')]) == 2
    assert contents(tmp_path) == before


def test_configuration_only_preview_and_conversion_are_explicit(tmp_path, monkeypatch, caplog):
    restore(tmp_path)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--dry-run']) == 0
    assert contents(tmp_path) == before
    assert 'configuration-only' in caplog.text
    assert _dispatch(['migrate']) == 0
    assert (tmp_path / 'result' / 'progress.sqlite').read_bytes() == before['result/progress.sqlite']


def test_ambiguous_unversioned_profile_requires_source_declaration(tmp_path, monkeypatch):
    restore(tmp_path)
    FileOperations().write_text_atomic(str(tmp_path / 'llm.toml'), '')
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--dry-run']) == 2
    assert contents(tmp_path) == before
    assert _dispatch(['migrate', '--source-version', '1.1.4']) == 0
    import tomllib
    current = tomllib.loads((tmp_path / 'llm.toml').read_text(encoding='utf-8'))
    assert current['translation']['sampling']['ollama']['temperature'] == 0.8
    assert current['translation']['sampling']['ollama']['omit_parameters'] == []


def test_current_transport_tables_without_user_prompt_remain_current(tmp_path, monkeypatch):
    restore(tmp_path)
    import tomllib

    from llm_conductor.cli.migrate import render_document
    old = tomllib.loads((tmp_path / 'llm.toml').read_text(encoding='utf-8'))
    current = convert_legacy_profile(old)['style']
    for operation in ('translation', 'verification'):
        current[operation]['prompts'].pop('user')
    FileOperations().write_text_atomic(str(tmp_path / 'llm.toml'), render_document(current))
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    assert _dispatch(['migrate']) == 0
    assert contents(tmp_path) == before


def test_full_key_uses_the_assemblers_actual_resource_key_decision(tmp_path):
    restore(tmp_path, 'complex')
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    file = plan.state.selection.works[0].files[0]
    profile = file.profiles[0]
    runtime = dict(profile.old['translation'])
    path = KeyPath(('speaker_m', 'line'))
    value = file.source['speaker_m']['line']
    request = assemble_leaf_request(value=value, path=path, is_verification=False, original_data=None,
        glossary=file.glossary, runtime_config=runtime, rules=runtime['processing'],
        context_analyzer=LinguisticContext(profile.config, file.context),
        cache_manager=profile.config.cache_manager, config=profile.config)
    expected = next(row.cache_key for row in load_review_snapshot(str(tmp_path / 'result'), FileOperations()).leaves
                    if row.stage == 'translated')
    # Marker origin may be a hint or glossary; the serializer receives an assembled request.
    runtime['prompt'] = runtime['prompt'].replace('{RESOURCE_KEY}', '')
    assert legacy_key(runtime, request, value, 'translation', 'style', path) == expected


def test_shared_cache_revocations_are_resolved_before_any_work_is_copied(tmp_path):
    first, second = tmp_path / 'first', tmp_path / 'second'
    restore(first)
    restore(second)
    first_plan = planner(first).plan((str(first / 'job.toml'),))
    key = next(row.before.cache_key for row in first_plan.state.databases[0].leaves
               if row.stage == 'translated')
    with closing(sqlite3.connect(second / 'result' / 'progress.sqlite')) as db, db:
        db.execute('INSERT INTO cache_write VALUES (?,?,?,?,?,?)',
                   ('revoked-from-second-work', str(first / 'cache'), 'translation', key, 1, 1))
    second_plan = planner(second).plan((str(second / 'job.toml'),))
    work = replace(second_plan.state.selection.works[0], cache_dir=str(first / 'cache'))
    inputs = dict(first_plan.state.selection.inputs)
    inputs.update(second_plan.state.selection.inputs)
    selection = replace(first_plan.state.selection, works=(*first_plan.state.selection.works, work),
                        inputs=tuple(inputs.items()))
    plan = plan_state_migration(selection, FileOperations(), RecordingLogger())
    assert plan.compatible, plan.issues
    new_key = next(row.after.cache_key for row in plan.databases[0].leaves if row.before.cache_key == key)
    document = json.loads(next(cache.document for cache in plan.caches if cache.path == str(first / 'cache/translation_cache.json')))
    assert key not in document and new_key not in document


def test_manifest_selection_must_match_the_actual_migrated_requests(tmp_path, monkeypatch):
    restore(tmp_path, 'strict')
    path = tmp_path / 'job.toml'
    FileOperations().write_text_atomic(str(path), path.read_text(encoding='utf-8').replace('strict=true', 'strict=false'))
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    plan = planner(tmp_path).plan((str(path),))
    assert not plan.state.compatible
    assert _dispatch(['migrate', '--target', str(path)]) == 2
    assert contents(tmp_path) == before


def test_orphan_accepted_rows_are_not_silently_excluded_from_the_plan(tmp_path):
    restore(tmp_path)
    with closing(sqlite3.connect(tmp_path / 'result' / 'progress.sqlite')) as db, db:
        db.execute("INSERT INTO leaf SELECT 'orphan.json',stage,leaf_path,cache_key,value,revision,origin,"
                   'input_digest,fingerprints_json,input_kind FROM leaf LIMIT 1')
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    assert not plan.state.compatible
    assert any('dependencies' in issue for issue in plan.state.issues)


@pytest.mark.parametrize('artifact', ['result/progress.sqlite', 'cache/translation_cache.json'])
def test_another_coordinators_guard_blocks_even_a_current_noop(tmp_path, monkeypatch, artifact):
    restore(tmp_path)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    target = str(tmp_path / 'job.toml')
    assert _dispatch(['migrate', '--target', target]) == 0
    FileOperations().write_json_atomic(str(tmp_path / artifact) + MIGRATION_GUARD_SUFFIX, {'journal': 'foreign'})
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--target', target]) == 2
    assert contents(tmp_path) == before


def test_partial_upgrade_calls_models_only_for_truly_missing_work(tmp_path, monkeypatch):
    restore(tmp_path)
    files = FileOperations()
    snapshot = load_review_snapshot(str(tmp_path / 'result'), files)
    missing = [row for row in snapshot.leaves if json.loads(row.leaf_path) == ['nested', 0]]
    assert len(missing) == 2
    with closing(sqlite3.connect(tmp_path / 'result' / 'progress.sqlite')) as db, db:
        db.execute('DELETE FROM leaf WHERE leaf_path=?', (missing[0].leaf_path,))
    for row in missing:
        operation = 'translation' if row.stage == 'translated' else 'verification'
        path = str(tmp_path / 'cache' / f'{operation}_cache.json')
        document = files.read_json(path)
        document.pop(row.cache_key)
        files.write_json_atomic(path, document)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    target = str(tmp_path / 'job.toml')
    assert _dispatch(['migrate', '--target', target]) == 0
    with responses.RequestsMock() as http:
        http.add(responses.POST, 'http://migration.invalid/api/chat',
                 json={'message': {'content': 'Дополнение'}}, status=200)
        assert _dispatch(['run', '--target', target, '--continue']) == 0
        assert [json.loads(call.request.body)['model'] for call in http.calls] == ['fixture', 'fixture-editor']
    current = load_review_snapshot(str(tmp_path / 'result'), files)
    old_values = {(row.relative_path, row.stage, row.leaf_path): row.value
                  for row in snapshot.leaves if row not in missing}
    assert all(row.value == old_values[row.relative_path, row.stage, row.leaf_path]
               for row in current.leaves if json.loads(row.leaf_path) != ['nested', 0])


def test_array_verification_cache_uses_accepted_translation_without_translation_cache(tmp_path, monkeypatch, no_sleep):
    restore(tmp_path)
    files = FileOperations()
    snapshot = load_review_snapshot(str(tmp_path / 'result'), files)
    row = next(row for row in snapshot.leaves if row.stage == 'translated'
               and json.loads(row.leaf_path) == ['nested', 0])
    with closing(sqlite3.connect(tmp_path / 'result' / 'progress.sqlite')) as db, db:
        db.execute("DELETE FROM leaf WHERE stage='redacted' AND leaf_path=?", (row.leaf_path,))
    path = str(tmp_path / 'cache/translation_cache.json')
    data = files.read_json(path)
    data.pop(row.cache_key)
    files.write_json_atomic(path, data)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    target = str(tmp_path / 'job.toml')
    assert _dispatch(['migrate', '--target', target]) == 0
    with responses.RequestsMock() as http:
        assert _dispatch(['run', '--target', target, '--continue']) == 0
        assert len(http.calls) == 0


@pytest.mark.parametrize('operation', ['translation', 'verification'])
@pytest.mark.parametrize('present', [False, True])
@pytest.mark.parametrize('selected', [False, True])
@pytest.mark.parametrize('confirmed', [False, True])
def test_guarded_cleanup_never_reads_writes_or_retires_obligations(
        tmp_path, mocker, operation, present, selected, confirmed):
    files = restore(tmp_path)
    directory = tmp_path / 'cache'
    paths = [directory / f'{op}_cache.json' for op in ('translation', 'verification')]
    guarded = directory / f'{operation}_cache.json'
    if not present:
        guarded.unlink()
    files.write_json_atomic(str(guarded) + MIGRATION_GUARD_SUFFIX, {'journal': 'pending'})
    with closing(sqlite3.connect(tmp_path / 'result/progress.sqlite')) as db, db:
        db.execute('DELETE FROM cache_write')
        db.executemany('INSERT INTO cache_write VALUES (?,?,?,?,?,?)', [
            ('pending', str(directory), op, 'missing-key', int(confirmed), 1)
            for op in ('translation', 'verification')])
    before = {path: path.read_bytes() if path.exists() else None for path in paths}
    read = mocker.spy(cache_reconcile, 'safe_read_file')
    write = mocker.spy(files, 'write_json_atomic')
    store = ProgressStore.open_existing(str(tmp_path / 'result'), files, RecordingLogger())
    try:
        obligations = store.cache_obligations()
        if selected:
            with pytest.raises(ProgressError, match='Required cache cleanup failed'):
                reconcile_caches(store, files, RecordingLogger(), selected=str(directory))
        else:
            assert reconcile_caches(store, files, RecordingLogger()) == (os.path.normcase(str(directory.resolve())),)
        assert store.cache_obligations() == obligations
    finally:
        store.close()
    read.assert_not_called()
    write.assert_not_called()
    assert {path: path.read_bytes() if path.exists() else None for path in paths} == before


def test_another_work_defers_guarded_cleanup_until_cli_recovery(tmp_path, monkeypatch):
    first, second = tmp_path / 'first', tmp_path / 'second'
    files = restore(first)
    restore(second)
    second_plan = planner(second).plan((str(second / 'job.toml'),))
    apply_migration(second_plan.state, dict(second_plan.texts), str(second), FileOperations(), RecordingLogger())
    plan = planner(first).plan((str(first / 'job.toml'),))
    key = next(row.before.cache_key for row in plan.state.databases[0].leaves if row.stage == 'translated')
    cache = first / 'cache/translation_cache.json'
    with closing(sqlite3.connect(second / 'result/progress.sqlite')) as db, db:
        db.execute('INSERT INTO cache_write VALUES (?,?,?,?,?,?)',
                   ('other-work', str(cache.parent), 'translation', key, 1, 1))
    copy_file = files.copy_file

    def interrupt(source, destination):
        copy_file(source, destination)
        if destination == str(cache):
            raise RunInterrupted('SIGINT', forced=True)

    files.copy_file = interrupt
    with pytest.raises(RunInterrupted):
        apply_migration(plan.state, dict(plan.texts), str(first), files, RecordingLogger())
    before = cache.read_bytes()
    monkeypatch.setenv('LLMC_CONFIG', str(second / 'conductor.toml'))
    with responses.RequestsMock() as http:
        assert _dispatch(['run', '--target', str(second / 'job.toml'), '--continue']) == 0
        assert not http.calls
    assert cache.read_bytes() == before
    assert any(row.operation_id == 'other-work' for row in load_review_snapshot(
        str(second / 'result'), FileOperations()).cache_writes)
    monkeypatch.setenv('LLMC_CONFIG', str(first / 'conductor.toml'))
    assert _dispatch(['migrate', '--target', str(first / 'job.toml')]) == 2
    assert not list(first.rglob('*' + MIGRATION_GUARD_SUFFIX))
    monkeypatch.setenv('LLMC_CONFIG', str(second / 'conductor.toml'))
    with responses.RequestsMock() as http:
        assert _dispatch(['run', '--target', str(second / 'job.toml'), '--continue']) == 0
        assert not http.calls
    assert key not in FileOperations().read_json(str(cache))
    assert not any(row.operation_id == 'other-work' for row in load_review_snapshot(
        str(second / 'result'), FileOperations()).cache_writes)


def add_branch_cache(root, file, branch):
    files = FileOperations()
    profile = next(profile for profile in file.profiles if profile.branch == branch)
    targets = []
    for segments, original in [(['a'], 'Hello'), (['nested', 0], 'World')]:
        translated = f'{branch} translation: {original}'
        for operation, value, source in [('translation', original, None), ('verification', translated, original)]:
            old_key, request = _proof(file, profile, operation, value, source, segments)
            answer = translated if operation == 'translation' else f'{branch} verified: {original}'
            path = str(root / 'cache' / f'{operation}_cache.json')
            document = files.read_json(path)
            document[old_key] = {'cache_key_version': 5, 'timestamp': EVIDENCE['timestamp'], 'value': answer}
            files.write_json_atomic(path, document)
            targets.append((operation, request.cache_key, answer))
    return targets


@pytest.mark.parametrize('accepted_branch,cache_branch', [('style', 'strict'), ('strict', 'style')])
def test_each_branch_verification_cache_uses_its_own_translation(
        tmp_path, monkeypatch, accepted_branch, cache_branch):
    restore(tmp_path, accepted_branch)
    target = str(tmp_path / 'job.toml')
    plan = planner(tmp_path).plan((target,))
    expected = add_branch_cache(tmp_path, plan.state.selection.works[0].files[0], cache_branch)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    monkeypatch.setattr(time, 'time', lambda: EVIDENCE['timestamp'])
    assert _dispatch(['migrate', '--target', target]) == 0
    for operation, key, answer in expected:
        assert FileOperations().read_json(str(tmp_path / 'cache' / f'{operation}_cache.json'))[key]['value'] == answer
    profile = 'llm.strict.toml' if cache_branch == 'strict' else 'llm.toml'
    manifest = tmp_path / 'cache-branch.toml'
    FileOperations().write_text_atomic(str(manifest),
        f'cache2target=true\nllm_config="{profile}"\n[[targets]]\noriginal="one.json"\n')
    with responses.RequestsMock() as http:
        assert _dispatch(['run', '--target', str(manifest), '--dry-run', '--continue']) == 0
        assert _dispatch(['run', '--target', str(manifest), '--continue']) == 0
        assert not http.calls


def mixed_work(root, *, accepted=False):
    files = restore(root)
    legacy_profile = files.read_text_with_retry(str(root / 'llm.toml'))
    plan = planner(root).plan((str(root / 'job.toml'),))
    apply_migration(plan.state, dict(plan.texts), str(root), files, RecordingLogger())
    files.write_text_atomic(str(root / 'legacy.toml'), legacy_profile)
    files.copy_file(str(root / 'one.json'), str(root / 'two.json'))
    document = tomllib.loads(files.read_text_with_retry(str(root / 'job.toml')))
    document['targets'].append({'original': 'two.json', 'llm_config': 'legacy.toml'})
    files.write_text_atomic(str(root / 'job.toml'), render_document(document))
    if accepted:
        seed = root / 'legacy-seed'
        restore(seed)
        with closing(sqlite3.connect(root / 'result/progress.sqlite')) as db, db:
            db.execute('ATTACH DATABASE ? AS legacy', (str(seed / 'result/progress.sqlite'),))
            for table in ('file_stage', 'leaf'):
                rows = db.execute(f'SELECT * FROM legacy.{table} WHERE relative_path=?', ('one.json',)).fetchall()
                for row in rows:
                    db.execute(f'INSERT INTO {table} VALUES ({",".join("?" for _ in row)})', ('two.json', *row[1:]))
    return files


def fresh_verification_import(root, monkeypatch):
    monkeypatch.setenv('LLMC_CONFIG', str(root / 'conductor.toml'))
    package = root / 'fresh-review.json'
    assert _dispatch(['export', '--target', str(root / 'one.json'), '--result2target', '--package', str(package)]) == 0
    document = FileOperations().read_json(str(package))
    record = next(row for row in document['records'] if row['stage'] == 'redacted')
    record['answer'] = 'Fresh verification correction'
    FileOperations().write_json_atomic(str(package), document)
    assert _dispatch(['import', '--target', str(root / 'one.json'), '--result2target', '--package', str(package)]) == 0


@pytest.mark.parametrize('no_cache', [False, True])
def test_mixed_configuration_only_upgrade_preserves_current_database_and_undo(tmp_path, monkeypatch, no_cache):
    files = mixed_work(tmp_path)
    fresh_verification_import(tmp_path, monkeypatch)
    before = load_review_snapshot(str(tmp_path / 'result'), files)
    assert before.journal is not None
    database = (tmp_path / 'result/progress.sqlite').read_bytes()
    profile = (tmp_path / 'llm.toml').read_bytes()
    target = str(tmp_path / 'job.toml')
    options = ['--no-cache'] if no_cache else []
    unchanged = contents(tmp_path)
    assert _dispatch(['migrate', '--target', target, '--dry-run', *options]) == 0
    assert contents(tmp_path) == unchanged
    assert _dispatch(['migrate', '--target', target, *options]) == 0
    assert (tmp_path / 'result/progress.sqlite').read_bytes() == database
    assert (tmp_path / 'llm.toml').read_bytes() == profile
    assert load_review_snapshot(str(tmp_path / 'result'), files) == before
    after = contents(tmp_path)
    assert _dispatch(['migrate', '--target', target, *options]) == 0
    assert contents(tmp_path) == after
    assert _dispatch(['undo-import', '--target', target, '--no-cache']) == 0
    if not no_cache:
        with responses.RequestsMock() as http:
            assert _dispatch(['run', '--target', target, '--dry-run', '--continue']) == 0
            assert _dispatch(['run', '--target', target, '--continue']) == 0
            assert not http.calls


@pytest.mark.parametrize('no_cache', [False, True])
def test_mixed_accepted_upgrade_changes_only_legacy_rows(tmp_path, monkeypatch, no_cache):
    files = mixed_work(tmp_path, accepted=True)
    before = load_review_snapshot(str(tmp_path / 'result'), files)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    target = str(tmp_path / 'job.toml')
    options = ['--no-cache'] if no_cache else []
    original = contents(tmp_path)
    assert _dispatch(['migrate', '--target', target, '--dry-run', *options]) == 0
    assert contents(tmp_path) == original
    assert _dispatch(['migrate', '--target', target, *options]) == 0
    after = load_review_snapshot(str(tmp_path / 'result'), files)
    assert tuple(row for row in after.leaves if row.relative_path == 'one.json') == tuple(
        row for row in before.leaves if row.relative_path == 'one.json')
    assert all(after.headers[key] == value for key, value in before.headers.items() if key[0] == 'one.json')
    assert all(after.generations[key] == value for key, value in before.generations.items() if key[0] == 'one.json')
    legacy = {row.stage + row.leaf_path: row for row in before.leaves if row.relative_path == 'two.json'}
    for row in (row for row in after.leaves if row.relative_path == 'two.json'):
        prior = legacy[row.stage + row.leaf_path]
        assert row.cache_key != prior.cache_key and row.revision > prior.revision
        assert (row.value, row.origin, row.input_kind) == (prior.value, prior.origin, prior.input_kind)
    assert after.cache_writes == before.cache_writes
    unchanged = contents(tmp_path)
    assert _dispatch(['migrate', '--target', target, *options]) == 0
    assert contents(tmp_path) == unchanged
    with responses.RequestsMock() as http:
        assert _dispatch(['run', '--target', target, '--dry-run', '--continue', *options]) == 0
        assert _dispatch(['run', '--target', target, '--continue', *options]) == 0
        assert not http.calls


@pytest.mark.parametrize('cache_enabled', [False, True])
def test_mixed_current_legacy_answer_conflicts_block_all_writes(tmp_path, monkeypatch, cache_enabled):
    files = mixed_work(tmp_path, accepted=True)
    with closing(sqlite3.connect(tmp_path / 'result/progress.sqlite')) as db, db:
        db.execute("UPDATE leaf SET value='Conflicting legacy answer' WHERE relative_path='two.json' AND stage='translated'")
        db.execute("DELETE FROM leaf WHERE relative_path='two.json' AND stage='redacted'")
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    target = str(tmp_path / 'job.toml')
    original = contents(tmp_path)
    options = [] if cache_enabled else ['--no-cache']
    plan = planner(tmp_path, files).plan((target,), no_cache=not cache_enabled)
    assert not plan.state.compatible and any('conflict' in issue for issue in plan.state.issues)
    assert _dispatch(['migrate', '--target', target, *options]) == 2
    assert contents(tmp_path) == original


def test_mixed_sql_conversion_resets_undo_but_keeps_cache_obligations(tmp_path, monkeypatch):
    files = mixed_work(tmp_path, accepted=True)
    fresh_verification_import(tmp_path, monkeypatch)
    before = load_review_snapshot(str(tmp_path / 'result'), files)
    assert before.journal is not None
    edited = next(row for row in before.leaves if row.origin == 'import' and row.stage == 'redacted'
                  and row.relative_path == 'one.json')
    # Keep both accepted source groups compatible with the new correction.
    with closing(sqlite3.connect(tmp_path / 'result/progress.sqlite')) as db, db:
        db.execute("UPDATE leaf SET value=? WHERE relative_path='two.json' AND stage=? AND cache_key="
                   "(SELECT cache_key FROM leaf WHERE relative_path='two.json' AND stage=? AND leaf_path=?)",
                   (edited.value, edited.stage, edited.stage, edited.leaf_path))
    before = load_review_snapshot(str(tmp_path / 'result'), files)
    plan = planner(tmp_path, files).plan((str(tmp_path / 'job.toml'),), no_cache=True)
    assert plan.state.compatible, plan.state.issues
    assert plan.state.databases[0].reset_undo
    assert any('undo will reset' in warning for warning in plan.state.warnings)
    prepared = apply_migration(plan.state, dict(plan.texts), str(tmp_path), files, RecordingLogger())
    after = load_review_snapshot(str(tmp_path / 'result'), files)
    assert after.journal is None and after.cache_writes == before.cache_writes
    assert tuple(row for row in after.leaves if row.relative_path == 'one.json') == tuple(
        row for row in before.leaves if row.relative_path == 'one.json')
    original = next(item.backup for item in prepared.artifacts if item.path.endswith('progress.sqlite'))
    with closing(files.open_sqlite(original, readonly=True)) as db:
        retained = json.loads(db.execute('SELECT document FROM review_journal').fetchone()[0])
    assert retained['operation_id'] == before.journal.operation_id
