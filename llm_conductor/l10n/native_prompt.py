"""Compile authored native prompts before any leaf data is inserted."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Mapping

from llm_conductor.constants import (
    NATIVE_PROMPT_CONDITIONS,
    NATIVE_PROMPT_CONTEXT,
    NATIVE_PROMPT_GLOSSARY,
    NATIVE_PROMPT_MARKERS,
    NATIVE_PROMPT_ORIGINAL_MASKED,
    NATIVE_PROMPT_PREFIX,
    NATIVE_PROMPT_TEXT,
    NATIVE_REFERENCE_SUBJECTS,
    NATIVE_SETUP_MARKERS,
    NATIVE_STAGES,
    STAGE_REFINE,
)
from llm_conductor.exceptions import ConfigValidationError

_ESCAPED = re.compile(r'\{\{([^{}]*)\}\}')
_BRACED = re.compile(r'\{([^{}]*)\}')


class PromptSyntaxError(ConfigValidationError):
    """A stage prompt cannot be rendered according to the authored grammar."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f'{code}: {message}')


@dataclass(frozen=True)
class Marker:
    """One dynamic textual substitution."""

    name: str


@dataclass(frozen=True)
class SectionStart:
    """Open a section with an ordered list of any-condition subjects."""

    subjects: tuple[str, ...]


@dataclass(frozen=True)
class SectionEnd:
    """Close the innermost previously validated section."""


PromptPart = str | Marker | SectionStart | SectionEnd


@dataclass(frozen=True)
class CompiledPrompt:
    """Static system text and checked user instructions for a single stage."""

    stage: str
    authored_system: str = field(repr=False)
    authored_user: str = field(repr=False)
    system: str
    parts: tuple[PromptPart, ...]
    markers: frozenset[str]
    repeated_markers: tuple[str, ...]

    @property
    def uses_prefix(self) -> bool:
        """Whether an active authored prefix marker requests prepared data."""
        return NATIVE_PROMPT_PREFIX in self.markers

    def warnings(self, *, context_selected: bool = False, glossary_selected: bool = False,
                 prefix_verified: bool = False) -> tuple[str, ...]:
        """Report nonfatal authored marker and selected-resource diagnostics."""
        result = []
        if self.repeated_markers:
            result.append('repeated_marker')
        if not (self.uses_prefix and prefix_verified):
            if context_selected and NATIVE_PROMPT_CONTEXT not in self.markers:
                result.append('unused_context')
            if glossary_selected and NATIVE_PROMPT_GLOSSARY not in self.markers:
                result.append('unused_glossary')
        return tuple(result)

    def render(self, values: Mapping[str, str], *, original_is_masked: bool = False) -> str:
        """Insert prepared values literally, evaluating authored sections once."""
        output: list[str] = []
        active = [True]
        for part in self.parts:
            if isinstance(part, SectionStart):
                active.append(active[-1] and any(
                    original_is_masked if subject == NATIVE_PROMPT_ORIGINAL_MASKED
                    else values.get(subject, '') != '' for subject in part.subjects
                ))
            elif isinstance(part, SectionEnd):
                active.pop()
            elif active[-1]:
                output.append(values.get(part.name, '') if isinstance(part, Marker) else part)
        return ''.join(output)


def _condition(text: str, field: str, offset: int) -> tuple[str, ...]:
    subjects = tuple(text.split('|'))
    if not set(subjects) <= NATIVE_PROMPT_CONDITIONS or len(set(subjects)) != len(subjects):
        raise PromptSyntaxError('invalid_template', f'{field}: invalid section condition at offset {offset}.')
    return subjects


def _reserved(text: str) -> bool:
    return text in NATIVE_PROMPT_MARKERS or text == NATIVE_PROMPT_ORIGINAL_MASKED or text.startswith(('#', '/'))


def _parse(text: str, stage: str, *, system: bool) -> tuple[tuple[PromptPart, ...], Counter[str], bool]:
    field = f'{stage}.prompts.{"system" if system else "user"}'
    for setup in NATIVE_SETUP_MARKERS:
        if setup in text:
            raise PromptSyntaxError('unresolved_setup_marker',
                                    f'{field}: replace {setup} at offset {text.index(setup)} with task instructions.')

    parts: list[PromptPart] = []
    markers: Counter[str] = Counter()
    sections: list[tuple[tuple[str, ...], int]] = []
    unconditional_text = False
    cursor = 0
    while cursor < len(text):
        start = text.find('{', cursor)
        if start < 0:
            parts.append(text[cursor:])
            break
        if start > cursor:
            parts.append(text[cursor:start])
        escaped = _ESCAPED.match(text, start)
        if escaped:
            name = escaped.group(1)
            if name.startswith(('#', '/')):
                _condition(name[1:], field, start)
            literal = '{' + name + '}' if name in NATIVE_PROMPT_MARKERS or name.startswith(('#', '/')) else escaped.group()
            parts.append(literal)
            cursor = escaped.end()
            continue

        match = _BRACED.match(text, start)
        if not match:
            if text.startswith(('{#', '{/'), start):
                raise PromptSyntaxError('invalid_template', f'{field}: unterminated section at offset {start}.')
            parts.append('{')
            cursor = start + 1
            continue
        name = match.group(1)
        cursor = match.end()
        if not _reserved(name):
            parts.append(match.group())
            continue
        if system:
            raise PromptSyntaxError('invalid_template', f'{field}: active construct at offset {start}.')
        if name.startswith(('#', '/')):
            subjects = _condition(name[1:], field, start)
            if stage != STAGE_REFINE and NATIVE_REFERENCE_SUBJECTS.intersection(subjects):
                raise PromptSyntaxError('invalid_template', f'{field}: refine-only condition at offset {start}.')
            if name.startswith('#'):
                sections.append((subjects, start))
                parts.append(SectionStart(subjects))
            elif not sections or sections.pop()[0] != subjects:
                raise PromptSyntaxError('invalid_template', f'{field}: mismatched closing section at offset {start}.')
            else:
                parts.append(SectionEnd())
            continue
        if name == NATIVE_PROMPT_ORIGINAL_MASKED or stage != STAGE_REFINE and name in NATIVE_REFERENCE_SUBJECTS:
            raise PromptSyntaxError('invalid_template', f'{field}: invalid textual marker at offset {start}.')
        markers[name] += 1
        unconditional_text |= name == NATIVE_PROMPT_TEXT and not sections
        parts.append(Marker(name))
    if sections:
        raise PromptSyntaxError('invalid_template', f'{field}: unclosed section at offset {sections[-1][1]}.')
    return tuple(parts), markers, unconditional_text


def compile_prompt(stage: str, system: str, user: str) -> CompiledPrompt:
    """Validate both authored fields and compile their native literal/section grammar."""
    if stage not in NATIVE_STAGES:
        raise PromptSyntaxError('invalid_template', f'{stage}: unsupported native prompt stage.')
    system_parts, _, _ = _parse(system, stage, system=True)
    parts, markers, has_text = _parse(user, stage, system=False)
    if not has_text:
        raise PromptSyntaxError('missing_marker', f'{stage}.prompts.user: an unconditional {{TEXT}} is required.')
    return CompiledPrompt(stage, system, user, ''.join(part for part in system_parts if isinstance(part, str)), parts,
                          frozenset(markers), tuple(name for name, count in markers.items() if count > 1))


def check_prompt_readiness(stage: str, system: str, user: str) -> tuple[str, ...]:
    """Adapt the native compiler to the stage readiness interface."""
    try:
        compile_prompt(stage, system, user)
    except PromptSyntaxError as error:
        return (str(error),)
    return ()
