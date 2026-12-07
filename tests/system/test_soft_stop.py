# -*- coding: utf-8 -*-
"""
Soft stop: finish the current response, then stop. No live inference.

Covers the phases named by the stop contract: idle, preflight, request,
validation, persistence is covered beside the journal-lock tests, plus
retry suppression, stage and file boundaries, and a forced finalization.
"""
import json
import signal
import threading
import time

import pytest
import requests

from llm_conductor.cli.heartbeat import HeartbeatWriter
from llm_conductor.cli.runner import FilePipeline, TargetRunner
from llm_conductor.constants import (
    EXIT_INTERRUPTED,
    OPERATION_TRANSLATION,
    STAGE_TRANSLATED,
    USAGE_STAGE_PREFLIGHT,
)
from llm_conductor.core import shutdown
from llm_conductor.core.cache import CacheManager
from llm_conductor.core.progress import ProgressStore
from llm_conductor.core.resume import StageResumeSession
from llm_conductor.l10n import processor as processor_module
from tests.system.test_resume import _accepted

RUN = ('run', '--target', 'sample.json')
TRANSLATE_NO_CACHE = (*RUN, '--stage', 'translate', '--no-cache')


def _translation_attempts(usage):
    return [
        attempt for attempt in usage['attempts']
        if attempt['stage'] == OPERATION_TRANSLATION
    ]


@pytest.mark.parametrize('failure', ['timeout', 'connection', 'http'])
def test_failed_preflight_after_stop_exits_130_with_reports(
        workspace, model, run_main, monkeypatch, failure):
    def probe():
        shutdown.signal_handler(signal.SIGINT, None)
        if failure == 'timeout':
            raise requests.Timeout('controlled timeout')
        if failure == 'connection':
            raise requests.ConnectionError('controlled connection error')

    model.on_probe = probe
    if failure == 'http':
        from llm_conductor.cli import validators
        original = validators.post_json

        def post(*args, **kwargs):
            response = original(*args, **kwargs)
            response.status_code = 503
            return response

        monkeypatch.setattr(validators, 'post_json', post)
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERRUPTED
    snapshot = workspace.read_json('cache/progress_state.json')
    assert snapshot['status'] == 'interrupted'
    assert snapshot['exit_code'] == EXIT_INTERRUPTED
    assert snapshot['stop']['accepted'] is True
    assert model.model_calls == []
    assert workspace.exists('result/sample.json/run_report.json')
    usage = workspace.read_json('result/sample.json/usage.json')
    assert len(usage['attempts']) == 1
    assert usage['attempts'][0]['outcome'] == 'failed'


def test_first_stop_during_end_reports_finishes_once_and_exits_130(
        workspace, model, run_main, monkeypatch):
    original = TargetRunner._write_run_artifacts
    writes = []

    def write(self):
        writes.append(True)
        shutdown.signal_handler(signal.SIGINT, None)
        original(self)

    monkeypatch.setattr(TargetRunner, '_write_run_artifacts', write)
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERRUPTED
    snapshot = workspace.read_json('cache/progress_state.json')
    assert snapshot['status'] == 'interrupted'
    assert snapshot['exit_code'] == EXIT_INTERRUPTED
    assert writes == [True]


@pytest.mark.parametrize('stage', ['translate', 'verify'])
def test_abandoned_attempt_is_counted_once_with_unknown_usage(
        workspace, model, run_main, stage):
    if stage == 'verify':
        workspace.write_json(workspace.result('translated'), {'text': 'Draft'})
        workspace.write_json('sample.json', {'text': 'Source'})

    def interrupt(number):
        if number == 1:
            shutdown.signal_handler(signal.SIGINT, None)
            shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = interrupt
    assert run_main(*RUN, '--stage', stage) == EXIT_INTERRUPTED
    assert len(model.model_calls) == 1
    usage = workspace.read_json('result/sample.json/usage.json')
    operation = 'verification' if stage == 'verify' else OPERATION_TRANSLATION
    attempts = [item for item in usage['attempts'] if item['stage'] == operation]
    assert len(attempts) == 1
    assert attempts[0]['outcome'] == 'failed'
    assert attempts[0]['failure_kind'] == 'interrupted'
    assert attempts[0]['usage_unknown'] is True
    assert attempts[0]['prompt_tokens'] is None
    assert attempts[0]['completion_tokens'] is None


@pytest.mark.parametrize('point', [
    'translation', 'verification', 'run report', 'usage report', 'preview', 'heartbeat',
])
@pytest.mark.parametrize('repeated', [False, True])
def test_signals_during_terminal_writes_do_not_restart_finalization(
        workspace, model, run_main, monkeypatch, point, repeated):
    from llm_conductor.cli import heartbeat as heartbeat_module
    from llm_conductor.cli import runner as runner_module

    calls = []
    fired = []
    heartbeat_entered = threading.Event()
    heartbeat_release = threading.Event()

    def interrupt(current):
        calls.append(current)
        if current == point and not fired:
            fired.append(True)
            shutdown.signal_handler(signal.SIGINT, None)
            if repeated:
                shutdown.signal_handler(signal.SIGINT, None)

    original_save = CacheManager.save

    def save(self, operation):
        interrupt(operation)
        return original_save(self, operation)

    original_write = runner_module.safe_write_file

    def write(path, data, description, *args, **kwargs):
        if description in ('run report', 'usage report'):
            interrupt(description)
        return original_write(path, data, description, *args, **kwargs)

    original_preview = TargetRunner._write_preview

    def preview(self):
        interrupt('preview')
        return original_preview(self)

    def heartbeat_write(path, data, description, *args, **kwargs):
        if point == 'heartbeat' and json.loads(data)['status'] != 'running' and not fired:
            heartbeat_entered.set()
            assert heartbeat_release.wait(3)
        return original_write(path, data, description, *args, **kwargs)

    original_wait = HeartbeatWriter._wait_for_attempt

    def wait(self, generation):
        if point == 'heartbeat' and not fired:
            assert heartbeat_entered.wait(3)
            try:
                # Signal delivery belongs to the main thread, while IO is blocked.
                interrupt('heartbeat')
            finally:
                heartbeat_release.set()
        return original_wait(self, generation)

    monkeypatch.setattr(CacheManager, 'save', save)
    monkeypatch.setattr(runner_module, 'safe_write_file', write)
    monkeypatch.setattr(TargetRunner, '_write_preview', preview)
    monkeypatch.setattr(heartbeat_module, 'safe_write_file', heartbeat_write)
    monkeypatch.setattr(HeartbeatWriter, '_wait_for_attempt', wait)
    assert run_main(*RUN, '--preview-output', 'preview.jsonl') == EXIT_INTERRUPTED
    assert fired == [True]
    for single_write in ('translation', 'verification', 'run report', 'usage report', 'preview'):
        assert calls.count(single_write) <= 1
    if not repeated:
        snapshot = workspace.read_json('cache/progress_state.json')
        assert snapshot['status'] == 'interrupted'
        assert snapshot['exit_code'] == EXIT_INTERRUPTED
        assert snapshot['stop']['accepted'] is True
        assert any(item['code'] == EXIT_INTERRUPTED for item in snapshot['problems'])
        assert workspace.exists('result/sample.json/usage.json')
        assert workspace.exists('preview.jsonl')
    else:
        assert calls[calls.index(point) + 1:] == []


def test_repeated_stop_during_preflight_records_unknown_attempt(workspace, model, run_main):
    def probe():
        shutdown.signal_handler(signal.SIGTERM, None)
        shutdown.signal_handler(signal.SIGTERM, None)

    model.on_probe = probe
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERRUPTED
    usage = workspace.read_json('result/sample.json/usage.json')
    assert len(usage['attempts']) == 1
    assert usage['attempts'][0]['stage'] == USAGE_STAGE_PREFLIGHT
    assert usage['attempts'][0]['failure_kind'] == 'interrupted'
    assert usage['attempts'][0]['usage_unknown'] is True


def test_later_run_does_not_inherit_normal_finalization_state(workspace, model, run_main):
    assert run_main(*RUN, '--stage', 'translate', '--no-cache') == 0
    model.requests.clear()

    def interrupt(number):
        if number == 1:
            shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = interrupt
    assert run_main(*RUN, '--stage', 'translate', '--no-cache') == EXIT_INTERRUPTED
    assert len(model.model_calls) == 1
    assert len(_accepted(workspace, 'translated')) == 1


def test_heartbeat_shows_the_wait_and_the_log_names_finished_leaves(
        workspace, model, run_main, capsys):
    seen = {}

    def interrupt(call_number):
        if call_number != 1:
            return
        shutdown.signal_handler(signal.SIGINT, None)
        deadline = time.monotonic() + 2
        path = workspace.root / 'cache' / 'progress_state.json'
        while time.monotonic() < deadline:
            if path.exists():
                snap = json.loads(path.read_text(encoding='utf-8'))
                stop = snap.get('stop') or {}
                if stop.get('wait') == 'current_response':
                    seen['stop'] = stop
                    return
            time.sleep(0.01)
        raise AssertionError('heartbeat did not show stop.wait=current_response')

    model.on_model_call = interrupt
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERRUPTED

    assert seen['stop']['accepted'] is True
    assert seen['stop']['signal'] == 'SIGINT'
    out = capsys.readouterr().out
    assert 'stop accepted' in out
    assert 'Waiting for the current response' in out
    log = workspace.log_text()
    snap = workspace.read_json('cache/progress_state.json')
    finished = snap['progress']['leaves_done']
    counted = 'leaf' if finished == 1 else 'leaves'
    assert f'after {finished} {counted}' in log
    assert 'file processing was ended by the stop request' in log
    usage = workspace.read_json('result/sample.json/usage.json')
    assert len(_translation_attempts(usage)) == len(model.model_calls) == 1
    assert workspace.exists('result/sample.json/run_report.json')


def test_rejected_in_flight_reply_is_not_marked_done(workspace, model, run_main):
    model.reject_leaf_substrings = ('Welcome to the Guild',)

    def interrupt(call_number):
        if call_number == 1:
            shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = interrupt
    assert run_main(*TRANSLATE_NO_CACHE) == EXIT_INTERRUPTED

    assert len(model.model_calls) == 1
    title = json.dumps(['ui', 'title'], separators=(',', ':'))
    assert title not in _accepted(workspace, 'translated')


def test_transport_error_after_soft_stop_does_not_start_another_attempt(
        workspace, model, run_main):
    def interrupt(_call_number):
        shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = interrupt
    model.fail_model_calls = True
    assert run_main(*TRANSLATE_NO_CACHE) == EXIT_INTERRUPTED
    assert len(model.model_calls) == 1
    assert _accepted(workspace, 'translated') == {}
    usage = workspace.read_json('result/sample.json/usage.json')
    assert len(_translation_attempts(usage)) == 1


def test_stop_between_leaves_starts_no_further_request(
        workspace, model, run_main, monkeypatch, capsys):
    original = HeartbeatWriter.note_leaf

    def note(self):
        original(self)
        if self._leaves_done == 1:
            shutdown.signal_handler(signal.SIGINT, None)

    monkeypatch.setattr(HeartbeatWriter, 'note_leaf', note)
    assert run_main(*TRANSLATE_NO_CACHE) == EXIT_INTERRUPTED
    assert len(model.model_calls) == 1
    assert 'No request is in flight' in capsys.readouterr().out
    assert 'after 1 leaf' in workspace.log_text()


def test_stop_during_preflight_does_not_replace_existing_caches(workspace, model, run_main):
    cache = workspace.root / 'cache'
    cache.mkdir(exist_ok=True)
    translation = cache / 'translation_cache.json'
    verification = cache / 'verification_cache.json'
    translation.write_text('SENTINEL-T', encoding='utf-8')
    verification.write_text('SENTINEL-V', encoding='utf-8')

    def probe():
        shutdown.signal_handler(signal.SIGINT, None)

    model.on_probe = probe
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERRUPTED
    assert translation.read_text(encoding='utf-8') == 'SENTINEL-T'
    assert verification.read_text(encoding='utf-8') == 'SENTINEL-V'


def test_soft_stop_during_compaction_keeps_accepted_progress(
        workspace, model, run_main, monkeypatch):
    original = ProgressStore.maybe_vacuum
    seen = {}

    def vacuum(self):
        shutdown.signal_handler(signal.SIGINT, None)
        original(self)
        seen['returned'] = True

    monkeypatch.setattr(ProgressStore, 'maybe_vacuum', vacuum)
    assert run_main(*TRANSLATE_NO_CACHE) == EXIT_INTERRUPTED
    assert seen.get('returned') is True
    assert _accepted(workspace, 'translated')


def test_soft_stop_during_preflight_does_not_start_the_pipeline(workspace, model, run_main):
    def probe():
        shutdown.signal_handler(signal.SIGINT, None)

    model.on_probe = probe
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERRUPTED
    assert model.model_calls == []
    usage = workspace.read_json('result/sample.json/usage.json')
    assert any(attempt['stage'] == USAGE_STAGE_PREFLIGHT for attempt in usage['attempts'])
    assert _translation_attempts(usage) == []


def test_repeated_stop_during_preflight_records_no_success(workspace, model, run_main):
    def probe():
        shutdown.signal_handler(signal.SIGINT, None)
        shutdown.signal_handler(signal.SIGINT, None)

    model.on_probe = probe
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERRUPTED
    assert model.model_calls == []
    usage = workspace.read_json('result/sample.json/usage.json')
    assert not any(
        attempt['stage'] == USAGE_STAGE_PREFLIGHT and attempt['outcome'] == 'success'
        for attempt in usage['attempts']
    )


def test_soft_stop_during_validation_still_accepts_the_reply(
        workspace, model, run_main, monkeypatch):
    original = processor_module.validate_model_reply

    def validate(*args, **kwargs):
        shutdown.signal_handler(signal.SIGINT, None)
        return original(*args, **kwargs)

    monkeypatch.setattr(processor_module, 'validate_model_reply', validate)
    assert run_main(*TRANSLATE_NO_CACHE) == EXIT_INTERRUPTED
    assert len(model.model_calls) == 1
    title = json.dumps(['ui', 'title'], separators=(',', ':'))
    assert title in _accepted(workspace, 'translated')


def test_stop_before_verification_does_not_mark_the_finished_stage(
        workspace, model, run_main, monkeypatch):
    original = FilePipeline._run_stage

    def run_stage(self, entry, stage, *args, **kwargs):
        result = original(self, entry, stage, *args, **kwargs)
        if stage == STAGE_TRANSLATED:
            shutdown.signal_handler(signal.SIGINT, None)
        return result

    monkeypatch.setattr(FilePipeline, '_run_stage', run_stage)
    assert run_main(*RUN, '--no-cache') == EXIT_INTERRUPTED
    log = workspace.log_text()
    assert 'not starting verification for sample.json' in log
    assert 'ended by the stop request' not in log
    assert workspace.exists(workspace.result('translated'))
    assert not workspace.exists(workspace.result('redacted'))


def test_stop_before_the_next_manifest_file(workspace, model, run_main, monkeypatch):
    workspace.write_json('later.json', {'text': 'Later file'})
    workspace.write_text(
        'job.toml',
        '[[targets]]\noriginal="sample.json"\n[[targets]]\noriginal="later.json"\n',
    )
    original = FilePipeline.process

    def process(self, entry, *args, **kwargs):
        outcome = original(self, entry, *args, **kwargs)
        shutdown.signal_handler(signal.SIGINT, None)
        return outcome

    monkeypatch.setattr(FilePipeline, 'process', process)
    assert run_main('run', '--target', 'job.toml', '--no-cache') == EXIT_INTERRUPTED
    log = workspace.log_text()
    assert 'not starting later.json' in log
    assert workspace.exists(workspace.result('final', target='job.toml'))
    assert not workspace.exists(
        workspace.result('final', relative='later.json', target='job.toml')
    )


def test_signal_during_finalization_does_not_save_caches(
        workspace, model, run_main, monkeypatch):
    def interrupt(call_number):
        if call_number == 1:
            shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = interrupt
    original = StageResumeSession.flush_for_shutdown

    def flushing(self):
        shutdown.signal_handler(signal.SIGINT, None)
        original(self)

    monkeypatch.setattr(StageResumeSession, 'flush_for_shutdown', flushing)
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERRUPTED
    assert not workspace.exists('cache/translation_cache.json')
    assert not workspace.exists('cache/verification_cache.json')
