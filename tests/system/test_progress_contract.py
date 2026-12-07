"""Cross-command accepted-state contracts, without live inference."""
import logging
import signal
import sqlite3
import threading
from contextlib import closing

import pytest
import responses

from llm_conductor.cli.heartbeat import HeartbeatWriter
from llm_conductor.cli.runner import TargetRunner
from llm_conductor.constants import (
    EXIT_API_UNAVAILABLE,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
)
from llm_conductor.core import shutdown
from llm_conductor.core.resume import StageResumeSession
from llm_conductor.exceptions import FileOperationError
from llm_conductor.l10n.processor import RecursiveProcessor
from tests.support import OLLAMA_URL, ollama_reply


def test_run_error_publishes_before_finalization_in_event_only_mode(workspace, model, run_main, monkeypatch):
    workspace.write_configs(heartbeat__interval_sec=0)
    published = threading.Event()
    original_publish = HeartbeatWriter._publish
    original_finalize = TargetRunner._finalize_run

    def publish(self, snapshot):
        if snapshot['status'] == 'running' and any(
                problem['code'] == EXIT_API_UNAVAILABLE for problem in snapshot['problems']):
            published.set()
        return original_publish(self, snapshot)

    def finalize(self, status):
        assert published.wait(3), 'run error waited for terminal publication'
        return original_finalize(self, status)

    monkeypatch.setattr(HeartbeatWriter, '_publish', publish)
    monkeypatch.setattr(TargetRunner, '_endpoints_available', lambda self: False)
    monkeypatch.setattr(TargetRunner, '_finalize_run', finalize)
    assert run_main('run', '--target', 'sample.json', '--stage', 'translate') == EXIT_API_UNAVAILABLE


def test_heartbeat_write_failure_keeps_accepted_progress_and_resume(workspace, model, run_main, monkeypatch):
    workspace.write_json('pair.json', {'a': 'Hello', 'b': 'World'})

    def fail(*args, **kwargs):
        raise OSError('controlled heartbeat disk failure')

    monkeypatch.setattr('llm_conductor.cli.heartbeat.safe_write_file', fail)
    args = ('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache')
    assert run_main(*args) == EXIT_SUCCESS
    first = workspace.read_json('result/pair.json/translated/pair.json')
    assert first['a'] != 'Hello' and first['b'] != 'World'
    model.requests.clear()
    assert run_main(*args, '--continue') == EXIT_SUCCESS
    assert model.model_calls == []
    assert workspace.read_json('result/pair.json/translated/pair.json') == first


def test_export_whole_shared_work(workspace, model, run_main):
    workspace.write_json('a.json', {'text': 'Hello'})
    workspace.write_json('b.json', {'text': 'World'})
    for target in ('a.json', 'b.json'):
        assert run_main('run', '--target', target, '--result2target',
                        '--stage', 'translate', '--no-cache') == EXIT_SUCCESS
    assert run_main('export', '--target', 'a.json', '--result2target',
                    '--package', 'review.json') == EXIT_SUCCESS
    records = workspace.read_json('review.json')['records']
    assert {record['relative_path'] for record in records} == {'a.json', 'b.json'}
    assert {record['source'] for record in records} == {'Hello', 'World'}


def test_stopped_translation_updates_verify_gates(workspace, model, run_main):
    workspace.write_configs(dedup__enabled=False)
    workspace.write_json('pair.json', {'a': 'Hello', 'b': 'World'})
    model.reject_leaf_substrings = ('Hello',)
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache') == EXIT_SUCCESS
    model.reject_leaf_substrings = ()
    model.requests.clear()

    def stop_after_first(number):
        if number == 1:
            shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = stop_after_first
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache') == EXIT_INTERRUPTED
    model.on_model_call = None
    model.requests.clear()
    sidecar = workspace.read_json('result/pair.json/leaves/pair.json')['leaves']
    assert sidecar['["a"]']['translation']['status'] == 'ok'
    assert '["b"]' not in sidecar
    assert run_main('run', '--target', 'pair.json', '--stage', 'verify',
                    '--no-cache', '--continue') == EXIT_SUCCESS
    assert workspace.read_json(workspace.result('final', 'pair.json', 'pair.json')) == {
        'a': 'OK(RU(Hello))', 'b': 'World',
    }
    assert len(model.model_calls) == 1


def test_schema_error_has_usage_exit(workspace, model, run_main):
    workspace.write_json('pair.json', {'a': 'Hello'})
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache') == EXIT_SUCCESS
    db = workspace.root / 'result/pair.json/progress.sqlite'
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute('ALTER TABLE leaf DROP COLUMN fingerprints_json')
    before = db.read_bytes()
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate',
                    '--dry-run', '--continue', '--no-cache') == EXIT_USAGE_ERROR
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate',
                    '--continue', '--no-cache') == EXIT_USAGE_ERROR
    assert db.read_bytes() == before


def test_export_after_new_translation(workspace, model, run_main):
    workspace.write_json('pair.json', {'a': 'Hello'})
    assert run_main('run', '--target', 'pair.json', '--no-cache') == EXIT_SUCCESS
    workspace.write_configs(translation__prompts__user='Translate in a new style the text: ')
    with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
        http.add(responses.POST, OLLAMA_URL, json=ollama_reply('Changed'))
        assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache') == EXIT_SUCCESS
    assert run_main('export', '--target', 'pair.json', '--package', 'review.json') == EXIT_SUCCESS
    records = workspace.read_json('review.json')['records']
    assert next(record for record in records if record['stage'] == 'redacted')['source'] is None
    assert next(record for record in records if record['stage'] == 'translated')['answer'] == 'Changed'
    assert run_main('import', '--target', 'pair.json', '--package', 'review.json') == EXIT_SUCCESS


def test_force_skips_remaining_saves(workspace, model, run_main, monkeypatch):
    workspace.write_json('pair.json', {'a': 'Hello'})
    writes_after_force = []
    original_publish = HeartbeatWriter._publish
    original_init = HeartbeatWriter.__init__
    writers = []
    entered = threading.Event()
    release = threading.Event()
    timed_out = []

    def initialize(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        writers.append(self)

    def busy_writer():
        with writers[0]._lock:
            entered.set()
            if not release.wait(2):
                timed_out.append(True)

    def publish(self, snapshot):
        if shutdown.is_forced_stop():
            writes_after_force.append(self.path)
        return original_publish(self, snapshot)

    def force(self):
        threading.Thread(target=busy_writer, daemon=True).start()
        assert entered.wait(1)
        shutdown.signal_handler(signal.SIGINT, None)
        shutdown.signal_handler(signal.SIGINT, None)

    monkeypatch.setattr(HeartbeatWriter, '__init__', initialize)
    monkeypatch.setattr(HeartbeatWriter, '_publish', publish)
    monkeypatch.setattr(TargetRunner, '_save_caches', force)
    try:
        assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache') == EXIT_INTERRUPTED
        assert timed_out == [], 'forced finalization waited for the heartbeat lock'
    finally:
        release.set()
    assert writes_after_force == []


def test_force_during_heartbeat_problem_update_stops_the_pulse(workspace, model, run_main, monkeypatch):
    writers = []

    def interrupt(self, records):
        writers.append(self)
        shutdown.signal_handler(signal.SIGINT, None)
        shutdown.signal_handler(signal.SIGINT, None)

    monkeypatch.setattr(HeartbeatWriter, 'set_problems', interrupt)
    assert run_main('run', '--target', 'sample.json', '--stage', 'translate', '--no-cache') == EXIT_INTERRUPTED
    assert writers[0].finalized
    assert writers[0]._stop.is_set()


def test_shared_export_protects_unselected_source_and_rejects_its_edit(workspace, model, run_main):
    for target, text in [('a.json', 'Hello'), ('b.json', 'World')]:
        workspace.write_json(target, {'t': text})
        assert run_main('run', '--target', target, '--result2target',
                        '--stage', 'translate', '--no-cache') == EXIT_SUCCESS
    before_source = (workspace.root / 'b.json').read_bytes()
    assert run_main('export', '--target', 'a.json', '--result2target',
                    '--package', 'b.json') == EXIT_USAGE_ERROR
    assert (workspace.root / 'b.json').read_bytes() == before_source
    assert run_main('export', '--target', 'a.json', '--result2target',
                    '--package', 'review.json') == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    for record in package['records']:
        record['answer'] = 'FIXED'
    workspace.write_json('review.json', package)
    db = workspace.root / 'result/progress.sqlite'
    before = db.read_bytes()
    assert run_main('import', '--target', 'a.json', '--result2target',
                    '--package', 'review.json') == EXIT_USAGE_ERROR
    assert db.read_bytes() == before


def test_unselected_external_draft_exports_null_without_guessing(workspace, model, run_main):
    workspace.write_json('a.json', {'t': 'Hello'})
    workspace.write_json('b.json', {'t': 'World'})
    workspace.write_json('draft.json', {'t': 'External'})
    assert run_main('run', '--target', 'a.json', '--result2target',
                    '--stage', 'translate', '--no-cache') == EXIT_SUCCESS
    workspace.write_text('job.toml', 'result2target = true\n[[targets]]\n'
                         'original = "b.json"\ndraft = "draft.json"\n')
    assert run_main('run', '--target', 'job.toml', '--no-cache') == EXIT_SUCCESS
    assert run_main('export', '--target', 'a.json', '--result2target',
                    '--package', 'review.json') == EXIT_SUCCESS
    external = next(record for record in workspace.read_json('review.json')['records']
                    if record['relative_path'] == 'b.json')
    assert external['source'] is None
    assert external['reference'] == 'World'
    assert external['answer'] == 'OK(External)'


@pytest.mark.parametrize('command', ['fresh', 'continue', 'dry-run', 'export', 'import'])
@pytest.mark.parametrize('version', [0, 1])
def test_invalid_schema_preserves_database_for_every_command(workspace, model, run_main, command, version):
    workspace.write_json('pair.json', {'a': 'Hello'})
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache') == EXIT_SUCCESS
    assert run_main('export', '--target', 'pair.json', '--package', 'review.json') == EXIT_SUCCESS
    db = workspace.root / 'result/pair.json/progress.sqlite'
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute('ALTER TABLE leaf DROP COLUMN fingerprints_json')
        connection.execute(f'PRAGMA user_version = {version}')
    before = db.read_bytes()
    model.requests.clear()
    if command in ('export', 'import'):
        args = (command, '--target', 'pair.json', '--package', 'review.json')
    else:
        flags = {'fresh': (), 'continue': ('--continue',),
                 'dry-run': ('--dry-run', '--continue')}[command]
        args = ('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache', *flags)
    assert run_main(*args) == EXIT_USAGE_ERROR
    assert db.read_bytes() == before
    assert not model.model_calls


def test_null_verification_edit_rejects_the_whole_package(workspace, model, run_main):
    workspace.write_json('pair.json', {'a': 'Hello'})
    assert run_main('run', '--target', 'pair.json', '--no-cache') == EXIT_SUCCESS
    workspace.write_json('result/pair.json/translated/pair.json', {'a': 'Old view'})
    with closing(sqlite3.connect(workspace.root / 'result/pair.json/progress.sqlite')) as connection, connection:
        connection.execute("UPDATE leaf SET value = 'New translation' WHERE stage = 'translated'")
    assert run_main('export', '--target', 'pair.json', '--package', 'review.json') == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    assert next(record for record in package['records'] if record['stage'] == 'redacted')['source'] is None
    for record in package['records']:
        record['answer'] = 'FIXED'
    workspace.write_json('review.json', package)
    db = workspace.root / 'result/pair.json/progress.sqlite'
    before = db.read_bytes()
    assert run_main('import', '--target', 'pair.json', '--package', 'review.json') == EXIT_USAGE_ERROR
    assert db.read_bytes() == before


def test_failed_shutdown_commit_does_not_publish_a_new_sidecar(workspace, model, run_main, monkeypatch):
    workspace.write_json('pair.json', {'a': 'Hello', 'b': 'World'})
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache') == EXIT_SUCCESS
    sidecar = workspace.root / 'result/pair.json/leaves/pair.json'
    before = sidecar.read_bytes()
    original = StageResumeSession.commit

    def commit(self):
        if shutdown.is_shutdown_requested():
            raise FileOperationError('controlled commit failure')
        return original(self)

    def stop(_number):
        shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = stop
    monkeypatch.setattr(StageResumeSession, 'commit', commit)
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache') == EXIT_INTERRUPTED
    assert sidecar.read_bytes() == before


def test_stop_before_first_leaf_does_not_send_originals_to_verify(workspace, model, run_main, monkeypatch):
    original = RecursiveProcessor.traverse

    def stop(self, *args, **kwargs):
        shutdown.signal_handler(signal.SIGINT, None)
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(RecursiveProcessor, 'traverse', stop)
        assert run_main('run', '--target', 'sample.json', '--stage',
                        'translate', '--no-cache') == EXIT_INTERRUPTED
    sidecar = workspace.read_json('result/sample.json/leaves/sample.json')
    assert sidecar['translation_started'] is True
    assert sidecar['leaves'] == {}
    model.requests.clear()
    assert run_main('run', '--target', 'sample.json', '--stage',
                    'verify', '--continue', '--no-cache') == EXIT_SUCCESS
    assert model.model_calls == []
    assert workspace.read_json('result/sample.json/final/sample.json') == workspace.read_json('sample.json')


def test_committed_input_digest_detects_stale_source_without_sidecar(workspace, model, run_main):
    workspace.write_configs(resilience__fail_on_any_error=True)
    workspace.write_json('pair.json', {'a': 'Hello'})
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache') == EXIT_SUCCESS
    (workspace.root / 'result/pair.json/leaves/pair.json').unlink()
    workspace.write_json('pair.json', {'a': 'Changed'})
    model.requests.clear()
    assert run_main('run', '--target', 'pair.json', '--stage', 'verify', '--continue', '--no-cache') == 5
    assert model.model_calls == []
    assert workspace.read_json('result/pair.json/final/pair.json') == {'a': 'Changed'}
    verification = workspace.read_json('result/pair.json/leaves/pair.json')['leaves']['["a"]']['verification']
    assert verification['error_kind'] == 'source_stale'


@pytest.mark.parametrize('continued_translation', [False, True])
def test_interrupted_translation_audit_matches_real_verify(workspace, model, run_main, caplog,
                                                         continued_translation):
    workspace.write_json('pair.json', {'a': 'Hello', 'b': 'World'})
    if continued_translation:
        model.reject_leaf_substrings = ('Hello',)
        run_main('run', '--target', 'pair.json', '--stage', 'translate', '--no-cache')
        model.reject_leaf_substrings = ()
    model.requests.clear()

    def stop(_number):
        shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = stop
    flags = ('--continue',) if continued_translation else ()
    assert run_main('run', '--target', 'pair.json', '--stage', 'translate',
                    '--no-cache', *flags) == EXIT_INTERRUPTED
    model.on_model_call = None
    model.requests.clear()
    # A previous verification header gives the audit a countable stage.
    assert run_main('run', '--target', 'pair.json', '--stage', 'verify', '--continue', '--no-cache') == EXIT_SUCCESS
    # Reintroduce a stale sidecar to exercise the shared reader, independently
    # of whether the graceful checkpoint itself was written correctly.
    sidecar = workspace.read_json('result/pair.json/leaves/pair.json')
    sidecar['leaves']['["a"]']['translation']['degraded'] = True
    workspace.write_json('result/pair.json/leaves/pair.json', sidecar)
    caplog.set_level(logging.INFO, logger='conductor')
    caplog.clear()
    model.requests.clear()
    command = ('run', '--target', 'pair.json', '--stage', 'verify', '--continue', '--no-cache')
    assert run_main(*command, '--dry-run') == EXIT_SUCCESS
    counts = ('confirmed 2, resume miss 0, undetermined 0, skipped 0'
              if continued_translation else 'confirmed 1, resume miss 0, undetermined 0, skipped 1')
    assert counts in caplog.text
    assert not model.requests
    assert run_main(*command) == EXIT_SUCCESS
    assert not model.model_calls
    assert workspace.read_json('result/pair.json/final/pair.json') == {
        'a': 'OK(RU(Hello))', 'b': 'OK(RU(World))' if continued_translation else 'World',
    }
