# -*- coding: utf-8 -*-
"""Unit tests for the shared leaf gate."""
from llm_conductor.core.leaf_report import hash_text
from llm_conductor.l10n.content import ContentRules
from llm_conductor.l10n.leaf_gate import LeafDisposition, classify_leaf_gate


def test_source_stale_is_decided_before_a_blank_skip():
    disposition = classify_leaf_gate(
        value="   ",
        is_verification=True,
        original_data="Hello",
        rules=ContentRules(),
        translation_source_hash=hash_text("other"),
        translation_recorded=True,
        sidecar_merged=True,
        translation_degraded=False,
    )
    assert disposition is LeafDisposition.SOURCE_STALE


def test_content_skip_precedes_a_verification_gate():
    disposition = classify_leaf_gate(
        value="123",
        is_verification=True,
        original_data="123",
        rules=ContentRules(),
        translation_source_hash=None,
        translation_recorded=False,
        sidecar_merged=True,
        translation_degraded=True,
    )
    assert disposition is LeafDisposition.CONTENT_SKIP
