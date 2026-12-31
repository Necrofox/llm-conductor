"""Offline conversion of released context rules and structural overrides."""
import tomllib
from typing import Any, Mapping

from llm_conductor.constants import (
    MIGRATED_CONTEXT_PREFIX,
    NATIVE_CONTEXT_MATCH_KEY,
    NATIVE_SCHEMA_VERSION,
)
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.l10n.native_context import NativeContext, resolve_instruction
from llm_conductor.migration_prompt import PromptMigrationError
from llm_conductor.native_config import resolve_context
from llm_conductor.source_contracts.constants_115 import (
    CONTEXT_MATCH_LAST,
    GLOSSARY_MARKER,
    LINGUISTIC_CONTEXT_MARKER,
    RESOURCE_KEY_MARKER,
)
from llm_conductor.source_contracts.context import (
    ContextRule,
    compile_context_rules,
    compile_leaf_context,
)
from llm_conductor.source_contracts.schema_115 import CONTEXT_SCHEMA
from llm_conductor.toml_render import serialize_document


def _instruction(row: Mapping[str, Any], rule: ContextRule,
                 templates: Mapping[str, Any]) -> dict[str, Any]:
    result = {'slot': rule.slot, 'priority': rule.priority, 'value': row['value'],
              'text': rule.text, 'template': ''}
    selector = row['template'].strip()
    if selector:
        # Native expansion preserves outer whitespace. Keep a live reference
        # only when it produces the exact instruction the released reader used.
        reference = dict(result, text='', template=selector)
        if resolve_instruction(reference, templates) == rule.text:
            return reference
    return result


def convert_context(document: Mapping[str, Any], path: str) -> bytes:
    """Project one complete released catalog without adding default rules.

    Args:
        document: Parsed released context TOML.
        path: Selected physical catalog path.

    Returns:
        Verified UTF-8 TOML for an in-place replacement.

    Raises:
        ConfigValidationError: The released or projected catalog is invalid.
    """
    try:
        rows, templates = CONTEXT_SCHEMA.resolve_catalog(document)
        leaves = CONTEXT_SCHEMA.resolve_leaves(document)
        rules = compile_context_rules(rows, templates)
        exact = compile_leaf_context(leaves, templates)
        overrides = []
        for row, rule in zip(leaves, exact, strict=True):
            if rule.exact_path is None:
                raise ConfigValidationError('Missing structural context path.')
            overrides.append({'key_path': list(rule.exact_path.segments), **_instruction(row, rule, templates)})
        target = {
            'schema_version': NATIVE_SCHEMA_VERSION,
            'inherited_prefix': MIGRATED_CONTEXT_PREFIX,
            'templates': {name: dict(entry) for name, entry in templates.items()},
            'rules': [
                {'name': rule.name, 'pattern': rule.pattern.pattern,
                 'match_on': NATIVE_CONTEXT_MATCH_KEY if rule.match == CONTEXT_MATCH_LAST else rule.match,
                 **_instruction(row, rule, templates)}
                for row, rule in zip(rows, rules, strict=True)
            ],
            'overrides': overrides,
        }
        data, parsed = serialize_document(target)
        NativeContext.compile(resolve_context(parsed, path))
        return data
    except (ConfigValidationError, ValueError, OverflowError, RecursionError):
        raise ConfigValidationError(f'Cannot preserve context catalog: {path}') from None


def context_for_prompts(data: bytes, users: tuple[str, ...]) -> tuple[bytes, bool]:
    """Preserve later released substitutions in a converted author-owned catalog.

    Args:
        data: Validated candidate context bytes before prompt-specific changes.
        users: All released user fields that share this catalog.

    Returns:
        Verified catalog bytes and whether the context wrapper must append KEY_PATH.

    Raises:
        PromptMigrationError: The effect depends on the selected data or stage.
    """
    catalog = tomllib.loads(data.decode('utf-8'))
    rows = [*catalog['rules'], *catalog['overrides']]
    texts = [resolve_instruction(row, catalog['templates']) for row in rows]
    # A combined context/glossary insertion has no second glossary pass.
    paired = [LINGUISTIC_CONTEXT_MARKER in user and GLOSSARY_MARKER in user for user in users]
    cleanup = any(paired) and any(GLOSSARY_MARKER in text for text in texts)
    lift = any(RESOURCE_KEY_MARKER in text for text in texts)
    if not cleanup and not lift:
        return data, False
    if cleanup and not all(both and user.rfind(LINGUISTIC_CONTEXT_MARKER) < user.rfind(GLOSSARY_MARKER)
                           for user, both in zip(users, paired, strict=True)):
        raise PromptMigrationError('Context changes glossary placement. Select the affected input with --job.')
    # Exactly one selected instruction can contribute this suffix, even through inheritance.
    if lift and (len({row['slot'] for row in rows}) != 1 or
                 not all(text.endswith(RESOURCE_KEY_MARKER) and text.count(RESOURCE_KEY_MARKER) == 1 for text in texts)):
        raise PromptMigrationError('Context key placement depends on selected slots. Select the input with --job.')
    for row, text in zip(rows, texts, strict=True):
        replacement = text.replace(GLOSSARY_MARKER, '') if cleanup else text
        if lift:
            replacement = replacement.removesuffix(RESOURCE_KEY_MARKER)
        if not replacement.strip() or RESOURCE_KEY_MARKER in replacement:
            raise PromptMigrationError('Context substitution changes an instruction. Select the input with --job.')
        if replacement != text:
            row.update(text=replacement, template='')
    result, parsed = serialize_document(catalog)
    NativeContext.compile(resolve_context(parsed, 'migrated context'))
    return result, lift
