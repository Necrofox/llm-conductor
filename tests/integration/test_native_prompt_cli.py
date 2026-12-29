"""Production native readiness, prefix preflight and explicit request preview."""
import hashlib
import json
import os
import shutil
import subprocess
import tomllib
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest
from jsonschema import Draft202012Validator

from llm_conductor.cli.main import _dispatch_native, _native_read_services
from llm_conductor.cli.native_jobs import JobOptions, NativeJobResolver
from llm_conductor.cli.work_layout import NativeWorkLayout
from llm_conductor.core.io import FileOperations
from llm_conductor.core.native_identity import domain_digest
from llm_conductor.core.request_prefixes import PrefixCatalog, load_prefix_catalog
from llm_conductor.exceptions import TargetError
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_acceptance import (
    Candidate,
    CandidateSource,
    final_answer,
)
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_identity import output_digest, source_digest
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import NativeGlossary, content_digest
from llm_conductor.native_config import NativeProfile, resolve_context


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


@pytest.fixture
def simple_job(tmp_path):
    conductor = tmp_path / 'conductor.toml'
    conductor.write_text('schema_version=10\n', encoding='utf-8')
    profile = tmp_path / 'profile.toml'
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{TEXT}"\nsystem="{{TEXT}}"\n'
                       '[refine.prompts]\nuser="{TEXT}"\n', encoding='utf-8')
    source = tmp_path / 'job.json'
    write_json(source, {'items': ['Guild'], 'a.b': 'Literal {TEXT}', 'a': {'b': 'Other'}})
    return conductor, profile, source


def invocation(conductor, source, *extra):
    return ['--config', str(conductor), 'run', '--job', str(source), '--dry-run', *extra]


def fixture_key(request):
    """Independent canonical request fixture identity, supplied at the consumer boundary."""
    body = {key: value for key, value in request.payload.items() if key != 'keep_alive'}
    material = {'stage': request.stage, 'protocol': request.protocol, 'endpoint': request.endpoint,
                'payload': body, 'input_text': request.input_text, 'content_digest': request.content_digest}
    canonical = json.dumps(['request', 10, material], ensure_ascii=False, sort_keys=True,
                           separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def test_readiness_parser_is_real_and_warning_only(simple_job, capsys):
    conductor, profile, source = simple_job
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{TEXT}/{TEXT}"\n'
                       '[refine.prompts]\nuser="{#CONTEXT}{TEXT}{/CONTEXT}"\n', encoding='utf-8')
    assert _dispatch_native(['--config', str(conductor), 'validate']) == 3
    output = capsys.readouterr().err
    assert 'missing_marker' in output and 'refine.prompts.user' in output
    assert _dispatch_native(invocation(conductor, source, '--stage', 'transform')) == 0
    assert 'repeated_marker' in capsys.readouterr().err
    assert not (source.parent / 'result').exists()


def test_dry_run_actual_stdout_and_jsonl_identity_boundary(simple_job, capsys):
    conductor, _, source = simple_job
    output = source.parent / 'requests.jsonl'
    args = invocation(conductor, source, '--stage', 'transform', '--preview-requests', '--preview-path', '["a.b"]')
    assert _dispatch_native(args) == 0
    captured = capsys.readouterr().out
    assert 'key_path: ["a.b"]' in captured and 'Literal {TEXT}' in captured and 'Other' not in captured
    output.write_text('keep', encoding='utf-8')
    assert _dispatch_native([*args, '--preview-output', str(output)], identity=lambda _: 'truncated') == 1
    assert output.read_text(encoding='utf-8') == 'keep'
    assert 'full native request identity' in capsys.readouterr().err
    assert _dispatch_native([*args, '--preview-output', str(output)]) == 0
    record = json.loads(output.read_text(encoding='utf-8'))
    schema = json.loads((Path(__file__).resolve().parents[2] / 'doc/contracts/managed-v10.schema.json').read_text(encoding='utf-8'))
    Draft202012Validator(schema).validate(record)
    assert record['key_path'] == ['a.b'] and record['payload']['messages'][0]['content'] == '{TEXT}'
    assert record['payload']['messages'][-1]['content'] == 'Literal {TEXT}'
    assert len(record['request_key']) == 64
    assert not (source.parent / 'result').exists()


def test_preliminary_refine_and_budget_are_across_stages(simple_job, capsys):
    conductor, _, source = simple_job
    output = source.parent / 'preview.jsonl'
    args = invocation(conductor, source, '--preview-path', '["items",0]', '--preview-output', str(output))
    assert _dispatch_native(args, identity=fixture_key) == 0
    rows = [json.loads(line) for line in output.read_text(encoding='utf-8').splitlines()]
    assert [(row['stage'], row['preliminary'], row['request_key'] is None) for row in rows] == [
        ('transform', False, False), ('refine', True, True)]
    assert 'preliminary' in rows[1]['note']
    assert not capsys.readouterr().out
    assert _dispatch_native([*args, '--preview-limit', '1'], identity=fixture_key) == 0
    assert len(output.read_text(encoding='utf-8').splitlines()) == 1
    assert _dispatch_native([*args, '--preview-limit', '0']) == 0
    assert output.read_text(encoding='utf-8') == ''


def create_catalog(source, layout, *, paths, glossary=None, context=None, stage='transform'):
    work = Path(layout.work_dir)
    work.mkdir(exist_ok=True)
    write_json(Path(layout.owner_path), layout.owner_document())
    profile = NativeProfile.from_toml({'schema_version': 10})
    live = {'source': domain_digest('source', json.loads(source.read_text(encoding='utf-8'))),
            'context': NativeContext.compile(context).digest, 'glossary': NativeGlossary.compile(glossary).digest,
            'content': content_digest(profile.content)}
    rows = [{'kind': 'request_prefix_catalog', 'schema_version': 10, 'owner_digest': layout.owner_digest},
            {'kind': 'request_prefix_binding', 'schema_version': 10, 'relative_path': source.name, 'stage': stage,
             **{f'{name}_digest': value for name, value in live.items()}}]
    for key, prefix in paths:
        rows.append({'kind': 'request_prefix', 'schema_version': 10, 'relative_path': source.name, 'stage': stage,
                     'key_path': key, 'prefix': prefix, 'prefix_digest': hashlib.sha256(prefix.encode('utf-8')).hexdigest()})
    catalog = work / 'request_prefixes.jsonl'
    catalog.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    return catalog


def test_prefix_complete_coverage_before_preview_even_with_limit_zero(simple_job, capsys, monkeypatch):
    conductor, profile, source = simple_job
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    catalog = create_catalog(source, layout, paths=[(['items', 0], 'literal {TEXT} ')])
    before = catalog.read_bytes()
    args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir,
                      '--cache-dir', layout.cache_dir, '--preview-requests', '--preview-limit', '0')

    def unexpected(*args, **kwargs):
        pytest.fail('Invalid prepared work attempted a write or provider call')

    monkeypatch.setattr(FileOperations, 'write_text_atomic', unexpected)
    monkeypatch.setattr('llm_conductor.core.api_client.post_json', unexpected)
    assert _dispatch_native(args) == 2
    assert 'prefix_missing' in capsys.readouterr().err
    assert catalog.read_bytes() == before
    assert not Path(layout.progress_path).exists()
    assert not (Path(layout.work_dir) / '.llmc.lock').exists()


def test_valid_prefix_and_stale_glossary_order(simple_job, capsys):
    conductor, profile, source = simple_job
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    glossary = source.parent / 'glossary.json'
    terms = {'Guild': 'G', 'Other': 'O'}
    write_json(glossary, terms)
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    create_catalog(source, layout, glossary=terms, paths=[(['items', 0], 'literal {TEXT}: '), (['a.b'], ''), (['a', 'b'], 'P')])
    args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir,
                      '--cache-dir', layout.cache_dir, '--preview-requests')
    assert _dispatch_native(args) == 0
    out = capsys.readouterr()
    assert 'literal {TEXT}: Guild' in out.out and 'unused_glossary' not in out.err
    write_json(glossary, dict(reversed(list(terms.items()))))
    assert _dispatch_native(args) == 2
    assert 'prefix_stale' in capsys.readouterr().err


def test_input_change_during_preparation_refuses_readiness(simple_job, capsys, monkeypatch):
    conductor, _, source = simple_job
    original_read = FileOperations.read_regular_bytes

    def change_after_read(self, file_path, *args, **kwargs):
        result = original_read(self, file_path, *args, **kwargs)
        if Path(file_path) == source:
            source.write_text('{"changed":"input"}', encoding='utf-8')
        return result

    monkeypatch.setattr(FileOperations, 'read_regular_bytes', change_after_read)
    assert _dispatch_native(invocation(conductor, source, '--stage', 'transform')) == 2
    assert 'external_change' in capsys.readouterr().err


def test_frozen_refine_prefix_with_changed_draft(simple_job, capsys):
    conductor, profile, source = simple_job
    write_json(source, {'items': ['Guild']})
    draft = source.parent / 'draft.json'
    write_json(draft, {'items': ['Draft one']})
    profile.write_text('schema_version=10\n[refine.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    manifest = source.parent / 'manifest.toml'
    manifest.write_text('schema_version=10\nwork_dir="work"\ncache_dir="cache"\n'
                        '[[jobs]]\ninput="job.json"\ndraft="draft.json"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(manifest), 'manifest', str(source.parent / 'work'), str(source.parent / 'cache'))
    catalog = create_catalog(source, layout, paths=[(['items', 0], 'Fixed reference: ')], stage='refine')
    before = catalog.read_bytes()
    args = invocation(conductor, manifest, '--preview-requests')
    assert _dispatch_native(args) == 0
    assert 'Fixed reference: Draft one' in capsys.readouterr().out
    write_json(draft, {'items': ['Draft two']})
    assert _dispatch_native(args) == 0
    assert 'Fixed reference: Draft two' in capsys.readouterr().out
    assert catalog.read_bytes() == before


def test_missing_prefix_in_last_manifest_file_blocks_all_sinks(simple_job, capsys):
    conductor, profile, source = simple_job
    write_json(source, {'x': 'First'})
    write_json(source.parent / 'second.json', {'x': 'Second'})
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    manifest = source.parent / 'manifest.toml'
    manifest.write_text('schema_version=10\nstage="transform"\nwork_dir="work"\ncache_dir="cache"\n'
                        '[[jobs]]\ninput="job.json"\n[[jobs]]\ninput="second.json"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(manifest), 'manifest', str(source.parent / 'work'), str(source.parent / 'cache'))
    create_catalog(source, layout, paths=[(['x'], 'first prefix: ')])
    output = source.parent / 'preview.jsonl'
    assert _dispatch_native(invocation(conductor, manifest, '--preview-requests', '--preview-output', str(output)),
                            identity=fixture_key) == 2
    result = capsys.readouterr()
    assert 'prefix_missing' in result.err and 'second.json' in result.err
    assert not result.out and not output.exists()


def test_catalog_presence_does_not_enable_prepared_mode_or_allow_alias(simple_job, capsys):
    import os

    conductor, _, source = simple_job
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    catalog = create_catalog(source, layout, paths=[])
    catalog.write_text('malformed but inactive', encoding='utf-8')
    args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir,
                      '--cache-dir', layout.cache_dir, '--preview-requests')
    assert _dispatch_native(args) == 0
    assert 'Guild' in capsys.readouterr().out
    alias = source.parent / 'alias.jsonl'
    os.link(catalog, alias)
    assert _dispatch_native([*args, '--preview-output', str(alias)], identity=fixture_key) == 2
    assert 'must not overwrite' in capsys.readouterr().err
    assert catalog.read_text(encoding='utf-8') == 'malformed but inactive'


@pytest.mark.parametrize('name,stage,uses_prefix', [('profile.example.toml', 'transform', False),
                                                     ('profile-refine.example.toml', 'refine', False),
                                                     ('profile-prepared.example.toml', 'transform', True)])
def test_native_documented_profile_templates_compile(name, stage, uses_prefix):
    examples = Path(__file__).resolve().parents[2] / 'examples'
    profile = NativeProfile.from_toml(tomllib.loads((examples / name).read_text(encoding='utf-8')))
    config = profile.stages[stage]
    prompt = compile_prompt(stage, config.system, config.user)
    assert not profile.readiness_errors((stage,))
    assert prompt.uses_prefix is uses_prefix
    assert 'example input' in prompt.render({'TEXT': 'example input', 'REQUEST_PREFIX': 'Reference: '})


def test_native_preview_respects_traversal_depth_but_prefix_coverage_remains_complete(simple_job, capsys):
    conductor, profile, source = simple_job
    conductor.write_text('schema_version=10\n[limits]\nmax_recursion_depth=1\n', encoding='utf-8')
    args = invocation(conductor, source, '--stage', 'transform', '--preview-requests')
    assert _dispatch_native(args) == 0
    output = capsys.readouterr().out
    assert 'Literal {TEXT}' in output and 'Other' not in output and 'Guild' not in output
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    create_catalog(source, layout, paths=[(['a.b'], '')])
    assert _dispatch_native([*args, '--work-dir', layout.work_dir, '--cache-dir', layout.cache_dir]) == 2
    assert 'prefix_missing' in capsys.readouterr().err


def test_native_preview_write_failure_does_not_publish_partial_stdout(simple_job, capsys, monkeypatch):
    conductor, _, source = simple_job
    output = source.parent / 'preview.jsonl'
    output.write_text('keep', encoding='utf-8')

    def refuse(*args, **kwargs):
        raise OSError('synthetic output write failure')

    monkeypatch.setattr(FileOperations, 'write_guarded_text_atomic', refuse)
    args = invocation(conductor, source, '--stage', 'transform', '--preview-requests', '--preview-output', str(output))
    assert _dispatch_native(args, identity=fixture_key) == 2
    result = capsys.readouterr()
    assert 'Cannot write request preview' in result.err
    assert not result.out
    assert output.read_text(encoding='utf-8') == 'keep'


def test_native_root_string_prepared_prefix_and_typed_address(simple_job, capsys):
    conductor, profile, source = simple_job
    write_json(source, 'Root text')
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{KEY_PATH}: {REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    create_catalog(source, layout, paths=[([], 'prepared: ')])
    output = source.parent / 'preview.jsonl'
    args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir,
                      '--cache-dir', layout.cache_dir, '--preview-output', str(output), '--preview-path', '[]')
    assert _dispatch_native(args, identity=fixture_key) == 0
    row = json.loads(output.read_text(encoding='utf-8'))
    assert row['key_path'] == [] and row['payload']['messages'][-1]['content'] == 'root: prepared: Root text'
    assert not capsys.readouterr().out


def test_selected_glossary_without_marker_warns_and_succeeds(simple_job, capsys):
    conductor, _, source = simple_job
    write_json(source.parent / 'glossary.json', {'Guild': 'G'})
    assert _dispatch_native(invocation(conductor, source, '--stage', 'transform', '--preview-requests')) == 0
    captured = capsys.readouterr()
    assert 'unused_glossary' in captured.err
    assert 'Guild' in captured.out


@pytest.mark.parametrize('resource', ['conductor', 'manifest', 'profile', 'context', 'glossary', 'source', 'draft', 'catalog'])
def test_snapshot_rejects_transient_bytes_from_every_selected_resource(simple_job, capsys, monkeypatch, resource):
    conductor, profile, source = simple_job
    write_json(source, {'x': 'Original A'})
    profile.write_text('schema_version=10\n[refine.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    directory = source.parent
    draft = directory / 'draft.json'
    write_json(draft, {'x': 'Draft'})
    context = directory / 'context.toml'
    context.write_text('schema_version=10\n', encoding='utf-8')
    glossary = directory / 'glossary.json'
    write_json(glossary, {})
    manifest = directory / 'manifest.toml'
    manifest.write_text('schema_version=10\nwork_dir="work"\ncache_dir="cache"\n'
                        '[[jobs]]\ninput="job.json"\ndraft="draft.json"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(manifest), 'manifest', str(directory / 'work'), str(directory / 'cache'))
    catalog = create_catalog(source, layout, stage='refine', glossary={},
                             context=resolve_context({'schema_version': 10}, str(context)), paths=[(['x'], 'P: ')])
    selected = {'conductor': conductor, 'manifest': manifest, 'profile': profile, 'context': context,
                'glossary': glossary, 'source': source, 'draft': draft, 'catalog': catalog}[resource]
    original = selected.read_bytes()
    reader = FileOperations.read_regular_bytes
    changed = False

    def transient_read(self, path, *args, **kwargs):
        nonlocal changed
        if Path(path) != selected or changed:
            return reader(self, path, *args, **kwargs)
        changed = True
        selected.write_bytes(b' ' + original)
        try:
            return reader(self, path, *args, **kwargs)
        finally:
            selected.write_bytes(original)

    monkeypatch.setattr(FileOperations, 'read_regular_bytes', transient_read)
    output = directory / 'preview.jsonl'
    assert _dispatch_native(invocation(conductor, manifest, '--preview-requests', '--preview-output', str(output)),
                            identity=fixture_key) == 2
    result = capsys.readouterr()
    assert changed and 'external_change' in result.err
    assert selected.read_bytes() == original and not result.out and not output.exists()


def test_transient_source_cannot_validate_binding_for_different_live_source(simple_job, capsys, monkeypatch):
    conductor, profile, source = simple_job
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    write_json(source, {'x': 'Transient B'})
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    create_catalog(source, layout, paths=[(['x'], 'Bound to B: ')])
    transient = source.read_bytes()
    write_json(source, {'x': 'Original A'})
    original = source.read_bytes()
    args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir,
                      '--cache-dir', layout.cache_dir)
    assert _dispatch_native(args) == 2
    assert 'prefix_stale' in capsys.readouterr().err
    reader = FileOperations.read_regular_bytes
    changed = False

    def temporary_source(self, path, *args, **kwargs):
        nonlocal changed
        if Path(path) != source or changed:
            return reader(self, path, *args, **kwargs)
        changed = True
        source.write_bytes(transient)
        try:
            return reader(self, path, *args, **kwargs)
        finally:
            source.write_bytes(original)

    monkeypatch.setattr(FileOperations, 'read_regular_bytes', temporary_source)
    assert _dispatch_native(args) == 2
    result = capsys.readouterr()
    assert 'external_change' in result.err and not result.out
    assert source.read_bytes() == original


@pytest.mark.parametrize('resource', ['context.toml', 'glossary.json', 'preferred-context'])
def test_default_resource_appearance_refuses_prepared_readiness(simple_job, capsys, monkeypatch, resource):
    conductor, profile, source = simple_job
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    write_json(source, {'x': 'Original'})
    context = None
    if resource == 'preferred-context':
        config = source.parent / 'config'
        config.mkdir()
        conductor = conductor.rename(config / conductor.name)
        profile.rename(config / profile.name)
        (config / 'context.toml').write_text('schema_version=10\n', encoding='utf-8')
        context = resolve_context({'schema_version': 10}, 'shared context')
        resource = 'context.toml'
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    create_catalog(source, layout, paths=[(['x'], 'Reference: ')], context=context)
    resolve_prepare = NativeJobResolver.prepare

    def appear(self, job, *args, **kwargs):
        if resource == 'glossary.json':
            material = '{}'
        elif context is None:
            material = 'schema_version=10\n'
        else:
            material = 'schema_version=10\ninherited_prefix="new"\n'
        (source.parent / resource).write_text(material, encoding='utf-8')
        return resolve_prepare(self, job, *args, **kwargs)

    monkeypatch.setattr(NativeJobResolver, 'prepare', appear)
    args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir, '--cache-dir', layout.cache_dir)
    assert _dispatch_native(args) == 2
    result = capsys.readouterr()
    assert 'external_change' in result.err and 'default resource' in result.err and not result.out
    monkeypatch.setattr(NativeJobResolver, 'prepare', resolve_prepare)
    assert _dispatch_native(args) == 2
    assert 'prefix_stale' in capsys.readouterr().err


def test_prepared_source_and_draft_views_cannot_change_snapshot(simple_job):
    conductor, profile, source = simple_job
    write_json(source, {'items': ['Original A']})
    draft = source.parent / 'draft.json'
    write_json(draft, {'items': ['Draft A']})
    profile.write_text('schema_version=10\n[refine.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    manifest = source.parent / 'manifest.toml'
    manifest.write_text('schema_version=10\nwork_dir="work"\ncache_dir="cache"\n'
                        '[[jobs]]\ninput="job.json"\ndraft="draft.json"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(manifest), 'manifest', str(source.parent / 'work'), str(source.parent / 'cache'))
    create_catalog(source, layout, paths=[(['items', 0], 'P: ')], stage='refine')
    reader, ops, logger = _native_read_services(30, 100, 'INFO')
    resolver = NativeJobResolver(reader, _native_read_services)
    prepared = resolver.prepare(resolver.resolve(str(manifest), str(conductor), JobOptions()), can_call_api=False)
    item = prepared.entries[0]
    item.original['items'][0] = 'Mutated source'
    item.draft['items'].append('Mutated draft')
    prepared.recheck(ops, logger)
    assert item.original == {'items': ['Original A']}
    assert item.draft == {'items': ['Draft A']}
    assessment = item.assess('refine', KeyPath(('items', 0)), prepared.prefix_catalog)
    assert assessment.proof.draft_digest == source_digest(item.draft)
    assert assessment.validator.request.input_text == 'Draft A'
    assert assessment.validator.request.payload['messages'][-1]['content'].startswith('P: ')


def test_prepared_snapshot_rechecks_dependent_answers(simple_job):
    conductor, _, source = simple_job
    reader, _, _ = _native_read_services(30, 100, 'INFO')
    resolver = NativeJobResolver(reader, _native_read_services)
    job = resolver.resolve(str(source), str(conductor), JobOptions(stage='all'))
    item = resolver.prepare(job, can_call_api=False).entries[0]
    path = KeyPath(('items', 0))
    transform = item.assess('transform', path, None)
    blocked = item.assess('refine', path, None).select([])
    assert not blocked.accepted and blocked.answer.result.reason == 'dependency_missing'
    refine_only = resolver.resolve(str(source), str(conductor), JobOptions(stage='refine'))
    with pytest.raises(TargetError, match='eligible transform'):
        resolver.prepare(refine_only, can_call_api=False).entries[0].assess('refine', path, None)
    with pytest.raises(TargetError, match='container'):
        item.assess('transform', KeyPath(('items', 0, 0)), None)

    def accepted(assessment, text):
        proof = assessment.proof
        return assessment.select([Candidate(CandidateSource.PROGRESS, proof.request_key, text,
                                            proof, output_digest(text))], accepted_only=True)

    selected = accepted(transform, 'Draft')
    other_snapshot = resolver.prepare(job, can_call_api=False).entries[0]
    mixed = other_snapshot.assess('refine', path, None, selected)
    assert mixed.proof is None
    assert final_answer('Guild', transform=selected, refine=mixed.select([])).value == 'Guild'
    with pytest.raises(TargetError, match='string leaf'):
        item.assess('refine', KeyPath(('items',)), None, selected)
    rechecked = accepted(other_snapshot.assess('transform', path, None), 'Draft')
    assert other_snapshot.assess('refine', path, None, rechecked).proof.input_kind == 'accepted_transform'
    assert item.assess('refine', KeyPath(('a.b',)), None, selected).proof is None
    refine = item.assess('refine', path, None, selected)
    assert refine.validator.request.input_text == 'Draft'
    assert refine.proof.stage_fingerprint == item.fingerprints['refine'].digest
    assert refine.proof.input_kind == 'accepted_transform'
    assert final_answer('Guild', transform=selected, refine=accepted(refine, 'New')).value == 'New'
    assert final_answer('Guild', transform=selected, refine=refine.select([])).value == 'Draft'
    assert not final_answer('Guild', transform=rechecked, refine=accepted(refine, 'New')).complete


def test_identity_callback_and_preview_share_authoritative_payload(simple_job, capsys):
    conductor, _, source = simple_job
    output = source.parent / 'preview.jsonl'
    expected = []

    def mutate_view(request):
        expected.append((fixture_key(request), request.payload))
        request.payload['messages'][-1]['content'] = 'Modified after key'
        return expected[-1][0]

    args = invocation(conductor, source, '--stage', 'transform', '--preview-path', '["items",0]',
                      '--preview-requests', '--preview-output', str(output))
    assert _dispatch_native(args, identity=mutate_view) == 0
    row = json.loads(output.read_text(encoding='utf-8'))
    assert row['payload'] == expected[0][1] and row['request_key'] == expected[0][0]
    assert 'Guild' in capsys.readouterr().out and row['payload']['messages'][-1]['content'] == 'Guild'


def test_preview_parent_redirect_after_guard_preserves_catalog(simple_job, capsys, monkeypatch):
    conductor, profile, source = simple_job
    write_json(source, {'x': 'Original'})
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    catalog = create_catalog(source, layout, paths=[(['x'], 'P: ')])
    before = catalog.read_bytes()
    parent = source.parent / 'preview-parent'
    output = parent / catalog.name
    mkdir = FileOperations.create_directory

    def redirected(path):
        if Path(path) != parent:
            return mkdir(path)
        if os.name == 'nt':
            subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(parent), layout.work_dir],
                           check=True, capture_output=True)
        else:
            parent.symlink_to(layout.work_dir, target_is_directory=True)

    monkeypatch.setattr(FileOperations, 'create_directory', staticmethod(redirected))
    try:
        args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir,
                          '--cache-dir', layout.cache_dir, '--preview-requests', '--preview-output', str(output))
        assert _dispatch_native(args, identity=fixture_key) == 2
        result = capsys.readouterr()
        assert not result.out and 'Cannot write request preview' in result.err
        assert catalog.read_bytes() == before
    finally:
        if parent.exists():
            if os.name == 'nt':
                parent.rmdir()
            else:
                parent.unlink()


def test_input_change_after_preview_parent_creation_refuses_commit(simple_job, capsys, monkeypatch):
    conductor, _, source = simple_job
    parent = source.parent / 'preview-parent'
    output = parent / 'preview.jsonl'
    mkdir = FileOperations.create_directory

    def change_source(path):
        mkdir(path)
        if Path(path) == parent:
            write_json(source, {'changed': 'late'})

    monkeypatch.setattr(FileOperations, 'create_directory', staticmethod(change_source))
    args = invocation(conductor, source, '--stage', 'transform', '--preview-requests', '--preview-output', str(output))
    assert _dispatch_native(args, identity=fixture_key) == 2
    result = capsys.readouterr()
    assert 'external_change' in result.err and not result.out and not output.exists()
    assert not list(parent.iterdir())


def test_unreadable_catalog_reports_corrupt(simple_job, capsys, monkeypatch):
    conductor, profile, source = simple_job
    write_json(source, {'x': 'Original'})
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    catalog = create_catalog(source, layout, paths=[(['x'], 'P: ')])
    reader = FileOperations.read_regular_bytes

    def refuse(self, path, *args, **kwargs):
        if Path(path) == catalog:
            raise PermissionError('synthetic catalog access error')
        return reader(self, path, *args, **kwargs)

    monkeypatch.setattr(FileOperations, 'read_regular_bytes', refuse)
    args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir, '--cache-dir', layout.cache_dir)
    assert _dispatch_native(args) == 2
    assert 'prefix_corrupt' in capsys.readouterr().err


def test_nonregular_profile_is_refused_before_read(simple_job, capsys, monkeypatch):
    conductor, _, source = simple_job
    directory = source.parent / 'directory.toml'
    directory.mkdir()
    reader = FileOperations.read_regular_bytes

    def inspect(self, path, *args, **kwargs):
        assert Path(path) != directory
        return reader(self, path, *args, **kwargs)

    monkeypatch.setattr(FileOperations, 'read_regular_bytes', inspect)
    assert _dispatch_native(invocation(conductor, source, '--stage', 'transform', '--profile', str(directory))) == 3
    assert 'regular file' in capsys.readouterr().err


@pytest.mark.skipif(os.name == 'nt', reason='POSIX filenames may contain backslash or a control character')
@pytest.mark.parametrize('filename', ['unsafe\\name.json', 'unsafe\nname.json'])
def test_native_manifest_and_single_file_reject_unportable_input(simple_job, capsys, filename):
    conductor, _, source = simple_job
    unsafe = source.parent / filename
    write_json(unsafe, {'x': 'Original'})
    (source.parent / 'unsafe').mkdir()
    write_json(source.parent / 'unsafe/name.json', {'x': 'Unrelated'})
    manifest = source.parent / 'manifest.toml'
    manifest.write_text(f'schema_version=10\nstage="transform"\n[[jobs]]\ninput={json.dumps(filename)}\n',
                        encoding='utf-8')
    for target in (unsafe, manifest):
        extra = ('--stage', 'transform') if target == unsafe else ()
        assert _dispatch_native(invocation(conductor, target, *extra)) == 2
        assert 'Invalid job file identity' in capsys.readouterr().err


def test_readiness_diagnostics_name_selected_profile_field_and_opening_offset(simple_job, capsys):
    conductor, _, source = simple_job
    other = source.parent / 'other.toml'
    other.write_text('schema_version=10\n[transform.prompts]\nuser="{TEXT}x{#CONTEXT}unclosed"\n', encoding='utf-8')
    manifest = source.parent / 'manifest.toml'
    manifest.write_text('schema_version=10\nstage="transform"\n[[jobs]]\ninput="job.json"\nprofile="other.toml"\n',
                        encoding='utf-8')
    assert _dispatch_native(invocation(conductor, manifest)) == 3
    message = capsys.readouterr().err
    assert str(other) in message and 'job.json' in message and 'transform.prompts.user' in message and 'offset 7' in message
    assert _dispatch_native(['--config', str(conductor), 'validate', '--profile', str(other)]) == 3
    assert str(other) in capsys.readouterr().err


def test_shared_resources_are_loaded_compiled_and_indexed_once_per_invocation(simple_job, capsys):
    conductor, profile, source = simple_job
    write_json(source, {'x': 'First'})
    second = source.parent / 'second.json'
    write_json(second, {'x': 'Second'})
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    context_path = source.parent / 'context.toml'
    context_path.write_text('schema_version=10\n', encoding='utf-8')
    write_json(source.parent / 'glossary.json', {})
    context = resolve_context({'schema_version': 10}, str(context_path))
    manifest = source.parent / 'manifest.toml'
    manifest.write_text('schema_version=10\nstage="transform"\nwork_dir="work"\ncache_dir="cache"\n'
                        '[[jobs]]\ninput="job.json"\n[[jobs]]\ninput="second.json"\n', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(manifest), 'manifest', str(source.parent / 'work'), str(source.parent / 'cache'))
    catalog = create_catalog(source, layout, paths=[(['x'], 'A: ')], context=context, glossary={})
    first = catalog.read_bytes()
    create_catalog(second, layout, paths=[(['x'], 'B: ')], context=context, glossary={})
    catalog.write_bytes(first + b''.join(catalog.read_bytes().splitlines(keepends=True)[1:]))
    with (patch('llm_conductor.cli.native_jobs.compile_prompt', wraps=compile_prompt) as compiler,
          patch('llm_conductor.cli.native_jobs.load_prefix_catalog', wraps=load_prefix_catalog) as loader,
          patch.object(NativeContext, 'compile', wraps=NativeContext.compile) as context_compiler,
          patch.object(NativeGlossary, 'compile', wraps=NativeGlossary.compile) as glossary_compiler,
          patch.object(FileOperations, 'read_regular_bytes', autospec=True,
                       side_effect=FileOperations.read_regular_bytes) as reads,
          patch.object(PrefixCatalog, 'lookup', autospec=True, side_effect=PrefixCatalog.lookup) as lookup):
        assert _dispatch_native(invocation(conductor, manifest, '--preview-requests')) == 0
    assert (compiler.call_count, loader.call_count, context_compiler.call_count, glossary_compiler.call_count) == (1, 1, 1, 1)
    assert lookup.call_count == 4
    assert Counter(Path(call.args[1]).name for call in reads.call_args_list) == {
        name: 3 for name in ('conductor.toml', 'manifest.toml', 'profile.toml', 'context.toml',
                             'glossary.json', 'job.json', 'second.json', 'request_prefixes.jsonl')}
    output = capsys.readouterr().out
    assert 'A: First' in output and 'B: Second' in output


@pytest.mark.parametrize('change', [
    ('transform.api', 'endpoint="http://localhost:3001/api/chat"'),
    ('transform.api', 'model="different-model"'),
    ('transform.sampling.ollama', 'temperature=0.75'),
    ('validation.length', 'enabled=false'),
])
def test_nonbinding_profile_changes_preserve_prepared_prefix(simple_job, capsys, change):
    conductor, profile, source = simple_job
    write_json(source, {'x': 'Text'})
    stage = 'schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n'
    profile.write_text(stage, encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    create_catalog(source, layout, paths=[(['x'], 'Fixed: ')])
    args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir,
                      '--cache-dir', layout.cache_dir, '--preview-requests')
    assert _dispatch_native(args) == 0
    assert 'Fixed: Text' in capsys.readouterr().out
    profile.write_text(stage + 'system="new system"\n' + f'[{change[0]}]\n{change[1]}\n', encoding='utf-8')
    assert _dispatch_native(args) == 0
    capture = capsys.readouterr()
    assert 'Fixed: Text' in capture.out and 'new system' in capture.out


@pytest.mark.parametrize('dependency', ['context-order', 'context-template', 'context-prefix',
                                       'content', 'source-nonstring', 'glossary-empty'])
def test_binding_refuses_changed_effective_dependencies(simple_job, capsys, dependency):
    conductor, profile, source = simple_job
    write_json(source, {'x': 'Text', 'n': 1})
    stage = 'schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n'
    profile.write_text(stage, encoding='utf-8')
    first = '[[rules]]\nname="first"\npattern="x"\nslot="a"\nmatch_on="key"\ntemplate="note"\nvalue="One"\n'
    second = '[[rules]]\nname="second"\npattern="x"\nslot="b"\nmatch_on="key"\ntext="Two"\n'
    header = 'schema_version=10\ninherited_prefix="Parent: "\n[templates.note]\ntext="Hint {value}"\n'
    context_path = source.parent / 'context.toml'
    context_path.write_text(header + first + second, encoding='utf-8')
    context = resolve_context(tomllib.loads(context_path.read_text(encoding='utf-8')), str(context_path))
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    create_catalog(source, layout, context=context, paths=[(['x'], 'Fixed: ')])
    args = invocation(conductor, source, '--stage', 'transform', '--work-dir', layout.work_dir, '--cache-dir', layout.cache_dir)
    assert _dispatch_native(args) == 0
    capsys.readouterr()
    if dependency == 'context-order':
        context_path.write_text(header + second + first, encoding='utf-8')
    elif dependency == 'context-template':
        context_path.write_text((header + first + second).replace('Hint {value}', 'New {value}'), encoding='utf-8')
    elif dependency == 'context-prefix':
        context_path.write_text((header + first + second).replace('Parent: ', 'Different: '), encoding='utf-8')
    elif dependency == 'content':
        profile.write_text(stage + '[content]\nprotect_pattern=""\n', encoding='utf-8')
    elif dependency == 'source-nonstring':
        write_json(source, {'x': 'Text', 'n': 2})
    else:
        write_json(source.parent / 'glossary.json', {})
    assert _dispatch_native(args) == 2
    assert 'prefix_stale' in capsys.readouterr().err


@pytest.mark.parametrize('missing', ['blank', 'ineligible', 'future-refine'])
def test_prefix_coverage_extends_to_skipped_and_future_leaves(simple_job, capsys, missing):
    conductor, profile, source = simple_job
    write_json(source, {'x': 'Text', 'blank': '   ', 'ineligible': '123'})
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n'
                       '[refine.prompts]\nuser="{REQUEST_PREFIX}{TEXT}"\n', encoding='utf-8')
    paths = [([key], 'P: ') for key in ('x', 'blank', 'ineligible') if key != missing]
    layout = NativeWorkLayout.resolve(str(source), 'json', str(source.parent / 'work'), str(source.parent / 'cache'))
    catalog = create_catalog(source, layout, paths=paths)
    if missing == 'future-refine':
        transform_rows = catalog.read_bytes()
        create_catalog(source, layout, paths=[(['x'], 'R: '), (['blank'], 'R: ')], stage='refine')
        catalog.write_bytes(transform_rows + b''.join(catalog.read_bytes().splitlines(keepends=True)[1:]))
    args = invocation(conductor, source, '--stage', 'all' if missing == 'future-refine' else 'transform',
                      '--work-dir', layout.work_dir, '--cache-dir', layout.cache_dir, '--preview-requests', '--preview-limit', '0')
    assert _dispatch_native(args) == 2
    capture = capsys.readouterr()
    assert 'prefix_missing' in capture.err and not capture.out
    assert ('refine' if missing == 'future-refine' else missing) in capture.err
    if missing == 'future-refine':
        assert 'ineligible' in capture.err


def test_multi_provider_preview_with_inherited_context_matches_wire_and_key(simple_job, capsys):
    conductor, profile, source = simple_job
    write_json(source, {'items': ['Guild']})
    write_json(source.parent / 'second.json', {'items': ['Order']})
    profile.write_text('schema_version=10\n[transform.api]\nprotocol="ollama"\nmodel="left"\n'
                       '[transform.prompts]\nuser="{CONTEXT}|{TEXT}"\n', encoding='utf-8')
    (source.parent / 'other.toml').write_text('schema_version=10\n[transform.api]\nprotocol="openai"\nmodel="right"\n'
                                            'token_limit_parameter="max_completion_tokens"\n'
                                            '[transform.prompts]\nuser="{CONTEXT}|{TEXT}"\n', encoding='utf-8')
    (source.parent / 'context.toml').write_text('schema_version=10\ninherited_prefix="Parent: "\n'
                                              '[[rules]]\nname="inherited"\nmatch_on="key"\npattern="^items$"\n'
                                              'slot="subject"\npriority=10\ntext="Hint"\n', encoding='utf-8')
    manifest = source.parent / 'manifest.toml'
    manifest.write_text('schema_version=10\nstage="transform"\n[[jobs]]\ninput="job.json"\n'
                        '[[jobs]]\ninput="second.json"\nprofile="other.toml"\n', encoding='utf-8')
    output = source.parent / 'preview.jsonl'
    observed = []

    def consume(request):
        observed.append((request.payload, fixture_key(request)))
        return observed[-1][1]

    assert _dispatch_native(invocation(conductor, manifest, '--preview-requests', '--preview-output', str(output)),
                            identity=consume) == 0
    schema = json.loads((Path(__file__).resolve().parents[2] / 'doc/contracts/managed-v10.schema.json').read_text(encoding='utf-8'))
    validator = Draft202012Validator(schema)
    records = [json.loads(line) for line in output.read_text(encoding='utf-8').splitlines()]
    assert len(records) == len(observed) == 2
    for row, (payload, key), protocol, model, text in zip(records, observed, ('ollama', 'openai'),
                                                         ('left', 'right'), ('Guild', 'Order')):
        validator.validate(row)
        assert row['payload'] == payload and row['request_key'] == key
        assert row['protocol'] == protocol and row['payload']['model'] == model
        assert row['key_path'] == ['items', 0] and row['context'][0]['parent'] == ['items']
        assert row['context'][0]['origin'] == 'inherited' and row['context'][0]['text'] == 'Parent: Hint'
        assert row['payload']['messages'][-1]['content'] == f'Parent: Hint|{text}'
    display = capsys.readouterr().out
    for body, _ in observed:
        assert json.dumps(body, ensure_ascii=False, indent=2) in display


@pytest.mark.parametrize('manifest_name,expected,origin', [
    ('job-manifest.example.toml',
     ('Task:\nRewrite the text as a concise support ticket title, preserving its meaning.\n\n'
      'Context:\nParent:  Related ticket title \n\nText:\n[T0]Printer[T1] jams again\n'), 'inherited'),
    ('job-refine.example.toml',
     ('Make the draft a concise support ticket title. Keep it unchanged if it is already suitable.\n'
      'Original:   [T0]Printer[T1] jams again  \nOriginal markers are reference only.\n'
      'Draft: [T0]Printer[T1] jam\n'), None),
])
def test_documented_examples_exact_native_preview(tmp_path, capsys, manifest_name, expected, origin):
    repository = Path(__file__).resolve().parents[2]
    examples = tmp_path / 'examples'
    shutil.copytree(repository / 'examples', examples)
    conductor = tmp_path / 'conductor.toml'
    conductor.write_text('schema_version=10\n', encoding='utf-8')
    output = tmp_path / 'preview.jsonl'
    assert _dispatch_native(invocation(conductor, examples / manifest_name, '--preview-output', str(output),
                                       '--preview-path', '["related",0]'), identity=fixture_key) == 0
    row = json.loads(output.read_text(encoding='utf-8'))
    assert row['key_path'] == ['related', 0] and row['payload']['messages'][-1]['content'] == expected
    assert row['preliminary'] is False
    if origin:
        assert row['context'][0]['origin'] == origin and row['context'][0]['parent'] == ['related']
        assert row['context'][0]['text'] == 'Parent:  Related ticket title '
    else:
        assert row['context'] == []
    assert json.dumps(expected) in (repository / 'doc/prompts.md').read_text(encoding='utf-8')
    assert not capsys.readouterr().out
