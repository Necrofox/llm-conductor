"""Offline CLI publication, accepted-state invariants and failure injection."""
import json
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
import requests
import responses

from llm_conductor.config import Config
from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    EXIT_CONFIG_ERROR,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    EXIT_TARGET_LOCKED,
    EXIT_USAGE_ERROR,
    PUBLICATION_REPORT_FILENAME,
)
from llm_conductor.core.cache import CacheManager
from llm_conductor.core.io import FileOperations
from llm_conductor.core.locking import FileLock
from llm_conductor.core.progress import ProgressStore
from llm_conductor.exceptions import FileDurabilityError, RunInterrupted
from tests.support import OLLAMA_URL, dump_toml
from tests.system.harness import base_docs
from tests.system.test_cli_subprocess import _run

PUBLISH = ('publish', '--target', 'sample.json')


def root(workspace, target='sample.json'):
    return workspace.root / 'result' / target


def report(workspace, target='sample.json'):
    return workspace.read_json(root(workspace, target) / PUBLICATION_REPORT_FILENAME)


def evidence(workspace):
    return {path: path.read_bytes() for path in workspace.root.rglob('*')
            if path.is_file() and (path.suffix == '.sqlite' or path.suffix == '.json')
            and path.name != PUBLICATION_REPORT_FILENAME and 'final' not in path.parts}


def forbid_generation(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Publication entered inference, cache IO or a writable progress connection')
    monkeypatch.setattr(requests.sessions.Session, 'request', forbidden)
    monkeypatch.setattr(Config, '__init__', forbidden)
    for name in ('get', 'set', 'load', 'save', 'bind_review'):
        monkeypatch.setattr(CacheManager, name, forbidden)
    for name in ('open', 'open_existing', 'mark_published', 'complete_file_stage'):
        monkeypatch.setattr(ProgressStore, name, forbidden)


@pytest.mark.parametrize('stage', ['all', 'translate', 'verify'])
def test_complete_without_any_generation_or_state_mutation(workspace, model, run_main, monkeypatch, stage):
    workspace.write_json('sample.json', {'a.b': ['Hello', '', '{0}', 7, None, False]})
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    before = evidence(workspace)
    requests_before = len(model.requests)
    forbid_generation(monkeypatch)
    assert run_main(*PUBLISH, '--stage', stage) == EXIT_SUCCESS
    expected = 'RU(Hello)' if stage == 'translate' else 'OK(RU(Hello))'
    assert workspace.read_json(workspace.result('final')) == {'a.b': [expected, '', '{0}', 7, None, False]}
    result = report(workspace)
    assert result['status'] == 'success' and result['complete']
    assert result['summary']['missing'] == 0
    assert result['summary']['fallback_original'] == 0
    assert result['files'][0]['written']
    assert evidence(workspace) == before
    assert len(model.requests) == requests_before


def test_incomplete_translation_and_verification_have_exact_fallbacks(workspace, model, run_main, monkeypatch):
    workspace.write_configs(resilience__max_consecutive_failures=0, resilience__fail_on_any_error=True)
    workspace.write_json('sample.json', {'yes': 'Good', 'no': 'Reject', 'blank': ''})
    model.reject_leaf_substrings = ('Reject',)
    assert run_main('run', '--target', 'sample.json') != EXIT_SUCCESS
    with closing(sqlite3.connect(root(workspace) / 'progress.sqlite')) as db, db:
        db.execute("DELETE FROM leaf WHERE stage='redacted'")
    before = evidence(workspace)
    forbid_generation(monkeypatch)
    assert run_main(*PUBLISH, '--details') == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final')) == {'yes': 'RU(Good)', 'no': 'Reject', 'blank': ''}
    result = report(workspace)
    assert not result['complete']
    assert result['summary']['missing'] == 3
    assert result['summary']['fallback_translation'] == 1
    assert result['summary']['fallback_original'] == 1
    assert result['files'][0]['stages']['redacted']['blocked'] == 1
    assert {(item['stage'], tuple(item['leaf_path'])) for item in result['files'][0]['issues']} == {
        ('translated', ('no',)), ('redacted', ('no',)), ('redacted', ('yes',)),
    }
    assert evidence(workspace) == before


def test_import_invalidation_and_undo_survive_publication(workspace, model, run_main):
    workspace.write_json('sample.json', {'a': 'Hello', 'b': 'Hello'})
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    assert run_main('export', '--target', 'sample.json', '--package', 'review.json') == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    record = next(row for row in package['records'] if row['stage'] == 'translated')
    record['answer'] = 'Исправлено'
    workspace.write_json('review.json', package)
    assert run_main('import', '--target', 'sample.json', '--package', 'review.json') == EXIT_SUCCESS
    before = evidence(workspace)
    calls = len(model.requests)
    assert run_main(*PUBLISH) == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final')) == {'a': 'Исправлено', 'b': 'Исправлено'}
    assert not report(workspace)['complete']
    assert evidence(workspace) == before
    assert len(model.requests) == calls
    assert run_main('undo-import', '--target', 'sample.json') == EXIT_SUCCESS
    assert run_main(*PUBLISH) == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final')) == {'a': 'OK(RU(Hello))', 'b': 'OK(RU(Hello))'}


def test_poisoned_or_missing_views_and_sidecar_are_not_authority(workspace, model, run_main):
    workspace.write_json('sample.json', {'x': 'Hello'})
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    for stage in ('translated', 'redacted', 'leaves', 'final'):
        workspace.write_text(str(workspace.result(stage)), 'not JSON')
    calls = len(model.requests)
    assert run_main(*PUBLISH, '--stage', 'verify') == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final')) == {'x': 'OK(RU(Hello))'}
    assert len(model.requests) == calls


@pytest.mark.parametrize('change', ['source', 'structure', 'profile', 'context', 'digest', 'key', 'path', 'provenance', 'answer_type'])
def test_incompatible_state_preserves_final(workspace, model, run_main, change):
    workspace.write_json('sample.json', {'x': 'Hello'})
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    before = (workspace.root / workspace.result('final')).read_bytes()
    if change == 'source':
        workspace.write_json('sample.json', {'x': 'Changed'})
    elif change == 'structure':
        workspace.write_json('sample.json', {'x': 'Hello', 'metadata': 7})
    elif change == 'profile':
        path = workspace.root / 'llm.toml'
        path.write_text(path.read_text(encoding='utf-8').replace('test-model', 'different-model'), encoding='utf-8')
    elif change == 'context':
        workspace.write_text('context.toml', '[[leaves]]\npath=\'["x"]\'\nslot="test"\ntext="New hint"\n')
    else:
        column, value = {'digest': ('input_digest', 'wrong'), 'key': ('cache_key', 'wrong'),
                         'path': ('leaf_path', '["absent"]'), 'provenance': ('input_kind', 'frozen_draft'),
                         'answer_type': ('value', b'not a string')}[change]
        with closing(sqlite3.connect(root(workspace) / 'progress.sqlite')) as db, db:
            db.execute(f"UPDATE leaf SET {column}=? WHERE stage='redacted'", (value,))
    calls = len(model.requests)
    assert run_main(*PUBLISH) == EXIT_USAGE_ERROR
    assert (workspace.root / workspace.result('final')).read_bytes() == before
    assert len(model.requests) == calls


def test_absent_empty_and_corrupt_progress(workspace, run_main):
    assert run_main(*PUBLISH) == EXIT_USAGE_ERROR
    directory = root(workspace)
    directory.mkdir(parents=True)
    store = ProgressStore.open(str(directory), FileOperations(), None, continue_mode=False)
    store.close()
    assert run_main(*PUBLISH) == EXIT_SUCCESS
    assert not report(workspace)['complete']
    assert workspace.read_json(workspace.result('final')) == workspace.read_json('sample.json')
    before = (workspace.root / workspace.result('final')).read_bytes()
    (directory / 'progress.sqlite').write_bytes(b'corrupt')
    assert run_main(*PUBLISH) == EXIT_USAGE_ERROR
    assert (workspace.root / workspace.result('final')).read_bytes() == before


@pytest.mark.parametrize('stage', ['translated', 'redacted'])
def test_orphaned_answers_fail_before_replacing_publication(workspace, model, run_main, monkeypatch, stage):
    workspace.write_json('sample.json', {'x': 'Hello'})
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    assert run_main(*PUBLISH) == EXIT_SUCCESS
    with closing(sqlite3.connect(root(workspace) / 'progress.sqlite')) as db, db:
        db.execute('DELETE FROM file_stage WHERE stage=?', (stage,))
        assert db.execute('PRAGMA foreign_key_check').fetchall()
    before = {path: path.read_bytes() for path in workspace.root.rglob('*') if path.is_file()}
    forbid_generation(monkeypatch)
    assert run_main(*PUBLISH) == EXIT_USAGE_ERROR
    assert {path: path.read_bytes() for path in workspace.root.rglob('*') if path.is_file()} == before


def test_depth_limit_preserves_deep_input_without_generation(workspace, run_main, monkeypatch):
    source = 'Hello'
    for _ in range(600):
        source = [source]
    workspace.write_json('sample.json', source)
    directory = root(workspace)
    directory.mkdir(parents=True)
    store = ProgressStore.open(str(directory), FileOperations(), None, continue_mode=False)
    store.close()
    before = evidence(workspace)
    forbid_generation(monkeypatch)
    assert run_main(*PUBLISH) == EXIT_SUCCESS
    final = workspace.root / workspace.result('final')
    assert json.dumps(json.loads(final.read_text(encoding='utf-8'))) == json.dumps(source)
    result = report(workspace)
    assert result['status'] == 'success' and result['complete']
    assert result['summary']['excluded_subtrees'] == 1
    assert result['summary']['missing'] == 0
    assert evidence(workspace) == before


@pytest.mark.parametrize('lock_target', ['target', 'root'])
def test_work_locks(workspace, model, run_main, lock_target):
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    path = workspace.root / 'sample.json' if lock_target == 'target' else root(workspace) / CACHE_LOCK_FILENAME
    with FileLock(str(path)):
        assert run_main(*PUBLISH) == EXIT_TARGET_LOCKED
    assert run_main(*PUBLISH) == EXIT_SUCCESS


@pytest.mark.parametrize('failure', ['first_report', 'final', 'last_report', 'interrupt'])
def test_write_failures_and_interrupt_never_report_success(workspace, model, run_main, monkeypatch, failure):
    workspace.write_json('sample.json', {'x': 'Hello'})
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    before = evidence(workspace)
    final = workspace.root / workspace.result('final')
    final.write_text('{"old": true}', encoding='utf-8')
    original = FileOperations.write_json_atomic
    calls = []

    def write(self, path, data, *args, **kwargs):
        calls.append(Path(path).name)
        if (failure == 'first_report' and len(calls) == 1
                or failure == 'last_report' and data.get('status') == 'success'
                or failure in ('final', 'interrupt') and Path(path) == final):
            if failure == 'interrupt':
                raise RunInterrupted('test')
            raise OSError('injected write failure')
        return original(self, path, data, *args, **kwargs)

    monkeypatch.setattr(FileOperations, 'write_json_atomic', write)
    assert run_main(*PUBLISH) == (EXIT_INTERRUPTED if failure == 'interrupt' else EXIT_USAGE_ERROR)
    assert evidence(workspace) == before
    if failure != 'last_report':
        assert json.loads(final.read_text(encoding='utf-8')) == {'old': True}
    if failure != 'first_report':
        result = report(workspace)
        assert result['status'] == 'error' and result['exit_code'] != 0
        assert result['summary']['files_written'] == int(failure == 'last_report')


def test_publish_openai_without_credentials_and_with_probes_enabled(workspace, run_main, monkeypatch):
    workspace.write_json('sample.json', {'x': 'Hello'})
    workspace.write_configs(translation__api__type='openai', translation__api__key='secret',
                            verification__api__type='openai', verification__api__key='secret',
                            preflight__check_availability=False)
    with responses.RequestsMock() as http:
        http.add(responses.POST, OLLAMA_URL, json={'choices': [{'message': {'content': 'Привет'}}]})
        assert run_main('run', '--target', 'sample.json', '--stage', 'translate') == EXIT_SUCCESS
    # Only credentials/preflight change, never request identity.
    path = workspace.root / 'llm.toml'
    path.write_text(path.read_text(encoding='utf-8').replace('secret', '').replace('check_availability = false',
                                                                                 'check_availability = true'), encoding='utf-8')
    forbid_generation(monkeypatch)
    assert run_main(*PUBLISH, '--stage', 'translate') == EXIT_SUCCESS
    assert report(workspace)['complete']
    assert run_main('check') == EXIT_CONFIG_ERROR


def test_mixed_manifest_and_draft_never_becomes_fallback(workspace, model, run_main):
    workspace.write_json('translated.json', {'x': 'Hello'})
    workspace.write_json('frozen.json', {'x': 'Other'})
    workspace.write_json('draft.json', {'x': 'Черновик'})
    workspace.write_text('job.toml', '[[targets]]\noriginal="translated.json"\nstage="translate"\n'
                         '[[targets]]\noriginal="frozen.json"\ndraft="draft.json"\n')
    assert run_main('run', '--target', 'job.toml') == EXIT_SUCCESS
    with closing(sqlite3.connect(root(workspace, 'job.toml') / 'progress.sqlite')) as db, db:
        db.execute("DELETE FROM leaf WHERE stage='redacted'")
    assert run_main('publish', '--target', 'job.toml') == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final', 'translated.json', 'job.toml')) == {'x': 'RU(Hello)'}
    assert workspace.read_json(workspace.result('final', 'frozen.json', 'job.toml')) == {'x': 'Other'}
    assert report(workspace, 'job.toml')['summary']['missing'] == 1
    assert run_main('publish', '--target', 'job.toml', '--stage', 'all') == EXIT_USAGE_ERROR


def test_subprocess_routing_and_help(workspace, model, run_main):
    assert run_main('run', '--target', 'sample.json', '--stage', 'translate') == EXIT_SUCCESS
    result = _run(workspace.root, *PUBLISH, '--stage', 'translate')
    assert result.returncode == EXIT_SUCCESS, result.stdout + result.stderr
    assert report(workspace)['complete']
    help_result = _run(workspace.root, 'publish', '--help')
    assert help_result.returncode == EXIT_SUCCESS and '--details' in help_result.stdout


@pytest.mark.parametrize('encoding', ['cp1251', 'cp1252'])
def test_redirected_details_keep_missing_paths_under_legacy_encoding(workspace, model, run_main, encoding):
    workspace.write_json('sample.json', {'missing界': 'Hello'})
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    with closing(sqlite3.connect(root(workspace) / 'progress.sqlite')) as db, db:
        db.execute("DELETE FROM leaf WHERE stage='redacted'")
        db.execute("DELETE FROM leaf WHERE stage='translated'")
    before = evidence(workspace)
    result = _run(workspace.root, *PUBLISH, '--details', io_encoding=encoding)
    assert result.returncode == EXIT_SUCCESS, result.stdout + result.stderr
    assert result.stderr == ''
    assert 'accepted_missing' in result.stdout and 'original' in result.stdout
    assert r'missing\u754c' in result.stdout
    assert workspace.read_json(workspace.result('final')) == {'missing界': 'Hello'}
    assert not report(workspace)['complete']
    assert evidence(workspace) == before


def test_output_alias_to_database_is_rejected(workspace, model, run_main):
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    final = workspace.root / workspace.result('final')
    final.unlink()
    os.link(root(workspace) / 'progress.sqlite', final)
    before = (root(workspace) / 'progress.sqlite').read_bytes()
    assert run_main(*PUBLISH) == EXIT_USAGE_ERROR
    assert (root(workspace) / 'progress.sqlite').read_bytes() == before


def test_redirected_final_directory_cannot_create_a_stage_view(workspace, model, run_main):
    workspace.write_json('sample.json', {'x': 'Hello'})
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    final = workspace.root / workspace.result('final')
    translated = workspace.root / workspace.result('translated')
    final.unlink()
    final.parent.rmdir()
    translated.unlink()
    try:
        final.parent.symlink_to(translated.parent, target_is_directory=True)
    except OSError as exc:
        if os.name != 'nt':
            pytest.skip(f'Directory symlinks are unavailable: {exc}')
        junction = subprocess.run(
            f'cmd.exe /d /v:off /c mklink /J "{final.parent}" "{translated.parent}"',
            capture_output=True, check=False,
        )
        if junction.returncode:
            pytest.skip(f'Directory junctions are unavailable: {junction.stderr!r}')
    assert run_main(*PUBLISH) == EXIT_USAGE_ERROR
    assert not translated.exists()


def test_missing_local_rows_are_not_filled_by_canonical_answers(workspace, model, run_main):
    workspace.write_json('sample.json', {'a': 'Hello', 'b': 'Hello'})
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    assert run_main('export', '--target', 'sample.json', '--package', 'review.json') == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    next(row for row in package['records'] if row['stage'] == 'redacted')['answer'] = 'Исправлено'
    workspace.write_json('review.json', package)
    assert run_main('import', '--target', 'sample.json', '--package', 'review.json') == EXIT_SUCCESS
    with closing(sqlite3.connect(root(workspace) / 'progress.sqlite')) as db, db:
        db.execute("DELETE FROM leaf WHERE stage='redacted' AND leaf_path='[\"a\"]'")
    assert run_main(*PUBLISH) == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final')) == {'a': 'RU(Hello)', 'b': 'Исправлено'}
    assert report(workspace)['summary']['missing'] == 1


def test_frozen_verification_survives_independent_translation_change(workspace, model, run_main):
    workspace.write_json('sample.json', {'x': 'Hello'})
    workspace.write_json('draft.json', {'x': 'Черновик'})
    workspace.write_text('job.toml', '[[targets]]\noriginal="sample.json"\n')
    assert run_main('run', '--target', 'job.toml') == EXIT_SUCCESS
    workspace.write_text('job.toml', '[[targets]]\noriginal="sample.json"\ndraft="draft.json"\n')
    assert run_main('run', '--target', 'job.toml') == EXIT_SUCCESS
    path = workspace.root / 'llm.toml'
    # The independent translation prompt may even be unconfigured.
    content = path.read_text(encoding='utf-8').replace('Translate the text: ', '<TARGET_LANGUAGE>')
    path.write_text(content, encoding='utf-8')
    calls = len(model.requests)
    assert run_main('publish', '--target', 'job.toml') == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final', 'sample.json', 'job.toml')) == {'x': 'OK(Черновик)'}
    assert report(workspace, 'job.toml')['complete']
    assert len(model.requests) == calls
    workspace.write_json('draft.json', {'x': 'Другой черновик'})
    assert run_main('publish', '--target', 'job.toml') == EXIT_USAGE_ERROR


def test_current_nesting_policy_rejects_saved_candidate_without_mutating_it(workspace, model, run_main):
    workspace.write_json('sample.json', {'x': '<b>Hello</b>'})
    assert run_main('run', '--target', 'sample.json', '--stage', 'translate') == EXIT_SUCCESS
    with closing(sqlite3.connect(root(workspace) / 'progress.sqlite')) as db, db:
        db.execute("UPDATE leaf SET value='<b>Broken' WHERE stage='translated'")
    workspace.write_configs(validation__check_tag_nesting=True)
    before = evidence(workspace)
    assert run_main(*PUBLISH, '--stage', 'translate') == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final')) == {'x': '<b>Hello</b>'}
    assert report(workspace)['files'][0]['issues'][0]['reason'] == 'saved_answer_unusable'
    assert evidence(workspace) == before


@pytest.mark.parametrize('bad_input', [None, {'wrong': 'Hello'}])
def test_invalid_inputs_are_errors(workspace, model, run_main, bad_input):
    assert run_main('run', '--target', 'sample.json') == EXIT_SUCCESS
    workspace.write_json('sample.json', bad_input)
    assert run_main(*PUBLISH) == EXIT_USAGE_ERROR


def test_entire_manifest_is_validated_before_writes_and_io_report_tracks_subset(workspace, model, run_main, monkeypatch):
    for name in ('one.json', 'two.json'):
        workspace.write_json(name, {'x': 'Hello'})
    workspace.write_text('job.toml', '[[targets]]\noriginal="one.json"\n[[targets]]\noriginal="two.json"\n')
    assert run_main('run', '--target', 'job.toml') == EXIT_SUCCESS
    first = workspace.root / workspace.result('final', 'one.json', 'job.toml')
    first.write_text('{"old": true}', encoding='utf-8')
    workspace.write_json('two.json', {'x': 'Changed'})
    assert run_main('publish', '--target', 'job.toml') == EXIT_USAGE_ERROR
    assert json.loads(first.read_text(encoding='utf-8')) == {'old': True}
    workspace.write_json('two.json', {'x': 'Hello'})
    original = FileOperations.write_json_atomic

    def write(self, path, data, *args, **kwargs):
        if Path(path).parent.name == 'final' and Path(path).name == 'two.json':
            raise OSError('second output failure')
        return original(self, path, data, *args, **kwargs)

    monkeypatch.setattr(FileOperations, 'write_json_atomic', write)
    assert run_main('publish', '--target', 'job.toml') == EXIT_USAGE_ERROR
    result = report(workspace, 'job.toml')
    assert result['status'] == 'error' and result['complete']
    assert result['summary']['files_written'] == 1
    assert [file['written'] for file in result['files']] == [True, False]


def test_readable_old_schema_is_not_upgraded_by_publish(workspace, model, run_main):
    workspace.write_json('sample.json', {'x': 'Hello'})
    assert run_main('run', '--target', 'sample.json', '--stage', 'translate') == EXIT_SUCCESS
    database = root(workspace) / 'progress.sqlite'
    with closing(sqlite3.connect(database)) as db, db:
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
            db.execute(f'DROP TRIGGER "{name}"')
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            if name not in {'meta', 'file_stage', 'leaf'}:
                db.execute(f'DROP TABLE "{name}"')
        db.execute('ALTER TABLE leaf DROP COLUMN input_kind')
        db.execute('PRAGMA user_version=1')
    before = database.read_bytes()
    assert run_main(*PUBLISH, '--stage', 'translate') == EXIT_SUCCESS
    assert report(workspace)['complete']
    assert database.read_bytes() == before


def test_root_string_and_empty_accepted_answer(workspace, model, run_main):
    workspace.write_json('sample.json', 'Hello')
    assert run_main('run', '--target', 'sample.json', '--stage', 'translate') == EXIT_SUCCESS
    with closing(sqlite3.connect(root(workspace) / 'progress.sqlite')) as db, db:
        db.execute("UPDATE leaf SET value='' WHERE stage='translated'")
    assert run_main(*PUBLISH, '--stage', 'translate') == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final')) == ''
    assert report(workspace)['complete']


def test_directory_sync_failure_records_replacement_but_fails(workspace, model, run_main, monkeypatch):
    workspace.write_json('sample.json', {'x': 'Hello'})
    assert run_main('run', '--target', 'sample.json', '--stage', 'translate') == EXIT_SUCCESS
    original = FileOperations.write_json_atomic

    def write(self, path, data, *args, **kwargs):
        assert kwargs['use_timeout'] is False
        original(self, path, data, *args, **kwargs)
        if Path(path).parent.name == 'final':
            raise FileDurabilityError('replacement completed; sync failed')

    monkeypatch.setattr(FileOperations, 'write_json_atomic', write)
    assert run_main(*PUBLISH, '--stage', 'translate') == EXIT_USAGE_ERROR
    result = report(workspace)
    assert result['status'] == 'error' and result['complete']
    assert result['summary']['files_written'] == 1 and result['files'][0]['written']


def test_manifest_uses_each_profiles_rules_and_requests(workspace, model, run_main):
    llm, _ = base_docs()
    llm['translation']['prompts']['user'] = 'Alternate Translate the text: '
    llm['processing'] = {'required_content_pattern': 'Other'}
    workspace.write_text('other.toml', dump_toml(llm))
    workspace.write_json('one.json', {'x': 'Hello'})
    workspace.write_json('two.json', {'x': 'Hello', 'y': 'Other'})
    workspace.write_text('job.toml', '[[targets]]\noriginal="one.json"\nstage="translate"\n'
                         '[[targets]]\noriginal="two.json"\nllm_config="other.toml"\nstage="translate"\n')
    assert run_main('run', '--target', 'job.toml') == EXIT_SUCCESS
    calls = len(model.requests)
    assert run_main('publish', '--target', 'job.toml') == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final', 'two.json', 'job.toml')) == {'x': 'Hello', 'y': 'RU(Other)'}
    assert report(workspace, 'job.toml')['summary']['accepted_translation'] == 2
    assert len(model.requests) == calls
