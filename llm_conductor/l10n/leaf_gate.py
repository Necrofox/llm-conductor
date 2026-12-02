# -*- coding: utf-8 -*-
"""
Decide whether a string leaf is eligible before request assembly.

The processor and the read-only resume audit both call this so a skip,
a stale verification, and a leaf that will be hashed stay the same decision.
"""
from enum import Enum
from typing import Any, Optional

from llm_conductor.core.leaf_report import hash_text
from llm_conductor.interfaces import ContentRulesProtocol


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
    is_verification: bool,
    original_data: Any,
    rules: ContentRulesProtocol,
    translation_source_hash: Optional[str],
    translation_recorded: bool,
    sidecar_merged: bool,
    translation_degraded: bool,
    translation_stale: bool = False,
) -> LeafDisposition:
    """
    Classify a leaf with the same order as the stage processor.

    ``source_stale`` is decided before the blank/content skip. Verification
    skip reasons apply only after the leaf would otherwise be sent.
    """
    if is_verification and translation_stale:
        return LeafDisposition.SOURCE_STALE
    if (
        is_verification
        and translation_recorded
        and translation_source_hash
        and isinstance(original_data, str)
        and hash_text(original_data) != translation_source_hash
    ):
        return LeafDisposition.SOURCE_STALE
    if not rules.accepts(value):
        return LeafDisposition.CONTENT_SKIP
    if is_verification and sidecar_merged and not translation_recorded:
        return LeafDisposition.VERIFY_MISSING
    if is_verification and translation_degraded:
        return LeafDisposition.VERIFY_DEGRADED
    return LeafDisposition.PROCEED
