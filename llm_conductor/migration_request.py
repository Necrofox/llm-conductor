"""Compare one concrete request with a compiled ordinary migration candidate."""
from __future__ import annotations

from typing import Any, Mapping

from llm_conductor.constants import STAGE_REFINE
from llm_conductor.l10n.native_request import NativeLeafRequest
from llm_conductor.migration_prompt import PromptConversion, PromptStatus
from llm_conductor.source_contracts.constants_115 import (
    GLOSSARY_MARKER,
    LINGUISTIC_CONTEXT_MARKER,
    RESOURCE_KEY_MARKER,
)
from llm_conductor.source_contracts.content import ContentRules
from llm_conductor.source_contracts.masking import mask_tags, split_boundary_whitespace
from llm_conductor.source_contracts.provider import build_model_payload
from llm_conductor.source_contracts.request import LeafRequest


def compare_prompt_request(candidate: PromptConversion, runtime: Mapping[str, Any], released: LeafRequest,
                           native: NativeLeafRequest | None, original: str | None) -> tuple[PromptStatus, str]:
    """Check one prepared leaf without granting a profile-wide proof.

    Args:
        candidate: Authored candidate used for the native preparation.
        runtime: Released stage and provider settings.
        released: Independently assembled source request for the same address.
        native: Result of ordinary native preparation, or an ineligible leaf.
        original: Selected reference before masking, when present.

    Returns:
        A disposition and a data-free reason. Only an ordinary result proves
        equality for this leaf. It does not establish work or cache identity.
    """
    if candidate.status in (PromptStatus.UNREADY, PromptStatus.INCOMPATIBLE):
        return candidate.status, candidate.reason
    if native is None or native.stage != candidate.stage:
        return PromptStatus.INCOMPATIBLE, 'stage or eligibility'
    if (native.protocol, native.endpoint) != (runtime['api_type'], runtime['api_url']):
        return PromptStatus.INCOMPATIBLE, 'provider'
    for name in ('prefix', 'core', 'suffix', 'masked_text', 'tag_map'):
        if getattr(released, name) != getattr(native, name):
            return PromptStatus.INCOMPATIBLE, name
    source = build_model_payload(released.masked_text, dict(runtime, prompt=released.request_prompt))
    target = native.payload
    if source == target:
        return PromptStatus.ORDINARY, ''
    # A job-specific prefix can only change the user text. Exclude all other
    # mismatches before attributing a difference to the old insertion order.
    if not target.get('messages') or target['messages'][-1].get('role') != 'user':
        return PromptStatus.INCOMPATIBLE, 'message layout'
    if native.masked_text and not target['messages'][-1]['content'].endswith(native.masked_text):
        return PromptStatus.INCOMPATIBLE, 'appended input'
    target['messages'][-1]['content'] = source['messages'][-1]['content']
    if source != target:
        return PromptStatus.INCOMPATIBLE, 'system or provider parameters'
    reference = ''
    if native.stage == STAGE_REFINE and original and original.strip():
        _, core, _ = split_boundary_whitespace(original)
        reference, _ = mask_tags(core, ContentRules(*native.content_identity))
    if any(marker in reference for marker in (LINGUISTIC_CONTEXT_MARKER, GLOSSARY_MARKER, RESOURCE_KEY_MARKER)):
        return PromptStatus.NEEDS_JOB, 'marker in reference'
    if any(RESOURCE_KEY_MARKER in hint.instruction for hint in released.hints):
        return PromptStatus.NEEDS_JOB, 'key in context'
    if RESOURCE_KEY_MARKER in released.glossary_string:
        return PromptStatus.NEEDS_JOB, 'key in glossary'
    if (GLOSSARY_MARKER in runtime['prompt'] and LINGUISTIC_CONTEXT_MARKER in runtime['prompt']
            and any(GLOSSARY_MARKER in hint.instruction for hint in released.hints)):
        return PromptStatus.NEEDS_JOB, 'glossary anchor in context'
    if candidate.status == PromptStatus.NEEDS_JOB and reference.strip() and (released.hints or released.glossary_string):
        return PromptStatus.NEEDS_JOB, 'keyword anchor in reference'
    return PromptStatus.INCOMPATIBLE, 'user prompt'
