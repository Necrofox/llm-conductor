"""Native configuration and command preparation against the frozen v10 contract."""
import json
import os
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from llm_conductor.cli.init import TomlTemplateRenderer
from llm_conductor.cli.locations import NativeConfigLocations
from llm_conductor.cli.main import _dispatch_native, _native_read_services
from llm_conductor.cli.native_commands import (
    native_preview_selection,
    parse_native_args,
)
from llm_conductor.cli.native_jobs import JobOptions, NativeJobResolver
from llm_conductor.cli.work_layout import NativeWorkLayout
from llm_conductor.cli.work_lock import hold_native_work
from llm_conductor.config import ConfigFileLoader, ConfigLogger
from llm_conductor.constants import MIGRATION_GUARD_SUFFIX
from llm_conductor.core.api_client import create_api_client
from llm_conductor.core.io import FileOperations
from llm_conductor.core.locking import FileLock
from llm_conductor.core.native_identity import canonical_json, domain_digest
from llm_conductor.exceptions import (
    ConfigValidationError,
    LockUnavailableError,
    TargetError,
)
from llm_conductor.native_config import NativeProfile, resolve_context
from llm_conductor.schema import (
    MANIFEST_SCHEMA,
    NATIVE_CONDUCTOR_SCHEMA,
    NATIVE_CONTEXT_SCHEMA,
    PROFILE_SCHEMA,
)

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / 'doc' / 'contracts'
FIXTURES = ROOT / 'tests' / 'fixtures' / 'contracts' / 'v10'


def _plain(value):
    if hasattr(value, 'items'):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def _schema_defaults(schema):
    if 'const' in schema:
        return schema['const']
    if 'default' in schema:
        return schema['default']
    return {key: _schema_defaults(child) for key, child in schema['properties'].items()}


@pytest.mark.parametrize('role,schema', [('conductor', NATIVE_CONDUCTOR_SCHEMA), ('profile', PROFILE_SCHEMA)])
def test_defaults_match_frozen_independent_schema(role, schema):
    definition = json.loads((CONTRACTS / 'configuration-v10.schema.json').read_text(encoding='utf-8'))['$defs'][role]
    resolved = _plain(schema.resolve_document({'schema_version': 10}))
    assert resolved == _schema_defaults(definition)
    Draft202012Validator(definition).validate(resolved)
    rendered = tomllib.loads(TomlTemplateRenderer(schema).render())
    assert rendered == resolved


def _scalar_fields(schema, prefix=()):
    for name, field in schema['properties'].items():
        path = (*prefix, name)
        if 'properties' in field:
            yield from _scalar_fields(field, path)
        elif name != 'schema_version':
            yield path, field


@pytest.mark.parametrize('role,schema', [('conductor', NATIVE_CONDUCTOR_SCHEMA), ('profile', PROFILE_SCHEMA)])
def test_all_declared_native_fields_enforce_frozen_scalar_constraints(role, schema):
    definition = json.loads((CONTRACTS / 'configuration-v10.schema.json').read_text(encoding='utf-8'))['$defs'][role]
    validator = Draft202012Validator(definition)
    for path, field in _scalar_fields(definition):
        invalid_values = [{} if field.get('type') == 'array' else []]
        if 'minimum' in field:
            invalid_values.append(field['minimum'] - 1)
        if 'maximum' in field:
            invalid_values.append(field['maximum'] + 1)
        if 'enum' in field or 'pattern' in field:
            invalid_values.append('__invalid_choice__')
        if field.get('minLength') == 1:
            invalid_values.append('')
        if 'enum' in field.get('items', {}):
            invalid_values.append(['__invalid_choice__'])
        for invalid in invalid_values:
            document = {'schema_version': 10}
            table = document
            for part in path[:-1]:
                table = table.setdefault(part, {})
            table[path[-1]] = invalid
            assert not validator.is_valid(document), (path, invalid)
            with pytest.raises(ConfigValidationError):
                schema.resolve_document(document)


@pytest.mark.parametrize('version', [None, 1, 9, 11, 10.0, True, '10'])
@pytest.mark.parametrize('schema', [NATIVE_CONDUCTOR_SCHEMA, PROFILE_SCHEMA, NATIVE_CONTEXT_SCHEMA, MANIFEST_SCHEMA])
def test_every_native_schema_rejects_inexact_version_before_fields(schema, version):
    data = {} if version is None else {'schema_version': version}
    data['unexpected'] = 'ignored until version is accepted'
    with pytest.raises(ConfigValidationError, match='schema_version = 10'):
        schema.resolve_document(data)


@pytest.mark.parametrize('settings', [
    {'transform': {'api': {'max_attempts': 0}}},
    {'refine': {'api': {'max_attempts': True}}},
    {'refine': {'sampling': {'ollama': {'max_output_tokens': 0}}}},
    {'refine': {'sampling': {'ollama': {'frequency_penalty': float('nan')}}}},
    {'transform': {'sampling': {'openai': {'omit_parameters': ['num_predict']}}}},
    {'validation': {'length': {'max_ratio': float('inf')}}},
    {'validation': {'scripts': {'allowed': ['unknown']}}},
    {'validation': {'tag_nesting': {'void_tags': ['<br>']}}},
    {'content': {'protect_pattern': '['}},
])
def test_full_profile_rejects_invalid_fields_even_if_unselected(settings):
    with pytest.raises(ConfigValidationError):
        NativeProfile.from_toml({'schema_version': 10, **settings})


def test_native_schema_error_does_not_include_credential_value():
    with pytest.raises(ConfigValidationError) as error:
        NativeProfile.from_toml({'schema_version': 10, 'transform': {'api': {'api_key': ['secret-value']}}})
    assert 'api_key' in str(error.value)
    assert 'secret-value' not in str(error.value)


def test_native_content_and_profile_validation_are_independent():
    left = NativeProfile.from_toml({'schema_version': 10, 'validation': {'length': {'enabled': True}}})
    right = NativeProfile.from_toml({'schema_version': 10, 'content': {'protect_pattern': ''},
                                   'validation': {'tag_nesting': {'enabled': True, 'void_tags': ['BR']}}})
    assert left.content.accepts('123') and not left.content.accepts('  ')
    assert left.content.protected_fragments('<b>') == ['<b>']
    assert right.content.protected_fragments('<b>') == []
    assert left.validation['length']['enabled'] and not right.validation['length']['enabled']
    assert right.validation['tag_nesting']['void_tags'] == ('br',)
    with pytest.raises(TypeError):
        left.validation['length']['enabled'] = False


def test_native_active_openai_stop_limit_and_env_fallback():
    settings = {'schema_version': 10, 'refine': {'api': {'protocol': 'openai', 'api_key_env': 'TOKEN',
                                                        'api_key': 'literal', 'max_attempts': 1},
                                                'sampling': {'openai': {'stop_sequences': ['a', 'b', 'c', 'd']}}}}
    profile = NativeProfile.from_toml(settings, environ={'TOKEN': '  '})
    assert profile.stages['refine'].api.api_key == 'literal'
    assert profile.stages['refine'].api.max_attempts == 1
    settings['refine']['sampling']['openai']['stop_sequences'].append('e')
    with pytest.raises(ConfigValidationError, match='at most 4'):
        NativeProfile.from_toml(settings)


@pytest.mark.parametrize('protocol', ['openai', 'ollama'])
def test_native_sampling_uses_provider_wire_names(protocol):
    profile = NativeProfile.from_toml({'schema_version': 10, 'transform': {
        'api': {'protocol': protocol.upper(), 'token_limit_parameter': 'max_completion_tokens',
                'api_key_env': 'TEST', 'api_key': 'fallback'},
        'sampling': {protocol: {'max_output_tokens': 77, 'context_window_tokens': 456,
                                'stop_sequences': ['STOP'], 'omit_parameters': ['top_p']}},
    }}, environ={'TEST': '  selected  '})
    stage = profile.stages['transform']
    payload = create_api_client(protocol).build_request_payload(stage.api.model, 'prepared text', '', stage.transport_sampling())
    assert stage.api.api_key == '  selected  '
    assert 'selected' not in repr(stage.api)
    if protocol == 'openai':
        assert stage.api.get_headers()['Authorization'] == 'Bearer selected'
        assert payload['max_completion_tokens'] == 77 and 'num_ctx' not in payload
        assert payload['stop'] == ['STOP'] and 'top_p' not in payload
    else:
        assert 'Authorization' not in stage.api.get_headers()
        assert payload['options']['num_predict'] == 77 and payload['options']['num_ctx'] == 456
        assert payload['options']['stop'] == ['STOP'] and 'top_p' not in payload['options']


def test_context_contract_and_typed_overrides():
    fixture = json.loads((FIXTURES / 'configuration-examples.json').read_text(encoding='utf-8'))['context']
    resolved = resolve_context(fixture, 'context.toml')
    assert resolved['overrides'][0]['key_path'] == ('items', 0, 'text')
    assert resolve_context({'schema_version': 10, 'overrides': [{'key_path': [], 'slot': 's', 'text': ' x '}]},
                           'context.toml')['overrides'][0]['text'] == ' x '
    for address in ([True], [-1], [10.0]):
        with pytest.raises(ConfigValidationError):
            resolve_context({'schema_version': 10, 'overrides': [{'key_path': address, 'slot': 's', 'text': 'x'}]}, 'ctx')
    for invalid in (
        {'rules': [{'name': 'a', 'slot': 's', 'match_on': 'key', 'pattern': '[', 'text': 'x'}]},
        {'overrides': [{'key_path': [], 'slot': 's', 'template': 'missing'}]},
        {'overrides': [{'key_path': [], 'slot': 's', 'text': 'x'}, {'key_path': [], 'slot': 's', 'text': 'y'}]},
        {'rules': [{'slot': 's', 'match_on': 'key', 'text': 'x'}]},
    ):
        with pytest.raises(ConfigValidationError):
            resolve_context({'schema_version': 10, **invalid}, 'ctx')


def test_native_manifest_strict_rows():
    for invalid in ({}, {'jobs': []}, {'jobs': [{}]}, {'jobs': [{'input': 'a.json', 'original': 'a.json'}]}):
        with pytest.raises(ConfigValidationError):
            MANIFEST_SCHEMA.resolve_document({'schema_version': 10, **invalid})


def _checker(stage: str, system: str, user: str) -> tuple[str, ...]:
    # The actual grammar belongs to the native renderer. This collaborator
    # isolates the command's selection of stages and literal setup checks.
    assert stage in ('transform', 'refine')
    assert isinstance(system, str) and isinstance(user, str)
    return ()


def test_native_init_retains_new_profile_and_context_defaults(tmp_path):
    assert _dispatch_native(['--config', str(tmp_path / 'conductor.toml'), 'init'], _checker) == 0
    io = FileOperations()
    profile = NativeProfile.from_toml(tomllib.loads(io.read_text_with_retry(str(tmp_path / 'profile.toml'))),
                                     environ={})
    assert profile.content.accepts('123') and not profile.content.required_content_pattern
    assert profile.validation['enabled']
    assert not profile.validation['length']['enabled'] and not profile.validation['scripts']['enabled']
    context = tmp_path / 'context.toml'
    catalog = resolve_context(tomllib.loads(io.read_text_with_retry(str(context))), str(context))
    assert catalog['inherited_prefix'] == ''
    assert not catalog['rules'] and not catalog['overrides'] and not catalog['templates']


def test_native_init_and_selected_dry_run(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    config = ['--config', 'settings/conductor.toml']
    assert _dispatch_native([*config, 'init'], _checker) == 0
    paths = [tmp_path / 'settings' / name for name in ('conductor.toml', 'profile.toml', 'context.toml')]
    original_bytes = [path.read_bytes() for path in paths]
    for path in paths:
        assert tomllib.loads(path.read_text(encoding='utf-8'))['schema_version'] == 10
    assert _dispatch_native([*config, 'init'], _checker) == 0
    assert [path.read_bytes() for path in paths] == original_bytes
    profile = paths[1]
    profile.write_text(profile.read_text(encoding='utf-8').replace('<TRANSFORM_TASK>', 'Write a concise title.'), encoding='utf-8')
    (tmp_path / 'tickets.json').write_text('{"value":"ticket", "blank":" ", "count":2}', encoding='utf-8')
    assert _dispatch_native([*config, 'validate'], _checker) == 3
    assert 'refine.prompts.user' in capsys.readouterr().err
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob('*'))
    selected = []

    def checker(stage, system, user):
        selected.append(stage)
        return ()

    invocation = [*config, 'run', '--job', 'tickets.json', '--stage', 'transform', '--work-dir', 'work']
    assert _dispatch_native([*invocation, '--dry-run'], checker) == 0
    assert selected == ['transform']
    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob('*')) == before
    # The interim native preparation has no production writer attached.
    assert _dispatch_native(invocation, checker) == 1
    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob('*')) == before


def test_native_init_keeps_arbitrary_existing_template_bytes(tmp_path):
    profile = tmp_path / 'profile.toml'
    profile.write_bytes(b'not a TOML file\xff\x00')
    assert _dispatch_native(['--config', str(tmp_path / 'conductor.toml'), 'init'], _checker) == 0
    assert profile.read_bytes() == b'not a TOML file\xff\x00'
    assert (tmp_path / 'conductor.toml').is_file()
    assert tomllib.loads((tmp_path / 'context.toml').read_text(encoding='utf-8')) == {
        'schema_version': 10, 'inherited_prefix': '',
    }


@pytest.mark.parametrize('arguments', [
    ['check'], ['publish', '--target', 'input.json'], ['run', '--target', 'a.json'], ['run', '--job', 'a', '--stage', 'translate'],
    ['export', '--job', 'x.json', '--package', 'p.json'], ['review', 'import', '--job', 'a', '--package', 'p', '--json'],
    ['run', '--job', 'a', '--preview-limit', '0'], ['run', '--job', 'a', '--preview-requests', '--preview-path', '[true]'],
    ['run', '--job', 'a', '--preview-requests', '--preview-limit', '-1'], ['validate', '--stage', 'refine'],
])
def test_native_parser_rejects_legacy_and_invalid_options(arguments, capsys):
    with pytest.raises(SystemExit) as exc:
        parse_native_args(arguments)
    assert exc.value.code == 2
    assert capsys.readouterr().err


def test_native_preview_sinks_and_filter_budget(tmp_path):
    args = parse_native_args(['run', '--job', 'a', '--preview-output', str(tmp_path / 'requests.jsonl'),
                              '--preview-path', '["a.b", 0]', '--preview-limit', '1'])
    preview = native_preview_selection(args)
    assert preview.captures and not preview.stdout
    assert not preview.reserve('["a","b",0]')
    assert preview.reserve('["a.b",0]')
    assert not preview.reserve('["a.b",0]')
    review = parse_native_args(['review', 'export', '--job', 'a', '--package', 'p', '--stage', 'transform', '--stage', 'refine'])
    assert review.stage == ['transform', 'refine']
    assert parse_native_args(['migrate', '--job', 'a', '--job', 'b', '--source-version', '1.1.5']).job == ['a', 'b']


def _resolver():
    logger = ConfigLogger.create(log_to_file=False)
    ops = FileOperations(logger=logger)
    return NativeJobResolver(ConfigFileLoader(logger=logger, file_ops=ops), _native_read_services)


def test_manifest_uses_per_profile_stages_and_common_paths(tmp_path):
    conductor = tmp_path / 'conductor.toml'
    conductor.write_text('schema_version=10\n', encoding='utf-8')
    job_dir = tmp_path / 'project'
    job_dir.mkdir()
    for name in ('a.json', 'b.json', 'draft.json'):
        (job_dir / name).write_text('{"x":"text"}', encoding='utf-8')
    (job_dir / 'left.toml').write_text('schema_version=10\n[transform.prompts]\nuser="{TEXT}"\n[validation.length]\nenabled=true\n', encoding='utf-8')
    (job_dir / 'right.toml').write_text('schema_version=10\n[refine.prompts]\nuser="{TEXT}"\n', encoding='utf-8')
    manifest = job_dir / 'jobs.toml'
    manifest.write_text('schema_version=10\nwork_dir="work"\ncache_dir="cache"\nstage="transform"\nprofile="left.toml"\n'
                        '[[jobs]]\ninput="a.json"\n[[jobs]]\ninput="b.json"\ndraft="draft.json"\nprofile="right.toml"\n', encoding='utf-8')
    resolver = _resolver()
    job = resolver.resolve(str(manifest), str(conductor), JobOptions(log_level='DEBUG', no_cache=True))
    assert job.layout.work_dir == os.path.normcase(str(job_dir / 'work'))
    assert job.layout.cache_dir == os.path.normcase(str(job_dir / 'cache'))
    prepared = resolver.prepare(job, _checker, can_call_api=False)
    assert [entry.entry.required_stages for entry in prepared.entries] == [('transform',), ('refine',)]
    assert [entry.profile.validation['length']['enabled'] for entry in prepared.entries] == [True, False]
    assert job.conductor.settings['logging']['level'] == 'DEBUG'
    assert not job.conductor.settings['cache']['enabled']
    with pytest.raises(TargetError, match='belong in the manifest'):
        resolver.resolve(str(manifest), str(conductor), JobOptions(stage='transform'))
    assert not (job_dir / 'work').exists() and not (job_dir / 'cache').exists()


def test_native_owner_matches_frozen_vector():
    vector = json.loads((FIXTURES / 'managed-examples.json').read_text(encoding='utf-8'))['documents']['work_owner']
    material = {'job_kind': vector['job']['kind'], 'job_path': vector['job']['path'], 'work_dir': vector['work_dir']}
    assert domain_digest('owner', material) == vector['owner_digest']
    with pytest.raises(TypeError):
        canonical_json({1: 'invalid object key'})


def test_native_owner_refuses_legacy_and_matches_sqlite(tmp_path):
    work = tmp_path / 'work'
    cache = tmp_path / 'cache'
    work.mkdir()
    layout = NativeWorkLayout.resolve(str(tmp_path / 'job.json'), 'json', str(work), str(cache))
    ops = FileOperations()
    assert not layout.check_owner(ops)
    legacy = work / 'translated'
    legacy.mkdir()
    with pytest.raises(TargetError, match='legacy artifacts'):
        layout.check_owner(ops)
    legacy.rmdir()
    Path(layout.owner_path).write_text(json.dumps(layout.owner_document()), encoding='utf-8')
    assert layout.check_owner(ops)
    wrong = NativeWorkLayout.resolve(str(tmp_path / 'other.json'), 'json', str(work), str(cache))
    with pytest.raises(TargetError, match='Work owner does not match'):
        wrong.check_owner(ops)
    connection = ops.open_sqlite(layout.progress_path)
    try:
        connection.execute('PRAGMA user_version=10')
        connection.execute('CREATE TABLE owner(singleton INTEGER, owner_digest TEXT)')
        connection.execute('INSERT INTO owner VALUES(1, ?)', (layout.owner_digest,))
    finally:
        connection.close()
    assert layout.check_owner(ops)
    with pytest.raises(TargetError, match='does not match'):
        wrong.check_owner(ops)
    connection = ops.open_sqlite(layout.progress_path)
    try:
        connection.execute('UPDATE owner SET owner_digest = ?', (wrong.owner_digest,))
    finally:
        connection.close()
    with pytest.raises(TargetError, match='Progress owner does not match'):
        layout.check_owner(ops)


def test_native_global_config_priority(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app_dir = str(tmp_path / 'installed')
    default = NativeConfigLocations.resolve(app_dir, environ={})
    assert default.conductor_path == str(tmp_path / 'installed' / 'conductor.toml')
    from_env = NativeConfigLocations.resolve(app_dir, environ={'LLMC_CONFIG': 'env/conductor.toml'})
    assert from_env.profile_path == str(tmp_path / 'env' / 'profile.toml')
    explicit = NativeConfigLocations.resolve(app_dir, 'direct/conductor.toml', 'custom.toml',
                                             environ={'LLMC_CONFIG': 'env/conductor.toml'})
    assert explicit.conductor_path == str(tmp_path / 'direct' / 'conductor.toml')
    assert explicit.profile_path == str(tmp_path / 'custom.toml')


def test_template_creation_never_overwrites_even_if_concurrent(tmp_path):
    path = tmp_path / 'profile.toml'
    ops = FileOperations()
    texts = ['first\n' * 40_000, 'second\n' * 40_000]
    with ThreadPoolExecutor(max_workers=2) as pool:
        created = list(pool.map(lambda text: ops.create_text_if_absent(str(path), text), texts))
    assert created.count(True) == 1
    assert path.read_bytes() == texts[created.index(True)].encode('utf-8')


def test_native_work_locks_are_held_and_cache_can_be_excluded(tmp_path):
    path = tmp_path / 'job.json'
    path.write_text('{}', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(path), 'json', str(tmp_path / 'work'), str(tmp_path / 'cache'))
    logger = ConfigLogger.create(log_to_file=False)
    ops = FileOperations(logger=logger)
    with hold_native_work(layout, (str(path),), ('job.json',), ops, logger, include_cache=False):
        for lock in (layout.job_path, *layout.lock_paths(include_cache=False)):
            with pytest.raises(LockUnavailableError), FileLock(lock):
                pytest.fail('a cooperating command acquired an already held lock')
        assert not Path(layout.cache_dir).exists()
        assert not Path(layout.owner_path).exists()
    with hold_native_work(layout, (str(path),), ('job.json',), ops, logger, include_cache=True):
        assert Path(layout.cache_dir).is_dir()


def test_native_layout_rejects_protected_and_managed_aliases(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    source = tmp_path / 'job.json'
    source.write_text('{}', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(source), 'json', str(work), str(tmp_path / 'cache'))
    inside = work / 'inside.json'
    inside.write_text('{}', encoding='utf-8')
    with pytest.raises(TargetError, match='inside the work directory'):
        layout.check_paths((str(inside),), ('inside.json',))
    transform = Path(layout.view_path('transform', 'job.json'))
    final = Path(layout.view_path('final', 'job.json'))
    transform.parent.mkdir()
    final.parent.mkdir()
    os.link(source, transform)
    with pytest.raises(TargetError, match='aliases protected input'):
        layout.check_paths((str(source),), ('job.json',))
    os.link(transform, final)
    with pytest.raises(TargetError, match='alias the same file'):
        layout.check_paths((str(source),), ('job.json',))


def test_native_cache_exclusion_does_not_open_cache_directory(tmp_path):
    source = tmp_path / 'job.json'
    source.write_text('{}', encoding='utf-8')
    cache = tmp_path / 'cache'
    cache.write_text('unavailable cache directory', encoding='utf-8')
    layout = NativeWorkLayout.resolve(str(source), 'json', str(tmp_path / 'work'), str(cache))
    layout.check_paths((str(source),), ('job.json',), include_cache=False)
    with pytest.raises(TargetError, match='Expected a directory'):
        layout.check_paths((str(source),), ('job.json',), include_cache=True)


def test_native_layout_refuses_cache_root_at_managed_output(tmp_path):
    source = tmp_path / 'job.json'
    source.write_text('{}', encoding='utf-8')
    work = tmp_path / 'work'
    layout = NativeWorkLayout.resolve(str(source), 'json', str(work), str(work / 'transform' / 'job.json'))
    with pytest.raises(TargetError, match='Managed output paths collide'):
        layout.check_paths((str(source),), ('job.json',))
    assert not work.exists()


def test_native_examples_follow_the_current_contract():
    examples = ROOT / 'examples'
    profile = NativeProfile.from_toml(tomllib.loads((examples / 'profile.example.toml').read_text(encoding='utf-8')))
    assert not profile.readiness_errors(('transform',), _checker)
    assert profile.readiness_errors(('refine',), _checker)
    context = resolve_context(tomllib.loads((examples / 'context-v10.example.toml').read_text(encoding='utf-8')), 'example')
    assert [rule['name'] for rule in context['rules']] == ['related-ticket'] and not context['overrides']
    manifest = MANIFEST_SCHEMA.resolve_document(tomllib.loads((examples / 'job-manifest.example.toml').read_text(encoding='utf-8')))
    assert manifest['stage'] == 'transform'
    for job in manifest['jobs']:
        assert (examples / job['input']).is_file()


@pytest.fixture
def native_job(tmp_path):
    conductor = tmp_path / 'conductor.toml'
    conductor.write_text('schema_version=10\n', encoding='utf-8')
    profile = tmp_path / 'profile.toml'
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{TEXT}"\n'
                       '[refine.prompts]\nuser="{TEXT}"\n', encoding='utf-8')
    source = tmp_path / 'job.json'
    source.write_text('{"x":"original"}', encoding='utf-8')
    return conductor, profile, source


def _owned_work(tmp_path, source):
    layout = NativeWorkLayout.resolve(str(source), 'json', str(tmp_path / 'work'), str(tmp_path / 'cache'))
    Path(layout.work_dir).mkdir(parents=True)
    Path(layout.owner_path).write_text(json.dumps(layout.owner_document()), encoding='utf-8')
    connection = FileOperations().open_sqlite(layout.progress_path)
    try:
        connection.execute('PRAGMA user_version=10')
        connection.execute('CREATE TABLE owner(singleton INTEGER, owner_digest TEXT)')
        connection.execute('INSERT INTO owner VALUES(1, ?)', (layout.owner_digest,))
    finally:
        connection.close()
    return layout


@pytest.mark.parametrize('destination', ['translated', 'final'])
def test_native_dispatch_refuses_redirected_stage_in_owned_work(tmp_path, native_job, destination, capsys):
    conductor, _, source = native_job
    layout = _owned_work(tmp_path, source)
    preserved = Path(layout.work_dir) / destination
    preserved.mkdir()
    old = preserved / source.name
    old.write_bytes(b'{"historical":"preserve these bytes"}')
    junction = Path(layout.work_dir) / 'transform'
    if os.name == 'nt':
        subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(junction), str(preserved)],
                       check=True, capture_output=True)
    else:
        junction.symlink_to(preserved, target_is_directory=True)
    try:
        assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source),
                                 '--work-dir', layout.work_dir, '--dry-run'], _checker) == 2
        assert 'redirected' in capsys.readouterr().err
        assert old.read_bytes() == b'{"historical":"preserve these bytes"}'
    finally:
        if os.name == 'nt':
            junction.rmdir()
        else:
            junction.unlink()


def test_native_guards_foreign_work_for_cache_package_and_preview(tmp_path, native_job, capsys):
    conductor, _, source = native_job
    foreign_source = tmp_path / 'foreign.json'
    foreign_source.write_text('{}', encoding='utf-8')
    foreign = _owned_work(tmp_path / 'foreign', foreign_source)
    foreign_view = Path(foreign.view_path('transform', 'transform_cache.json'))
    foreign_view.parent.mkdir()
    foreign_view.write_text('{"foreign":true}', encoding='utf-8')
    before = Path(foreign.progress_path).read_bytes(), foreign_view.read_bytes()
    prefix = ['--config', str(conductor)]
    job = ['--job', str(source)]
    invocations = [
        ['run', *job, '--cache-dir', str(foreign_view.parent), '--dry-run'],
        ['run', *job, '--work-dir', str(foreign_view.parent / 'new-work'), '--dry-run'],
        ['run', *job, '--preview-output', foreign.progress_path, '--dry-run'],
        ['review', 'export', *job, '--package', foreign.progress_path],
        ['review', 'import', *job, '--package', str(tmp_path / 'package.json'), '--dry-run',
         '--preview-output', foreign.progress_path],
    ]
    for invocation in invocations:
        assert _dispatch_native([*prefix, *invocation], _checker) == 2
        assert 'different work directory' in capsys.readouterr().err
    assert (Path(foreign.progress_path).read_bytes(), foreign_view.read_bytes()) == before
    assert not (tmp_path / 'result').exists()


def test_native_work_rejects_hardlink_to_retained_database(tmp_path, native_job, capsys):
    conductor, _, source = native_job
    layout = _owned_work(tmp_path, source)
    backup = Path(layout.progress_path + '.pre-migration')
    os.link(layout.progress_path, backup)
    before = backup.read_bytes()
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source),
                             '--work-dir', layout.work_dir, '--dry-run'], _checker) == 2
    assert 'alias a historical artifact' in capsys.readouterr().err
    assert backup.read_bytes() == before


def test_native_preview_rejects_alias_to_selected_view(tmp_path, native_job, capsys):
    conductor, _, source = native_job
    layout = _owned_work(tmp_path, source)
    view = Path(layout.view_path('final', source.name))
    view.parent.mkdir()
    view.write_bytes(b'{"accepted":"keep"}')
    alias = tmp_path / 'preview.jsonl'
    os.link(view, alias)
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source),
                             '--work-dir', layout.work_dir, '--preview-output', str(alias), '--dry-run'], _checker) == 2
    assert 'must not overwrite' in capsys.readouterr().err
    assert view.read_bytes() == b'{"accepted":"keep"}'


def test_native_external_guard_checks_physical_address(tmp_path, native_job, capsys):
    conductor, _, source = native_job
    actual = tmp_path / 'actual'
    actual.mkdir()
    guard = actual / ('preview.jsonl' + MIGRATION_GUARD_SUFFIX)
    guard.write_text('{}', encoding='utf-8')
    junction = tmp_path / 'alias'
    if os.name == 'nt':
        subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(junction), str(actual)],
                       check=True, capture_output=True)
    else:
        junction.symlink_to(actual, target_is_directory=True)
    try:
        assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source),
                                 '--preview-output', str(junction / 'preview.jsonl'), '--dry-run'], _checker) == 2
        assert 'Incomplete migration' in capsys.readouterr().err
        assert guard.exists() and not (actual / 'preview.jsonl').exists()
    finally:
        if os.name == 'nt':
            junction.rmdir()
        else:
            junction.unlink()


@pytest.mark.parametrize('command,flag', [(['run', '--dry-run'], '--preview-output'),
                                          (['review', 'export'], '--package')])
def test_native_external_guard_protects_migration_and_unselected_resources(tmp_path, native_job, command, flag, capsys):
    conductor, _, source = native_job
    selected = tmp_path / 'selected.toml'
    selected.write_text('schema_version=10\n', encoding='utf-8')
    context = tmp_path / 'context.toml'
    context.write_text('schema_version=10\n', encoding='utf-8')
    glossary = tmp_path / 'glossary.json'
    glossary.write_text('{"old":"term"}', encoding='utf-8')
    selected_glossary = tmp_path / 'selected.json'
    selected_glossary.write_text('{}', encoding='utf-8')
    output = tmp_path / 'out.json'
    Path(str(output) + MIGRATION_GUARD_SUFFIX).write_text('{}', encoding='utf-8')
    prefix = ['--config', str(conductor), *command, '--job', str(source),
              '--context', str(selected), '--glossary', str(selected_glossary), flag]
    assert _dispatch_native([*prefix, str(output)], _checker) == 2
    assert 'Incomplete migration' in capsys.readouterr().err
    for resource in (context, glossary):
        before = resource.read_bytes()
        assert _dispatch_native([*prefix, str(resource)], _checker) == 2
        assert 'must not overwrite' in capsys.readouterr().err
        assert resource.read_bytes() == before
    alias = tmp_path / 'alias.json'
    os.link(glossary, alias)
    assert _dispatch_native([*prefix, str(alias)], _checker) == 2
    assert 'must not overwrite' in capsys.readouterr().err
    assert not output.exists()


def test_native_layout_checks_existing_and_planned_path_roles(tmp_path, native_job):
    _, _, source = native_job
    work = tmp_path / 'work'
    layout = NativeWorkLayout.resolve(str(source), 'json', str(work), str(work / 'transform' / 'job.json' / 'cache'))
    with pytest.raises(TargetError, match='collide|planned file'):
        layout.check_paths((str(source),), ('job.json',))
    layout = NativeWorkLayout.resolve(str(source), 'json', str(work), str(work / 'progress.sqlite' / 'cache'))
    with pytest.raises(TargetError, match='planned file'):
        layout.check_paths((str(source),), ('job.json',))
    assert not work.exists()
    layout = NativeWorkLayout.resolve(str(source), 'json', str(work), str(work / 'cache'))
    layout.check_paths((str(source),), ('nested/job.json',))
    Path(layout.view_path('final', 'nested/job.json')).mkdir(parents=True)
    with pytest.raises(TargetError, match='Expected a regular file'):
        layout.check_paths((str(source),), ('nested/job.json',))
    assert Path(layout.view_path('final', 'nested/job.json')).is_dir()
    other = NativeWorkLayout.resolve(str(source), 'json', str(tmp_path / 'other'), str(tmp_path / 'other'))
    other.check_paths((str(source),), ('nested/job.json',))


@pytest.mark.parametrize('invalid', ['null', '{"x":NaN}', '{"x":1e400}', '{"x":"\\ud800"}', '{"\\udc00":"x"}'])
@pytest.mark.parametrize('role', ['original', 'draft'])
def test_native_dispatch_rejects_noncanonical_input_material(tmp_path, native_job, invalid, role, capsys):
    conductor, _, source = native_job
    manifest = tmp_path / 'job.toml'
    if role == 'draft':
        (tmp_path / 'draft.json').write_text(invalid, encoding='utf-8')
        manifest.write_text('schema_version=10\n[[jobs]]\ninput="job.json"\ndraft="draft.json"\n', encoding='utf-8')
        selected = manifest
    else:
        source.write_text(invalid, encoding='utf-8')
        selected = source
    for options in (['--dry-run'], []):
        assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(selected), *options], _checker) == 2
        assert f'Invalid {"frozen draft" if role == "draft" else "job input"}' in capsys.readouterr().err
    assert not (tmp_path / 'result').exists()


@pytest.mark.parametrize('valid', ['true', '42', '"text"', '["text", null]', '{"a":null,"b":-0.5}'])
def test_native_dispatch_keeps_supported_json_roots(native_job, valid):
    conductor, _, source = native_job
    source.write_text(valid, encoding='utf-8')
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source), '--dry-run'], _checker) == 0


def test_native_offline_commands_ignore_unavailable_cache(tmp_path, native_job, capsys, monkeypatch):
    conductor, _, source = native_job
    conductor.write_text('schema_version=10\n[cache]\ndir="blocked-cache"\n', encoding='utf-8')
    cache = tmp_path / 'blocked-cache'
    cache.write_text('preserve', encoding='utf-8')
    guard = Path(str(cache) + MIGRATION_GUARD_SUFFIX)
    guard.write_text('{}', encoding='utf-8')
    prefix = ['--config', str(conductor)]
    job = ['--job', str(source)]
    package = ['--package', str(tmp_path / 'package.json')]
    realpath = os.path.realpath
    resolved_paths = []

    def observed(path, *args, **kwargs):
        resolved_paths.append(Path(path))
        return realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, 'realpath', observed)
    assert _dispatch_native([*prefix, 'export', *job], _checker) == 1
    assert cache not in resolved_paths
    assert 'requires its production pipeline components' in capsys.readouterr().err
    for command in (['review', 'export', *job, *package],
                    ['review', 'import', *job, *package, '--dry-run'],
                    ['review', 'undo', *job, '--dry-run'], ['review', 'undo', *job, '--no-cache']):
        assert _dispatch_native([*prefix, *command], _checker) == 1
        assert 'requires its production pipeline components' in capsys.readouterr().err
    assert _dispatch_native([*prefix, 'run', *job, '--no-cache', '--dry-run'], _checker) == 0
    assert _dispatch_native([*prefix, 'run', *job, '--dry-run'], _checker) == 2
    assert 'Incomplete migration' in capsys.readouterr().err
    assert cache.read_text(encoding='utf-8') == 'preserve' and guard.exists()
    assert not (tmp_path / 'result').exists()


def test_native_reads_use_actual_effective_limits_and_logging(tmp_path, native_job, monkeypatch, capsys):
    from llm_conductor.cli import main as cli

    conductor, _, source = native_job
    conductor.write_text('schema_version=10\n[limits]\nfile_operation_timeout_seconds=1\nlarge_file_threshold_mib=2\n'
                         '[logging]\nlevel="ERROR"\n', encoding='utf-8')
    source.write_text('{"x":"first","x":"last"}', encoding='utf-8')
    manifest = tmp_path / 'job.toml'
    manifest.write_text('schema_version=10\nlog_level="WARNING"\n[[jobs]]\ninput="job.json"\n', encoding='utf-8')
    reads = []

    class ObservedOperations(FileOperations):
        def read_regular_bytes(self, file_path, *args, **kwargs):
            reads.append((Path(file_path).name, self.timeout, self.large_file_threshold_mb))
            return super().read_regular_bytes(file_path, *args, **kwargs)

    monkeypatch.setattr(cli, 'FileOperations', ObservedOperations)
    prefix = ['--config', str(conductor), 'run', '--job']
    assert _dispatch_native([*prefix, str(manifest), '--dry-run'], _checker) == 0
    captured = capsys.readouterr()
    assert 'duplicate key(s); last value wins' in captured.err
    assert 'Log level: WARNING' in captured.out
    assert reads[0] == ('conductor.toml', 30, 100)
    assert reads[1:] == [('job.toml', 1, 2), ('profile.toml', 1, 2), ('job.json', 1, 2),
                         ('conductor.toml', 1, 2), ('job.toml', 1, 2), ('profile.toml', 1, 2), ('job.json', 1, 2)]
    assert _dispatch_native([*prefix, str(manifest), '--dry-run', '--log-level', 'ERROR'], _checker) == 0
    captured = capsys.readouterr()
    assert 'Log level: ERROR' in captured.out
    assert 'duplicate key' not in captured.err
    assert _dispatch_native([*prefix, str(source), '--dry-run'], _checker) == 0
    assert 'duplicate key' not in capsys.readouterr().err


@pytest.mark.parametrize('pattern', ['a{999999999999999999999999999999999999}', '(' * 1000 + 'a' + ')' * 1000])
def test_native_context_regex_limits_report_config_error(tmp_path, native_job, pattern, capsys):
    conductor, _, source = native_job
    context = tmp_path / 'context.toml'
    context.write_text(f'schema_version=10\n[[rules]]\nname="test"\nmatch_on="key"\nslot="context"\n'
                       f'text="test"\npattern={json.dumps(pattern)}\n', encoding='utf-8')
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source), '--dry-run'], _checker) == 3
    assert 'invalid regex' in capsys.readouterr().err
    assert not (tmp_path / 'result').exists()


@pytest.mark.parametrize('field', ['work_dir', 'cache_dir', 'profile', 'context', 'glossary', 'input', 'draft'])
def test_native_manifest_rejects_nul_paths(tmp_path, native_job, field, capsys):
    conductor, _, _ = native_job
    manifest = tmp_path / 'job.toml'
    header = 'schema_version=10\n'
    row = '[[jobs]]\n'
    if field != 'input':
        row += 'input="job.json"\n'
    value = f'{field}="bad\\u0000path"\n'
    manifest.write_text(header + (row + value if field in ('input', 'draft') else value + row), encoding='utf-8')
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(manifest), '--dry-run'], _checker) == 2
    assert 'NUL' in capsys.readouterr().err


@pytest.mark.parametrize('section', ['logging', 'cache'])
def test_native_conductor_rejects_nul_paths(native_job, section, capsys):
    conductor, _, source = native_job
    conductor.write_text(f'schema_version=10\n[{section}]\ndir="bad\\u0000path"\n', encoding='utf-8')
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source), '--dry-run'], _checker) == 3
    assert 'NUL' in capsys.readouterr().err


def test_native_manifest_alias_checks_scale_linearly(tmp_path, native_job, monkeypatch):
    conductor, _, _ = native_job
    manifest = tmp_path / 'jobs.toml'
    for index in range(100):
        (tmp_path / f'job-{index}.json').write_text('{}', encoding='utf-8')
    realpath = os.path.realpath
    calls = 0

    def counted(path, *args, **kwargs):
        nonlocal calls
        calls += 1
        return realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, 'realpath', counted)
    counts = []
    for size in (25, 100):
        manifest.write_text('schema_version=10\n' + ''.join(
            f'[[jobs]]\ninput="job-{index}.json"\n' for index in range(size)), encoding='utf-8')
        calls = 0
        assert len(_resolver().resolve(str(manifest), str(conductor), JobOptions()).entries) == size
        counts.append(calls)
    assert counts[1] < counts[0] * 5
    assert counts[1] < 1600
    os.link(tmp_path / 'job-0.json', tmp_path / 'alias.json')
    manifest.write_text('schema_version=10\n[[jobs]]\ninput="job-0.json"\n[[jobs]]\ninput="alias.json"\n', encoding='utf-8')
    with pytest.raises(TargetError, match='Duplicate job input'):
        _resolver().resolve(str(manifest), str(conductor), JobOptions())


def test_native_bom_manifest_context_and_mixed_dry_run_details(tmp_path, native_job, capsys):
    conductor, profile, _ = native_job
    context = tmp_path / 'context.toml'
    context.write_text('schema_version=10\ninherited_prefix="context"\n', encoding='utf-8-sig')
    glossary = tmp_path / 'glossary.json'
    glossary.write_text('{"old":"new"}', encoding='utf-8')
    other = tmp_path / 'other.json'
    other.write_text('{"x":"source"}', encoding='utf-8')
    draft = tmp_path / 'draft.json'
    draft.write_text('{"x":"first","x":"last"}', encoding='utf-8')
    second_profile = tmp_path / 'other.toml'
    second_profile.write_text(profile.read_text(encoding='utf-8') +
                              '[refine.api]\nprotocol="openai"\napi_key="secret-value"\n', encoding='utf-8')
    manifest = tmp_path / 'mixed.toml'
    manifest.write_text('schema_version=10\nstage="transform"\n[[jobs]]\ninput="job.json"\n'
                        '[[jobs]]\ninput="other.json"\ndraft="draft.json"\nprofile="other.toml"\n',
                        encoding='utf-8-sig')
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(manifest), '--dry-run'], _checker) == 0
    output = capsys.readouterr()
    assert 'duplicate key(s); last value wins' in output.err
    assert 'job.json | transform' in output.out and 'other.json | refine' in output.out
    assert all(str(path) in output.out for path in (profile, second_profile, context, glossary, draft))
    assert 'secret-value' not in output.out + output.err
    assert _dispatch_native(['--config', str(conductor), 'validate'], _checker) == 0
    assert not (tmp_path / 'result').exists()
    resolver = _resolver()
    job = resolver.resolve(str(manifest), str(conductor), JobOptions())
    prepared = resolver.prepare(job, _checker, can_call_api=True)
    assert [entry.context['inherited_prefix'] for entry in prepared.entries] == ['context', 'context']
    assert [entry.glossary for entry in prepared.entries] == [{'old': 'new'}, {'old': 'new'}]


def test_native_selected_credentials_and_setup_diagnostics(native_job, capsys):
    conductor, profile, source = native_job
    profile.write_text('schema_version=10\n[transform.prompts]\nuser="{TEXT}"\n'
                       '[refine.api]\nprotocol="openai"\napi_key_env=""\napi_key=""\n'
                       '[refine.prompts]\nuser="{TEXT}"\n', encoding='utf-8')
    prefix = ['--config', str(conductor), 'run', '--job', str(source)]
    assert _dispatch_native([*prefix, '--stage', 'transform'], _checker) == 1
    assert _dispatch_native([*prefix, '--stage', 'all'], _checker) == 3
    assert 'refine.api.api_key' in capsys.readouterr().err
    assert _dispatch_native([*prefix, '--stage', 'all', '--dry-run'], _checker) == 0
    profile.write_text('schema_version=10\n', encoding='utf-8')

    def diagnostic(stage, system, user):
        return (f'{stage}: invalid grammar',)

    assert _dispatch_native(['--config', str(conductor), 'validate'], diagnostic) == 3
    errors = capsys.readouterr().err
    assert all(message in errors for message in ('transform.prompts.user', 'refine.prompts.user',
                                                  'transform: invalid grammar', 'refine: invalid grammar'))


@pytest.mark.parametrize('role', ['profile', 'conductor'])
def test_native_config_toml_remains_strict_about_bom(native_job, role, capsys):
    conductor, profile, source = native_job
    path = profile if role == 'profile' else conductor
    path.write_text(path.read_text(encoding='utf-8'), encoding='utf-8-sig')
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source), '--dry-run'], _checker) == 3
    assert 'not valid TOML' in capsys.readouterr().err


def test_native_content_regex_invalid_repetition_returns_config_error(native_job, capsys):
    conductor, profile, source = native_job
    profile.write_text(profile.read_text(encoding='utf-8') +
                       '[content]\nprotect_pattern="a{999999999999999999999999999999999999}"\n', encoding='utf-8')
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(source), '--dry-run'], _checker) == 3
    assert 'protect_pattern' in capsys.readouterr().err


@pytest.mark.parametrize('flags', [['--stage', 'transform'], ['--profile', 'profile.toml'], ['--context', 'context.toml'],
                                   ['--glossary', 'glossary.json'], ['--work-dir', 'work'], ['--cache-dir', 'cache']])
def test_native_manifest_rejects_cli_job_overrides(tmp_path, native_job, flags, capsys):
    conductor, _, _ = native_job
    manifest = tmp_path / 'job.toml'
    manifest.write_text('schema_version=10\n[[jobs]]\ninput="job.json"\n', encoding='utf-8')
    assert _dispatch_native(['--config', str(conductor), 'run', '--job', str(manifest), '--dry-run', *flags], _checker) == 2
    assert 'belong in the manifest' in capsys.readouterr().err


@pytest.mark.parametrize('command,options', [
    (['run'], ('--resume', '--preview-requests', '--cache-dir', '--stage')),
    (['export'], ('--job', '--stage', '--details')),
    (['review', 'export'], ('--package', '--file', '--stage')),
    (['review', 'import'], ('--package', '--dry-run', '--preview-output', '--json')),
    (['review', 'undo'], ('--no-cache', '--dry-run', '--details')),
    (['migrate'], ('--source-version', '--job', '--no-cache')),
])
def test_native_help_describes_command_flags(command, options, capsys):
    with pytest.raises(SystemExit) as exc:
        parse_native_args([*command, '--help'])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert all(option in help_text for option in options)


def test_native_cli_rejects_nul_path_without_file_operations(capsys):
    with pytest.raises(SystemExit) as exc:
        parse_native_args(['run', '--job', 'bad\x00path', '--dry-run'])
    assert exc.value.code == 2
    assert 'NUL' in capsys.readouterr().err
