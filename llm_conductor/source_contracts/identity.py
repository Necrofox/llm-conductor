"""Full released MD5 identities for explicit source proof."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

from llm_conductor.source_contracts.constants_114 import (
    CACHE_KEY_VERSION as V114_KEY_VERSION,
)
from llm_conductor.source_contracts.constants_115 import (
    CACHE_FINGERPRINT_LENGTH,
    DEFAULT_CONTENT_IDENTITY,
    RESOURCE_KEY_CACHE_NAMESPACE,
)
from llm_conductor.source_contracts.constants_115 import (
    CACHE_KEY_VERSION as V115_KEY_VERSION,
)
from llm_conductor.source_contracts.sampling import build_sampling_identity


def _md5(text: str) -> str:
    return hashlib.md5(text.encode('utf-8')).hexdigest()


def source_fingerprint(source: Any) -> str:
    """Return the full released source-tree digest (both supported releases)."""
    return _md5(json.dumps(source, ensure_ascii=False, sort_keys=True, default=str))


def leaf_input_digest(text: str | None) -> str | None:
    """Return the released leaf input digest, including the absent case."""
    return None if text is None else _md5(text)


@dataclass(frozen=True)
class SourceRequestIdentity:
    """Released request keys and diagnostic component fingerprints.

    With a mode, use the v1.1.4 v5 key. Without a mode, use v1.1.5 v6.
    No native version or defaults are consulted.
    """

    mode: str | None = None

    @property
    def version(self) -> int:
        """Return the released request-key version."""
        return V114_KEY_VERSION if self.mode is not None else V115_KEY_VERSION

    def create_cache_key(self, operation_type: str, model: str, system_prompt: str,
                         enhanced_prompt: str, value: str, sampling_identity: str, *,
                         api_url: str = '', allowed_scripts: tuple[str, ...] = (),
                         content_identity: tuple[str, str] = DEFAULT_CONTENT_IDENTITY,
                         resource_key: str | None = None) -> str:
        """Hash the complete released leaf request, using the source-version layout."""
        material: list[Any] = [self.version, operation_type, model, system_prompt, enhanced_prompt]
        if self.mode is not None:
            material.append(self.mode)
        material.extend([value, sampling_identity, api_url, sorted(set(allowed_scripts)), content_identity])
        if resource_key is not None:
            material.append((RESOURCE_KEY_CACHE_NAMESPACE, resource_key))
        return _md5(json.dumps(material, ensure_ascii=False))

    def compute_fingerprints(self, operation_type: str, model: str, system_prompt: str,
                             prompt_template: str, hints_text: str, glossary_string: str,
                             sampling_identity: str, *, api_url: str = '',
                             allowed_scripts: tuple[str, ...] = (),
                             content_identity: tuple[str, str] = DEFAULT_CONTENT_IDENTITY,
                             resource_key: str | None = None) -> dict[str, str]:
        """Compute the released short request diagnostic fingerprints."""
        components = {
            'cache_key_version': str(self.version),
            'operation_type': operation_type, 'model': model, 'system_prompt': system_prompt,
            'prompt_template': prompt_template, 'hints': hints_text, 'glossary': glossary_string,
            'sampling': sampling_identity, 'api_url': api_url,
            'allowed_scripts': json.dumps(sorted(set(allowed_scripts))),
            'content_rules': json.dumps(content_identity, ensure_ascii=False),
        }
        if self.mode is not None:
            components['mode'] = self.mode
        if resource_key is not None:
            components['resource_key'] = json.dumps((RESOURCE_KEY_CACHE_NAMESPACE, resource_key),
                                                    ensure_ascii=False)
        return {name: _md5(text)[:CACHE_FINGERPRINT_LENGTH] for name, text in components.items()}

    def stage(self, runtime: Mapping[str, Any], source: Any, operation: str) -> tuple[str, str, dict[str, str]]:
        """Return source digest, complete stage digest and released component digests."""
        digest = source_fingerprint(source)
        sampling = build_sampling_identity(runtime)
        scripts = sorted(set(runtime['allowed_scripts']))
        content = list(runtime['processing'].identity)
        material: list[Any] = [self.version, operation, runtime['model'], runtime['system_prompt'], runtime['prompt']]
        if self.mode is not None:
            material.append(self.mode)
        material.extend([sampling, runtime.get('api_url', ''), scripts, content, digest])
        parts = {
            'cache_key_version': str(self.version), 'operation': operation,
            'model': runtime['model'], 'system_prompt': runtime['system_prompt'],
            'prompt_template': runtime['prompt'], 'sampling': sampling, 'api_url': runtime.get('api_url', ''),
            'allowed_scripts': json.dumps(scripts, ensure_ascii=False),
            'content_rules': json.dumps(content, ensure_ascii=False), 'source': digest,
        }
        if self.mode is not None:
            parts['mode'] = self.mode
        return digest, _md5(json.dumps(material, ensure_ascii=False)), {
            name: _md5(text) for name, text in parts.items()
        }
