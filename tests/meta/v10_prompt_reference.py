"""Independent, test-only interpretation of the authored prompt examples."""
from __future__ import annotations

import re
from collections import Counter

TEXT_NAMES = frozenset({'TEXT', 'CONTEXT', 'GLOSSARY', 'ORIGINAL_TEXT', 'KEY_PATH', 'REQUEST_PREFIX'})
SUBJECTS = frozenset({'CONTEXT', 'GLOSSARY', 'ORIGINAL_TEXT', 'ORIGINAL_IS_MASKED'})
REFERENCE_ONLY = frozenset({'ORIGINAL_TEXT', 'ORIGINAL_IS_MASKED'})
SETUP_MARKERS = ('<TRANSFORM_TASK>', '<REFINE_TASK>', '<SOURCE_LANGUAGE>', '<TARGET_LANGUAGE>')
BRACED = re.compile(r'\{\{[^{}]*\}\}|\{[^{}]*\}')


class InvalidTemplate(ValueError):
    """The example has an invalid reserved construct."""


def _condition(name):
    subjects = name.split('|')
    if not set(subjects) <= SUBJECTS or len(subjects) != len(set(subjects)):
        raise InvalidTemplate('invalid_template')
    return subjects


def _reserved(item):
    return item in TEXT_NAMES or item == 'ORIGINAL_IS_MASKED' or item.startswith(('#', '/'))


def _render(template, stage, values, replacements, *, system=False):
    output = []
    sections = []
    markers = Counter()
    unconditional_text = False
    previous = 0

    def active():
        return all(selected for _, selected in sections)

    for match in BRACED.finditer(template):
        if active():
            output.append(template[previous:match.start()])
        previous = match.end()
        literal = match.group()
        escaped = literal.startswith('{{')
        item = literal[2:-2] if escaped else literal[1:-1]
        if escaped or not _reserved(item):
            if active():
                is_escape = item in TEXT_NAMES
                if escaped and item.startswith(('#', '/')):
                    _condition(item[1:])
                    is_escape = True
                output.append('{' + item + '}' if escaped and is_escape else literal)
            continue
        if system:
            raise InvalidTemplate('invalid_template')
        if item.startswith(('#', '/')):
            condition = item[1:]
            subjects = _condition(condition)
            if stage != 'refine' and REFERENCE_ONLY.intersection(subjects):
                raise InvalidTemplate('invalid_template')
            if item.startswith('#'):
                selected = any(bool(replacements) if subject == 'ORIGINAL_IS_MASKED'
                               else values.get(subject, '') != '' for subject in subjects)
                sections.append((condition, selected))
            elif not sections or sections.pop()[0] != condition:
                raise InvalidTemplate('invalid_template')
            continue
        if item not in TEXT_NAMES or stage != 'refine' and item in REFERENCE_ONLY:
            raise InvalidTemplate('invalid_template')
        markers[item] += 1
        if item == 'TEXT' and not sections:
            unconditional_text = True
        if active():
            output.append(values.get(item, ''))
    if sections:
        raise InvalidTemplate('invalid_template')
    output.append(template[previous:])
    return ''.join(output), markers, unconditional_text


def authored_prompt_outcome(case):
    """Evaluate independent fixture inputs for grammar and readiness evidence."""
    try:
        if any(marker in case['system'] or marker in case['user'] for marker in SETUP_MARKERS):
            raise InvalidTemplate('unresolved_setup_marker')
        _render(case['system'], case['stage'], case['blocks'], case['original_replacements'], system=True)
        rendered, markers, has_text = _render(case['user'], case['stage'], case['blocks'],
                                               case['original_replacements'])
        if not has_text:
            raise InvalidTemplate('missing_marker')
    except InvalidTemplate as error:
        return {'rendered_user': None, 'reason_code': str(error), 'warnings': []}
    warnings = []
    if any(count > 1 for count in markers.values()):
        warnings.append('repeated_marker')
    for block in ('CONTEXT', 'GLOSSARY'):
        if case['blocks'].get(block, '') and not (markers[block] or markers['REQUEST_PREFIX']):
            warnings.append('unused_' + block.lower())
    return {'rendered_user': rendered, 'reason_code': None, 'warnings': warnings}


def effective_system_reference(template, stage):
    """Return a static system prompt with only authored escapes decoded."""
    rendered, _, _ = _render(template, stage, {}, {}, system=True)
    return rendered
