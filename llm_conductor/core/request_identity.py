"""Pure full-request identity shared by inference and offline commands."""
import hashlib
import json
from typing import Optional, Tuple

from llm_conductor.constants import (
    CACHE_FINGERPRINT_LENGTH,
    CACHE_KEY_VERSION,
    DEFAULT_CONTENT_IDENTITY,
    RESOURCE_KEY_CACHE_NAMESPACE,
)


class RequestIdentity:
    """Compute request keys without cache storage or inference services."""

    def create_cache_key(self, operation_type: str, model: str, system_prompt: str,
                          enhanced_prompt: str,  value: str,
                          sampling_identity: str, *, api_url: str = '',
                          allowed_scripts: Tuple[str, ...] = (),
                          content_identity: Tuple[str, str] = DEFAULT_CONTENT_IDENTITY,
                          resource_key: Optional[str] = None) -> str:
        """
        Build an MD5 cache key from the full request sent to the model.

        The key is MD5 of the canonical JSON
        ``[CACHE_KEY_VERSION, operation_type, model, system_prompt,
        enhanced_prompt, value, sampling_identity, api_url,
        sorted_allowed_scripts, content_identity]``.
        ``enhanced_prompt`` is the already assembled prompt (linguistic hints
        and glossary included — see ``build_enhanced_prompt``)
        and is hashed whole, not by component, so any future prompt ingredient
        joins the key automatically (see ``doc/pipeline.md``). ``value`` is
        the unmasked leaf source (pipeline invariant: cache stores unmasked
        results). ``sampling_identity`` is the canonical JSON from
        ``build_sampling_identity`` (no cross-parameter reuse).
        Keyed requests append a versioned namespace and the substituted key;
        ``None`` keeps the legacy unkeyed format, while ``""`` is a keyed request.

        Args:
            operation_type: OPERATION_TRANSLATION or OPERATION_VERIFICATION.
            model: API model name.
            system_prompt: System prompt.
            enhanced_prompt: Assembled user prompt (hints and glossary included).

            value: Leaf source value.
            sampling_identity: Canonical sampling JSON from
                ``build_sampling_identity``.
            api_url: Endpoint that generates the reply.
            allowed_scripts: Writing systems allowed by the active profile.
            content_identity: Eligibility and masking expressions.
            resource_key: Substituted resource key, or None when no marker was used.

        Returns:
            32-character MD5 hex digest.
        """
        cache_key_data = [
            CACHE_KEY_VERSION, operation_type, model, system_prompt,
            enhanced_prompt, value, sampling_identity,
            api_url, sorted(set(allowed_scripts)), content_identity,
        ]
        if resource_key is not None:
            cache_key_data.append((RESOURCE_KEY_CACHE_NAMESPACE, resource_key))
        cache_key_str = json.dumps(cache_key_data, ensure_ascii=False)
        return hashlib.md5(cache_key_str.encode('utf-8')).hexdigest()

    def compute_fingerprints(self, operation_type: str, model: str, system_prompt: str,
                              prompt_template: str, hints_text: str, glossary_string: str,
                               sampling_identity: str, *, api_url: str = '',
                              allowed_scripts: Tuple[str, ...] = (),
                              content_identity: Tuple[str, str] = DEFAULT_CONTENT_IDENTITY,
                              resource_key: Optional[str] = None) -> dict:
        """
        Build short component fingerprints for miss diagnostics.

        Fingerprints are not part of the cache key (see create_cache_key) —
        only the full key decides a hit. They are stored in entry metadata
        and used by diagnose_miss() to name which component changed (model,
        system prompt, prompt template, hints, glossary, sampling,
        endpoint, allowed scripts, content rules, or a substituted resource key)
        without logging the component contents.

        Args:
            operation_type: OPERATION_TRANSLATION or OPERATION_VERIFICATION.
            model: API model name.
            system_prompt: System prompt.
            prompt_template: Base user prompt before hint/glossary injection
                (RuntimeConfig['prompt']).
            hints_text: Joined linguistic-hint text.
            glossary_string: Assembled glossary string.

            sampling_identity: Canonical sampling JSON from
                ``build_sampling_identity``.
            api_url: Endpoint that generates the reply.
            allowed_scripts: Writing systems allowed by the active profile.
            content_identity: Eligibility and masking expressions.
            resource_key: Substituted resource key, or None when no marker was used.

        Returns:
            Mapping of component name to truncated hex digest.
        """
        components = {
            'cache_key_version': str(CACHE_KEY_VERSION),
            'operation_type': operation_type,
            'model': model,
            'system_prompt': system_prompt,
            'prompt_template': prompt_template,
            'hints': hints_text,
            'glossary': glossary_string,
            'sampling': sampling_identity,
            'api_url': api_url,
            'allowed_scripts': json.dumps(sorted(set(allowed_scripts))),
            'content_rules': json.dumps(content_identity, ensure_ascii=False),
        }
        if resource_key is not None:
            components['resource_key'] = json.dumps(
                (RESOURCE_KEY_CACHE_NAMESPACE, resource_key), ensure_ascii=False,
            )
        return {
            name: hashlib.md5(text.encode('utf-8')).hexdigest()[:CACHE_FINGERPRINT_LENGTH]
            for name, text in components.items()
        }

