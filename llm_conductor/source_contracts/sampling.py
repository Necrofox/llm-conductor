"""Released v1.1.5 sampling identity and wire parameters semantics, isolated for explicit migration."""

import json
from typing import Any, Dict, FrozenSet, Mapping

from llm_conductor.source_contracts.constants_115 import (
    CACHE_SAMPLING_IDENTITY_FIELDS,
    DEFAULT_MAX_TOKENS_PARAM,
    OPENAI_SAMPLING_CACHE_NAMESPACE,
)


def build_openai_sampling_payload(sampling_params: Mapping[str, Any]) -> Dict[str, Any]:
    """Select and map the sampling fields sent to an OpenAI-compatible API.

    Args:
        sampling_params: Logical sampling names after explicit omissions,
            plus the optional ``max_tokens_param`` transport selector.

    Returns:
        The actual JSON field names and values, without messages or model.
        Unsupported fields, None values, and empty stop lists are absent.
    """
    openai_params: Dict[str, Any] = {}
    if sampling_params.get('num_predict') is not None:
        tokens_key = sampling_params.get('max_tokens_param') or DEFAULT_MAX_TOKENS_PARAM
        openai_params[tokens_key] = sampling_params['num_predict']
    if sampling_params.get('temperature') is not None:
        openai_params['temperature'] = sampling_params['temperature']
    if sampling_params.get('top_p') is not None:
        openai_params['top_p'] = sampling_params['top_p']
    if sampling_params.get('frequency_penalty') is not None:
        openai_params['frequency_penalty'] = sampling_params['frequency_penalty']
    if sampling_params.get('presence_penalty') is not None:
        openai_params['presence_penalty'] = sampling_params['presence_penalty']
    if sampling_params.get('stop'):
        openai_params['stop'] = sampling_params['stop']
    return openai_params


def omitted_sampling_names(runtime_config: Mapping[str, Any]) -> FrozenSet[str]:
    """
    Logical sampling names the effective request must not send.

    Args:
        runtime_config: Flattened stage config. A missing ``omit_parameters``
            key means nothing is excluded.

    Returns:
        The configured names. Unknown names are rejected earlier, at load.
    """
    raw = runtime_config.get('omit_parameters') or ()
    return frozenset(name for name in raw if isinstance(name, str))


def build_sampling_identity(runtime_config: Mapping[str, Any]) -> str:
    """
    Canonical JSON of generation-affecting sampling parameters that are sent.

    Used as one component of the cache key and as the ``sampling`` fingerprint.
    Logical fields come from ``CACHE_SAMPLING_IDENTITY_FIELDS``. Explicit
    omissions are applied first. OpenAI uses the HTTP sampling serializer,
    including its reply-length field name and omission of unsupported or
    empty fields, in a namespace isolated from legacy entries. Ollama keeps
    the previous logical-field document. Stop order is preserved and JSON
    object keys are sorted. See ``doc/pipeline.md`` for cache migration.

    Args:
        runtime_config: Flattened stage config from ConfigBuilder (``temp``,
            ``top_p``, …, ``stop``, ``omit_parameters``, ``api_type``,
            ``max_tokens_param``). Missing ``api_type`` means Ollama.

    Returns:
        Stable JSON string suitable for hashing.
    """
    omitted = omitted_sampling_names(runtime_config)
    payload: Dict[str, Any] = {}
    for name, runtime_key in CACHE_SAMPLING_IDENTITY_FIELDS:
        if name in omitted:
            continue
        value = runtime_config[runtime_key]
        if name == 'stop':
            value = list(value) if value is not None else []
        payload[name] = value
    if runtime_config.get('api_type') == 'openai':
        payload['max_tokens_param'] = runtime_config.get('max_tokens_param', DEFAULT_MAX_TOKENS_PARAM)
        wire = build_openai_sampling_payload(payload)
        payload = {'transport': OPENAI_SAMPLING_CACHE_NAMESPACE, 'parameters': wire}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)
