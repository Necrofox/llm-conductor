# -*- coding: utf-8 -*-
"""Unit tests for the shared leaf gate."""
from llm_conductor.core.leaf_report import LeafOutcomeRecorder, make_ok
from llm_conductor.l10n.content import ContentRules
from llm_conductor.l10n.leaf_gate import LeafDisposition, classify_leaf_gate


def test_source_stale_is_decided_before_a_blank_skip():
    outcomes = LeafOutcomeRecorder()
    outcomes.replace_translation_records({"line": make_ok("other", "   ")})
    disposition = classify_leaf_gate(
        value="   ",
        leaf_path="line",
        is_verification=True,
        original_data="Hello",
        rules=ContentRules(),
        outcomes=outcomes,
    )
    assert disposition is LeafDisposition.SOURCE_STALE


def test_content_skip_precedes_a_verification_gate():
    outcomes = LeafOutcomeRecorder()
    outcomes.replace_translation_records({})
    disposition = classify_leaf_gate(
        value="123",
        leaf_path="line",
        is_verification=True,
        original_data="123",
        rules=ContentRules(),
        outcomes=outcomes,
    )
    assert disposition is LeafDisposition.CONTENT_SKIP
