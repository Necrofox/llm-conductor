# -*- coding: utf-8 -*-
"""
Integration tests for the HTTP layer: call_model_api / make_request_with_retry /
check_api_availability on top of responses (no real network).

Failure policy §4.3: a request or parsing failure does not raise;
call_model_api() returns a CallOutcome with success=False and text = the
original value. A stop raises RunInterrupted.
"""
import json
import signal
import time

import pytest
import requests
import responses

from llm_conductor.cli.validators import check_api_availability
from llm_conductor.constants import (
    DEFAULT_OPENAI_PREFLIGHT_MAX_TOKENS,
    HTTP_WAIT_POLL_SEC,
    MAX_RETRY_AFTER_SECONDS,
    MODE_STRICT,
    MODE_STYLE,
    MODE_VERIFICATION,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    SAMPLING_OMITTABLE_PARAMETERS,
)
from llm_conductor.core import shutdown
from llm_conductor.core.api_client import (
    CallOutcome,
    build_model_payload,
    call_model_api,
    translate_key,
    verify_key,
)
from llm_conductor.exceptions import RunInterrupted
from llm_conductor.l10n.context import KeyPath, LinguisticContext
from llm_conductor.l10n.preview import PreviewSelection
from llm_conductor.l10n.processor import RecursiveProcessor
from tests.support import OLLAMA_URL, OPENAI_URL, ollama_reply, openai_reply


def _runtime(config, **overrides):
    runtime = config.get_translation_config_for_mode(MODE_STYLE)
    runtime.update(overrides)
    return runtime


def _metrics(config, operation=OPERATION_TRANSLATION):
    return config.metrics.get_snapshot()[operation]


def _sent_json(http, index=0):
    return json.loads(http.calls[index].request.body)


def _openai_config(make_config, **overrides):
    return make_config(translation__api__type="openai", translation__api__url=OPENAI_URL,
                       translation__api__key="sk-test", **overrides)


@pytest.mark.parametrize('mode', [MODE_STRICT, MODE_STYLE, MODE_VERIFICATION])
@pytest.mark.parametrize('field, before, after, before_omit, after_omit, calls', [
    ('max_tokens_param', 'max_tokens', 'max_completion_tokens', (), (), 2),
    ('top_k', 40, 60, (), (), 1),
    ('repeat_penalty', 1.0, 1.2, (), (), 1),
    ('num_ctx', 2048, 4096, (), (), 1),
    ('max_tokens_param', 'max_tokens', 'max_completion_tokens', ('num_predict',), ('num_predict',), 1),
    ('top_k', 40, 40, (), ('top_k',), 1),
    ('stop', [], [], (), ('stop',), 1),
    ('temperature', 0.3, 0.7, (), (), 2),
])
def test_openai_warm_cache_tracks_only_effective_sampling(
        make_config, http, mode, field, before, after, before_omit, after_omit, calls):
    stage = OPERATION_VERIFICATION if mode == MODE_VERIFICATION else OPERATION_TRANSLATION
    operation = verify_key if mode == MODE_VERIFICATION else translate_key
    if field == 'max_tokens_param':
        setting = f'{stage}__api__{field}'
    elif field == 'stop' or mode == MODE_VERIFICATION:
        setting = f'{stage}__sampling__{field}'
    else:
        setting = f'{stage}__sampling__{mode}__{field}'

    def configured(value, omitted):
        return make_config(**{
            f'{stage}__api__type': 'openai', f'{stage}__api__url': OPENAI_URL,
            f'{stage}__api__key': 'test-key',
            f'{stage}__sampling__omit_parameters': list(omitted),
            setting: value, 'validation__enabled': False,
        })

    def process(config):
        preview = PreviewSelection(output_path='preview.jsonl')
        processor = RecursiveProcessor(config, LinguisticContext(config, ()), preview=preview)
        runtime = (config.get_verification_config() if mode == MODE_VERIFICATION
                   else config.get_translation_config_for_mode(mode))
        result = processor.traverse(
            data={'title': 'Hello'}, current_path=KeyPath(()), process_func=operation,
            glossary={}, runtime_config=runtime, mode=mode,
            original_data={'title': 'Hello'} if mode == MODE_VERIFICATION else None,
            is_verification=mode == MODE_VERIFICATION,
        )
        assert result == {'title': 'Привет'}
        return json.loads(preview.jsonl_text())['payload']

    http.post(OPENAI_URL, json=openai_reply('Привет'))
    first = configured(before, before_omit)
    first_payload = process(first)
    assert len(http.calls) == 1
    assert _sent_json(http) == first_payload
    assert first.cache_manager.save(stage)

    changed = configured(after, after_omit)
    assert changed.cache_manager.load(stage)
    changed_payload = process(changed)
    assert len(http.calls) == calls
    assert (first_payload == changed_payload) is (calls == 1)
    assert _sent_json(http, -1) == changed_payload
    assert changed.cache_manager.save(stage)

    restored = configured(before, before_omit)
    assert restored.cache_manager.load(stage)
    assert process(restored) == first_payload
    assert len(http.calls) == calls


@pytest.mark.parametrize('mode', [MODE_STRICT, MODE_STYLE])
@pytest.mark.parametrize('field, changed_value, omitted, calls', [
    ('max_tokens_param', 'max_completion_tokens', False, 2),
    ('top_k', 60, False, 1),
    ('max_tokens_param', 'max_completion_tokens', True, 1),
])
def test_openai_in_run_dedup_uses_the_same_effective_sampling(
        make_config, http, mode, field, changed_value, omitted, calls):
    config = _openai_config(
        make_config, cache__enabled=False, validation__enabled=False,
        translation__sampling__omit_parameters=['num_predict'] if omitted else [],
    )
    processor = RecursiveProcessor(config, LinguisticContext(config, ()))
    runtime = config.get_translation_config_for_mode(mode)
    http.post(OPENAI_URL, json=openai_reply('Привет'))

    def process(key, effective):
        return processor.traverse(
            data={key: 'Hello'}, current_path=KeyPath(()), process_func=translate_key,
            glossary={}, runtime_config=effective, mode=mode,
        )

    assert process('first', runtime) == {'first': 'Привет'}
    assert process('second', dict(runtime, **{field: changed_value})) == {'second': 'Привет'}
    assert len(http.calls) == calls
    assert processor.get_stats_summary()['deduplicated_leaves'] == (1 if calls == 1 else 0)


# ============================================================================
# Successful requests
# ============================================================================

def test_ollama_translation_roundtrip(make_config, http):
    config = make_config(translation__prompts__system="SYS")
    http.post(OLLAMA_URL, json=ollama_reply("  Привет, мир  ", 11, 4))

    result = translate_key("Hello, world", config, _runtime(config))

    assert result.text == "Привет, мир"                  # model reply is strip()'d
    assert result.success is True
    sent = _sent_json(http)
    assert sent["model"] == "test-model"
    assert sent["messages"][0] == {"role": "system", "content": "SYS"}
    # prompt and value are concatenated without a separator (§9.1)
    assert sent["messages"][1]["content"] == "Translate the text: Hello, world"
    assert "Authorization" not in http.calls[0].request.headers
    metrics = _metrics(config)
    assert (metrics['total_requests'], metrics['failed_requests']) == (1, 0)
    assert (metrics['prompt_tokens'], metrics['completion_tokens']) == (11, 4)


def test_openai_request_carries_bearer_key(make_config, http):
    config = make_config(translation__api__type="openai", translation__api__url=OPENAI_URL,
                         translation__api__key="sk-test")
    http.post(OPENAI_URL, json=openai_reply("Привет"))

    result = translate_key("Hello", config, _runtime(config))

    assert result.text == "Привет"
    assert http.calls[0].request.headers["Authorization"] == "Bearer sk-test"
    assert "max_tokens" in _sent_json(http)


def test_claude_request_sends_temperature_and_omits_top_p(make_config, http):
    """Claude-compatible endpoints reject top_p; the profile drops it itself."""
    config = _openai_config(
        make_config, logging__level="DEBUG",
        translation__sampling__omit_parameters=["top_p"],
    )
    http.post(OPENAI_URL, json=openai_reply("Привет"))

    assert translate_key("Hello", config, _runtime(config)).success is True
    body = _sent_json(http)
    assert body["temperature"] == _runtime(config)["temp"]
    assert "top_p" not in body
    assert config.logger.contains("top_p=omitted", level="DEBUG")
    assert config.logger.contains(f"configured {_runtime(config)['top_p']!r}", level="DEBUG")


@pytest.mark.parametrize("provider", ["ollama", "openai"])
def test_omitted_num_predict_drops_the_transport_reply_limit(make_config, http, provider):
    overrides = {"translation__sampling__omit_parameters": ["num_predict"]}
    if provider == "openai":
        config = _openai_config(
            make_config, translation__api__max_tokens_param="max_completion_tokens", **overrides,
        )
        url, reply = OPENAI_URL, openai_reply("Привет")
    else:
        config = make_config(**overrides)
        url, reply = OLLAMA_URL, ollama_reply("Привет")
    http.post(url, json=reply)

    assert translate_key(
        "Hello", config, _runtime(config, api_type=provider, api_url=url, api_key="sk-test"),
    ).success is True
    body = _sent_json(http)
    if provider == "ollama":
        assert "num_predict" not in body["options"]
        assert "temperature" in body["options"]
    else:
        assert "max_completion_tokens" not in body
        assert "max_tokens" not in body
        assert "temperature" in body
        assert "top_p" in body


def test_verification_omission_does_not_change_the_translation_request(make_config, http):
    config = make_config(verification__sampling__omit_parameters=["top_p"])
    http.post(OLLAMA_URL, json=ollama_reply("Привет"))

    translate_key("Hello", config, _runtime(config))

    assert "top_p" in _sent_json(http)["options"]
    assert config.get_verification_config()["omit_parameters"] == ["top_p"]
    assert _runtime(config)["omit_parameters"] == []


def test_openai_request_uses_max_completion_tokens_from_api_section(make_config, http):
    config = _openai_config(make_config, translation__api__max_tokens_param="max_completion_tokens")
    http.post(OPENAI_URL, json=openai_reply("Привет"))

    assert translate_key("Hello", config, _runtime(config)).success is True
    body = _sent_json(http)
    assert body["max_completion_tokens"] == config.get_translation_config_for_mode(MODE_STYLE)["num_predict"]
    assert "max_tokens" not in body


def test_ollama_request_sends_keep_alive_at_top_level(make_config, http):
    config = make_config(translation__api__keep_alive="5m")
    http.post(OLLAMA_URL, json=ollama_reply("Привет"))

    assert translate_key("Hello", config, _runtime(config)).success is True
    body = _sent_json(http)
    assert body["keep_alive"] == "5m"
    assert "keep_alive" not in body["options"]


def test_ollama_request_omits_blank_keep_alive(make_config, http):
    config = make_config(translation__api__keep_alive="")
    http.post(OLLAMA_URL, json=ollama_reply("Привет"))

    assert translate_key("Hello", config, _runtime(config)).success is True
    body = _sent_json(http)
    assert "keep_alive" not in body
    assert "keep_alive" not in body["options"]


def test_verification_returns_call_outcome(make_config, http):
    config = make_config()
    http.post(OLLAMA_URL, json=ollama_reply("Проверено"))

    outcome = verify_key("Проверить", config, config.get_verification_config())
    assert outcome.text == "Проверено"
    assert outcome.success is True
    assert outcome.failure_kind is None
    assert outcome.usage_attempt_id is not None
    assert _metrics(config, OPERATION_VERIFICATION)['total_requests'] == 1


@pytest.mark.parametrize("operation", [OPERATION_TRANSLATION, OPERATION_VERIFICATION])
def test_blank_value_makes_no_request(make_config, http, operation):
    config = make_config()

    outcome = call_model_api("   ", operation, config, _runtime(config))

    assert outcome == CallOutcome("   ", True, None)
    assert len(http.calls) == 0


@pytest.mark.characterization(
    reason="unknown runtime api_type is swapped for ollama instead of raising")
def test_unknown_api_type_falls_back_to_ollama(make_config, http):
    config = make_config()
    http.post(OLLAMA_URL, json=ollama_reply("Привет"))

    assert translate_key("Hello", config, _runtime(config, api_type="grpc")).text == "Привет"
    assert config.logger.contains("Falling back to 'ollama'", level='WARNING')


# ============================================================================
# Retries and exhausted attempts
# ============================================================================

def _assert_backoff(delays, expected):
    """Each expected delay is the sum of the poll steps that waited it out."""
    cursor = 0
    for target in expected:
        total = 0.0
        while cursor < len(delays) and total + 1e-9 < target:
            total += delays[cursor]
            cursor += 1
        assert total == pytest.approx(target)
    assert cursor == len(delays)


def test_retry_with_exponential_backoff_then_success(make_config, http, no_sleep):
    config = make_config(translation__api__max_retries=3, translation__api__retry_backoff_factor=2)
    http.post(OLLAMA_URL, status=500)
    http.post(OLLAMA_URL, status=503)
    http.post(OLLAMA_URL, json=ollama_reply("Привет"))

    assert translate_key("Hello", config, _runtime(config)).text == "Привет"
    assert len(http.calls) == 3
    _assert_backoff(no_sleep, [1, 2])                 # backoff_factor ** attempt


def test_soft_stop_keeps_a_successful_response_and_skips_retries(make_config, http, no_sleep):
    config = make_config(translation__api__max_retries=3)

    def answer(_request):
        shutdown.signal_handler(signal.SIGINT, None)
        return (200, {}, json.dumps(ollama_reply("Привет")))

    http.add_callback(responses.POST, OLLAMA_URL, callback=answer)

    assert translate_key("Hello", config, _runtime(config)).text == "Привет"
    assert len(http.calls) == 1
    assert no_sleep == []


def test_soft_stop_after_a_transport_error_does_not_retry(make_config, http, no_sleep):
    config = make_config(translation__api__max_retries=3)

    def fail(_request):
        shutdown.signal_handler(signal.SIGINT, None)
        return (500, {}, '{"error":"down"}')

    http.add_callback(responses.POST, OLLAMA_URL, callback=fail)

    with pytest.raises(RunInterrupted) as exc:
        translate_key("Hello", config, _runtime(config))

    assert not exc.value.forced
    assert len(http.calls) == 1
    assert no_sleep == []


def test_soft_stop_on_timeout_does_not_retry(make_config, http, no_sleep):
    config = make_config(translation__api__max_retries=3)

    def fail(_request):
        shutdown.signal_handler(signal.SIGINT, None)
        raise requests.Timeout('slow')

    http.add_callback(responses.POST, OLLAMA_URL, callback=fail)

    with pytest.raises(RunInterrupted):
        translate_key('Hello', config, _runtime(config))

    assert len(http.calls) == 1
    assert no_sleep == []


def test_soft_stop_during_backoff_ends_on_the_next_poll(make_config, http, monkeypatch):
    config = make_config(translation__api__max_retries=3)
    delays = []

    def sleep(seconds):
        delays.append(seconds)
        shutdown.signal_handler(signal.SIGINT, None)

    monkeypatch.setattr(time, 'sleep', sleep)
    http.post(OLLAMA_URL, status=429, headers={'Retry-After': '30'})

    with pytest.raises(RunInterrupted):
        translate_key('Hello', config, _runtime(config))

    assert len(http.calls) == 1
    assert delays
    assert sum(delays) <= HTTP_WAIT_POLL_SEC


def test_repeated_stop_does_not_accept_the_response_body(make_config, http):
    config = make_config()

    def answer(_request):
        shutdown.signal_handler(signal.SIGINT, None)
        shutdown.signal_handler(signal.SIGINT, None)
        return (200, {}, json.dumps(ollama_reply("Привет")))

    http.add_callback(responses.POST, OLLAMA_URL, callback=answer)

    with pytest.raises(RunInterrupted) as exc:
        translate_key("Hello", config, _runtime(config))

    assert not exc.value.forced
    assert len(http.calls) == 1


def test_abandoned_retry_records_both_started_attempts(make_config, http, no_sleep):
    config = make_config(translation__api__max_retries=3)
    http.post(OLLAMA_URL, status=500)

    def abandon(_request):
        shutdown.signal_handler(signal.SIGINT, None)
        shutdown.signal_handler(signal.SIGINT, None)
        return (200, {}, json.dumps(ollama_reply('unused')))

    http.add_callback(responses.POST, OLLAMA_URL, callback=abandon)
    with pytest.raises(RunInterrupted):
        translate_key('Hello', config, _runtime(config))
    attempts = config.usage_ledger.build_export()['attempts']
    assert [item['attempt'] for item in attempts] == [1, 2]
    assert [item['failure_kind'] for item in attempts] == ['network', 'interrupted']
    assert all(item['usage_unknown'] and item['outcome'] == 'failed' for item in attempts)
    assert len(http.calls) == 2


def test_stop_before_admission_records_no_api_attempt(make_config, http):
    config = make_config()
    shutdown._shutdown_manager.request_shutdown()
    with pytest.raises(RunInterrupted):
        translate_key('Hello', config, _runtime(config))
    assert config.usage_ledger.build_export()['attempts'] == []
    assert len(http.calls) == 0


def test_exhausted_retries_degrade_to_original_and_count_failure(make_config, http, no_sleep):
    config = make_config(translation__api__max_retries=3)
    http.post(OLLAMA_URL, status=500)

    assert translate_key("Hello", config, _runtime(config)).text == "Hello"
    assert len(http.calls) == 3
    _assert_backoff(no_sleep, [1, 2])                 # no wait after the last attempt
    metrics = _metrics(config)
    assert (metrics['total_requests'], metrics['failed_requests']) == (1, 1)
    assert config.logger.contains("API request failed", level='WARNING')


def test_connection_error_is_retried_and_degrades(make_config, http, no_sleep):
    """URL not registered in responses — ConnectionError on every attempt."""
    config = make_config(translation__api__url="http://unreachable.test/api/chat",
                         translation__api__max_retries=2)

    assert translate_key("Hello", config, _runtime(config)).text == "Hello"
    assert _metrics(config)['failed_requests'] == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_task25_client_errors_are_not_retried(make_config, http, no_sleep, status):
    config = make_config(translation__api__max_retries=3)
    http.post(OLLAMA_URL, status=status)

    translate_key("Hello", config, _runtime(config))

    assert len(http.calls) == 1
    assert no_sleep == []


# ============================================================================
# Invalid replies
# ============================================================================

@pytest.mark.parametrize("reply", [
    ollama_reply(""),                    # empty text
    {"unexpected": "shape"},             # no message — empty text
])
def test_empty_model_answer_degrades_to_original(make_config, http, reply):
    config = make_config()
    http.post(OLLAMA_URL, json=reply)

    assert translate_key("Hello", config, _runtime(config)).text == "Hello"
    assert config.logger.contains("API returned invalid response", level='WARNING')


def test_non_json_body_degrades_to_original(make_config, http):
    config = make_config()
    http.post(OLLAMA_URL, body="<html>502 Bad Gateway</html>", content_type="text/html")

    assert translate_key("Hello", config, _runtime(config)).text == "Hello"
    assert config.logger.contains("Failed to parse response", level='ERROR')


def test_openai_reply_without_choices_degrades_to_original(make_config, http):
    config = make_config(translation__api__type="openai", translation__api__url=OPENAI_URL,
                         translation__api__key="sk-test")
    http.post(OPENAI_URL, json={"error": {"message": "model not found"}})

    assert translate_key("Hello", config, _runtime(config)).text == "Hello"


def test_task2_parse_failure_counts_as_failed_request(make_config, http):
    config = make_config()
    http.post(OLLAMA_URL, body="<html>502</html>", content_type="text/html")

    translate_key("Hello", config, _runtime(config))

    assert _metrics(config)['failed_requests'] == 1


def test_task2_empty_answer_counts_as_failed_request(make_config, http):
    config = make_config()
    http.post(OLLAMA_URL, json=ollama_reply(""))

    translate_key("Hello", config, _runtime(config))

    assert _metrics(config)['failed_requests'] == 1


def test_task2_incomplete_runtime_config_degrades_instead_of_raising(make_config, http):
    """A caller bug that drops a runtime_config key degrades like any other
    failure instead of raising KeyError - no route is registered here, so
    the request itself still fails and falls back to the original value."""
    config = make_config()
    runtime = _runtime(config)
    del runtime['temp']

    assert translate_key("Hello", config, runtime).text == "Hello"


# ============================================================================
# Provider reports the problem itself: truncation and model refusal
# ============================================================================

def test_ollama_length_done_reason_degrades_and_is_not_cached_as_success(make_config, http):
    config = make_config()
    http.post(OLLAMA_URL, json={**ollama_reply("Обрез"), "done_reason": "length"})

    outcome = translate_key("Hello", config, _runtime(config))

    assert outcome == CallOutcome("Hello", False, "truncated")
    assert _metrics(config)['truncated_responses'] == 1
    assert _metrics(config)['failed_requests'] == 1


def test_openai_length_finish_reason_degrades(make_config, http):
    config = _openai_config(make_config)
    http.post(OPENAI_URL, json={
        "choices": [{"message": {"content": "Обрез"}, "finish_reason": "length"}],
    })

    outcome = translate_key("Hello", config, _runtime(config))

    assert outcome == CallOutcome("Hello", False, "truncated")
    assert _metrics(config)['truncated_responses'] == 1


def test_openai_refusal_degrades_and_is_not_truncated(make_config, http):
    config = _openai_config(make_config)
    http.post(OPENAI_URL, json={
        "choices": [{"message": {"content": None, "refusal": "I can't help with that."}}],
    })

    outcome = translate_key("Hello", config, _runtime(config))

    assert outcome == CallOutcome("Hello", False, "refusal")
    assert _metrics(config)['refusal_responses'] == 1


# ============================================================================
# check_api_availability (preflight)
# ============================================================================

def test_preflight_ok_sends_minimal_test_payload(make_config, http):
    config = make_config()
    http.post(OLLAMA_URL, json=ollama_reply("ok"))

    assert check_api_availability(OLLAMA_URL, "test-model", "ollama", config) is True
    assert _sent_json(http)["options"] == {"num_predict": 1}


def test_preflight_openai_sends_bearer(make_config, http):
    config = make_config()
    http.post(OPENAI_URL, json=openai_reply("ok"))

    assert check_api_availability(OPENAI_URL, "gpt", "openai", config, api_key="sk-1") is True
    assert http.calls[0].request.headers["Authorization"] == "Bearer sk-1"


def test_preflight_openai_honours_max_tokens_param(make_config, http):
    config = make_config()
    http.post(OPENAI_URL, json=openai_reply("ok"))

    assert check_api_availability(
        OPENAI_URL, "gpt", "openai", config, api_key="sk-1",
        max_tokens_param="max_completion_tokens") is True
    body = _sent_json(http)
    assert body["max_completion_tokens"] == DEFAULT_OPENAI_PREFLIGHT_MAX_TOKENS
    assert "max_tokens" not in body


@pytest.mark.parametrize('provider, tokens_key', [
    ('ollama', 'num_predict'),
    ('openai', 'max_tokens'),
    ('openai', 'max_completion_tokens'),
])
def test_preflight_omits_reply_limit_for_a_server_that_rejects_it(
        make_config, http, provider, tokens_key):
    config = make_config()
    url = OLLAMA_URL if provider == 'ollama' else OPENAI_URL

    def endpoint(request):
        payload = json.loads(request.body)
        sampling = payload['options'] if provider == 'ollama' else payload
        if tokens_key in sampling:
            return 400, {}, json.dumps({'error': 'reply limit is not supported'})
        assert payload['model'] == 'test-model'
        assert payload['messages'] == [{'role': 'user', 'content': 'test'}]
        if provider == 'openai':
            assert request.headers['Authorization'] == 'Bearer test-key'
        reply = ollama_reply('ok') if provider == 'ollama' else openai_reply('ok')
        return 200, {}, json.dumps(reply)

    http.add_callback('POST', url, callback=endpoint)
    assert check_api_availability(
        url, 'test-model', provider, config, api_key='test-key',
        max_tokens_param=tokens_key, omit_parameters=['num_predict'],
    )
    assert len(http.calls) == 1


@pytest.mark.parametrize("status", [401, 404, 500])
def test_preflight_non_200_is_unavailable(make_config, http, status):
    config = make_config()
    http.post(OLLAMA_URL, status=status)

    assert check_api_availability(OLLAMA_URL, "test-model", "ollama", config) is False
    assert config.logger.contains(f"returned status code {status}", level='ERROR')


@pytest.mark.parametrize("error, log_fragment", [
    (requests.Timeout(), "timed out"),
    (requests.ConnectionError(), "Failed to connect"),
])
def test_preflight_network_errors_are_unavailable(make_config, http, error, log_fragment):
    config = make_config()
    http.post(OLLAMA_URL, body=error)

    assert check_api_availability(OLLAMA_URL, "test-model", "ollama", config) is False
    assert config.logger.contains(log_fragment, level='ERROR')


def test_preflight_unknown_api_type_is_unavailable(make_config, http):
    config = make_config()

    assert check_api_availability(OLLAMA_URL, "test-model", "grpc", config) is False
    assert len(http.calls) == 0


# ============================================================================
# Hardening of the transport against hostile or odd provider behaviour
# ============================================================================

def test_max_retries_zero_still_makes_one_attempt(make_config, http, no_sleep):
    config = make_config()
    http.post(OLLAMA_URL, json=ollama_reply("Привет"))

    assert translate_key("Hello", config, _runtime(config, max_retries=0)).text == "Привет"
    assert len(http.calls) == 1


def test_max_retries_zero_failure_degrades_instead_of_raising(make_config, http, no_sleep):
    config = make_config()
    http.post(OLLAMA_URL, status=500)

    assert translate_key("Hello", config, _runtime(config, max_retries=0)).text == "Hello"
    assert len(http.calls) == 1


def test_api_key_surrounding_whitespace_is_stripped_from_header(make_config, http):
    config = make_config()
    http.post(OPENAI_URL, json=openai_reply("Привет"))
    runtime = _runtime(config, api_type="openai", api_url=OPENAI_URL, api_key="  sk-test\n")

    assert translate_key("Hello", config, runtime).text == "Привет"
    assert http.calls[0].request.headers["Authorization"] == "Bearer sk-test"


def test_invalid_header_value_is_not_retried_and_never_logged(make_config, http, no_sleep):
    """A key with an embedded newline cannot be sent (stripping only fixes the
    edges); the failure is permanent and the secret must not reach the log
    through the exception text."""
    config = make_config()
    secret = "sk-SECRET\nTAIL"
    runtime = _runtime(config, api_type="openai", api_url=OPENAI_URL, api_key=secret)

    assert translate_key("Hello", config, runtime).text == "Hello"
    assert no_sleep == []
    assert len(http.calls) == 0
    assert not config.logger.contains("SECRET")
    assert config.logger.contains("invalid HTTP header", level='WARNING')


@pytest.mark.parametrize("status", [402, 413])
def test_non_recoverable_statuses_are_not_retried(make_config, http, no_sleep, status):
    config = make_config(translation__api__max_retries=3)
    http.post(OLLAMA_URL, status=status)

    translate_key("Hello", config, _runtime(config))

    assert len(http.calls) == 1
    assert no_sleep == []


@pytest.mark.parametrize("status", [408, 409, 425])
def test_transient_looking_statuses_are_still_retried(make_config, http, no_sleep, status):
    config = make_config(translation__api__max_retries=3)
    http.post(OLLAMA_URL, status=status)

    translate_key("Hello", config, _runtime(config))

    assert len(http.calls) == 3


def test_retry_after_is_capped(make_config, http, no_sleep):
    config = make_config(translation__api__max_retries=2)
    http.post(OLLAMA_URL, status=429, headers={"Retry-After": "999999"})
    http.post(OLLAMA_URL, json=ollama_reply("Привет"))

    assert translate_key("Hello", config, _runtime(config)).text == "Привет"
    _assert_backoff(no_sleep, [MAX_RETRY_AFTER_SECONDS])


@pytest.mark.parametrize("body", [
    {"choices": [None]},
    {"choices": [{"message": None}]},
    {"choices": [{"message": {"content": None}}]},
    [1, 2, 3],
    "just a string",
])
def test_malformed_openai_body_degrades_instead_of_raising(make_config, http, body):
    config = _openai_config(make_config)
    http.post(OPENAI_URL, json=body)

    assert translate_key("Hello", config, _runtime(config)).text == "Hello"
    assert _metrics(config)['failed_requests'] == 1


def test_openai_null_usage_is_a_successful_answer_with_unknown_tokens(make_config, http):
    config = _openai_config(make_config)
    http.post(OPENAI_URL, json={"choices": [{"message": {"content": "Привет"}}], "usage": None})

    assert translate_key("Hello", config, _runtime(config)).text == "Привет"
    assert _metrics(config)['failed_requests'] == 0


@pytest.mark.parametrize("body", [{"message": None}, {"message": "text"}, [1]])
def test_malformed_ollama_body_degrades_instead_of_raising(make_config, http, body):
    config = make_config()
    http.post(OLLAMA_URL, json=body)

    assert translate_key("Hello", config, _runtime(config)).text == "Hello"
    assert _metrics(config)['failed_requests'] == 1


@pytest.mark.parametrize("body", [[{"error": "x"}], "oops", 42])
def test_non_object_json_error_body_degrades_instead_of_raising(make_config, http, no_sleep, body):
    config = make_config(translation__api__max_retries=2)
    http.post(OLLAMA_URL, status=500, json=body)

    assert translate_key("Hello", config, _runtime(config)).text == "Hello"
    assert len(http.calls) == 2


def test_fastapi_style_error_detail_is_reported_without_non_json_label(make_config, http):
    config = _openai_config(make_config)
    http.post(OPENAI_URL, status=401, json={"detail": "Invalid API Key"})

    translate_key("Hello", config, _runtime(config))

    assert config.logger.contains("Invalid API Key", level='WARNING')
    assert not config.logger.contains("non-JSON", level='WARNING')


def test_unrecognised_json_error_body_is_not_labelled_non_json(make_config, http):
    config = make_config()
    http.post(OLLAMA_URL, status=400, json={"unexpected": "shape"})

    translate_key("Hello", config, _runtime(config))

    assert config.logger.contains("unexpected", level='WARNING')
    assert not config.logger.contains("non-JSON", level='WARNING')


@pytest.mark.parametrize("bad_key", [123, ["sk"], {"k": 1}])
def test_non_string_api_key_degrades_instead_of_raising(make_config, http, bad_key):
    config = make_config()
    http.post(OPENAI_URL, json=openai_reply("Привет"))
    runtime = _runtime(config, api_type="openai", api_url=OPENAI_URL, api_key=bad_key)

    assert translate_key("Hello", config, runtime).text in ("Hello", "Привет")
    for call in http.calls:
        assert "Authorization" not in call.request.headers


@pytest.mark.parametrize("provider", ["ollama", "openai"])
@pytest.mark.parametrize("verification", [False, True])
def test_preview_payload_equals_the_submitted_request(make_config, http, capsys, provider, verification):
    from llm_conductor.l10n.context import (
        KeyPath,
        LinguisticContext,
        compile_leaf_context,
    )
    from llm_conductor.l10n.processor import RecursiveProcessor

    config = make_config(cache__enabled=False, validation__enabled=False)
    runtime = config.get_verification_config() if verification else _runtime(config)
    runtime.update(api_type=provider, api_url=OPENAI_URL if provider == "openai" else OLLAMA_URL,
                   api_key="fixture-secret", system_prompt="System instruction",
                   prompt="Key {RESOURCE_KEY}\n{LINGUISTIC_CONTEXT}{GLOSSARY}Text to process:\n")
    rules = compile_leaf_context(({"path": '["title"]', "slot": "role", "text": "Third-person referent"},))
    data = {"title": "  Hello <b>world</b>  "}
    original = {"title": "Hello <b>source</b>"} if verification else None
    operation = verify_key if verification else translate_key
    mode = "verification" if verification else MODE_STYLE
    args = {"data": data, "current_path": KeyPath(()), "process_func": operation,
                "glossary": {"Hello": "Bonjour"}, "runtime_config": runtime, "mode": mode,
                "original_data": original, "is_verification": verification}
    offline = RecursiveProcessor(config, LinguisticContext(config, rules),
                                 preview_prompts=True, preview_only=True)
    assert offline.traverse(**args) == data
    offline_text = capsys.readouterr().out
    assert "fixture-secret" not in offline_text
    expected = json.loads(offline_text[offline_text.index("{\n"):])
    assert expected["messages"][0]["content"] == "System instruction"
    assert "Hello [T0]world[T1]" in expected["messages"][-1]["content"]
    assert "Third-person referent" in expected["messages"][-1]["content"]
    assert len(http.calls) == 0
    reply = openai_reply("Bonjour [T0]world[T1]") if provider == "openai" else ollama_reply("Bonjour [T0]world[T1]")
    http.post(runtime["api_url"], json=reply)
    live = RecursiveProcessor(config, LinguisticContext(config, rules), preview_prompts=True)
    live.traverse(**args)
    live_text = capsys.readouterr().out
    assert json.loads(live_text[live_text.index("{\n"):]) == expected == _sent_json(http)


def test_preview_and_request_both_drop_an_omitted_parameter(make_config, http, capsys):
    from llm_conductor.l10n.context import KeyPath, LinguisticContext
    from llm_conductor.l10n.processor import RecursiveProcessor

    config = make_config(
        cache__enabled=False, validation__enabled=False,
        translation__api__type="openai", translation__api__url=OPENAI_URL,
        translation__api__key="sk-test",
        translation__sampling__omit_parameters=["top_p"],
    )
    runtime = _runtime(config)
    runtime.update(system_prompt="System instruction", prompt="Text to process:\n")
    args = {
        "data": {"title": "Hello"},
        "current_path": KeyPath(()),
        "process_func": translate_key,
        "glossary": {},
        "runtime_config": runtime,
        "mode": MODE_STYLE,
        "original_data": None,
        "is_verification": False,
    }
    offline = RecursiveProcessor(
        config, LinguisticContext(config), preview_prompts=True, preview_only=True,
    )
    assert offline.traverse(**args) == {"title": "Hello"}
    offline_text = capsys.readouterr().out
    expected = json.loads(offline_text[offline_text.index("{\n"):])
    assert expected["temperature"] == runtime["temp"]
    assert "top_p" not in expected
    http.post(OPENAI_URL, json=openai_reply("Bonjour"))
    live = RecursiveProcessor(config, LinguisticContext(config), preview_prompts=True)
    live.traverse(**args)
    live_text = capsys.readouterr().out
    assert json.loads(live_text[live_text.index("{\n"):]) == expected == _sent_json(http)


def test_ollama_request_drops_an_omitted_top_p(make_config, http):
    config = make_config(translation__sampling__omit_parameters=["top_p"])
    http.post(OLLAMA_URL, json=ollama_reply("Привет"))

    assert translate_key("Hello", config, _runtime(config)).success is True
    options = _sent_json(http)["options"]
    assert "top_p" not in options
    assert options["temperature"] == _runtime(config)["temp"]


@pytest.mark.parametrize('provider', ['ollama', 'openai'])
@pytest.mark.parametrize('mode', [MODE_STRICT, MODE_STYLE, MODE_VERIFICATION])
@pytest.mark.parametrize('name', SAMPLING_OMITTABLE_PARAMETERS)
def test_all_sampling_omissions_reach_both_transports_and_every_mode(
        make_config, http, provider, mode, name):
    stage = OPERATION_VERIFICATION if mode == MODE_VERIFICATION else OPERATION_TRANSLATION
    url = OPENAI_URL if provider == 'openai' else OLLAMA_URL
    config = make_config(**{
        f'{stage}__api__type': provider, f'{stage}__api__url': url,
        f'{stage}__api__key': 'test-key', f'{stage}__sampling__omit_parameters': [name],
    })
    runtime = (config.get_verification_config() if stage == OPERATION_VERIFICATION
               else config.get_translation_config_for_mode(mode))
    preview = build_model_payload('Hello', runtime)
    reply = openai_reply('Привет') if provider == 'openai' else ollama_reply('Привет')
    http.post(url, json=reply)
    call = verify_key if stage == OPERATION_VERIFICATION else translate_key
    assert call('Hello', config, runtime).success
    body = _sent_json(http)
    assert body == preview
    sampling = body['options'] if provider == 'ollama' else body
    transport_name = 'max_tokens' if provider == 'openai' and name == 'num_predict' else name
    assert transport_name not in sampling
    assert body['model'] == runtime['model']
    assert body['messages']
