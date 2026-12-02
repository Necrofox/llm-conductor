"""Import preview, strict restoration, and cache recovery across commands."""
import sqlite3
from contextlib import closing

import pytest

from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    CACHE_REVIEW_OPERATION,
    EXIT_SUCCESS,
    EXIT_TARGET_LOCKED,
    EXIT_USAGE_ERROR,
)
from llm_conductor.core.io import FileOperations
from llm_conductor.core.locking import FileLock
from llm_conductor.core.progress import ProgressStore, load_review_snapshot
from llm_conductor.exceptions import FileOperationError, RunInterrupted
from tests.support import RecordingLogger


def prepare(workspace, run_main, *, stage='all'):
    workspace.write_json('pair.json', {'a': 'Hello', 'b': 'Hello', 'c': 'Other'})
    assert run_main('run', '--target', 'pair.json', '--stage', stage, '--no-cache') == 0
    assert run_main('export', '--target', 'pair.json', '--package', 'review.json') == 0
    package = workspace.read_json('review.json')
    next(r for r in package['records'] if r['stage'] == 'translated' and r['leaf_path'] == ['a'])['answer'] = 'FIXED'
    workspace.write_json('review.json', package)
    return workspace.root / 'result/pair.json'


def apply(run_main):
    return run_main('import', '--target', 'pair.json', '--package', 'review.json')


def snapshot(root):
    return load_review_snapshot(str(root), FileOperations())


def test_preview_is_readonly_and_reports_propagation(workspace, model, run_main, capsys):
    root = prepare(workspace, run_main)
    files = {p: p.read_bytes() for p in workspace.root.rglob('*') if p.is_file()}
    model.requests.clear()
    with FileLock(str(root / CACHE_LOCK_FILENAME), create=True):
        # Snapshot is available even while another command holds the work lock.
        assert run_main('import', '--target', 'pair.json', '--package', 'review.json', '--dry-run', '--details') == 0
    output = capsys.readouterr().out
    assert '2 answer update(s)' in output and '2 verification reset(s)' in output
    assert 'leaf ["b"]' in output
    assert {p: p.read_bytes() for p in workspace.root.rglob('*') if p.is_file()} == files
    assert not model.requests
    assert apply(run_main) == 0
    assert len(snapshot(root).journal.before) == 4


def test_undo_restores_values_provenance_and_new_revisions(workspace, model, run_main):
    root = prepare(workspace, run_main)
    before = snapshot(root)
    assert apply(run_main) == 0
    imported = {(r.stage, r.leaf_path): r.revision for r in snapshot(root).leaves}
    database = (root / 'progress.sqlite').read_bytes()
    assert run_main('undo-import', '--target', 'pair.json', '--dry-run', '--details') == 0
    assert (root / 'progress.sqlite').read_bytes() == database
    assert run_main('undo-import', '--target', 'pair.json', '--no-cache') == 0
    after = snapshot(root)
    assert after.journal is None
    for old in before.leaves:
        new = next(r for r in after.leaves if (r.stage, r.leaf_path) == (old.stage, old.leaf_path))
        assert (new.value, new.origin, new.cache_key, new.input_kind) == (
            old.value, old.origin, old.cache_key, old.input_kind)
        if old.leaf_path in ('["a"]', '["b"]'):
            assert new.revision > max(old.revision, imported.get((old.stage, old.leaf_path), 0))
        else:
            assert new == old
    assert apply(run_main) == EXIT_USAGE_ERROR
    assert run_main('undo-import', '--target', 'pair.json') == EXIT_USAGE_ERROR


@pytest.mark.parametrize('missing', ['pair.json', 'llm.toml'])
def test_undo_does_not_require_external_inputs(workspace, model, run_main, missing):
    root = prepare(workspace, run_main)
    assert apply(run_main) == 0
    (workspace.root / missing).unlink()
    model.requests.clear()
    assert run_main('undo-import', '--target', 'pair.json', '--dry-run') == 0
    assert run_main('undo-import', '--target', 'pair.json') == 0
    assert snapshot(root).journal is None
    assert not model.requests


@pytest.mark.parametrize('change', ['answer', 'new_leaf', 'verification', 'fresh'])
def test_undo_conflict_preserves_database_and_journal(workspace, model, run_main, change):
    root = prepare(workspace, run_main)
    assert apply(run_main) == 0
    db = root / 'progress.sqlite'
    with closing(sqlite3.connect(db)) as connection, connection:
        if change == 'answer':
            connection.execute("UPDATE leaf SET value='NEW' WHERE stage='translated' AND leaf_path='[\"a\"]'")
        elif change == 'new_leaf':
            connection.execute("INSERT INTO leaf SELECT relative_path,stage,'[\"new\"]',cache_key,value,"
                               "revision,origin,input_digest,fingerprints_json,input_kind FROM leaf "
                               "WHERE stage='translated' AND leaf_path='[\"a\"]'")
        elif change == 'verification':
            connection.execute("INSERT INTO leaf VALUES ('pair.json','redacted','[\"a\"]',"
                               "'new-key','NEW',1,'model',NULL,NULL,'accepted_translation')")
        else:
            connection.execute("UPDATE stage_generation SET generation=generation+1 WHERE stage='translated'")
    before = db.read_bytes()
    for flags in (('--dry-run',), ()):
        assert run_main('undo-import', '--target', 'pair.json', *flags) == EXIT_USAGE_ERROR
        assert db.read_bytes() == before
    assert snapshot(root).journal is not None


def test_independent_progress_and_unchanged_resume_allow_undo(workspace, model, run_main):
    root = prepare(workspace, run_main, stage='translate')
    assert apply(run_main) == 0
    with closing(sqlite3.connect(root / 'progress.sqlite')) as connection, connection:
        connection.execute("UPDATE leaf SET value='INDEPENDENT' WHERE leaf_path='[\"c\"]'")
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue', '--no-cache') == 0
    assert run_main('undo-import', '--target', 'pair.json') == 0
    assert next(r.value for r in snapshot(root).leaves if r.leaf_path == '["c"]') == 'INDEPENDENT'


def test_noop_and_failed_import_retain_previous_undo(workspace, model, run_main):
    root = prepare(workspace, run_main)
    assert apply(run_main) == 0
    operation = snapshot(root).journal.operation_id
    assert apply(run_main) == EXIT_USAGE_ERROR
    workspace.write_json('review.json', {'schema_version': 1, 'kind': 'llm-conductor.review', 'records': []})
    assert apply(run_main) == 0
    assert snapshot(root).journal.operation_id == operation


def test_second_import_replaces_only_undo_journal(workspace, model, run_main):
    root = prepare(workspace, run_main, stage='translate')
    assert apply(run_main) == 0
    assert run_main('export', '--target', 'pair.json', '--package', 'review.json') == 0
    package = workspace.read_json('review.json')
    package['records'][0]['answer'] = 'SECOND'
    workspace.write_json('review.json', package)
    assert apply(run_main) == 0
    assert run_main('undo-import', '--target', 'pair.json') == 0
    assert {r.value for r in snapshot(root).leaves if r.leaf_path in ('["a"]', '["b"]')} == {'FIXED'}


def test_undo_cleans_written_cache_after_cache_dir_change(workspace, model, run_main):
    root = prepare(workspace, run_main, stage='translate')
    assert apply(run_main) == 0
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    cached = workspace.read_json('cache/translation_cache.json')
    affected = {key for key, entry in cached.items() if entry['value'] == 'FIXED'}
    assert affected and all(cached[key].get(CACHE_REVIEW_OPERATION) for key in affected)
    workspace.write_configs(cache__dir='./other-cache')
    assert run_main('undo-import', '--target', 'pair.json') == 0
    remaining = workspace.read_json('cache/translation_cache.json')
    assert not affected & remaining.keys()
    assert set(remaining) == set(cached) - affected
    assert not (workspace.root / 'other-cache').exists()
    assert snapshot(root).journal is None


def test_disabled_and_locked_cache_cleanup_survives_until_run(workspace, model, run_main):
    root = prepare(workspace, run_main, stage='translate')
    assert apply(run_main) == 0
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    cached = (workspace.root / 'cache/translation_cache.json').read_bytes()
    with FileLock(str(workspace.root / 'cache' / CACHE_LOCK_FILENAME), create=True):
        assert run_main('undo-import', '--target', 'pair.json') == 0
    assert (workspace.root / 'cache/translation_cache.json').read_bytes() == cached
    store = ProgressStore.open_existing(str(root), FileOperations(), RecordingLogger())
    try:
        assert any(row.revoked for row in store.cache_obligations())
    finally:
        store.close()
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    assert all(entry['value'] != 'FIXED' for entry in workspace.read_json('cache/translation_cache.json').values())


def test_work_lock_blocks_undo_apply_but_not_preview(workspace, model, run_main):
    root = prepare(workspace, run_main)
    assert apply(run_main) == 0
    with FileLock(str(root / CACHE_LOCK_FILENAME), create=True):
        assert run_main('undo-import', '--target', 'pair.json', '--dry-run') == EXIT_SUCCESS
        assert run_main('undo-import', '--target', 'pair.json') == EXIT_TARGET_LOCKED


def test_multiple_invalid_edits_report_all_paths(workspace, model, run_main, capsys):
    root = prepare(workspace, run_main)
    package = workspace.read_json('review.json')
    for row in package['records']:
        if row['stage'] == 'translated':
            row['answer'] = 'INVALID'
            row['revision'] += 10
    workspace.write_json('review.json', package)
    before = (root / 'progress.sqlite').read_bytes()
    assert apply(run_main) == EXIT_USAGE_ERROR
    output = capsys.readouterr().out
    assert all(f'leaf ["{path}"]' in output for path in ('a', 'b', 'c'))
    assert before == (root / 'progress.sqlite').read_bytes()


def test_stale_translated_view_blocks_fresh_verify(workspace, model, run_main):
    prepare(workspace, run_main)
    assert apply(run_main) == 0
    model.requests.clear()
    assert run_main('run', '--target', 'pair.json', '--stage', 'verify', '--no-cache') != 0
    assert not model.model_calls


def test_frozen_verification_is_independent_and_survives_translation_import(workspace, model, run_main):
    workspace.write_json('pair.json', {'a': 'Hello'})
    workspace.write_text('job.toml', 'stage="translate"\n[[targets]]\noriginal="pair.json"\n')
    assert run_main('run', '--target', 'job.toml', '--no-cache') == 0
    workspace.write_json('draft.json', {'a': 'FROZEN'})
    workspace.write_text('job.toml', '[[targets]]\noriginal="pair.json"\ndraft="draft.json"\n')
    assert run_main('run', '--target', 'job.toml', '--no-cache') == 0
    root = workspace.root / 'result/job.toml'
    verified = next(r for r in snapshot(root).leaves if r.stage == 'redacted')
    assert verified.input_kind == 'frozen_draft'
    assert run_main('export', '--target', 'job.toml', '--package', 'review.json') == 0
    package = workspace.read_json('review.json')
    next(r for r in package['records'] if r['stage'] == 'translated')['answer'] = 'FIXED'
    workspace.write_json('review.json', package)
    assert run_main('import', '--target', 'job.toml', '--package', 'review.json') == 0
    assert next(r for r in snapshot(root).leaves if r.stage == 'redacted') == verified
    # Independently accepted frozen-draft progress does not enter the undo region.
    with closing(sqlite3.connect(root / 'progress.sqlite')) as connection, connection:
        connection.execute("UPDATE leaf SET value='NEW FROZEN' WHERE stage='redacted'")
    (workspace.root / 'draft.json').unlink()
    (workspace.root / 'pair.json').unlink()
    (workspace.root / 'llm.toml').unlink()
    assert run_main('undo-import', '--target', 'job.toml', '--dry-run') == 0
    assert run_main('undo-import', '--target', 'job.toml', '--no-cache') == 0
    assert next(r.value for r in snapshot(root).leaves if r.stage == 'redacted') == 'NEW FROZEN'


def test_undo_tracks_both_written_cache_directories(workspace, model, run_main):
    prepare(workspace, run_main, stage='translate')
    assert apply(run_main) == 0
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    workspace.write_configs(cache__dir='./cache-b')
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    assert run_main('undo-import', '--target', 'pair.json') == 0
    for directory in ('cache', 'cache-b'):
        assert all(r['value'] != 'FIXED' for r in workspace.read_json(f'{directory}/translation_cache.json').values())


def test_unavailable_historical_cache_does_not_block_another_cache(workspace, model, run_main):
    prepare(workspace, run_main, stage='translate')
    assert apply(run_main) == 0
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    (workspace.root / 'cache').rename(workspace.root / 'unavailable-cache')
    workspace.write_configs(cache__dir='./cache-b')
    assert run_main('undo-import', '--target', 'pair.json') == 0
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    (workspace.root / 'unavailable-cache').rename(workspace.root / 'cache')
    workspace.write_configs(cache__dir='./cache')
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    assert all(r['value'] != 'FIXED' for r in workspace.read_json('cache/translation_cache.json').values())


def test_no_cache_preserves_pending_cleanup(workspace, model, run_main):
    root = prepare(workspace, run_main, stage='translate')
    assert apply(run_main) == 0
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    before = (workspace.root / 'cache/translation_cache.json').read_bytes()
    assert run_main('undo-import', '--target', 'pair.json', '--no-cache') == 0
    assert (workspace.root / 'cache/translation_cache.json').read_bytes() == before
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue', '--no-cache') == 0
    store = ProgressStore.open_existing(str(root), FileOperations(), RecordingLogger())
    try:
        assert any(row.revoked for row in store.cache_obligations())
    finally:
        store.close()


@pytest.mark.parametrize('selected_root', [False, True])
def test_cache_in_work_root_uses_the_already_held_lock(workspace, model, run_main, selected_root):
    root = prepare(workspace, run_main, stage='translate')
    workspace.write_configs(cache__dir='./result/pair.json')
    assert apply(run_main) == EXIT_SUCCESS
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == EXIT_SUCCESS
    cache_path = 'result/pair.json/translation_cache.json'
    assert any(row['value'] == 'FIXED' for row in workspace.read_json(cache_path).values())
    assert run_main('undo-import', '--target', 'pair.json', '--no-cache') == EXIT_SUCCESS
    # The equivalent path also exercises canonical comparison of held directories.
    selected = './result/./pair.json' if selected_root else './new-cache'
    workspace.write_configs(cache__dir=selected)
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == EXIT_SUCCESS
    assert all(row['value'] != 'FIXED' for row in workspace.read_json(cache_path).values())
    assert snapshot(root).cache_writes == ()


def test_publication_clears_only_the_written_views(workspace, model, run_main):
    root = prepare(workspace, run_main)
    assert apply(run_main) == 0
    assert {stage for _, stage in snapshot(root).stale} == {'translated', 'redacted', 'final'}
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue', '--no-cache') == 0
    assert snapshot(root).stale == (('pair.json', 'redacted'),)


@pytest.mark.parametrize('operation', ['import', 'undo'])
def test_interrupt_after_commit_reports_applied_database(workspace, model, run_main, monkeypatch, capsys, operation):
    root = prepare(workspace, run_main, stage='translate')
    if operation == 'undo':
        assert apply(run_main) == 0
    name = 'apply_review' if operation == 'import' else 'undo_import'
    original = getattr(ProgressStore, name)

    def interrupt(self, *args):
        original(self, *args)
        raise RunInterrupted('SIGINT')
    monkeypatch.setattr(ProgressStore, name, interrupt)
    result = apply(run_main) if operation == 'import' else run_main('undo-import', '--target', 'pair.json')
    assert result == 130
    assert 'already committed' in capsys.readouterr().out
    assert (snapshot(root).journal is not None) == (operation == 'import')


def test_required_cleanup_failure_stops_run_before_leaf_processing(workspace, model, run_main, monkeypatch):
    prepare(workspace, run_main, stage='translate')
    assert apply(run_main) == 0
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == 0
    assert run_main('undo-import', '--target', 'pair.json', '--no-cache') == 0
    original = FileOperations.write_json_atomic

    def fail(self, path, *args, **kwargs):
        if str(path).endswith('translation_cache.json'):
            raise FileOperationError('injected cache failure')
        return original(self, path, *args, **kwargs)
    monkeypatch.setattr(FileOperations, 'write_json_atomic', fail)
    model.requests.clear()
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--continue') == EXIT_USAGE_ERROR
    assert not model.model_calls
