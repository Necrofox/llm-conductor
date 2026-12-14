# -*- coding: utf-8 -*-
"""
Decide whether a string leaf is eligible before request assembly.

Processing, verification input checks and resume audits share this decision.
"""
from enum import Enum
from typing import Any, Optional

from llm_conductor.constants import LEAF_ERROR_KIND_SOURCE_STALE
from llm_conductor.core.leaf_report import hash_text
from llm_conductor.interfaces import ContentRulesProtocol, LeafOutcomeRecorderProtocol


class LeafDisposition(Enum):
    """What happens to a leaf before a cache key is computed."""

    PROCEED = 'proceed'
    SOURCE_STALE = 'source_stale'
    CONTENT_SKIP = 'content_skip'
    VERIFY_MISSING = 'verify_missing'
    VERIFY_DEGRADED = 'verify_degraded'


def classify_leaf_gate(
    *,
    value: str,
    leaf_path: str,
    is_verification: bool,
    original_data: Any,
    rules: ContentRulesProtocol,
    outcomes: Optional[LeafOutcomeRecorderProtocol],
) -> LeafDisposition:
    """
    Classify a leaf with the same order as the stage processor.

    ``source_stale`` is decided before the blank/content skip. Verification
    skip reasons apply only after the leaf would otherwise be sent.
    """
    verification_outcomes = outcomes if is_verification else None
    translation = (
        verification_outcomes.get_translation_record(leaf_path)
        if verification_outcomes is not None else None
    )
    if translation is not None and (
        translation.error_kind == LEAF_ERROR_KIND_SOURCE_STALE
        or (
            translation.source_hash
            and isinstance(original_data, str)
            and hash_text(original_data) != translation.source_hash
        )
    ):
        return LeafDisposition.SOURCE_STALE
    if not rules.accepts(value):
        return LeafDisposition.CONTENT_SKIP
    if verification_outcomes is not None:
        if translation is None and verification_outcomes.sidecar_was_merged():
            return LeafDisposition.VERIFY_MISSING
        if verification_outcomes.is_translation_degraded(leaf_path):
            return LeafDisposition.VERIFY_DEGRADED
    return LeafDisposition.PROCEED
