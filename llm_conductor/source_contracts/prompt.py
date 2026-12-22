# Frozen from released source; see doc/contracts/source-releases.md.
# -*- coding: utf-8 -*-
"""
Assemble the user prompt hashed as part of a leaf's cache key.

The processor and review import call ``build_enhanced_prompt`` so hint,
glossary, and original-text placement stay in one implementation.
"""
from __future__ import annotations

from typing import Optional, Sequence

from llm_conductor.interfaces import Logger
from llm_conductor.source_contracts.constants_115 import (
    GLOSSARY_MARKER,
    LINGUISTIC_CONTEXT_BLOCK_TEMPLATE,
    LINGUISTIC_CONTEXT_MARKER,
    OPERATION_TRANSLATION,
    ORIGINAL_TEXT_MARKER,
    TRANSLATION_TEXT_MARKER,
    VERIFICATION_TEXT_MARKER,
)
from llm_conductor.source_contracts.context import LinguisticHint


def _find_sentence_start(text: str, position: int) -> int:
    """Index of the sentence that contains ``position``."""
    double_newline = text.rfind("\n\n", 0, position)
    if double_newline != -1:
        return double_newline + 2
    single_newline = text.rfind("\n", 0, position)
    if single_newline != -1:
        return single_newline + 1
    dot_space = text.rfind(". ", 0, position)
    if dot_space != -1:
        return dot_space + 2
    return 0


def _replace_last_marker(text: str, marker: str, replacement: str) -> str:
    """
    Replace the last occurrence of ``marker`` with ``replacement``;
    remove every earlier occurrence.
    """
    if not replacement:
        return text.replace(marker, "")
    last_pos = text.rfind(marker)
    if last_pos == -1:
        return text
    text_without_markers = text.replace(marker, "")
    markers_before = text[:last_pos].count(marker)
    adjusted_pos = last_pos - (markers_before * len(marker))
    return (
        text_without_markers[:adjusted_pos]
        + replacement
        + text_without_markers[adjusted_pos:]
    )


def _inject_original_text(prompt: str, original_text_block: str, operation_type: str) -> str:
    """
    Place the verification reference block, before any other marker is resolved.

    Runs first in ``build_enhanced_prompt``, so the {LINGUISTIC_CONTEXT}/
    {GLOSSARY} scenarios below always see the result and keep anchoring
    themselves relative to it - that is what keeps the trailing
    "Text to translate:"/"Text to proofread:" label immediately followed
    by the leaf value. Always a no-op for translation, since
    original_text_block is "" there.

    Replaced at {ORIGINAL_TEXT} if the prompt declares it; otherwise
    inserted before the sentence containing the operation's keyword
    ("verify" here - translation never reaches this branch), same anchor
    ``_find_sentence_start`` gives the context/glossary fallback below; with
    no keyword either, appended at the end as a last resort.
    """
    if ORIGINAL_TEXT_MARKER in prompt:
        return _replace_last_marker(prompt, ORIGINAL_TEXT_MARKER, original_text_block)
    if not original_text_block:
        return prompt
    keyword = "translate" if operation_type == OPERATION_TRANSLATION else "verify"
    keyword_pos = prompt.lower().rfind(keyword)
    if keyword_pos != -1:
        sentence_start = _find_sentence_start(prompt, keyword_pos)
        return prompt[:sentence_start] + original_text_block + prompt[sentence_start:]
    return prompt + original_text_block


def build_enhanced_prompt(
    base_prompt: str,
    hints: Sequence[LinguisticHint],
    glossary_string: str,
    operation_type: str = OPERATION_TRANSLATION,
    original_text_block: str = "",
    *,
    debug: bool = False,
    logger: Optional[Logger] = None,
) -> str:
    """
    Inject linguistic hints, the glossary and (verification only) the
    original-text reference block into the prompt.

    {ORIGINAL_TEXT} (verification only) is resolved first
    (``_inject_original_text``), independently of the scenarios below -
    it is orthogonal to the context/glossary pairing. Everything that
    follows then operates on the result of that step.

    Injection strategy for {LINGUISTIC_CONTEXT}/{GLOSSARY} (4 scenarios):
    1. Both markers present -> each replaced independently.
    2. Only {LINGUISTIC_CONTEXT} -> context at the marker, glossary right after it.
    3. Only {GLOSSARY} -> context before the marker, glossary at the marker.
    4. No markers -> fallback (insert before "Translate"/"Verify", or append).

    Rules for {LINGUISTIC_CONTEXT}/{GLOSSARY}:
    - Only the last occurrence of each marker is replaced.
    - Other occurrences are removed ("the clarification goes at the end").
    - An empty block is not inserted and its marker is stripped.

    Context block format: LINGUISTIC_CONTEXT_BLOCK_TEMPLATE
    (instructions joined as "<hint1>; <hint2>; <hint3>").

    Args:
        base_prompt: Base prompt from the configuration.
        hints: Hints, sorted by priority.
        glossary_string: Glossary definitions block.
        operation_type: OPERATION_TRANSLATION or OPERATION_VERIFICATION.
        original_text_block: ORIGINAL_TEXT_BLOCK_TEMPLATE (+ optional note),
            or "" (translation always passes "").
        debug: Log placement choices when a logger is supplied.
        logger: Destination of those debug lines.

    Returns:
        The prompt with context, glossary and the original-text block injected.
    """
    base_prompt = _inject_original_text(base_prompt, original_text_block, operation_type)

    if hints:
        hint_instructions = "; ".join(hint.instruction for hint in hints)
        context_block = LINGUISTIC_CONTEXT_BLOCK_TEMPLATE.format(
            instructions=hint_instructions
        )
    else:
        context_block = ""

    has_context_marker = LINGUISTIC_CONTEXT_MARKER in base_prompt
    has_glossary_marker = GLOSSARY_MARKER in base_prompt

    if has_context_marker and has_glossary_marker:
        if debug and logger is not None:
            context_pos = base_prompt.rfind(LINGUISTIC_CONTEXT_MARKER)
            glossary_pos = base_prompt.rfind(GLOSSARY_MARKER)
            if glossary_pos < context_pos:
                logger.debug(
                    "WARNING: Unusual marker order detected: {GLOSSARY} appears before "
                    "{LINGUISTIC_CONTEXT}. Consider placing context hints before glossary "
                    "for better model comprehension."
                )
            logger.debug("Prompt injection: using both markers")
        result = _replace_last_marker(base_prompt, LINGUISTIC_CONTEXT_MARKER, context_block)
        result = _replace_last_marker(result, GLOSSARY_MARKER, glossary_string)
        return result

    if has_context_marker and not has_glossary_marker:
        if debug and logger is not None:
            logger.debug("Prompt injection: using context marker, glossary after it")
        combined_block = context_block + glossary_string
        return _replace_last_marker(base_prompt, LINGUISTIC_CONTEXT_MARKER, combined_block)

    if not has_context_marker and has_glossary_marker:
        if debug and logger is not None:
            logger.debug("Prompt injection: using glossary marker, context before it")
        combined_block = context_block + glossary_string
        return _replace_last_marker(base_prompt, GLOSSARY_MARKER, combined_block)

    keyword = "translate" if operation_type == OPERATION_TRANSLATION else "verify"
    keyword_pos = base_prompt.lower().rfind(keyword)

    if keyword_pos != -1:
        sentence_start = _find_sentence_start(base_prompt, keyword_pos)
        if debug and logger is not None:
            logger.debug(
                f"Prompt injection: detected '{keyword}' at position {keyword_pos}, "
                f"sentence starts at {sentence_start} (operation: {operation_type})"
            )
        injection = context_block + glossary_string
        return base_prompt[:sentence_start] + injection + base_prompt[sentence_start:]

    if debug and logger is not None:
        logger.debug(
            "Prompt injection: fallback mode (no markers or 'Translate' found), "
            "appending to end with explicit marker"
        )

    result = base_prompt
    if context_block or glossary_string:
        result += "\n\n"
        if context_block:
            result += context_block
        result += glossary_string
        result += (
            TRANSLATION_TEXT_MARKER
            if operation_type == OPERATION_TRANSLATION
            else VERIFICATION_TEXT_MARKER
        )
    return result
