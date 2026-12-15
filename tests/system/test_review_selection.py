"""Exercise review subsets and import previews through the offline CLI."""
import json
import sqlite3
from contextlib import closing

import pytest

from llm_conductor.cli.work_inputs import WorkInputs
from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    EXIT_CONFIG_ERROR,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    REVIEW_KIND,
    REVIEW_PREVIEW_KIND,
    REVIEW_PREVIEW_SCHEMA_VERSION,
    REVIEW_SCHEMA_VERSION,
)
from llm_conductor.core import io
from llm_conductor.core.io import FileOperations
from llm_conductor.core.locking import FileLock
from llm_conductor.core.progress import load_review_snapshot
from llm_conductor.exceptions import TimeoutError
from tests.system.test_cli_subprocess import _run

EXPORT = ('export', '--target', 'job.toml', '--package', 'review.json')
IMPORT = ('import', '--target', 'job.toml', '--package', 'review.json')
FIRST = 'one/strings.json'
SECOND = 'two/strings.json'
FROZEN = 'frozen.json'
EMPTY = 'empty.json'


@pytest.fixture
def work(workspace, model, run_main):
    workspace.write_json(FIRST, {'строка': ['Hello', 'Hello', 'Other']})
    workspace.write_json(SECOND, {'t': 'Hello'})
    workspace.write_json(FROZEN, {'t': 'Hello'})
    workspace.write_json(EMPTY, {})
    workspace.write_json('draft.json', {'t': 'RU(Hello)'})
    entries = ''.join(f'[[targets]]\noriginal = "{name}"\n' for name in (FIRST, SECOND, EMPTY, FROZEN))
    workspace.write_text('job.toml', entries)
    assert run_main('run', '--target', 'job.toml', '--no-cache') == EXIT_SUCCESS
    workspace.write_text('job.toml', entries + 'draft = "draft.json"\n')
    assert run_main('run', '--target', 'job.toml', '--continue', '--no-cache') == EXIT_SUCCESS
    model.requests.clear()
    return workspace.root / 'result/job.toml'


def _file_bytes(workspace):
    return {path: path.read_bytes() for path in workspace.root.rglob('*') if path.is_file()}


def _row_id(relative_path, stage, leaf_path):
    return {'relative_path': relative_path, 'stage': stage, 'leaf_path': leaf_path}


def _error(output, code):
    document = json.loads(output.out)
    assert document == {
        'kind': REVIEW_PREVIEW_KIND,
        'schema_version': REVIEW_PREVIEW_SCHEMA_VERSION,
        'status': 'error',
        'error': {'exit_code': code, 'message': document['error']['message']},
    }
    assert document['error']['message']
    assert output.err
    return document['error']['message']


def test_export_filters_keep_the_package_contract(workspace, work, model, run_main, monkeypatch):
    assert run_main(*EXPORT) == EXIT_SUCCESS
    full = workspace.read_json('review.json')
    assert full['kind'] == REVIEW_KIND and full['schema_version'] == REVIEW_SCHEMA_VERSION
    workspace.write_json(workspace.result('translated', FIRST, 'job.toml'), {'строка': ['stale']})
    reads = []
    original = WorkInputs.resolve_for_export

    def observe(inputs, leaf):
        reads.append((leaf.relative_path, leaf.stage))
        return original(inputs, leaf)

    monkeypatch.setattr(WorkInputs, 'resolve_for_export', observe)
    assert run_main(*EXPORT, '--file', SECOND, '--file', FIRST, '--file', SECOND,
                    '--stage', 'redacted', '--stage', 'redacted') == EXIT_SUCCESS
    expected = [row for row in full['records']
                if row['relative_path'] in {FIRST, SECOND} and row['stage'] == 'redacted']
    assert workspace.read_json('review.json') == {**full, 'records': expected}
    assert sorted(reads) == sorted((row['relative_path'], row['stage']) for row in expected)
    assert all(row['source'] == 'RU(Hello)' for row in expected if row['leaf_path'] != ['строка', 2])
    assert run_main(*EXPORT, '--stage', 'translated') == EXIT_SUCCESS
    assert workspace.read_json('review.json')['records'] == [row for row in full['records']
                                                            if row['stage'] == 'translated']
    assert run_main(*EXPORT, '--file', FIRST, '--stage', 'translated', '--stage', 'redacted') == EXIT_SUCCESS
    assert workspace.read_json('review.json')['records'] == [row for row in full['records']
                                                            if row['relative_path'] == FIRST]
    assert not model.requests


def test_export_empty_selection_and_unknown_file(workspace, work, run_main, capsys):
    assert run_main(*EXPORT) == EXIT_SUCCESS
    before = (workspace.root / 'review.json').read_bytes()
    for unknown in ('strings.json', FIRST.upper(), 'one/*.json'):
        assert run_main(*EXPORT, '--file', FIRST, '--file', unknown) == EXIT_USAGE_ERROR
        assert f'Unknown --file selector(s) for this work: {unknown!r}' in capsys.readouterr().out
        assert (workspace.root / 'review.json').read_bytes() == before
    assert run_main(*EXPORT, '--file', EMPTY, '--stage', 'translated') == EXIT_SUCCESS
    assert workspace.read_json('review.json') == {'kind': REVIEW_KIND, 'schema_version': REVIEW_SCHEMA_VERSION,
                                                 'records': []}


def test_export_recognizes_a_committed_file_header_without_leaves(workspace, work, run_main):
    with closing(sqlite3.connect(work / 'progress.sqlite')) as connection, connection:
        connection.execute(
            'INSERT INTO file_stage (relative_path, stage, operation, run_fingerprint) '
            'SELECT ?, stage, operation, run_fingerprint FROM file_stage WHERE relative_path = ?',
            ('old.json', FIRST),
        )
    assert run_main(*EXPORT, '--file', 'old.json') == EXIT_SUCCESS
    assert workspace.read_json('review.json')['records'] == []


@pytest.mark.parametrize(('flag', 'value'), [
    ('--file', ''), ('--file', '/file.json'), ('--file', './file.json'), ('--file', 'a/../file.json'),
    ('--file', 'a//file.json'), ('--file', 'a/file.json/'), ('--file', 'C:file.json'),
    ('--file', 'a\\file.json'), ('--stage', 'all'), ('--stage', 'verify'),
])
def test_invalid_export_selector_is_usage_error(workspace, run_main, capsys, flag, value):
    workspace.write_text('review.json', 'previous package')
    assert run_main(*EXPORT, flag, value) == EXIT_USAGE_ERROR
    assert flag in capsys.readouterr().err
    assert (workspace.root / 'review.json').read_text(encoding='utf-8') == 'previous package'


def test_filtered_export_and_preview_protect_sources_in_shared_work(workspace, model, run_main, capsys):
    for name in ('a.json', 'b.json'):
        workspace.write_json(name, {'t': name + ' Hello'})
        assert run_main('run', '--target', name, '--result2target', '--stage', 'translate',
                        '--no-cache') == EXIT_SUCCESS
    target = ('--target', 'a.json', '--result2target')
    before = (workspace.root / 'b.json').read_bytes()
    assert run_main('export', *target, '--package', 'b.json', '--file', 'a.json') == EXIT_USAGE_ERROR
    assert (workspace.root / 'b.json').read_bytes() == before
    assert run_main('export', *target, '--package', 'review.json', '--file', 'b.json') == EXIT_SUCCESS
    assert {row['relative_path'] for row in workspace.read_json('review.json')['records']} == {'b.json'}
    capsys.readouterr()
    assert run_main('import', *target, '--package', 'review.json', '--dry-run', '--json',
                    '--preview-output', 'b.json') == EXIT_USAGE_ERROR
    assert 'must not overwrite' in _error(capsys.readouterr(), EXIT_USAGE_ERROR)
    assert (workspace.root / 'b.json').read_bytes() == before


def test_subset_preview_matches_apply_across_the_work(workspace, work, model, run_main, capsys):
    assert run_main(*EXPORT, '--file', FIRST, '--stage', 'translated') == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    package['records'][0]['answer'] = 'FIXED'
    workspace.write_json('review.json', package)
    capsys.readouterr()
    before = _file_bytes(workspace)
    assert run_main(*IMPORT, '--dry-run', '--details', '--preview-output', 'reports/preview.json') == EXIT_SUCCESS
    output = capsys.readouterr()
    assert '4 answer update(s)' in output.out
    assert '3 verification reset(s)' in output.out
    file_report = workspace.root / 'reports/preview.json'
    with FileLock(str(work / CACHE_LOCK_FILENAME), create=True):
        assert run_main(*IMPORT, '--dry-run', '--json', '--preview-output', 'reports/preview.json') == EXIT_SUCCESS
    output = capsys.readouterr()
    assert 'REVIEW IMPORT' in output.err
    report = json.loads(output.out)
    assert report == workspace.read_json('reports/preview.json')
    assert report['kind'] == REVIEW_PREVIEW_KIND and report['schema_version'] == REVIEW_PREVIEW_SCHEMA_VERSION
    assert report['status'] == 'ok'
    assert report['direct_edits'] == [_row_id(FIRST, 'translated', ['строка', 0])]
    assert report['propagated_updates'] == [
        _row_id(FROZEN, 'translated', ['t']), _row_id(FIRST, 'translated', ['строка', 1]),
        _row_id(SECOND, 'translated', ['t']),
    ]
    assert report['verification_resets'] == [
        _row_id(FIRST, 'redacted', ['строка', 0]), _row_id(FIRST, 'redacted', ['строка', 1]),
        _row_id(SECOND, 'redacted', ['t']),
    ]
    assert report['unchanged_records'] == [_row_id(FIRST, 'translated', ['строка', i]) for i in (1, 2)]
    assert report['counts'] == {'direct_edits': 1, 'propagated_updates': 3, 'verification_resets': 3,
                                'unchanged_records': 2, 'answer_updates': 4}
    assert _file_bytes(workspace) == {**before, file_report: file_report.read_bytes()}

    file_ops = FileOperations()
    previous = load_review_snapshot(str(work), file_ops)
    assert run_main(*IMPORT) == EXIT_SUCCESS
    current = load_review_snapshot(str(work), file_ops)
    previous_rows = {(row.relative_path, row.stage, row.leaf_path): row for row in previous.leaves}
    current_rows = {(row.relative_path, row.stage, row.leaf_path): row for row in current.leaves}
    updated = current_rows.keys() & previous_rows.keys()
    assert {key for key in updated if current_rows[key] != previous_rows[key]} == {
        (row['relative_path'], row['stage'], json.dumps(row['leaf_path'], separators=(',', ':'), ensure_ascii=False))
        for row in report['direct_edits'] + report['propagated_updates']
    }
    assert [_row_id(path, stage, json.loads(leaf)) for path, stage, leaf in sorted(
        previous_rows.keys() - current_rows.keys())] == report['verification_resets']
    assert report['affected_views'] == [{'relative_path': path, 'stage': stage} for path, stage in current.stale]
    assert current_rows[FROZEN, 'redacted', '["t"]'] == previous_rows[FROZEN, 'redacted', '["t"]']
    assert not model.requests


def test_preview_lists_a_propagated_update_followed_by_a_reset(workspace, work, run_main, capsys):
    assert run_main(*EXPORT, '--file', FIRST, '--file', FROZEN) == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    for row in package['records']:
        if row['relative_path'] == FIRST and row['stage'] == 'translated' and row['leaf_path'] == ['строка', 0]:
            row['answer'] = 'FIXED'
        elif row['relative_path'] == FROZEN and row['stage'] == 'redacted':
            row['answer'] = 'CHECKED'
    workspace.write_json('review.json', package)
    capsys.readouterr()
    assert run_main(*IMPORT, '--dry-run', '--json') == EXIT_SUCCESS
    report = json.loads(capsys.readouterr().out)
    dependent = _row_id(FIRST, 'redacted', ['строка', 0])
    assert dependent in report['propagated_updates']
    assert dependent in report['verification_resets']
    assert run_main(*IMPORT) == EXIT_SUCCESS
    rows = load_review_snapshot(str(work), FileOperations()).leaves
    assert all((row.relative_path, row.stage, json.loads(row.leaf_path)) != (FIRST, 'redacted', ['строка', 0])
               for row in rows)


@pytest.mark.parametrize('case', ['empty', 'unchanged', 'stale', 'conflicting', 'invalid'])
def test_import_preview_preserves_validation_and_previous_report(workspace, work, model, run_main, capsys, case):
    assert run_main(*EXPORT, '--file', FIRST, '--stage', 'translated') == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    if case == 'empty':
        package['records'] = []
    elif case in ('stale', 'conflicting'):
        package['records'][0]['answer'] = 'FIXED'
        package['records'][1]['answer'] = 'OTHER'
        if case == 'stale':
            for record in package['records']:
                record['answer'] = 'FIXED'
                record['revision'] += 10
    elif case == 'invalid':
        package['schema_version'] += 1
    workspace.write_json('review.json', package)
    workspace.write_text('previous.json', 'earlier report')
    before = _file_bytes(workspace)
    capsys.readouterr()
    if case in ('empty', 'unchanged'):
        assert run_main(*IMPORT, '--dry-run', '--json') == EXIT_SUCCESS
        assert json.loads(capsys.readouterr().out)['counts'] == {
            'direct_edits': 0, 'propagated_updates': 0, 'verification_resets': 0,
            'unchanged_records': len(package['records']), 'answer_updates': 0,
        }
        if case == 'unchanged':
            # A newer row makes an edited package stale, but an unedited one still succeeds.
            edited = {**package, 'records': [{**package['records'][0], 'answer': 'FIXED'}]}
            workspace.write_json('edit.json', edited)
            assert run_main('import', '--target', 'job.toml', '--package', 'edit.json') == EXIT_SUCCESS
            capsys.readouterr()
            before = _file_bytes(workspace)
            assert run_main(*IMPORT, '--dry-run', '--json') == EXIT_SUCCESS
            assert json.loads(capsys.readouterr().out)['counts']['unchanged_records'] == 3
    else:
        assert run_main(*IMPORT, '--dry-run', '--json', '--preview-output', 'previous.json') == EXIT_USAGE_ERROR
        message = _error(capsys.readouterr(), EXIT_USAGE_ERROR)
        if case == 'stale':
            assert message.count('stale review edit') == 3
        elif case == 'conflicting':
            assert 'different edited answers for one full cache key' in message
        else:
            assert 'schema_version' in message
        assert _file_bytes(workspace) == before
        assert run_main(*IMPORT) == EXIT_USAGE_ERROR
        assert {path: data for path, data in _file_bytes(workspace).items()
                if path.parent != workspace.root / 'logs'} == before
        assert not model.requests
        return
    assert _file_bytes(workspace) == before
    assert not model.requests


def test_preview_output_protects_inputs_and_handles_failed_replace(workspace, work, run_main, capsys, monkeypatch):
    assert run_main(*EXPORT, '--file', FIRST) == EXIT_SUCCESS
    workspace.write_json('glossary.json', {'Hello': 'Здравствуйте'})
    workspace.write_text('previous.json', 'earlier report')
    before = _file_bytes(workspace)
    for path in ('review.json', FIRST, 'draft.json', 'job.toml', 'llm.toml', 'conductor.toml',
                 'context.toml', 'glossary.json', 'result/job.toml/preview.json',
                 'cache/preview.json', 'logs/preview.json'):
        capsys.readouterr()
        assert run_main(*IMPORT, '--dry-run', '--json', '--preview-output', path) == EXIT_USAGE_ERROR
        assert '--preview-output' in _error(capsys.readouterr(), EXIT_USAGE_ERROR)

    def fail_replace(*_args):
        raise PermissionError('replace denied')

    monkeypatch.setattr('llm_conductor.core.io.os.replace', fail_replace)
    assert run_main(*IMPORT, '--dry-run', '--json', '--preview-output', 'previous.json') == EXIT_USAGE_ERROR
    assert 'replace denied' in _error(capsys.readouterr(), EXIT_USAGE_ERROR)
    assert _file_bytes(workspace) == before


def test_preview_replacement_cannot_report_a_late_write_timeout(workspace, work, run_main, capsys, monkeypatch):
    assert run_main(*EXPORT, '--file', FIRST) == EXIT_SUCCESS
    original = io.run_with_timeout

    def timeout_after_replace(operation, seconds, name):
        if name.startswith('write(') and name.endswith('preview.json)'):
            operation()
            raise TimeoutError('deadline elapsed during atomic replacement')
        return original(operation, seconds, name)

    monkeypatch.setattr(io, 'run_with_timeout', timeout_after_replace)
    capsys.readouterr()
    assert run_main(*IMPORT, '--dry-run', '--json', '--preview-output', 'preview.json') == EXIT_SUCCESS
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'ok' and report == workspace.read_json('preview.json')


def test_json_errors_and_argparse_over_real_stdout(workspace):
    def invoke(*args):
        return _run(workspace.root, 'import', '--target', 'sample.json', '--package', 'review.json', *args)

    result = invoke('--json', '--dry-run')
    assert result.returncode == EXIT_USAGE_ERROR
    assert json.loads(result.stdout)['error']['exit_code'] == EXIT_USAGE_ERROR
    assert 'cannot' in result.stderr.lower() or 'not found' in result.stderr.lower()
    result = invoke('--json', '--dry-run', '--target', 'missing.toml')
    assert result.returncode == EXIT_USAGE_ERROR
    assert json.loads(result.stdout)['error']['exit_code'] == EXIT_USAGE_ERROR
    assert 'missing.toml' in result.stderr
    (workspace.root / 'llm.toml').unlink()
    result = invoke('--json', '--dry-run')
    assert result.returncode == EXIT_CONFIG_ERROR
    assert json.loads(result.stdout)['error']['exit_code'] == EXIT_CONFIG_ERROR
    assert 'llm.toml' in result.stderr

    result = invoke('--json')
    assert result.returncode == EXIT_USAGE_ERROR
    assert '--dry-run' in json.loads(result.stdout)['error']['message']
    result = invoke('--preview-output', 'preview.json')
    assert result.returncode == EXIT_USAGE_ERROR
    assert not workspace.exists('preview.json')
    result = invoke('--json', '--unknown')
    assert result.returncode == EXIT_USAGE_ERROR and not result.stdout
    assert 'usage:' in result.stderr.lower()
