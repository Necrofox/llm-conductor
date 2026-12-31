"""Branch-preserving migration, job selection and real configuration installation."""
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

from llm_conductor.cli.main import _native_read_services
from llm_conductor.cli.migration_jobs import plan_job
from llm_conductor.cli.migration_plan import plan_configuration
from llm_conductor.cli.native_jobs import JobOptions, NativeJobResolver
from llm_conductor.config import ConfigFileLoader, ConfigLogger
from llm_conductor.core.access import require_private
from llm_conductor.core.io import FileOperations
from llm_conductor.core.native_migration import apply
from llm_conductor.exceptions import (
    ConfigValidationError,
    FileOperationError,
    ProgressError,
    TargetError,
)
from llm_conductor.migration_config import convert_profile_release
from llm_conductor.migration_legacy import (
    convert_legacy_conductor,
    convert_legacy_profile,
)
from llm_conductor.toml_render import render_document

IO = FileOperations()
LOGGER = ConfigLogger.create(log_to_file=False)
ROOT = Path(__file__).resolve().parents[1] / 'fixtures/migration/v1_1_4'
OLD = """[translation.prompts]
style = "Style {GLOSSARY}"
strict = "Strict {GLOSSARY}"
[verification.prompts]
edit = "Review {ORIGINAL_TEXT}{GLOSSARY}"
"""
SINGLE = """[translation.prompts]
system = "Translate."
user = "Single {GLOSSARY}"
[verification.prompts]
system = "Review."
user = "Review {ORIGINAL_TEXT}{GLOSSARY}"
"""
MIXED = """strict = true
[[targets]]
original = "one.json"
strict = false
[[targets]]
original = "two.json"
[[targets]]
original = "three.json"
draft = "drafts/three.json"
"""


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    IO.write_text_atomic(str(path), text)


def _tree(root):
    return {p.relative_to(root): IO.read_regular_bytes(str(p)) if p.is_file() else None for p in root.rglob('*')}


def _setup(root, manifest=MIXED, model=OLD):
    path = root / 'jobs/batch.toml'
    _write(root / 'conductor.toml', '')
    _write(root / 'llm.toml', model)
    _write(path, manifest)
    for name in ('one.json', 'two.json', 'three.json', 'drafts/three.json'):
        _write(path.parent / name, '{"line":"Hello"}')
    return path


def _plan(root, path, **options):
    return plan_job(str(root), str(path), IO, LOGGER, environ={}, **options)


def _payload(plan, path):
    return next(item.payload for item in plan.files if item.target.path == str(path))


def _install(selected):
    result = apply(selected.configuration, IO)
    assert result.code == 0, result
    job = selected.job
    resolver = NativeJobResolver(ConfigFileLoader(logger=LOGGER, file_ops=IO), _native_read_services, environ={})
    current = resolver.resolve(job.path, job.conductor_path, JobOptions())
    assert current.entries == job.entries
    assert current.layout == job.layout
    assert current.default_selection == job.default_selection
    resolver.prepare(current, can_call_api=False)
    return result


@pytest.mark.parametrize('name', ['omitted', 'init', 'custom_ollama', 'custom_openai'])
def test_direct_and_two_step_have_identical_verified_bytes(tmp_path, name):
    case = IO.read_json(str(ROOT / 'inputs.json'))['configs'][name]
    model, conductor = case.get('llm', {}), case.get('conductor', {})
    if case.get('use_init_templates'):
        schemas = IO.read_json(str(ROOT / 'expected.json'))['schemas']
        model, conductor = [tomllib.loads(schemas[key]['template']) for key in ('llm.toml', 'conductor.toml')]
    path = tmp_path / 'conductor.toml'
    _write(path, render_document(conductor))
    _write(tmp_path / 'llm.toml', render_document(model))
    before = _tree(tmp_path)
    plan = plan_configuration(str(tmp_path), IO, environ=case['environ'], source_version='1.1.4')
    assert _tree(tmp_path) == before
    assert {item.source_version for item in plan.files} == {'1.1.4'}
    for branch, intermediate in convert_legacy_profile(model).items():
        separate = convert_profile_release(convert_legacy_conductor(conductor), intermediate, str(path), case['environ'])
        assert _payload(plan, path) == separate.conductor
        destination = 'profile.strict.toml' if branch == 'strict' else 'profile.toml'
        assert _payload(plan, tmp_path / destination) == separate.profile
    assert any('--profile' in note and 'profile.strict.toml' in note for note in plan.notices)


@pytest.mark.parametrize('interval,timer', [(100, None), (0, 0), (7, 53)])
def test_old_timer_and_custom_profile_archive(tmp_path, interval, timer):
    text = f'[heartbeat]\ninterval={interval}\n'
    if timer is not None:
        text += f'interval_sec={timer}\n'
    config = tmp_path / 'conductor.toml'
    source = tmp_path / 'game.ru.toml'
    strict = tmp_path / 'game.ru.strict.toml'
    _write(config, text)
    _write(source, OLD)
    plan = plan_configuration(str(tmp_path), IO, profile=str(source), environ={})
    assert any('leaf trigger' in n for n in plan.notices) == bool(interval)
    assert tomllib.loads(_payload(plan, config).decode())['heartbeat']['interval_seconds'] == (
        30 if timer is None else timer)
    result = apply(plan, IO)
    assert result.code == 0, result
    assert {p.name for p in tmp_path.glob('*.toml')} == {config.name, source.name, strict.name}
    assert 'Style ' in IO.read_text_with_retry(str(source))
    assert 'Strict ' in IO.read_text_with_retry(str(strict))
    journal = IO.read_json(result.paths[0])
    for target in (source, strict):
        assert {(row['original_path'], row['source_version']) for row in journal['source_bindings']
                if row['target_path'] == str(target)} == {(str(config), '1.1.4'), (str(source), '1.1.4')}
    assert apply(plan_configuration(str(tmp_path), IO, profile=str(source), environ={}), IO).code == 0


def test_mixed_default_uses_only_one_private_copy(tmp_path):
    path = _setup(tmp_path)
    _write(tmp_path / 'llm.toml', OLD + '[translation.api]\nkey="private-credential"\n')
    before = _tree(tmp_path)
    selected = _plan(tmp_path, path)
    copy = path.parent / 'profile.strict.toml'
    main = tmp_path / copy.name
    assert [e.profile_path for e in selected.job.entries] == [str(tmp_path / 'profile.toml'), str(copy), str(copy)]
    plan = selected.configuration
    dry = apply(plan, IO, dry_run=True)
    assert dry.code == 0 and _tree(tmp_path) == before
    assert any(str(copy) in note and 'synchronized' in note for note in dry.notices)
    assert 'private-credential' not in repr(selected) + repr(dry)
    assert _payload(plan, copy) == _payload(plan, main)
    assert sum(f.target.path == str(copy) for f in plan.files) == 1
    doc = tomllib.loads(_payload(plan, path).decode())
    assert 'profile' not in doc and 'profile' not in doc['jobs'][0]
    assert 'stage' not in doc['jobs'][2]
    assert doc['jobs'][1]['profile'] == copy.name
    _install(selected)
    require_private(str(copy))
    assert not (path.parent / 'profile.toml').exists()
    assert not (tmp_path / 'llm.strict.toml').exists()
    repeat = _plan(tmp_path, path)
    assert repeat.job.entries == selected.job.entries
    after = _tree(tmp_path)
    assert apply(repeat.configuration, IO).code == 0
    assert _tree(tmp_path) == after


@pytest.mark.parametrize('name', ['omitted', 'mixed', 'target_strict'])
def test_manifest_fixture_matches_frozen_resolution_and_reopens(tmp_path, name):
    inputs = IO.read_json(str(ROOT / 'inputs.json'))
    expected = IO.read_json(str(ROOT / 'expected.json'))['manifests'][name]
    path = _setup(tmp_path, inputs['manifests'][name])
    for custom in ('profiles/base.toml', 'profiles/alternate.toml'):
        _write(path.parent / custom, OLD)
    _write(path.parent / 'context/custom.toml', '')
    _write(path.parent / 'terms/custom.json', '{"Hello":"Greeting"}')
    selected = _plan(tmp_path, path)
    source = selected.source
    assert (source.result2target, source.cache2target, source.verb) == (
        expected['result2target'], expected['cache2target'], expected['verb'])
    for row, frozen, entry in zip(source.targets, expected['targets'], selected.job.entries, strict=True):
        for field, value in frozen.items():
            if isinstance(value, str) and value.startswith('$'):
                value = os.path.normpath(value.replace('$WORK', str(path.parent)).replace('$APP', str(tmp_path)))
            assert getattr(row, field) == value
        assert entry.stage == {'verify': 'refine', 'translate': 'transform', 'all': 'all'}[row.stage]
        assert Path(entry.profile_path).name.endswith('.strict.toml') == row.strict
        assert (entry.context_path, entry.glossary_path, entry.draft_path) == (row.context, row.glossary, row.draft)
    _install(selected)


def test_frozen_invalid_manifests_leave_full_selection_untouched(tmp_path):
    for text in IO.read_json(str(ROOT / 'inputs.json'))['invalid_manifests'].values():
        path = _setup(tmp_path, text)
        before = _tree(tmp_path)
        with pytest.raises(TargetError):
            _plan(tmp_path, path)
        assert before == _tree(tmp_path)


@pytest.mark.parametrize('work', [True, False, None])
@pytest.mark.parametrize('cache', [True, False, None])
def test_effective_paths_115_are_independent_of_cwd(tmp_path, monkeypatch, work, cache):
    flags = ''.join(f'{name} = {str(value).lower()}\n'
                    for name, value in (('result2target', work), ('cache2target', cache)) if value is not None)
    path = _setup(tmp_path, flags + """stage = 'verify'
llm_config = 'llm.strict.toml'
context = 'shared.toml'
glossary = 'shared.json'
[[targets]]
original = 'a/text.json'
[[targets]]
original = 'b/text.json'
stage = 'translate'
llm_config = 'llm.toml'
context = 'other.toml'
glossary = 'other.json'
""", SINGLE)
    _write(tmp_path / 'conductor.toml', '[cache]\ndir="store"')
    for name in ('a/text.json', 'b/text.json', 'shared.json', 'other.json'):
        _write(path.parent / name, '{}')
    for name in ('shared.toml', 'other.toml'):
        _write(path.parent / name, '')
    for name in ('llm.toml', 'llm.strict.toml'):
        _write(path.parent / name, SINGLE)
    monkeypatch.chdir(path.parent / 'a')
    selected = _plan(tmp_path, '../batch.toml')
    job = selected.job
    doc = tomllib.loads(_payload(selected.configuration, path).decode())
    assert doc.get('work_dir') == ('result' if work else None)
    assert doc.get('cache_dir') == ('cache' if cache else None)
    assert Path(job.layout.work_dir) == (path.parent / 'result' if work else tmp_path / 'result/batch.toml')
    assert Path(job.layout.cache_dir) == (path.parent / 'cache' if cache else tmp_path / 'store')
    assert [e.stage for e in job.entries] == ['refine', 'transform']
    assert [Path(e.profile_path).name for e in job.entries] == ['llm.strict.toml', 'profile.toml']
    for entry, directory, resource in zip(job.entries, ('a', 'b'), ('shared', 'other'), strict=True):
        assert entry.relative_path == directory + '/text.json'
        assert Path(entry.context_path) == path.parent / (resource + '.toml')
        assert Path(entry.glossary_path) == path.parent / (resource + '.json')
        assert Path(job.layout.view_path(entry.stage, entry.relative_path)) == (
            Path(job.layout.work_dir) / entry.stage / directory / 'text.json')
    if work is False and cache is None:
        _install(selected)


@pytest.mark.parametrize('name', ['profile.strict.toml', 'jobs/profile.strict.toml', 'profile.toml'])
def test_conflicting_destination_blocks_all_branches(tmp_path, name):
    path = _setup(tmp_path)
    _write(tmp_path / name, 'foreign=true')
    before = _tree(tmp_path)
    with pytest.raises(ProgressError, match='Conflicting'):
        _plan(tmp_path, path)
    assert before == _tree(tmp_path)


def test_existing_private_copy_requires_exact_bytes_and_preserves_identity(tmp_path):
    path = _setup(tmp_path)
    copy = path.parent / 'profile.strict.toml'
    expected = _payload(_plan(tmp_path, path).configuration, copy)
    IO.write_private_bytes(str(copy), expected)
    plan = _plan(tmp_path, path)
    item = next(f for f in plan.configuration.files if f.target.path == str(copy))
    assert item.action == 'unchanged'
    _install(plan)
    item.target.verify(IO)


@pytest.mark.parametrize('change', ['one.json', 'drafts/three.json', 'glossary.json', 'context.toml', 'batch.toml'])
def test_mutation_after_selection_cannot_publish(tmp_path, change):
    path = _setup(tmp_path)
    plan = _plan(tmp_path, path).configuration
    _write(path.parent / change, '{}')
    before = _tree(tmp_path)
    assert apply(plan, IO).code != 0
    assert before == _tree(tmp_path)


def test_redirected_profile_parent_cannot_receive_migrated_secrets(tmp_path):
    path = _setup(tmp_path, "llm_config='alias/game.toml'\n" + MIXED)
    _write(tmp_path / 'external/game.toml', OLD)
    alias = path.parent / 'alias'
    if os.name == 'nt':
        subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(alias), str(tmp_path / 'external')],
                       check=True, capture_output=True)
    else:
        alias.symlink_to(tmp_path / 'external', target_is_directory=True)
    try:
        with pytest.raises((FileOperationError, ProgressError, TargetError)):
            _plan(tmp_path, path)
        assert not (tmp_path / 'external/game.strict.toml').exists()
    finally:
        if os.name == 'nt':
            alias.rmdir()
        else:
            alias.unlink()


@pytest.mark.parametrize('link', ['hard', 'symbolic'])
def test_aliasing_inputs_are_refused(tmp_path, link):
    path = _setup(tmp_path, "[[targets]]\noriginal='one.json'\n[[targets]]\noriginal='alias.json'")
    alias = path.parent / 'alias.json'
    try:
        if link == 'hard':
            alias.hardlink_to(path.parent / 'one.json')
        else:
            alias.symlink_to(path.parent / 'one.json')
    except OSError as error:
        pytest.skip(str(error))
    with pytest.raises((FileOperationError, ProgressError, TargetError)):
        _plan(tmp_path, path)
    assert not (tmp_path / 'profile.toml').exists()


@pytest.mark.parametrize('case', ['draft', 'glossary', 'input', 'missing', 'context', 'escape', 'override'])
def test_invalid_selection_is_read_only(tmp_path, case):
    path = _setup(tmp_path)
    if case == 'draft':
        _write(path.parent / 'drafts/three.json', '{"other": "x"}')
    if case == 'glossary':
        _write(path.parent / 'glossary.json', '{"a": false}')
    if case == 'input':
        _write(path.parent / 'one.json', 'unreadable')
    if case in ('missing', 'escape', 'context'):
        _write(path, {'missing': "[[targets]]\noriginal='lost.json'",
                      'escape': "llm_config='../llm.toml'\n" + MIXED,
                      'context': "context='missing.toml'\n" + MIXED}[case])
    before = _tree(tmp_path)
    with pytest.raises((ConfigValidationError, TargetError)):
        _plan(tmp_path, path, options=JobOptions(profile='other.toml') if case == 'override' else None)
    assert before == _tree(tmp_path)


def test_json_selection_and_explicit_locations(tmp_path, monkeypatch):
    path = _setup(tmp_path)
    _write(path.parent / 'custom.toml', SINGLE)
    _write(tmp_path / 'context.toml', '')
    _write(path.parent / 'terms.json', '{}')
    monkeypatch.chdir(path.parent)
    options = JobOptions(profile='custom.toml', work_dir='output', cache_dir='elsewhere',
                         glossary='terms.json', no_cache=True)
    selected = _plan(tmp_path, 'one.json', options=options)
    entry, = selected.job.entries
    assert Path(entry.profile_path) == path.parent / 'custom.toml'
    assert Path(entry.context_path) == tmp_path / 'context.toml'
    assert Path(entry.glossary_path) == path.parent / 'terms.json'
    assert not selected.job.conductor.cache_enabled
    assert Path(selected.job.layout.work_dir) == path.parent / 'output'
    assert Path(selected.job.layout.cache_dir) == path.parent / 'elsewhere'
    assert not any(f.artifact_kind == 'manifest' for f in selected.configuration.files)
    assert apply(selected.configuration, IO, dry_run=True).code == 0


def test_release_evidence_includes_later_rows_and_explicit_false(tmp_path):
    path = _setup(tmp_path, "[[targets]]\noriginal='one.json'\nstrict=false", '')
    assert _plan(tmp_path, path).source.targets[0].strict is False
    with pytest.raises(ConfigValidationError):
        _plan(tmp_path, path, source_version='1.1.5')
    _write(path, "[[targets]]\noriginal='one.json'\n[[targets]]\noriginal='two.json'\nllm_config='other.toml'")
    _write(path.parent / 'other.toml', SINGLE)
    assert {f.source_version for f in _plan(tmp_path, path).configuration.files} == {'1.1.5'}
    _write(tmp_path / 'llm.toml', OLD)
    with pytest.raises(ConfigValidationError):
        _plan(tmp_path, path)


def test_common_strict_profile_in_same_directory_and_unrelated_files(tmp_path):
    path = _setup(tmp_path, "strict=true\n[[targets]]\noriginal='one.json'\n[[targets]]\noriginal='two.json'")
    _write(path.parent / 'conductor.toml', '')
    _write(path.parent / 'llm.toml', OLD)
    unrelated = [path.parent / name for name in ('old-report.json', 'run.ps1', 'one.json', 'two.json')]
    for candidate in unrelated[:2]:
        _write(candidate, 'untouched')
    before = [IO.read_regular_bytes(str(p)) for p in unrelated]
    selected = _plan(path.parent, path)
    doc = tomllib.loads(_payload(selected.configuration, path).decode())
    assert doc['profile'] == 'profile.strict.toml'
    assert all('profile' not in row for row in doc['jobs'])
    assert not any('Local profile copy' in note for note in selected.configuration.notices)
    assert [Path(e.profile_path) for e in selected.source_entries] == [path.parent / 'llm.toml'] * 2
    _install(selected)
    assert before == [IO.read_regular_bytes(str(p)) for p in unrelated]


def test_two_sources_cannot_claim_one_local_profile_even_with_equal_bytes(tmp_path):
    path = _setup(tmp_path, """strict=true
[[targets]]
original='one.json'
[[targets]]
original='two.json'
llm_config='llm.toml'
""")
    _write(path.parent / 'llm.toml', OLD)
    before = _tree(tmp_path)
    with pytest.raises(ProgressError, match='Conflicting migration destinations'):
        _plan(tmp_path, path)
    assert before == _tree(tmp_path)


def test_identical_copy_with_unverified_owner_blocks_set(tmp_path, monkeypatch):
    from llm_conductor.cli import migration_plan

    path = _setup(tmp_path)
    copy = path.parent / 'profile.strict.toml'
    IO.write_private_bytes(str(copy), _payload(_plan(tmp_path, path).configuration, copy))
    before = _tree(tmp_path)

    def foreign(candidate):
        assert Path(candidate) == copy
        raise FileOperationError('foreign owner')

    monkeypatch.setattr(migration_plan, 'require_account_owner', foreign)
    with pytest.raises(FileOperationError, match='foreign owner'):
        _plan(tmp_path, path)
    assert before == _tree(tmp_path)


def test_current_json_context_and_absent_explicit_resource(tmp_path):
    path = _setup(tmp_path).parent / 'one.json'
    _write(tmp_path / 'conductor.toml', 'schema_version=10')
    _write(tmp_path / 'profile.toml', 'schema_version=10')
    _write(tmp_path / 'context.toml', 'schema_version=10')
    selected = _plan(tmp_path, path)
    assert all(item.action == 'unchanged' for item in selected.configuration.files)
    assert selected.job.entries[0].context_path == str(tmp_path / 'context.toml')
    with pytest.raises(TargetError, match='Missing selected context'):
        _plan(tmp_path, path, options=JobOptions(context=str(tmp_path / 'missing.toml')))
    _write(tmp_path / 'profile.toml', 'private_key="sensitive"')
    with pytest.raises(ConfigValidationError, match='Invalid selected profile') as error:
        _plan(tmp_path, path)
    assert 'sensitive' not in str(error.value)


@pytest.mark.parametrize('mode', ['stage', 'work_dir', 'cache_dir', 'log_level'])
def test_reloaded_manifest_must_prove_effective_selections(tmp_path, monkeypatch, mode):
    from llm_conductor.cli import migration_jobs

    path = _setup(tmp_path)
    before = _tree(tmp_path)
    real = migration_jobs.project_manifest

    def drift(*args):
        _, doc = real(*args)
        doc[mode] = {'stage': 'transform', 'work_dir': 'other', 'cache_dir': 'another', 'log_level': 'ERROR'}[mode]
        return render_document(doc).encode(), doc

    monkeypatch.setattr(migration_jobs, 'project_manifest', drift)
    with pytest.raises(TargetError, match='changed'):
        _plan(tmp_path, path)
    assert before == _tree(tmp_path)


def test_missing_default_appearing_during_selection_is_rejected(tmp_path, monkeypatch):
    from llm_conductor.cli import migration_jobs

    path = _setup(tmp_path)
    read = migration_jobs.capture_file

    def appeared(candidate, io):
        if Path(candidate) == path.parent / 'context.toml':
            _write(Path(candidate), '')
        return read(candidate, io)

    monkeypatch.setattr(migration_jobs, 'capture_file', appeared)
    with pytest.raises(ProgressError, match='external_change'):
        _plan(tmp_path, path)


def test_manifest_arguments_and_malformed_toml(tmp_path):
    path = _setup(tmp_path, '[[private-data')
    with pytest.raises(TargetError, match='Invalid manifest') as error:
        _plan(tmp_path, path)
    assert 'private-data' not in str(error.value)
    with pytest.raises(TargetError, match='List manifests'):
        _plan(tmp_path, path.with_suffix('.list'))
    with pytest.raises(TargetError, match='Invalid job path'):
        _plan(tmp_path, ' ')
    with pytest.raises(ConfigValidationError, match='source-version'):
        _plan(tmp_path, path, source_version='unknown')
    for options in (JobOptions(context='\x00'), JobOptions(glossary=' ')):
        with pytest.raises(TargetError, match='nonempty filesystem path'):
            _plan(tmp_path, path.parent / 'one.json', options=options)


def test_reject_invalid_old_heartbeat_and_unknown_release(tmp_path):
    from llm_conductor.migration_config import convert_branches

    path = _setup(tmp_path)
    _write(tmp_path / 'conductor.toml', '[heartbeat]\ninterval=-1')
    with pytest.raises(ConfigValidationError, match='Invalid legacy'):
        _plan(tmp_path, path)
    with pytest.raises(ConfigValidationError, match='Unsupported source release'):
        convert_branches('unknown', {}, {}, str(tmp_path / 'conductor.toml'), {}, None)


def test_draft_path_may_be_shared_without_duplicate_proofs(tmp_path):
    path = _setup(tmp_path, """[[targets]]
original='one.json'
draft='drafts/three.json'
[[targets]]
original='two.json'
draft='drafts/three.json'
""")
    selected = _plan(tmp_path, path)
    assert sum(p.path == str(path.parent / 'drafts/three.json') for p in selected.configuration.inputs) == 1
    assert all(e.stage == 'refine' for e in selected.job.entries)
