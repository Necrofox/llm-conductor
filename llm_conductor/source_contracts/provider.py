"""Released v1.1.5 provider payload assembly semantics, isolated for explicit migration."""

from llm_conductor.source_contracts.constants_115 import DEFAULT_MAX_TOKENS_PARAM
from llm_conductor.source_contracts.sampling import (
    build_openai_sampling_payload,
    omitted_sampling_names,
)


def _ollama_payload(model: str, prompt: str, system_prompt: str,
                    sampling_params: dict) -> dict:
    """
    Build the payload for the Ollama /api/chat endpoint.

    Uses the messages[] structure for native isolation between the
    system and user context.
    """
    messages = []

    # Only attach a system message when a non-blank prompt is configured
    if system_prompt and system_prompt.strip():
        messages.append({
            "role": "system",
            "content": system_prompt
        })

    messages.append({
        "role": "user",
        "content": prompt
    })

    # A None option means "not configured"; Ollama would read an explicit
    # null as a value, so unset parameters are left out. keep_alive is a
    # top-level Ollama field, not an options entry. max_tokens_param is
    # an OpenAI field selector, never an Ollama option.
    options = {
        k: v for k, v in sampling_params.items()
        if v is not None and k not in ('keep_alive', 'max_tokens_param')
    }
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": options,
    }

    keep_alive = sampling_params.get('keep_alive')
    if isinstance(keep_alive, str) and keep_alive.strip():
        payload['keep_alive'] = keep_alive.strip()

    return payload


def _openai_payload(model: str, prompt: str, system_prompt: str,
                    sampling_params: dict) -> dict:
    """
    Build the payload for an OpenAI-compatible /chat/completions endpoint.

    Parameters that are absent or None are omitted rather than sent as
    null, which strict servers reject. Ollama-only parameters (top_k,
    repeat_penalty, num_ctx, keep_alive) are dropped; num_predict is
    sent under sampling_params['max_tokens_param'] (default max_tokens).
    """
    openai_params = build_openai_sampling_payload(sampling_params)

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    return {
        "model": model,
        "messages": messages,
        "stream": False,
        **openai_params
    }


def build_model_payload(value: str, runtime_config: dict, glossary_string: str = "") -> dict:
    """Build the provider payload used by preview and HTTP submission.

    Args:
        value: Masked leaf text.
        runtime_config: Effective endpoint, prompts and sampling parameters.
        glossary_string: Optional glossary text appended before the leaf.
    Returns:
        Provider-specific JSON payload, without authentication headers.
    """
    builder = _openai_payload if runtime_config.get('api_type') == 'openai' else _ollama_payload
    # value may already be tag-masked by the caller (_process_leaf)
    user_prompt = runtime_config.get('prompt', '') + glossary_string + value
    system_prompt = runtime_config.get('system_prompt', '')
    model_name = runtime_config.get('model', '')

    keep_alive = runtime_config.get('keep_alive') or None
    sampling_params = {
        'temperature': runtime_config.get('temp'),
        'top_p': runtime_config.get('top_p'),
        'top_k': runtime_config.get('top_k'),
        'num_predict': runtime_config.get('num_predict'),
        'num_ctx': runtime_config.get('num_ctx'),
        'repeat_penalty': runtime_config.get('repeat_penalty'),
        'frequency_penalty': runtime_config.get('frequency_penalty'),
        'presence_penalty': runtime_config.get('presence_penalty'),
        'stop': runtime_config.get('stop', []),
        'keep_alive': keep_alive,
        'max_tokens_param': runtime_config.get(
            'max_tokens_param', DEFAULT_MAX_TOKENS_PARAM),
    }
    for name in omitted_sampling_names(runtime_config):
        if name in sampling_params:
            sampling_params[name] = None

    return builder(model_name, user_prompt, system_prompt, sampling_params)
