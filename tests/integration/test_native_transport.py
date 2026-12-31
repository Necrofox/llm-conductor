"""Prepared requests through CLI JSONL, leaf selection and intercepted HTTP."""
import hashlib
import json
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest
import requests
import responses

from llm_conductor.cli.main import _dispatch_native, _native_read_services
from llm_conductor.cli.native_jobs import JobOptions, NativeJobResolver
from llm_conductor.core.circuit_breaker import ConsecutiveFailureTracker
from llm_conductor.exceptions import RunInterrupted
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_acceptance import (
    BlockedLeaf,
    Candidate,
    CandidateSource,
    LeafAddress,
    LeafAssessment,
)
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_identity import (
    output_digest,
    source_digest,
    stage_fingerprint,
)
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import NativeGlossary, prepare_native_request
from llm_conductor.l10n.native_validation import LeafValidator, ResponsePolicy
from llm_conductor.l10n.processor import NativeLeafProcessor
from llm_conductor.native_config import NativeProfile
from tests.support import OLLAMA_URL, OPENAI_URL, StubConfig, ollama_reply, openai_reply


def leaf(settings, stage='transform', text=' <b>Open</b> '):
    settings.setdefault(stage, {}).setdefault('prompts', {'system': '', 'user': '{TEXT}'})
    profile = NativeProfile.from_toml(settings, environ={})
    config = profile.stages[stage]
    prompt = compile_prompt(stage, config.system, config.user)
    glossary = NativeGlossary.compile(None)
    request = prepare_native_request(stage=config, template=prompt, relative_path='job.json', path=KeyPath(('x',)),
                                     value=text, original=text, context=NativeContext.compile(None),
                                     glossary=glossary, rules=profile.content)
    validator = LeafValidator(request, ResponsePolicy.resolve(profile.validation, profile.content, glossary))
    fingerprint = stage_fingerprint(config, prompt, profile.content, source_digest({'x': text}))
    draft = source_digest({'x': text}) if stage == 'refine' else None
    return config.api, LeafAssessment(validator, fingerprint.digest, draft_digest=draft)


@pytest.mark.parametrize('protocol,url,reply', [('ollama', OLLAMA_URL, ollama_reply),
                                                ('openai', OPENAI_URL, openai_reply)])
def test_preview_matches_serialized_http_and_retry(tmp_path, make_config, http, protocol, url, reply):
    config = make_config()
    folder = tmp_path / 'native'
    folder.mkdir()
    conductor = folder / 'conductor.toml'
    conductor.write_text('schema_version=10\n', encoding='utf-8')
    settings = (f'schema_version=10\n[transform.api]\nprotocol="{protocol}"\nendpoint="{url}"\n'
                'model="fixture"\nkeep_alive="3m"\napi_key="sentinel-secret"\nmax_attempts=2\n'
                '[transform.prompts]\nuser="Text: {TEXT}"\nsystem="Task"\n')
    (folder / 'profile.toml').write_text(settings, encoding='utf-8')
    source = folder / 'job.json'
    source.write_text('{"x":" <b>Open</b> "}', encoding='utf-8')
    output = folder / 'requests.jsonl'
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source), '--stage', 'transform',
                             '--dry-run', '--preview-output', str(output)]) == 0
    assert not http.calls
    preview = json.loads(output.read_text(encoding='utf-8'))
    assert 'sentinel-secret' not in str(preview)
    reader, _, _ = _native_read_services(30, 100, 'INFO')
    resolver = NativeJobResolver(reader, _native_read_services, environ={})
    job = resolver.resolve(str(source), str(conductor), JobOptions(stage='transform'))
    prepared = resolver.prepare(job, can_call_api=True)
    item = prepared.entries[0]
    endpoint = item.profile.stages['transform'].api
    assessment = item.assess('transform', KeyPath(('x',)), prepared.prefix_catalog)
    request = assessment.validator.request
    http.add(responses.POST, url, body=requests.ConnectionError('retry'))
    http.add(responses.POST, url, json=reply(request.masked_text.replace('Open', 'OK')))
    bad = Candidate(CandidateSource.CACHE, assessment.proof.request_key, 'lost tags')
    with patch('llm_conductor.core.api_client.build_model_payload', side_effect=AssertionError('rebuilt')), \
            patch('llm_conductor.core.api_client._wait_backoff'):
        result = NativeLeafProcessor(config, endpoint).process(assessment, [bad])
    assert result.accepted and result.answer.value == ' <b>OK</b> '
    assert len(result.rejected) == 1 and len(http.calls) == 2
    for call in http.calls:
        wire = json.loads(call.request.body)
        assert wire == preview['payload'] == request.payload
        if protocol == 'ollama':
            assert wire.pop('keep_alive') == '3m'
        else:
            assert call.request.headers['Authorization'] == 'Bearer sentinel-secret'
        material = {'stage': 'transform', 'protocol': protocol, 'endpoint': call.request.url,
                    'payload': wire, 'input_text': ' <b>Open</b> ', 'content_digest': request.content_digest}
        encoded = json.dumps(['request', 10, material], sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        assert hashlib.sha256(encoded.encode()).hexdigest() == preview['request_key'] == result.proof.request_key


@pytest.mark.parametrize('stage,operation', [('transform', 'translation'), ('refine', 'verification')])
def test_reuse_rejection_and_attempt_accounting(make_config, http, stage, operation):
    config = make_config()
    endpoint, assessment = leaf({'schema_version': 10, stage: {'api': {'endpoint': OLLAMA_URL},
                                                                'prompts': {'system': '', 'user': '{TEXT}'}}}, stage)
    processor = NativeLeafProcessor(config, endpoint)
    key = assessment.proof.request_key
    bad = Candidate(CandidateSource.CACHE, key, 'bad')
    good = Candidate(CandidateSource.DEDUP, key, ' <b>Yes</b> ')
    assert processor.process(assessment, [bad, good]).source == CandidateSource.DEDUP
    assert not http.calls
    http.add(responses.POST, OLLAMA_URL, json=ollama_reply('missing'))
    result = processor.process(assessment, [bad])
    assert not result.accepted and result.answer.value is None
    assert result.result_source is None
    metrics = config.metrics.get_snapshot()[operation]
    assert metrics['total_requests'] == metrics['rejected_responses'] == len(http.calls) == 1
    http.add(responses.POST, OLLAMA_URL, json={})
    assert not processor.process(assessment, []).accepted
    assert len(http.calls) == 2


def test_transport_mismatch_and_interruption(make_config, http):
    config = make_config()
    endpoint, assessment = leaf({'schema_version': 10, 'transform': {'prompts': {'system': '', 'user': '{TEXT}'}}})
    with pytest.raises(ValueError, match='endpoint'):
        NativeLeafProcessor(config, replace(endpoint, endpoint=OPENAI_URL)).process(assessment, [])
    heartbeat = Mock()
    with patch('llm_conductor.l10n.processor.raise_if_stop_requested', side_effect=[None, RunInterrupted('SIGINT')]), \
            pytest.raises(RunInterrupted):
        NativeLeafProcessor(config, endpoint, heartbeat).process(assessment, [])
    heartbeat.note_leaf.assert_not_called()
    assert not http.calls


@pytest.mark.parametrize('protocol', ['ollama', 'openai'])
@pytest.mark.parametrize('failure,attempts', [('malformed', 1), ('400', 1), ('500', 2), ('network', 2),
                                               ('invalid_url', 1), ('json', 1)])
def test_native_failures_are_safe_at_every_level(http, capsys, protocol, failure, attempts):
    config = StubConfig(is_debug_mode=True)
    url = 'https://fixture.invalid/chat?token=URL_SENTINEL'
    api = {'protocol': protocol, 'endpoint': url, 'api_key': 'KEY_SENTINEL', 'max_attempts': 2}
    endpoint, assessment = leaf({'schema_version': 10, 'transform': {'api': api}}, text='INPUT_SENTINEL')
    if failure == 'malformed':
        http.add(responses.POST, url, json={'message': 'BODY_SENTINEL', 'choices': ['BODY_SENTINEL']})
    elif failure == 'json':
        http.add(responses.POST, url, body='JSON_SENTINEL')
    elif failure == 'network':
        http.add(responses.POST, url, body=requests.ConnectionError('NETWORK_SENTINEL'))
    elif failure == 'invalid_url':
        http.add(responses.POST, url, body=requests.exceptions.InvalidURL('INVALID_SENTINEL'))
    else:
        http.add(responses.POST, url, status=int(failure), json={'error': 'ERROR_SENTINEL'})
    with patch('llm_conductor.core.api_client._wait_backoff'):
        result = NativeLeafProcessor(config, endpoint).process(assessment, [])
    assert len(http.calls) == attempts
    assert not result.accepted
    assert result.answer.result.reason == ('parse' if failure in ('json', 'malformed') else 'network')
    assert config.logger.messages('DEBUG') and (config.logger.messages('WARNING') or config.logger.messages('ERROR'))
    if failure in ('400', '500'):
        assert config.logger.contains(failure)
    assert not config.logger.contains('SENTINEL')
    assert 'SENTINEL' not in str(capsys.readouterr())


@pytest.mark.parametrize('protocol,url,reply', [('ollama', OLLAMA_URL, ollama_reply),
                                                 ('openai', OPENAI_URL, openai_reply)])
@pytest.mark.parametrize('validation,content,protected', [
    ({}, {}, True), ({'enabled': False}, {}, False), ({}, {'protect_pattern': ''}, False),
    ({}, {'protect_pattern': r'\r?\n'}, True),
])
def test_untrimmed_wire_validation(http, protocol, url, reply, validation, content, protected):
    api = {'protocol': protocol, 'endpoint': url, 'api_key': 'fixture'}
    endpoint, assessment = leaf({'schema_version': 10, 'transform': {'api': api}, 'content': content,
                                 'validation': validation}, text=' \tOpen  ')
    processor = NativeLeafProcessor(StubConfig(), endpoint)
    for newline in ('\n', '\r\n'):
        for raw in (newline + 'OK', 'O' + newline + 'K', 'OK' + newline, '  OK\t', ' \t '):
            http.add(responses.POST, url, json=reply(raw))
            result = processor.process(assessment, [])
            assert result.answer == assessment.validator.raw(raw)
            if not raw.strip():
                assert not result.accepted
            elif protected and newline in raw:
                assert result.answer.result.reason == 'newline_in_reply'
            else:
                assert result.accepted and result.answer.value == ' \t' + raw.strip() + '  '


@pytest.mark.parametrize('source,counter', [(CandidateSource.CACHE, 'cache_hit'), (CandidateSource.DEDUP, 'dedup'),
                                            (CandidateSource.PROGRESS, 'resume'), (CandidateSource.CORRECTION, 'resume')])
def test_processor_reuse_reports_warnings_and_one_hit(http, source, counter):
    policy = {'tag_nesting': {'enabled': True},
              'scripts': {'enabled': True, 'allowed': ['cyrillic'], 'latin_policy': 'warn'}}
    endpoint, assessment = leaf({'schema_version': 10, 'validation': policy}, text='<b>дом')
    config = StubConfig()
    heartbeat = Mock()
    processor = NativeLeafProcessor(config, endpoint, heartbeat)
    proof = assessment.proof
    candidate = Candidate(source, proof.request_key, '<b>Z', proof, output_digest('<b>Z'))
    result = processor.process(assessment, [replace(candidate, revoked=True), candidate])
    assert result.accepted and result.warnings == ('tag_nesting_skipped', 'unexpected_latin')
    assert result.assessment.address.path == ('x',) and len(result.rejected) == 1
    heartbeat.note_leaf.assert_called_once_with()
    heartbeat.set_activity.assert_not_called()
    assert not http.calls
    counts = config.usage_ledger.stage_activity()['translation']
    assert counts[counter] == sum(counts[k] for k in ('cache_hit', 'dedup', 'resume', 'api_attempts')) == 1


@pytest.mark.parametrize('body,reason', [({}, 'parse'), (ollama_reply('lost tags'), 'tag_marker_mismatch')])
def test_breaker_reports_first_trip_then_stop_and_blocked_never_calls(http, body, reason):
    endpoint, assessment = leaf({'schema_version': 10, 'transform': {'api': {'endpoint': OLLAMA_URL}}})
    config = StubConfig(circuit_breaker=ConsecutiveFailureTracker(1))
    processor = NativeLeafProcessor(config, endpoint)
    blocked = BlockedLeaf(LeafAddress('job.json', ('x',), 'refine'), assessment.policy)
    assert processor.process(blocked, []).answer.result.reason == 'dependency_missing'
    http.add(responses.POST, OLLAMA_URL, json=body)
    initial = processor.process(assessment, [])
    assert initial.breaker_tripped and initial.answer.result.reason == reason
    stopped = processor.process(assessment, [])
    assert stopped.breaker_tripped and stopped.answer.result.reason == 'forced_stop'
    assert assessment.select([]).answer.result.reason == 'candidate_unavailable'
    assert sum('Circuit breaker tripped' in message for message in config.logger.messages('ERROR')) == 1
    assert len(http.calls) == 1
