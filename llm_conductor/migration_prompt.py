"""Compile authored released prompts without teaching the native renderer old heuristics."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from itertools import product
from typing import Iterator

from llm_conductor.constants import (
    MIGRATION_TRANSLATE_KEYWORD,
    MIGRATION_VERIFY_KEYWORD,
    NATIVE_PROMPT_CONTEXT,
    NATIVE_PROMPT_GLOSSARY,
    NATIVE_PROMPT_MARKERS,
    NATIVE_PROMPT_ORIGINAL,
    NATIVE_PROMPT_ORIGINAL_MASKED,
    NATIVE_PROMPT_PATH,
    NATIVE_PROMPT_TEXT,
    NATIVE_SETUP_MARKERS,
    STAGE_REFINE,
)
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.l10n.native_prompt import (
    CompiledPrompt,
    PromptSyntaxError,
    compile_prompt,
)
from llm_conductor.source_contracts.constants_115 import (
    GLOSSARY_DEFINITIONS_BLOCK_TEMPLATE,
    GLOSSARY_MARKER,
    LINGUISTIC_CONTEXT_BLOCK_TEMPLATE,
    LINGUISTIC_CONTEXT_MARKER,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    ORIGINAL_TEXT_BLOCK_NOTE,
    ORIGINAL_TEXT_BLOCK_TEMPLATE,
    ORIGINAL_TEXT_MARKER,
    RESOURCE_KEY_MARKER,
    TRANSLATION_TEXT_MARKER,
    VERIFICATION_TEXT_MARKER,
)
from llm_conductor.source_contracts.context import HintType, LinguisticHint
from llm_conductor.source_contracts.prompt import (
    _find_sentence_start,
    build_enhanced_prompt,
)

_BRACES = re.compile(r'\{([^{}]*)\}')
_AUXILIARY = re.compile(f'({re.escape(LINGUISTIC_CONTEXT_MARKER)}|{re.escape(GLOSSARY_MARKER)})')


class PromptStatus(Enum):
    """What the selected configuration proves before any work is opened."""

    ORDINARY = 'ordinary'
    UNREADY = 'unready'
    NEEDS_JOB = 'needs_job'
    INCOMPATIBLE = 'incompatible'


class PromptMigrationError(ConfigValidationError):
    """A safe diagnostic for an unprovable prompt conversion."""


@dataclass(frozen=True)
class PromptConversion:
    """One deterministic candidate. A job-dependent candidate is for comparison only."""

    stage: str
    status: PromptStatus
    system: str = field(repr=False)
    user: str = field(repr=False)
    reason: str = ''

    def require_configuration(self) -> None:
        """Refuse a configuration-only installation without disclosing either prompt."""
        if self.status in (PromptStatus.NEEDS_JOB, PromptStatus.INCOMPATIBLE):
            raise PromptMigrationError(f'{self.stage}: {self.reason}')


def _slot(name: str) -> str:
    return f'{{{name}}}'


def _section(name: str, body: str) -> str:
    return f'{{#{name}}}{body}{{/{name}}}'


def _escape(text: str) -> str:
    def literal(match: re.Match[str]) -> str:
        name = match[1]
        if name in NATIVE_PROMPT_MARKERS or name.startswith(('#', '/')):
            return '{' + match[0] + '}'
        return match[0]

    return _BRACES.sub(literal, text)


def _authored(text: str) -> str:
    # Only the released user field undergoes the final resource-key pass.
    return _slot(NATIVE_PROMPT_PATH).join(_escape(part) for part in text.split(RESOURCE_KEY_MARKER))


def _anchor(text: str, keyword: str) -> int | None:
    position = text.lower().rfind(keyword)
    return _find_sentence_start(text, position) if position >= 0 else None


def _split_original(user: str, refine: bool) -> tuple[str, str]:
    """Keep the reference boundary distinct from literal braces in authored text."""
    if not refine:
        return user.replace(ORIGINAL_TEXT_MARKER, ''), ''
    left, marker, right = user.rpartition(ORIGINAL_TEXT_MARKER)
    if marker:
        return left.replace(ORIGINAL_TEXT_MARKER, ''), right
    anchor = _anchor(user, MIGRATION_VERIFY_KEYWORD)
    return (user, '') if anchor is None else (user[:anchor], user[anchor:])


def _explicit(parts: tuple[str, str], reference: str, context: str, glossary: str) -> str:
    # Consume authored anchors only. A single marker receives the combined block.
    remaining = {marker: sum(part.count(marker) for part in parts)
                 for marker in (LINGUISTIC_CONTEXT_MARKER, GLOSSARY_MARKER)}
    both = all(remaining.values())
    output = []
    for index, part in enumerate(parts):
        if index:
            output.append(reference)
        for piece in _AUXILIARY.split(part):
            if piece not in remaining:
                output.append(_authored(piece))
                continue
            remaining[piece] -= 1
            if not remaining[piece]:
                block = context if piece == LINGUISTIC_CONTEXT_MARKER else glossary
                output.append(block if both else context + glossary)
    return ''.join(output)


def _layout(user: str, refine: bool, context_key: bool) -> tuple[str, bool]:
    """Return a candidate and whether reference data can move an auxiliary block."""
    left, right = _split_original(user, refine)
    reference = ''
    if refine:
        reference = _section(NATIVE_PROMPT_ORIGINAL, ORIGINAL_TEXT_BLOCK_TEMPLATE.format(
            masked_original=_slot(NATIVE_PROMPT_ORIGINAL)))
        reference += _section(NATIVE_PROMPT_ORIGINAL_MASKED, ORIGINAL_TEXT_BLOCK_NOTE)
    instructions = _slot(NATIVE_PROMPT_CONTEXT) + (_slot(NATIVE_PROMPT_PATH) if context_key else '')
    context = _section(NATIVE_PROMPT_CONTEXT, LINGUISTIC_CONTEXT_BLOCK_TEMPLATE.format(instructions=instructions))
    glossary = _section(NATIVE_PROMPT_GLOSSARY, GLOSSARY_DEFINITIONS_BLOCK_TEMPLATE.format(
        entries=_slot(NATIVE_PROMPT_GLOSSARY)))
    if _AUXILIARY.search(left) or _AUXILIARY.search(right):
        return _explicit((left, right), reference, context, glossary), False

    keyword = MIGRATION_VERIFY_KEYWORD if refine else MIGRATION_TRANSLATE_KEYWORD
    anchor = _anchor(left + right, keyword)
    blocks = context + glossary
    if anchor is None:
        label = VERIFICATION_TEXT_MARKER if refine else TRANSLATION_TEXT_MARKER
        guard = f'{NATIVE_PROMPT_CONTEXT}|{NATIVE_PROMPT_GLOSSARY}'
        tail = _section(guard, '\n\n' + blocks + label)
        return _authored(left) + reference + _authored(right) + tail, refine
    if not refine:
        return _authored(left[:anchor]) + blocks + _authored(left[anchor:]), False

    # The reference always ends in LF, including when the masking note is present.
    # Only a later authored paragraph boundary can dominate every possible
    # double LF inside the reference. A single later LF is insufficient.
    last = right.lower().rfind(keyword)
    before = right[:last] if last >= 0 else ''
    stable = '\n\n' in before or before.startswith('\n')
    if last >= 0:
        offset = _find_sentence_start('\n' + right, last + 1) - 1
        body = _authored(left) + reference + _authored(right[:offset]) + blocks + _authored(right[offset:])
    else:
        body = _authored(left[:anchor]) + blocks + _authored(left[anchor:]) + reference + _authored(right)
    return body, not stable


def _without_setup(text: str) -> str:
    # Only the grammar check sees this stand-in. Preserve the actual setup text on disk.
    for marker in NATIVE_SETUP_MARKERS:
        text = text.replace(marker, '_' * len(marker))
    return text


def prompt_branches(template: CompiledPrompt, user: str, *, context_key: bool = False) -> Iterator[tuple[str, str]]:
    """Compare released and native expansions with distinct opaque values per slot.

    Args:
        template: Parsed native candidate.
        user: Released user field.
        context_key: A migrated single-slot instruction ends in a dynamic key.

    Yields:
        Pairs of released and native user strings including the appended input.
    """
    refine = template.stage == STAGE_REFINE
    operation = OPERATION_VERIFICATION if refine else OPERATION_TRANSLATION
    # A delimiter absent from authored text makes each expansion an unambiguous
    # ordered sequence of literal fragments and whole variables.
    delimiter = '\x00'
    while delimiter in user:
        delimiter += delimiter

    def variable(name: str) -> str:
        return delimiter + name + delimiter

    originals = ('', variable(NATIVE_PROMPT_ORIGINAL)) if refine else ('',)
    path, text = variable(NATIVE_PROMPT_PATH), variable(NATIVE_PROMPT_TEXT)
    for context, glossary, original in product(('', variable(NATIVE_PROMPT_CONTEXT)),
                                                ('', variable(NATIVE_PROMPT_GLOSSARY)), originals):
        instruction = context + (RESOURCE_KEY_MARKER if context_key else '')
        hints = (LinguisticHint(HintType.CUSTOM, instruction),) if context else ()
        definitions = GLOSSARY_DEFINITIONS_BLOCK_TEMPLATE.format(entries=glossary) if glossary else ''
        for masked in ((False, True) if original else (False,)):
            reference = ORIGINAL_TEXT_BLOCK_TEMPLATE.format(masked_original=original) if original else ''
            if masked:
                reference += ORIGINAL_TEXT_BLOCK_NOTE
            prefix = build_enhanced_prompt(user, hints, definitions, operation, reference)
            native = template.render({
                NATIVE_PROMPT_CONTEXT: context, NATIVE_PROMPT_GLOSSARY: glossary,
                NATIVE_PROMPT_ORIGINAL: original, NATIVE_PROMPT_TEXT: text, NATIVE_PROMPT_PATH: path,
            }, original_is_masked=masked)
            yield prefix.replace(RESOURCE_KEY_MARKER, path) + text, native


def compile_released_prompt(stage: str, system: str, user: str, *, context_key: bool = False) -> PromptConversion:
    """Classify authored prompts independently of a particular leaf or captured answer.

    Args:
        stage: Native stage name.
        system: Released system field.
        user: Released user field.
        context_key: Lift a proved trailing resource key out of a single context slot.

    Returns:
        The candidate fields and their configuration-only disposition.
    """
    body, variable_anchor = _layout(user, stage == STAGE_REFINE, context_key)
    target_system = _escape(system)
    target_user = body + _slot(NATIVE_PROMPT_TEXT)
    try:
        template = compile_prompt(stage, _without_setup(target_system), _without_setup(target_user))
    except PromptSyntaxError:
        return PromptConversion(stage, PromptStatus.INCOMPATIBLE, system, user, 'Unsupported literal prompt syntax.')
    if template.system != _without_setup(system) or template.uses_prefix:
        return PromptConversion(stage, PromptStatus.INCOMPATIBLE, system, user, 'Cannot preserve literal prompt text.')
    unready = any(marker in text for text in (system, user) for marker in NATIVE_SETUP_MARKERS)
    if variable_anchor and unready:
        return PromptConversion(stage, PromptStatus.INCOMPATIBLE, system, user,
                                'Complete the unresolved setup before proving keyword placement with --job.')
    if variable_anchor:
        return PromptConversion(stage, PromptStatus.NEEDS_JOB, target_system, target_user,
                                'The original can move a keyword anchor. Select the affected input with --job.')
    if any(a != b for a, b in prompt_branches(template, _without_setup(user), context_key=context_key)):
        return PromptConversion(stage, PromptStatus.INCOMPATIBLE, system, user, 'Cannot preserve prompt boundaries.')
    if unready:
        return PromptConversion(stage, PromptStatus.UNREADY, target_system, target_user,
                                'Unresolved setup markers remain. Complete the prompt before use.')
    return PromptConversion(stage, PromptStatus.ORDINARY, target_system, target_user)
