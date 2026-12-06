"""Resume JSON loading and the stage session on top of the progress database."""
import json
import os
from dataclasses import replace

import pytest

from llm_conductor.constants import RESUME_SCHEMA_VERSION
from llm_conductor.core import resume as resume_module
from llm_conductor.core.io import FileOperations
from llm_conductor.core.legacy_resume import (
    ResumeIndex,
    ResumeLeafEntry,
    load_resume_index,
    resume_index_to_dict,
)
from llm_conductor.core.progress import ProgressStore
from llm_conductor.core.resume import StageResumeSession
from llm_conductor.exceptions import FileOperationError
from tests.support import RecordingLogger


def _sample_index() -> ResumeIndex:
    return ResumeIndex(
        RESUME_SCHEMA_VERSION, 'translated', 'translation', 'fp', 'sample.json', {
            '["a"]': ResumeLeafEntry('key-a', 'first'),
            '["b"]': ResumeLeafEntry('key-b', 'second'),
        },
    )


def test_changed_key_version_requires_migration_without_changing_accepted_rows(tmp_path):
    store, seeded = _session(tmp_path, continue_mode=False, save_interval=0)
    try:
        seeded.note_accepted('["a"]', 'old-key', 'manual answer', input_text='one')
        assert seeded.commit()
        header = store.fetch_file_stage('sample.json', 'translated')
        store.complete_file_stage(replace(header, components_json='{"cache_key_version":"old"}'))
        before = store.fetch_leaves('sample.json', 'translated')
        with pytest.raises(FileOperationError, match='explicit.*migration'):
            StageResumeSession(
                store=store, source={'a': 'one'}, stage='translated', operation='translation',
                relative_path='sample.json', run_fingerprint='new', source_digest='digest',
                components_json='{"cache_key_version":"new"}', stage_path=str(tmp_path / 'stage.json'),
                file_ops=FileOperations(), logger=RecordingLogger(), continue_mode=True, save_interval=0,
            )
        assert store.fetch_leaves('sample.json', 'translated') == before
    finally:
        store.close()


def _session(tmp_path, *, continue_mode: bool, save_interval: int,
             fingerprint: str = 'fp', operation: str = 'translation') -> tuple:
    root = tmp_path / 'result'
    ops = FileOperations()
    logger = RecordingLogger()
    store = ProgressStore.open(str(root), ops, logger, continue_mode=continue_mode)
    session = StageResumeSession(
        store=store, source={'a': 'one', 'b': 'two'}, stage='translated',
        operation=operation, relative_path='sample.json', run_fingerprint=fingerprint,
        source_digest='digest', components_json=None,
        stage_path=str(tmp_path / 'stage.json'), file_ops=ops, logger=logger,
        continue_mode=continue_mode, save_interval=save_interval,
    )
    return store, session


@pytest.fixture
def session(tmp_path):
    root = tmp_path / 'result'
    ops = FileOperations()
    seeder = RecordingLogger()
    store = ProgressStore.open(str(root), ops, seeder, continue_mode=False)
    seeded = StageResumeSession(
        store=store, source={'a': 'one', 'b': 'two'}, stage='translated',
        operation='translation', relative_path='sample.json', run_fingerprint='fp',
        source_digest='digest', components_json=None,
        stage_path=str(tmp_path / 'seed.json'), file_ops=ops, logger=seeder,
        continue_mode=False, save_interval=0,
    )
    seeded.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    seeded.note_accepted('["b"]', 'key-b', 'second', input_text='two')
    assert seeded.commit()
    store.close()

    logger = RecordingLogger()
    store = ProgressStore.open(str(root), ops, logger, continue_mode=True)
    opened = StageResumeSession(
        store=store, source={'a': 'one', 'b': 'two'}, stage='translated',
        operation='translation', relative_path='sample.json', run_fingerprint='fp',
        source_digest='digest', components_json=None,
        stage_path=str(tmp_path / 'stage.json'), file_ops=ops, logger=logger,
        continue_mode=True, save_interval=2,
    )
    try:
        yield opened
    finally:
        store.close()


def test_missing_index_is_optional_but_invalid_json_is_not(tmp_path):
    path = tmp_path / 'index.json'
    logger = RecordingLogger()
    assert load_resume_index(str(path), FileOperations(), logger) is None
    assert not logger.records
    path.write_text('{', encoding='utf-8')
    with pytest.raises(FileOperationError, match='invalid JSON'):
        load_resume_index(str(path), FileOperations())


@pytest.mark.parametrize('name', ['index.json', 'index', 'index.data'])
def test_resume_index_is_json_regardless_of_target_extension(tmp_path, name):
    path = str(tmp_path / name)
    expected = _sample_index()
    FileOperations().write_json_atomic(path, resume_index_to_dict(expected))
    assert load_resume_index(path, FileOperations()) == expected


@pytest.mark.parametrize(('field', 'value'), [
    ('schema_version', 999), ('stage', ''), ('operation', None),
    ('run_fingerprint', ''), ('relative_path', None), ('leaves', []),
])
def test_invalid_index_header_is_refused(tmp_path, field, value):
    document = resume_index_to_dict(_sample_index())
    document[field] = value
    path = str(tmp_path / 'index.json')
    FileOperations().write_json_atomic(path, document)
    with pytest.raises(FileOperationError):
        load_resume_index(path, FileOperations())


@pytest.mark.parametrize('document', [None, [], 'not an object'])
def test_non_object_index_is_refused(tmp_path, document):
    path = tmp_path / 'index.json'
    path.write_text(json.dumps(document), encoding='utf-8')
    with pytest.raises(FileOperationError, match='not a JSON object'):
        load_resume_index(str(path), FileOperations())


def test_corrupt_leaf_entries_are_never_reused(tmp_path):
    document = resume_index_to_dict(_sample_index())
    document['leaves'] = {'["a"]': None, '["b"]': {'cache_key': 'key-b', 'value': 42}}
    path = str(tmp_path / 'index.json')
    FileOperations().write_json_atomic(path, document)
    with pytest.raises(FileOperationError, match='corrupt leaf'):
        load_resume_index(path, FileOperations())


def test_flush_retains_unvisited_prior_and_drops_mismatched_or_skipped_leaves(session):
    session.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    session.flush_for_shutdown()
    restored = session._store.fetch_leaves('sample.json', 'translated')
    assert set(restored) == {'["a"]', '["b"]'}
    assert session.file_ops.read_json(session.stage_path) == {'a': 'first', 'b': 'second'}
    assert session.lookup('["b"]', 'changed-key') is None
    session.discard_prior('["a"]')
    session.flush()
    assert set(session._store.fetch_leaves('sample.json', 'translated')) == {'["a"]'}


def test_discard_skipped_prior_candidate(session):
    session.discard_prior('["b"]')
    session.flush()
    assert set(session._store.fetch_leaves('sample.json', 'translated')) == {'["a"]'}


def test_unchanged_resume_hit_is_not_rewritten(session):
    before = session._store.commit_count
    session.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    session.note_accepted('["b"]', 'key-b', 'second', input_text='two')
    assert session.commit()
    assert session._store.commit_count == before
    session.discard_prior('["a"]')
    assert '["a"]' in session._store.fetch_leaves('sample.json', 'translated')


def test_lookup_without_continue_does_not_reuse_loaded_rows(session):
    session.continue_mode = False
    assert session.lookup('["a"]', 'key-a') is None


def test_continue_fingerprint_mismatch_keeps_the_rows(tmp_path):
    store, seeded = _session(tmp_path, continue_mode=False, save_interval=0)
    seeded.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    assert seeded.commit()
    store.close()

    root = tmp_path / 'result'
    ops = FileOperations()
    store = ProgressStore.open(str(root), ops, RecordingLogger(), continue_mode=True)
    try:
        with pytest.raises(FileOperationError, match='fingerprint does not match'):
            StageResumeSession(
                store=store, source={'a': 'one', 'b': 'two'}, stage='translated',
                operation='translation', relative_path='sample.json',
                run_fingerprint='other', source_digest='digest', components_json=None,
                stage_path=str(tmp_path / 'stage.json'), file_ops=ops,
                logger=RecordingLogger(), continue_mode=True, save_interval=0,
            )
        assert store.fetch_leaves('sample.json', 'translated')['["a"]'].value == 'first'
    finally:
        store.close()


@pytest.mark.parametrize('error', [FileOperationError('full'), OSError('unavailable')])
def test_periodic_flush_failure_keeps_accepted_values_for_later_retry(session, monkeypatch, error):
    original = session.commit

    def fail():
        raise error

    monkeypatch.setattr(session, 'commit', fail)
    session.note_accepted('["a"]', 'key-a', 'changed-a', input_text='one')
    session.note_accepted('["b"]', 'key-b', 'changed-b', input_text='two')
    assert session.logger.messages('WARNING')
    monkeypatch.setattr(session, 'commit', original)
    assert session.flush()
    leaves = session._store.fetch_leaves('sample.json', 'translated')
    assert leaves['["a"]'].value == 'changed-a'
    assert leaves['["b"]'].value == 'changed-b'


def test_final_commit_failure_does_not_write_the_stage_view(session, monkeypatch):
    def fail():
        raise FileOperationError('full')

    monkeypatch.setattr(session, 'commit', fail)
    session.note_accepted('["a"]', 'new-key', 'changed', input_text='one')
    with pytest.raises(FileOperationError):
        session.flush(stage_tree={'a': 'changed', 'b': 'two'})
    assert not os.path.exists(session.stage_path)


def test_shutdown_flush_error_is_logged(session, monkeypatch):
    def fail(*args, **kwargs):
        raise FileOperationError('full')

    monkeypatch.setattr(resume_module, 'safe_write_file', fail)
    session.flush_for_shutdown()
    assert session.logger.contains('Failed to flush stage resume during shutdown', 'WARNING')
