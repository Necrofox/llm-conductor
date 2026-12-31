"""Check native prepared payloads against the independent released capture matrix."""
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from llm_conductor.core.native_identity import domain_digest
from llm_conductor.core.request_prefixes import PrefixCatalogError, parse_prefix_catalog
from llm_conductor.l10n.content import ContentRules
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_identity import native_request_key
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import (
    NativeGlossary,
    content_digest,
    prepare_native_request,
    string_leaves,
)
from llm_conductor.migration_prompt import PromptStatus, compile_released_prompt
from llm_conductor.native_config import NativeEndpoint, NativeStage, resolve_context

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'
SOURCE = FIXTURES / 'migration' / 'v1_1_5'
CATALOG = json.loads((FIXTURES / 'contracts' / 'v10' / 'prefix-catalog.json').read_text(encoding='utf-8'))
DEPENDENCIES = [row for row in json.loads((FIXTURES / 'contracts' / 'v10' / 'identity.json').read_text(
    encoding='utf-8'))['vectors'] if row['domain'] in ('source', 'context', 'glossary', 'content')]


def read_jsonl(name):
    return [json.loads(line) for line in (SOURCE / name).read_text(encoding='utf-8').split('\n') if line]


def jsonl(rows):
    return ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows)


def stage_for(case):
    runtime = case['runtime']
    protocol = runtime['api_type']
    endpoint = NativeEndpoint(runtime['api_url'], protocol, '', None, 30, 1, 1.0,
                              runtime['model'], '', 'max_tokens')
    field_names = {'temperature': 'temp', 'top_p': 'top_p', 'top_k': 'top_k',
                   'max_output_tokens': 'num_predict', 'context_window_tokens': 'num_ctx',
                   'repeat_penalty': 'repeat_penalty', 'frequency_penalty': 'frequency_penalty',
                   'presence_penalty': 'presence_penalty', 'stop_sequences': 'stop'}
    sampling = {key: runtime[source] for key, source in field_names.items() if runtime[source] is not None}
    sampling['omit_parameters'] = []
    return NativeStage(case['stage'], endpoint, runtime['system_prompt'], '{REQUEST_PREFIX}{TEXT}', {protocol: sampling})


def synthetic_source(path, value):
    for segment in reversed(path):
        value = [None] * segment + [value] if type(segment) is int else {segment: value}
    return value


def context_from_material(material):
    if material is None:
        return NativeContext.compile(None)
    document = {'schema_version': 10, **material,
                'templates': {name: {'text': text} for name, text in material['templates'].items()}}
    return NativeContext.compile(resolve_context(document, 'released fixture'))


@pytest.mark.parametrize('vector', DEPENDENCIES, ids=lambda row: row['id'])
def test_production_dependency_projections_match_independent_identity_vectors(vector):
    value = vector['value']
    domain = vector['domain']
    if domain == 'source':
        actual = domain_digest(domain, value)
    elif domain == 'context':
        actual = context_from_material(value).digest
    elif domain == 'glossary':
        actual = NativeGlossary.compile(None if value is None else dict(value)).digest
    else:
        actual = content_digest(ContentRules(value['include_pattern'], value['protect_pattern']))
    assert actual == vector['digest']


def prepared_request(case, context, glossary, content, prefix, relative='fixture.json'):
    stage = stage_for(case)
    template = compile_prompt(stage.name, stage.system, stage.user)
    return prepare_native_request(stage=stage, template=template, relative_path=relative,
                                  path=KeyPath(tuple(case['key_path'])), value=case['input_text'],
                                  original=case['original_text'], context=context, glossary=glossary,
                                  rules=content, request_prefix=prefix)


def assert_request(case, expected, context, glossary, rules, prefix, relative='fixture.json'):
    prepared = prepared_request(case, context, glossary, rules, prefix, relative)
    assert prepared is not None, case['id']
    assert prepared.payload == expected['payload'], case['id']
    body = expected['payload'].copy()
    runtime = case['runtime']
    if runtime['api_type'] == 'ollama':
        body.pop('keep_alive', None)
    material = {'stage': case['stage'], 'protocol': runtime['api_type'], 'endpoint': runtime['api_url'],
                'payload': body, 'input_text': case['input_text'], 'content_digest': content_digest(rules)}
    wire = json.dumps(['request', 10, material], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    assert native_request_key(prepared) == hashlib.sha256(wire.encode('utf-8')).hexdigest(), case['id']
    for name in ('prefix', 'core', 'suffix', 'masked_text', 'tag_map'):
        assert getattr(prepared, name) == expected['request'][name], (case['id'], name)


@pytest.mark.parametrize('suite,count', [('baseline', 92), ('conditional', 108), ('original_note', 156),
                                         ('data_markers', 544), ('inheritance', 128), ('keyword_anchors', 1792)])
def test_reconstructible_released_requests(suite, count):
    cases = read_jsonl('prompt-inputs.jsonl')
    expected = {row['id']: row for row in read_jsonl('prompt-expected.jsonl')}
    # The capture's source hints are resolved instruction evidence. No native
    # conversion algorithm or target response is used to construct expectations.
    selected = [case for case in cases if case['suite'] == suite and expected[case['id']]['stage_identity'] is not None]
    assert len(selected) == count
    owner = CATALOG['owner_digest']
    relative = 'fixture.json'
    for case in selected:
        capture = expected[case['id']]
        path = tuple(case['key_path'])
        source_value = case['input_text'] if case['stage'] == 'transform' else case['original_text']
        source = synthetic_source(path, source_value)
        hints = capture['request']['hints']
        context = context_from_material({'inherited_prefix': '', 'rules': [], 'templates': {},
                                         'overrides': [{'key_path': list(path), 'slot': hint['slot'],
                                                        'priority': hint['priority'], 'text': hint['instruction']}
                                                       for hint in hints]}) if hints else NativeContext.compile(None)
        glossary = NativeGlossary.compile(dict(case['glossary']))
        rules = ContentRules(case['content']['required_content_pattern'], case['content']['mask_pattern'])
        live = {'source': domain_digest('source', source), 'context': context.digest,
                'glossary': glossary.digest, 'content': content_digest(rules)}
        prefix = capture['request']['request_prompt']
        records = [
            {'kind': 'request_prefix_catalog', 'schema_version': 10, 'owner_digest': owner},
            {'kind': 'request_prefix_binding', 'schema_version': 10, 'relative_path': relative, 'stage': case['stage'],
             **{f'{key}_digest': value for key, value in live.items()}},
            {'kind': 'request_prefix', 'schema_version': 10, 'relative_path': relative, 'stage': case['stage'],
             'key_path': list(path), 'prefix': prefix, 'prefix_digest': hashlib.sha256(prefix.encode('utf-8')).hexdigest()},
        ]
        catalog = parse_prefix_catalog(jsonl(records), owner)
        catalog.validate_binding(relative, case['stage'], live, (p.segments for p, _ in string_leaves(source)))
        assert_request(case, capture, context, glossary, rules, catalog.lookup(relative, case['stage'], path))


def test_released_api_only_requests_do_not_claim_work_proof():
    cases = read_jsonl('prompt-inputs.jsonl')
    expected = {row['id']: row for row in read_jsonl('prompt-expected.jsonl')}
    selected = [case for case in cases if expected[case['id']]['stage_identity'] is None]
    assert len(selected) == 140
    assert len(cases) - len(selected) == 2820
    for case in selected:
        capture = expected[case['id']]
        assert case['stage'] == 'refine' and not isinstance(case['original_text'], str)
        rules = ContentRules(case['content']['required_content_pattern'], case['content']['mask_pattern'])
        assert_request(case, capture, NativeContext.compile(None), NativeGlossary.compile(dict(case['glossary'])),
                       rules, capture['request']['request_prompt'])


def test_released_bound_catalog_changed_drafts_and_base_requests():
    vector = CATALOG['catalogs']['released_bound']
    catalog = parse_prefix_catalog(jsonl(vector['records']), CATALOG['owner_digest'])
    expected = {row['id']: row for row in read_jsonl('prefix-expected.jsonl')}
    count = 0
    for case in read_jsonl('prefix-inputs.jsonl'):
        if case['variant'] not in ('base', 'changed'):
            continue
        relative = case['relative_path']
        source = vector['live'][relative]
        context = context_from_material(source['context'])
        glossary = NativeGlossary.compile(dict(source['glossary']))
        rules = ContentRules(source['content']['include_pattern'], source['content']['protect_pattern'])
        live = {'source': domain_digest('source', source['source']), 'context': context.digest,
                'glossary': glossary.digest, 'content': content_digest(rules)}
        catalog.validate_binding(relative, case['stage'], live, (path.segments for path, _ in string_leaves(source['source'])))
        assert_request(case, expected[case['id']], context, glossary, rules,
                       catalog.lookup(relative, case['stage'], tuple(case['key_path'])), relative)
        count += 1
    assert count == 80


def test_reordered_glossary_binding_refuses_before_lookup():
    vector = CATALOG['catalogs']['ordered']
    owner = CATALOG['owner_digest']
    catalog = parse_prefix_catalog(jsonl(vector['records']), owner)
    record = next(row for row in vector['records'] if row['kind'] == 'request_prefix')
    relative = record['relative_path']
    live = vector['live'][relative]
    changed = {domain: domain_digest(domain, value) for domain, value in live.items()}
    changed['glossary'] = NativeGlossary.compile(dict(reversed(live['glossary']))).digest
    with pytest.raises(PrefixCatalogError, match='prefix_stale'):
        catalog.validate_binding(relative, record['stage'], changed, (tuple(record['key_path']),))


@pytest.mark.parametrize('compiled', [False, True])
def test_ordered_glossary_ordinary_native_rewrite_matches_four_captures(compiled):
    expected = {row['id']: row for row in read_jsonl('prefix-expected.jsonl')}
    selected = [case for case in read_jsonl('prefix-inputs.jsonl') if case['variant'] == 'order']
    assert len(selected) == 4
    for case in selected:
        if compiled:
            runtime = case['runtime']
            candidate = compile_released_prompt(case['stage'], runtime['system_prompt'], runtime['prompt'])
            assert candidate.status == PromptStatus.ORDINARY and candidate.system == runtime['system_prompt']
            stage = replace(stage_for(case), system=candidate.system, user=candidate.user)
        else:
            stage = replace(stage_for(case), user='Rules.\n[GLOSSARY DEFINITIONS]: {GLOSSARY}.\nTranslate: {TEXT}')
        template = compile_prompt(stage.name, stage.system, stage.user)
        request = prepare_native_request(stage=stage, template=template, relative_path='ordered.json',
                                         path=KeyPath(tuple(case['key_path'])), value=case['input_text'], original=None,
                                         context=NativeContext.compile(None), glossary=NativeGlossary.compile(dict(case['glossary'])),
                                         rules=ContentRules(case['content']['required_content_pattern'], case['content']['mask_pattern']))
        assert request is not None and request.payload == expected[case['id']]['payload']
