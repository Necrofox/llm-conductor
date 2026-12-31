"""Independent disposition and wire checks, without prefix catalogs or captured hints."""
import json
import logging
import tomllib
from collections import Counter
from dataclasses import replace
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm_conductor.core.io import FileOperations
from llm_conductor.l10n.content import ContentRules as NativeRules
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import NativeGlossary, prepare_native_request
from llm_conductor.migration_config import (
    convert_profile_release,
    project_configuration,
)
from llm_conductor.migration_context import convert_context
from llm_conductor.migration_legacy import (
    convert_legacy_conductor,
    convert_legacy_profile,
)
from llm_conductor.migration_prompt import PromptStatus, compile_released_prompt
from llm_conductor.migration_request import compare_prompt_request
from llm_conductor.native_config import NativeProfile, resolve_context
from llm_conductor.source_contracts import configuration_114
from llm_conductor.source_contracts.content import ContentRules
from llm_conductor.source_contracts.context import (
    HintType,
    LinguisticContext,
    LinguisticHint,
    compile_context_rules,
    compile_leaf_context,
)
from llm_conductor.source_contracts.context import (
    KeyPath as SourcePath,
)
from llm_conductor.source_contracts.glossary_cache import GlossaryPatternCache
from llm_conductor.source_contracts.provider import build_model_payload
from llm_conductor.source_contracts.request import assemble_leaf_request
from llm_conductor.toml_render import serialize_document

ROOT = Path(__file__).resolve().parents[1] / 'fixtures/migration'
IO = FileOperations()
# Per protocol: exact ordinary leaf requests, job-dependent requests, API-only.
COUNTS = {
    'baseline': (42, 4, 0), 'conditional': (54, 0, 0), 'original_note': (78, 0, 6),
    'data_markers': (235, 37, 0), 'inheritance': (64, 0, 0), 'keyword_anchors': (773, 123, 64),
}


def _expected_job(case):
    # Independent controls derived from the ordering of the released passes.
    if case['suite'] == 'baseline':
        return int(case['id'].split('-')[-1]) in {54, 55, 56, 57, 87, 89, 90, 91}
    prompt = case['runtime']['prompt']
    original = case['original_text'] or ''
    hints = case['source_hints']
    if case['suite'] == 'data_markers':
        instructions = [h['instruction'] for h in hints]
        inserted = [original, *instructions, *(v for _, v in case['glossary'])]
        if any('{RESOURCE_KEY}' in value for value in inserted):
            return True
        if '{LINGUISTIC_CONTEXT}' in original or '{GLOSSARY}' in original:
            return True
        return ('{LINGUISTIC_CONTEXT}' in prompt and '{GLOSSARY}' in prompt
                and any('{GLOSSARY}' in text for text in instructions))
    if case['suite'] != 'keyword_anchors' or not (hints or case['glossary']):
        return False
    protected = bool(case['content']['mask_pattern'])
    if prompt in ('Verify the draft:\n', '{ORIGINAL_TEXT}Verify the draft:\n'):
        # Boundary LF survives protection. Interior LF is masked in one variant.
        return original == '\n\nGuild original' or (not protected and original in (
            'Guild\n\nVerify this', 'Guild\n\nOriginal only'))
    if prompt in ('Do your best.', 'Verify the draft:\n{ORIGINAL_TEXT}', 'Review the draft:\n{ORIGINAL_TEXT}'):
        return 'verify' in original.lower() and not (protected and original.startswith('<span'))
    return False


def _check(condition, case_id, category):
    if not condition:
        pytest.fail(f'{case_id}: {category}', pytrace=False)


@pytest.fixture(scope='module')
def matrix():
    def rows(name):
        text = IO.read_text_with_retry(str(ROOT / 'v1_1_5' / name))
        return [json.loads(line) for line in text.splitlines()]

    cases = rows('prompt-inputs.jsonl')
    expected = rows('prompt-expected.jsonl')
    ids = {c['id'] for c in cases}
    captures = {c['id']: c for c in expected}
    assert len(cases) == len(ids) == len(expected) == len(captures) == 2960
    assert ids == captures.keys()
    assert len({c['runtime']['prompt'] for c in cases}) == 32
    assert Counter(c['runtime']['api_type'] for c in cases) == {'openai': 1480, 'ollama': 1480}
    assert {c['suite'] for c in cases} == COUNTS.keys()
    return cases, captures


@cache
def _profile(stage, encoded_runtime, encoded_content):
    runtime = json.loads(encoded_runtime)
    protocol = runtime['api_type']
    operation = 'translation' if stage == 'transform' else 'verification'
    sampling = {key: runtime[key] for key in (
        'top_p', 'top_k', 'num_predict', 'num_ctx', 'repeat_penalty', 'stop', 'frequency_penalty', 'presence_penalty')}
    omitted = [key for key, value in sampling.items() if value is None]
    fields = {key: value for key, value in sampling.items() if value is not None}
    model = {
        'processing': json.loads(encoded_content),
        operation: {
            'api': {'model': runtime['model'], 'url': runtime['api_url'], 'type': protocol},
            'sampling': {protocol: dict(fields, temperature=runtime['temp'], omit_parameters=omitted)},
            'prompts': {'system': runtime['system_prompt'], 'user': runtime['prompt']},
        },
    }
    projected = project_configuration({}, model, 'conductor.toml', {})
    settings = projected.profile[stage]
    candidate = compile_released_prompt(stage, **settings['prompts'])
    if candidate.status == PromptStatus.ORDINARY:
        data = convert_profile_release({}, model, 'conductor.toml', {}).profile
    else:
        # A candidate with a variable anchor can be tested on a particular
        # address, but the configuration planner must never install it.
        settings['prompts'] = {'system': candidate.system, 'user': candidate.user}
        data, _ = serialize_document(projected.profile)
    active = NativeProfile.from_toml(tomllib.loads(data.decode()), environ={})
    return candidate, active


def _contexts(case):
    catalog = case['context_catalog']
    if catalog is None:
        # Synthetic detector inputs, never the hints from the expected request.
        hints = tuple(LinguisticHint(**dict(row, hint_type=HintType(row['hint_type'])))
                      for row in case['source_hints'])
        analyzer = SimpleNamespace(analyze=lambda *_: hints)
        native = {'schema_version': 10, 'overrides': [
            {'key_path': case['key_path'], 'slot': h.slot, 'text': h.instruction, 'priority': h.priority}
            for h in hints]}
    else:
        rows, exact, templates = catalog['rows'], catalog['exact'], catalog['templates'] or {}
        source_rules = compile_leaf_context(tuple(exact), templates) + compile_context_rules(tuple(rows), templates)
        analyzer = LinguisticContext(_services(), source_rules)
        data = convert_context({'rules': rows, 'leaves': exact, 'templates': templates}, 'context.toml')
        native = tomllib.loads(data.decode())
    return analyzer, NativeContext.compile(resolve_context(native, 'context.toml'))


def _services():
    return SimpleNamespace(glossary_patterns_cache=GlossaryPatternCache(), logger=logging.getLogger(__name__),
                           validation=SimpleNamespace(allowed_scripts=()), is_debug_mode=False)


def _requests(case):
    runtime, stage = case['runtime'], case['stage']
    candidate, active = _profile(stage, json.dumps(runtime), json.dumps(case['content']))
    analyzer, context = _contexts(case)
    path, terms = tuple(case['key_path']), dict(case['glossary'])
    value, original = case['input_text'], case['original_text']
    source = assemble_leaf_request(
        value=value, path=SourcePath(path), is_verification=stage == 'refine', original_data=original,
        glossary=terms, runtime_config=runtime, rules=ContentRules(**case['content']),
        context_analyzer=analyzer, cache_manager=None, config=_services())
    selected = active.stages[stage]
    template = compile_prompt(stage, selected.system, selected.user)
    _check(not template.uses_prefix, case['id'], 'unexpected prefix')
    target = prepare_native_request(
        stage=selected, template=template, relative_path='item.json', path=KeyPath(path), value=value, original=original,
        context=context, glossary=NativeGlossary.compile(terms), rules=active.content)
    return candidate, source, target


@pytest.mark.parametrize('protocol', ['ollama', 'openai'])
@pytest.mark.parametrize('suite', COUNTS)
def test_released_matrix(matrix, suite, protocol):
    cases, captures = matrix
    counts = Counter()
    for case in cases:
        if case['suite'] != suite or case['runtime']['api_type'] != protocol:
            continue
        identifier = case['id']
        initial = json.dumps(case)
        api_only = case['stage'] == 'refine' and not isinstance(case['original_text'], str)
        job = _expected_job(case)
        candidate, source, target = _requests(case)
        status, reason = compare_prompt_request(candidate, case['runtime'], source, target, case['original_text'])
        _check(json.dumps(case) == initial, identifier, 'input mutated')
        capture = captures[identifier]
        _check((capture['stage_identity'] is None) == api_only, identifier, 'input classification')
        payload = build_model_payload(source.masked_text, dict(case['runtime'], prompt=source.request_prompt))
        _check(payload == capture['payload'], identifier, 'released reconstruction')
        for name in ('prefix', 'core', 'suffix', 'masked_text', 'tag_map'):
            _check(getattr(target, name) == capture['request'][name], identifier, name)
        if job:
            _check(not api_only and status == PromptStatus.NEEDS_JOB and bool(reason), identifier, 'job proof')
            _check(target.payload != capture['payload'], identifier, 'unexpected ordinary match')
            counts['job'] += 1
        else:
            _check(status == PromptStatus.ORDINARY, identifier, reason or 'ordinary classification')
            _check(target.payload == capture['payload'], identifier, 'native payload')
            counts['api' if api_only else 'ordinary'] += 1
    assert (counts['ordinary'], counts['job'], counts['api']) == COUNTS[suite]


def test_one_candidate_cannot_split_an_original_at_a_moving_anchor(matrix):
    cases, _ = matrix
    base = next(c for c in cases if c['suite'] == 'keyword_anchors' and c['runtime']['prompt'] == 'Do your best.'
                and c['source_hints'] and not c['glossary'] and not c['content']['mask_pattern'])
    templates, prefixes = set(), set()
    for original in ('Guild A', 'Guild A\n\nVerify this', 'Guild B\n\nVerify this'):
        candidate, source, target = _requests(dict(base, original_text=original))
        templates.add(candidate.user)
        assert candidate.status == PromptStatus.NEEDS_JOB
        status, reason = compare_prompt_request(candidate, base['runtime'], source, target, original)
        if '\n\n' in original:
            assert status == PromptStatus.NEEDS_JOB and reason == 'keyword anchor in reference'
            assert original not in source.request_prompt
            prefixes.add(source.request_prompt)
        else:
            assert status == PromptStatus.ORDINARY
    assert len(templates) == 1 and len(prefixes) == 2


@pytest.mark.parametrize('fault', ['setup', 'skipped', 'endpoint', 'core', 'system', 'role', 'input', 'user'])
def test_request_drift_is_not_a_prefix_proof(matrix, fault):
    case = matrix[0][0]
    candidate, source, target = _requests(case)
    if fault == 'setup':
        candidate = compile_released_prompt('transform', '<TARGET_LANGUAGE>', 'Translate')
    elif fault == 'skipped':
        target = None
    elif fault in ('endpoint', 'core'):
        target = replace(target, **{fault: 'private-value'})
    else:
        payload = target.payload
        if fault == 'system':
            payload['messages'][0]['content'] = 'private-value'
        elif fault == 'role':
            payload['messages'][-1]['role'] = 'system'
        else:
            payload['messages'][-1]['content'] = 'private-value' + (target.masked_text if fault == 'user' else '')
        target = replace(target, _payload=payload)
    status, reason = compare_prompt_request(candidate, case['runtime'], source, target, None)
    assert status == (PromptStatus.UNREADY if fault == 'setup' else PromptStatus.INCOMPATIBLE)
    assert reason and 'private-value' not in reason


@pytest.mark.parametrize('name', ['omitted', 'init', 'custom_ollama', 'custom_openai'])
def test_114_prompt_paths(name, tmp_path):
    inputs = IO.read_json(str(ROOT / 'v1_1_4/inputs.json'))
    evidence = IO.read_json(str(ROOT / 'v1_1_4/expected.json'))
    case, leaf = inputs['configs'][name], inputs['leaf']
    model, conductor = case.get('llm', {}), case.get('conductor', {})
    if case.get('use_init_templates'):
        model, conductor = [tomllib.loads(evidence['schemas'][key]['template']) for key in ('llm.toml', 'conductor.toml')]
    source = configuration_114.ConfigData.from_toml(model, conductor, environ=case['environ'])
    factory = configuration_114.RuntimeConfigFactory(source)
    catalog = convert_context(leaf['context'], 'context.toml')
    context = NativeContext.compile(resolve_context(tomllib.loads(catalog.decode()), 'context.toml'))
    for branch, profile in convert_legacy_profile(model).items():
        result = convert_profile_release(convert_legacy_conductor(conductor), profile, str(tmp_path / 'conductor.toml'),
                                         case['environ'], context=catalog)
        active = NativeProfile.from_toml(tomllib.loads(result.profile.decode()), environ=case['environ'])
        for stage in active.stages.values():
            refine = stage.name == 'refine'
            key = 'verification' if refine else branch
            runtime = factory.get_verification_config() if refine else factory.get_translation_config_for_mode(branch)
            value = leaf['draft'] if refine else leaf['original']
            request = prepare_native_request(
                stage=stage, template=compile_prompt(stage.name, stage.system, stage.user), relative_path='item.json',
                path=KeyPath(tuple(leaf['path'])), value=value,
                original=leaf['original'] if refine else None, context=context,
                glossary=NativeGlossary.compile(leaf['glossary']), rules=active.content)
            _check((request is not None) == source.processing.accepts(value), name, key + ' eligibility')
            if request is None:
                # The frozen API capture includes a Cyrillic-only draft excluded by
                # the fixture's Latin filter. Verify the wire builder in isolation.
                assert (name, key) == ('custom_ollama', 'verification')
                request = prepare_native_request(
                    stage=stage, template=compile_prompt(stage.name, stage.system, stage.user),
                    relative_path='item.json', path=KeyPath(tuple(leaf['path'])), value=value,
                    original=leaf['original'], context=context, glossary=NativeGlossary.compile(leaf['glossary']),
                    rules=NativeRules('', active.content.mask_pattern, native=True))
            expected = evidence['configs'][name]['requests'][key]
            _check(stage.api.protocol == runtime['api_type'], name, key + ' protocol')
            _check(request.payload == expected['payload'], name, key + ' payload')
            for field in ('prefix', 'core', 'suffix', 'masked_text', 'tag_map'):
                _check(getattr(request, field) == expected['request'][field], name, key + ' ' + field)
