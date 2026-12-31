# Frozen from released source; see doc/contracts/source-releases.md.
# -*- coding: utf-8 -*-
"""
Full request identity of one string leaf.

The processor and review import both call this so a corrected answer is
checked against the same cache key the run would hash.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

from llm_conductor.source_contracts.constants_115 import (
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    ORIGINAL_TEXT_BLOCK_NOTE,
    ORIGINAL_TEXT_BLOCK_TEMPLATE,
    RESOURCE_KEY_MARKER,
)
from llm_conductor.source_contracts.context import (
    KeyPath,
    LinguisticHint,
    build_glossary_string,
)
from llm_conductor.source_contracts.interfaces import (
    ContentRulesProtocol,
    LinguisticAnalyzerProtocol,
    RequestIdentityProtocol,
    RequestPreparationConfigProtocol,
)
from llm_conductor.source_contracts.masking import mask_tags, split_boundary_whitespace
from llm_conductor.source_contracts.prompt import build_enhanced_prompt
from llm_conductor.source_contracts.sampling import build_sampling_identity


@dataclass(frozen=True)
class LeafRequest:
    """Assembled prompt, masks, and the full cache key of one leaf."""

    glossary_string: str
    hints: Tuple[LinguisticHint, ...]
    request_prompt: str
    masked_text: str
    tag_map: Dict[str, str]
    cache_key: Optional[str]
    fingerprints: Dict[str, str]
    allowed_scripts: Tuple[str, ...]
    prefix: str
    core: str
    suffix: str


def assemble_leaf_request(
    *,
    value: str,
    path: KeyPath,
    is_verification: bool,
    original_data: Any,
    glossary: Mapping[str, str],
    runtime_config: Mapping[str, Any],
    rules: ContentRulesProtocol,
    context_analyzer: LinguisticAnalyzerProtocol,
    cache_manager: Optional[RequestIdentityProtocol],
    config: RequestPreparationConfigProtocol,
) -> LeafRequest:
    """
    Build the request the leaf pipeline hashes.

    Args:
        value: Unmasked leaf text that would be sent.
        path: Structural path of the leaf.
        is_verification: True on the verification stage.
        original_data: source of the leaf, verification only.
        glossary: Glossary terms for this file.
        runtime_config: Flat stage configuration, including the prompt.

        rules: Content rules of the active profile.
        context_analyzer: Hint lookup for ``path``.
        cache_manager: Supplies ``create_cache_key`` and fingerprints.
        config: Processor configuration used by glossary matching.

    Returns:
        The assembled request. ``cache_key`` is None when no cache manager
        is available.
    """
    operation_type = OPERATION_VERIFICATION if is_verification else OPERATION_TRANSLATION
    prefix, core, suffix = split_boundary_whitespace(value)
    if is_verification and isinstance(original_data, str):
        glossary_string = build_glossary_string(original_data, dict(glossary), config)
    else:
        glossary_string = build_glossary_string(value, dict(glossary), config)

    original_text_block = ''
    if is_verification and isinstance(original_data, str) and original_data.strip():
        original_prefix, original_core, original_suffix = split_boundary_whitespace(original_data)
        masked_original, original_tag_map = mask_tags(original_core, rules)
        masked_original = original_prefix + masked_original + original_suffix
        original_text_block = ORIGINAL_TEXT_BLOCK_TEMPLATE.format(masked_original=masked_original)
        if original_tag_map:
            original_text_block += ORIGINAL_TEXT_BLOCK_NOTE

    linguistic_hints = tuple(context_analyzer.analyze(path, value))
    hints_text = '; '.join(hint.instruction for hint in linguistic_hints)
    prompt_template = runtime_config['prompt']
    enhanced_prompt = build_enhanced_prompt(
        prompt_template,
        linguistic_hints,
        glossary_string,
        operation_type,
        original_text_block,
        debug=config.is_debug_mode,
        logger=config.logger,
    )
    resource_key: Optional[str] = None
    if RESOURCE_KEY_MARKER in enhanced_prompt:
        resource_key = str(path)
        request_prompt = enhanced_prompt.replace(RESOURCE_KEY_MARKER, resource_key)
    else:
        request_prompt = enhanced_prompt
    masked_text, tag_map = mask_tags(core, rules)
    allowed_scripts = tuple(runtime_config.get(
        'allowed_scripts', config.validation.allowed_scripts,
    ))
    cache_key: Optional[str] = None
    fingerprints: Dict[str, str] = {}
    if cache_manager is not None:
        api_url = runtime_config.get('api_url', '')
        sampling_identity = build_sampling_identity(runtime_config)
        content_identity = rules.identity
        fingerprints = cache_manager.compute_fingerprints(
            operation_type=operation_type,
            model=runtime_config['model'],
            system_prompt=runtime_config['system_prompt'],
            prompt_template=prompt_template,
            hints_text=hints_text,
            glossary_string=glossary_string,
            sampling_identity=sampling_identity,
            api_url=api_url,
            allowed_scripts=allowed_scripts,
            content_identity=content_identity,
            resource_key=resource_key,
        )
        cache_key = cache_manager.create_cache_key(
            operation_type=operation_type,
            model=runtime_config['model'],
            system_prompt=runtime_config['system_prompt'],
            enhanced_prompt=request_prompt,
            value=value,
            sampling_identity=sampling_identity,
            api_url=api_url,
            allowed_scripts=allowed_scripts,
            content_identity=content_identity,
            resource_key=resource_key,
        )
    return LeafRequest(
        glossary_string=glossary_string,
        hints=linguistic_hints,
        request_prompt=request_prompt,
        masked_text=masked_text,
        tag_map=tag_map,
        cache_key=cache_key,
        fingerprints=fingerprints,
        allowed_scripts=allowed_scripts,
        prefix=prefix,
        core=core,
        suffix=suffix,
    )
