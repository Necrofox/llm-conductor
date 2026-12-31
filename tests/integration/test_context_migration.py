"""Check projected context both as typed settings and as selected leaf instructions."""
import json
import logging
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm_conductor import migration_context
from llm_conductor.cli.migration_plan import plan_configuration
from llm_conductor.core.access import platform
from llm_conductor.core.io import FileOperations
from llm_conductor.core.migration_archive import resolve_source
from llm_conductor.core.native_migration import apply
from llm_conductor.core.native_migration_types import ArchiveRef
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.migration_context import convert_context
from llm_conductor.native_config import resolve_context
from llm_conductor.schema import NATIVE_CONTEXT_SCHEMA
from llm_conductor.source_contracts.context import KeyPath as ReleasedPath
from llm_conductor.source_contracts.context import (
    LinguisticContext,
    compile_context_rules,
    compile_leaf_context,
)
from llm_conductor.source_contracts.schema_115 import CONTEXT_SCHEMA
from llm_conductor.toml_render import render_document

ROOT = Path(__file__).resolve().parents[2]
IO = FileOperations()
CASES = IO.read_json(str(ROOT / 'tests/fixtures/contracts/v10/context-cases.json'))['cases']
TEMPLATE = 'agent."путь"\\topic'
BODY = 'Say "{value}"\r\nNext\\{value}'
VALUE = 'Снег {value} ❄'
SOURCE = {
    'templates': {TEMPLATE: {'text': BODY}, 'padded': {'text': '\t{value}\r\n'}},
    'rules': [
        {'name': ' first ', 'slot': ' tone ', 'match': ' last ', 'pattern': '^actor$',
         'priority': 11, 'template': ' padded ', 'value': '  quiet  '},
        {'name': 'second', 'slot': 'tone', 'match': 'last', 'pattern': '^actor$', 'priority': 20, 'text': 'loud'},
        {'name': 'line', 'slot': 'role', 'match': ' path ', 'pattern': 'line$', 'priority': 7,
         'template': ' ' + TEMPLATE, 'value': VALUE},
        {'name': 'space', 'slot': 'space', 'match': 'last', 'pattern': '  ', 'text': '  two  '},
    ],
    'leaves': [
        {'path': '[]', 'slot': ' root ', 'text': ' whole ', 'template': '  ', 'value': 'unused'},
        {'path': '["actor", 0]', 'slot': 'tone', 'text': 'index', 'priority': 4},
        {'path': '["actor", "0"]', 'slot': 'tone', 'text': 'key'},
        {'path': '["actor", 1]', 'slot': 'custom', 'template': 'padded', 'value': ' explicit '},
    ],
}


def _resolved(source):
    return resolve_context(tomllib.loads(convert_context(source, 'context.toml').decode()), 'context.toml')


@pytest.mark.parametrize('case', CASES, ids=lambda case: case['id'])
def test_frozen_context_examples(case):
    assert _resolved(case['source']) == resolve_context(case['target'], 'context.toml')


def test_all_dynamic_paths_and_values():
    mapping = IO.read_json(str(ROOT / 'doc/contracts/configuration-field-map.json'))
    source = IO.read_json(str(ROOT / 'tests/fixtures/migration/v1_1_5/configuration-expected.json'))
    schema = source['schemas']['context.toml']
    keys = {f"{a['path'][0]}[].{field['key']}" for a in schema['arrays'] for field in a['row']}
    keys.update(f"{m['path'][0]}.<name>.{field['key']}" for m in schema['maps'] for field in m['entry'])
    pairs = {item['source']: item['target'] for item in mapping['context_mappings']}
    assert len(pairs) == len(mapping['context_mappings']) == 15 and pairs.keys() == keys
    target_keys = {f'{a.name}[].{field.key}' for a in NATIVE_CONTEXT_SCHEMA.arrays for field in a.row}
    target_keys.update(f'{m.name}.<name>.{field.key}' for m in NATIVE_CONTEXT_SCHEMA.maps for field in m.entry)
    assert set(pairs.values()) == target_keys
    catalog = _resolved(SOURCE)
    assert catalog['inherited_prefix'] == mapping['context_values']['inherited_prefix'] == '(inherited from parent) '
    assert catalog['templates'][TEMPLATE]['text'] == BODY
    assert catalog['rules'][0]['text'] == 'quiet' and catalog['rules'][0]['template'] == ''
    assert catalog['rules'][2]['template'] == TEMPLATE and catalog['rules'][2]['value'] == VALUE
    assert catalog['overrides'][0]['value'] == 'unused' and catalog['overrides'][0]['template'] == ''
    assert catalog['overrides'][3]['text'] == 'explicit' and not catalog['overrides'][3]['template']
    for table, target in [('rules', 'rules'), ('leaves', 'overrides')]:
        assert len(catalog[target]) == len(SOURCE[table])
        for old, new in zip(SOURCE[table], catalog[target], strict=True):
            for key, value in old.items():
                address = pairs[f'{table}[].{key}']
                assert address.startswith(target + '[].')
                field = address.split('.')[-1]
                if key == 'match':
                    value = mapping['context_values']['match'][value.strip()]
                elif key == 'path':
                    value = tuple(json.loads(value))
                elif key in ('name', 'slot', 'text', 'template'):
                    value = value.strip()
                if key == 'template' and value == 'padded':
                    value = ''
                assert new[field] == value, address
    assert pairs['templates.<name>.text'] == 'templates.<name>.text'


def test_context_order_selection_and_inheritance():
    rows, templates = CONTEXT_SCHEMA.resolve_catalog(SOURCE)
    exact = compile_leaf_context(CONTEXT_SCHEMA.resolve_leaves(SOURCE), templates)
    analyzer = LinguisticContext(SimpleNamespace(is_debug_mode=False, logger=logging.getLogger(__name__)),
                                 exact + compile_context_rules(rows, templates))
    native = NativeContext.compile(_resolved(SOURCE))

    def hints(items):
        return [(hint.slot, hint.priority, hint.instruction, hint.origin) for hint in items]

    for segments in [(), ('actor',), ('actor', 0), ('actor', '0'), ('actor', 1), ('actor', 0, 'line'), ('x  y',)]:
        assert hints(native.select(KeyPath(segments))) == hints(analyzer.analyze(ReleasedPath(segments), 'sample'))
    assert [h.instruction for h in native.select(KeyPath(('actor', 0, 'line')))] == [
        BODY.replace('{value}', VALUE), '(inherited from parent) quiet']


@pytest.mark.parametrize('source', [
    {'leaves': [{'path': path, 'slot': 'one', 'text': 'ok'}]}
    for path in ['[true]', '[-1]', '[1.0]', '[null]', 'not JSON', '{}', r'["\ud800"]']
] + [
    {'leaves': [dict(SOURCE['leaves'][0]), {'path': '[ ]', 'slot': 'root', 'text': 'two'}]},
    {'rules': [dict(SOURCE['rules'][1]), dict(SOURCE['rules'][1], name=' second ')]},
    {'rules': [dict(SOURCE['rules'][1], pattern='[')]},
    {'rules': [dict(SOURCE['rules'][1], template='also')]},
    {'rules': [dict(SOURCE['rules'][1], text='', template='missing')]},
    {'rules': [dict(SOURCE['rules'][1], unknown=True)]},
    {'templates': {'invalid': {'text': ' '}}},
])
def test_reject_invalid_catalog_without_echoing_values(source):
    with pytest.raises(ConfigValidationError, match='Cannot preserve context') as error:
        convert_context(source, 'context.toml')
    assert 'missing' not in str(error.value)


def test_override_without_a_compiled_address_cannot_become_a_root_rule(monkeypatch):
    rule, = compile_context_rules((SOURCE['rules'][1],))
    monkeypatch.setattr(migration_context, 'compile_leaf_context', lambda *_: (rule,))
    with pytest.raises(ConfigValidationError, match='Cannot preserve context'):
        convert_context({'leaves': [SOURCE['leaves'][0]]}, 'context.toml')


def _inputs(root):
    IO.write_text_atomic(str(root / 'conductor.toml'), '[heartbeat]\ninterval_sec=5')
    IO.write_text_atomic(str(root / 'llm.toml'), '[translation.prompts]\nsystem="Translate."\n'
                         'user="Task{LINGUISTIC_CONTEXT}{GLOSSARY}"\n[verification.prompts]\nsystem="Review."')


@pytest.mark.parametrize('explicit', [True, False])
def test_context_installed_and_archived_in_one_operation(tmp_path, monkeypatch, explicit):
    monkeypatch.chdir(tmp_path)
    _inputs(tmp_path)
    name = 'my-context.toml' if explicit else 'context.toml'
    if explicit:
        IO.write_text_atomic(str(tmp_path / 'context.toml'), 'invalid unselected context')
    path = str(tmp_path / name)
    original = b'\xef\xbb\xbf' + render_document(SOURCE).replace('\n', '\r\n').encode()
    IO.write_private_bytes(path, original)
    options = {'context': name if explicit else None, 'environ': {}}
    preview = plan_configuration(str(tmp_path), IO, **options)
    assert apply(preview, IO, dry_run=True).code == 0
    assert IO.read_regular_bytes(path)[0] == original
    plan = plan_configuration(str(tmp_path), IO, **options)
    assert plan == preview
    item = plan.files[-1]
    assert item.artifact_kind == 'context' and item.action == 'replace'
    result = apply(plan, IO)
    assert result.code == 0 and len(result.paths) == 1, result
    assert platform.capture(path) == item.target.destination.access
    journal = IO.read_json(result.paths[0])
    binding, = [b for b in journal['source_bindings'] if b['target_path'] == path]
    assert binding['original_path'] == path and binding['source_version'] == '1.1.5'
    archive = resolve_source(plan.base, ArchiveRef(**binding['source_ref']), IO)
    assert IO.read_regular_bytes(archive)[0] == original
    assert IO.read_regular_bytes(path)[0] == item.payload
    assert resolve_context(tomllib.loads(item.payload.decode()), path) == _resolved(SOURCE)
    repeat = plan_configuration(str(tmp_path), IO, **options)
    assert all(f.action == 'unchanged' for f in repeat.files)
    again = apply(repeat, IO)
    assert again.code == 0 and not again.paths
    repeat.files[-1].target.verify(IO)


def test_already_native_catalog_is_not_reformatted(tmp_path):
    _inputs(tmp_path)
    path = str(tmp_path / 'context.toml')
    IO.write_text_atomic(path, '# custom formatting\nschema_version  =  10\n')
    plan = plan_configuration(str(tmp_path), IO, environ={})
    assert plan.files[-1].action == 'unchanged'
    assert apply(plan, IO).code == 0
    plan.files[-1].target.verify(IO)


def test_changed_catalog_blocks_the_complete_configuration(tmp_path):
    _inputs(tmp_path)
    path = str(tmp_path / 'context.toml')
    IO.write_text_atomic(path, render_document(SOURCE))
    plan = plan_configuration(str(tmp_path), IO, environ={})
    IO.write_text_atomic(path, '# changed by another writer')
    for dry_run in (True, False):
        result = apply(plan, IO, dry_run=dry_run)
        assert result.code == 2 and not result.paths
        for item in plan.files[:-1]:
            item.target.verify(IO)
        assert IO.read_text_with_retry(path) == '# changed by another writer'


@pytest.mark.parametrize('context', [' ', 'missing.toml'])
def test_explicit_catalog_is_required(tmp_path, context):
    _inputs(tmp_path)
    with pytest.raises(ConfigValidationError, match='context'):
        plan_configuration(str(tmp_path), IO, environ={}, context=context)
