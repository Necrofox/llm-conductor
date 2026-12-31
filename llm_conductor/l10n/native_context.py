"""Native context selection and canonical material without historical trimming."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Mapping

from llm_conductor.constants import (
    CONTEXT_MATCH_PATH,
    HINT_ORIGIN_INHERITED,
    INHERITED_CONFIDENCE_FACTOR,
    INHERITED_MIN_PRIORITY,
    INHERITED_PRIORITY_REDUCTION,
)
from llm_conductor.core.native_identity import domain_digest
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.l10n.context import ContextRule, KeyPath, LinguisticHint


def resolve_instruction(row: Mapping[str, Any], templates: Mapping[str, Any]) -> str:
    """Resolve one literal instruction or expand its selected template once."""
    text = row['text']
    if row['template']:
        text = templates[row['template']]['text'].replace('{value}', row['value'])
    if not text.strip():
        raise ConfigValidationError('Context instruction has empty or blank effective text.')
    return text


@dataclass(frozen=True)
class NativeContext:
    """Compiled context rules and the digest of their effective material."""

    inherited_prefix: str
    rules: tuple[ContextRule, ...]
    exact: Mapping[KeyPath, tuple[ContextRule, ...]]
    digest: str

    @classmethod
    def compile(cls, catalog: Mapping[str, Any] | None) -> NativeContext:
        """Build one selector and canonical digest from a resolved catalog."""
        if catalog is None:
            return cls('', (), MappingProxyType({}), domain_digest('context', None))
        templates = catalog['templates']
        rule_material = []
        override_material = []
        rules = []
        exact: dict[KeyPath, list[ContextRule]] = {}
        seen_addresses: set[tuple[KeyPath, str]] = set()
        for row in catalog['rules']:
            instruction = resolve_instruction(row, templates)
            material = {key: row[key] for key in ('name', 'match_on', 'pattern', 'slot', 'priority')}
            rule_material.append({**material, 'text': instruction})
            rules.append(ContextRule(row['name'], row['match_on'], re.compile(row['pattern']),
                                     row['slot'], row['priority'], instruction))
        for index, row in enumerate(catalog['overrides']):
            path = KeyPath(tuple(row['key_path']))
            instruction = resolve_instruction(row, templates)
            override_material.append({'key_path': list(path.segments), 'slot': row['slot'],
                                      'priority': row['priority'], 'text': instruction})
            address = (path, row['slot'])
            if address in seen_addresses:
                raise ConfigValidationError('Duplicate context override address and slot.')
            seen_addresses.add(address)
            exact.setdefault(path, []).append(ContextRule(f'leaf-{index}', CONTEXT_MATCH_PATH, re.compile(''), row['slot'],
                                                          row['priority'], instruction, exact_path=path))
        inherited_prefix = catalog['inherited_prefix']
        material = {'inherited_prefix': inherited_prefix, 'rules': rule_material, 'overrides': override_material,
                    'templates': {name: template['text'] for name, template in templates.items()}}
        return cls(inherited_prefix, tuple(rules), MappingProxyType({key: tuple(value) for key, value in exact.items()}),
                   domain_digest('context', material))

    def select(self, leaf: KeyPath) -> tuple[LinguisticHint, ...]:
        """Select local overrides, regex hints and nearest inherited hints by slot."""
        hints = [rule.as_hint() for rule in self.exact.get(leaf, ())]
        seen = {hint.slot for hint in hints}
        for path in (leaf, *reversed(leaf.iter_ancestors())):
            inherited = path != leaf
            if inherited and not path.segments:
                continue
            for rule in self.rules:
                if rule.slot in seen or not rule.matches(path):
                    continue
                hint = rule.as_hint()
                seen.add(rule.slot)
                if inherited:
                    hint = replace(hint, instruction=self.inherited_prefix + hint.instruction,
                                   priority=max(hint.priority - INHERITED_PRIORITY_REDUCTION, INHERITED_MIN_PRIORITY),
                                   confidence=hint.confidence * INHERITED_CONFIDENCE_FACTOR,
                                   origin=HINT_ORIGIN_INHERITED, parent_path=path.report_key())
                hints.append(hint)
        return tuple(sorted(hints, key=lambda hint: hint.priority, reverse=True))
