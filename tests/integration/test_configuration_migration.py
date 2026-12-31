"""Offline configuration selection, released request parity and protected installation."""
import os
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm_conductor import migration_config, toml_render
from llm_conductor.cli import migration_plan
from llm_conductor.cli.migration_plan import plan_configuration
from llm_conductor.core.access import platform, require_private
from llm_conductor.core.io import FileOperations
from llm_conductor.core.migration_archive import resolve_source
from llm_conductor.core.native_migration import apply
from llm_conductor.core.native_migration_types import ArchiveRef
from llm_conductor.exceptions import ConfigValidationError, ProgressError, TargetError
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import NativeGlossary, prepare_native_request
from llm_conductor.native_config import NativeConductor, NativeProfile
from llm_conductor.source_contracts.configuration_115 import (
    ConfigData,
    RuntimeConfigFactory,
)
from llm_conductor.source_contracts.context import KeyPath as ReleasedPath
from llm_conductor.source_contracts.glossary_cache import GlossaryPatternCache
from llm_conductor.source_contracts.provider import build_model_payload
from llm_conductor.source_contracts.request import assemble_leaf_request

CONDUCTOR = '[cache]\nmax_size = 1234\n[validation]\nmax_length_slack = 29\n'
PROFILE = r'''[translation.api]
type = "openai"
url = "https://offline.invalid/v1/chat/completions"
model = "offline"
key_env = "SOURCE_KEY"
[translation.prompts]
system = "Translate English into French."
user = "Keep punctuation.{LINGUISTIC_CONTEXT}{GLOSSARY}\nInput:\n"
[verification.prompts]
system = "Review this French translation."
user = "Check meaning.{LINGUISTIC_CONTEXT}{GLOSSARY}{ORIGINAL_TEXT}\nDraft:\n"
'''
AMBIGUOUS = '[translation.prompts]\nsystem="Translate."\n[verification.prompts]\nsystem="Check."'
ENV = {'SOURCE_KEY': 'secret-from-environment'}


def _inputs(root, *, profile=PROFILE, conductor=CONDUCTOR, name='llm.toml'):
    io = FileOperations()
    io.write_text_atomic(str(root / 'conductor.toml'), conductor)
    io.write_text_atomic(str(root / name), profile)
    return io


def _tree(root):
    return {p.relative_to(root): (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns, platform.capture(str(p)))
            if p.is_file() else None for p in root.rglob('*')}


def _compare_requests(active):
    source = ConfigData.from_toml(tomllib.loads(PROFILE), tomllib.loads(CONDUCTOR), environ=ENV)
    factory = RuntimeConfigFactory(source)
    glossary = {'Hello': 'Bonjour'}
    for operation, name in [('translation', 'transform'), ('verification', 'refine')]:
        refine = name == 'refine'
        value = ' Bonjour <b>!</b> ' if refine else ' Hello <b>!</b> '
        original = ' Hello <b>!</b> ' if refine else None
        runtime = factory.get_stage_config(operation)
        released = assemble_leaf_request(
            value=value, path=ReleasedPath(('line',)), is_verification=refine, original_data=original,
            glossary=glossary, runtime_config=runtime, rules=source.processing,
            context_analyzer=SimpleNamespace(analyze=lambda *_: ()), cache_manager=None,
            config=SimpleNamespace(glossary_patterns_cache=GlossaryPatternCache(), logger=None,
                                   validation=source.validation, is_debug_mode=False))
        expected = build_model_payload(released.masked_text, dict(runtime, prompt=released.request_prompt))
        stage = active.stages[name]
        request = prepare_native_request(
            stage=stage, template=compile_prompt(name, stage.system, stage.user), relative_path='story.json',
            path=KeyPath(('line',)), value=value, original=original, context=NativeContext.compile(None),
            glossary=NativeGlossary.compile(glossary), rules=active.content)
        assert request.payload == expected


def test_preview_install_and_repeat(tmp_path, monkeypatch):
    io = _inputs(tmp_path)
    work = tmp_path / 'work'
    work.mkdir()
    io.write_text_atomic(str(work / 'progress.sqlite'), 'unreadable as sqlite')
    before = _tree(tmp_path)
    scan = os.scandir
    read = io.read_regular_bytes
    digest = io.file_digest

    def selected_only(fn):
        def checked(path, *args, **kwargs):
            assert not Path(path).is_relative_to(work)
            return fn(path, *args, **kwargs)
        return checked

    def only_selected(path):
        assert Path(path) not in (tmp_path, work)
        return scan(path)

    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected work or network access')

    monkeypatch.setattr(io, 'open_sqlite', forbidden)
    monkeypatch.setattr(io, 'read_regular_bytes', selected_only(read))
    monkeypatch.setattr(io, 'file_digest', selected_only(digest))
    monkeypatch.setattr(io, 'read_text_with_retry', selected_only(io.read_text_with_retry))
    monkeypatch.setattr('requests.sessions.Session.request', forbidden)
    with monkeypatch.context() as guard:
        guard.setattr(os, 'scandir', only_selected)
        reader = SimpleNamespace(file_digest=io.file_digest, read_regular_bytes=io.read_regular_bytes)
        preview = plan_configuration(str(tmp_path), reader, environ=ENV)
        assert [item.action for item in preview.files] == ['replace', 'archive', 'create']
        dry = apply(preview, io, dry_run=True)
        assert dry.code == 0 and not dry.paths
    assert _tree(tmp_path) == before
    with monkeypatch.context() as guard:
        guard.setattr(os, 'scandir', only_selected)
        plan = plan_configuration(str(tmp_path), io, environ=ENV)
        assert plan == preview
        result = apply(plan, io)
    assert result.code == 0 and len(result.paths) == 1, result
    config, history, profile = plan.files
    assert profile.sources == (history.target, config.target)
    assert profile.target.path == str(tmp_path / 'profile.toml')
    assert profile.target.destination is None
    for item in (config, profile):
        assert io.read_regular_bytes(item.target.path)[0] == item.payload
        assert ENV['SOURCE_KEY'].encode() not in item.payload
    require_private(profile.target.path)
    assert platform.capture(config.target.path) == config.target.destination.access
    after = _tree(tmp_path)
    for path in ('llm.toml', 'work/progress.sqlite'):
        assert after[Path(path)] == before[Path(path)]
    journal = io.read_json(result.paths[0])
    assert journal['state'] == 'COMMITTED'
    assert sum('source' in a['roles'] for a in journal['archives']) == 2
    links = [row for row in journal['source_bindings'] if row['target_path'] == profile.target.path]
    assert len(links) == 2 and {row['original_path'] for row in links} == {s.path for s in profile.sources}
    for row in links:
        assert row['source_version'] == '1.1.5'
        archive = resolve_source(plan.base, ArchiveRef(**row['source_ref']), io)
        assert io.read_regular_bytes(archive)[0] == before[Path(row['original_path']).relative_to(tmp_path)][0]
    settings = tomllib.loads(io.read_text_with_retry(config.target.path))
    NativeConductor.from_toml(settings, config.target.path)
    assert settings['cache']['max_entries'] == 1234
    document = tomllib.loads(io.read_text_with_retry(profile.target.path))
    assert document['validation']['length']['extra_chars'] == 29
    _compare_requests(NativeProfile.from_toml(document, environ=ENV))
    repeat = plan_configuration(str(tmp_path), io, environ=ENV)
    assert [f.action for f in repeat.files] == ['unchanged', 'unchanged']
    outcome = apply(repeat, io)
    assert outcome.code == 0 and not outcome.paths
    assert _tree(tmp_path) == after


def test_identical_existing_profile_keeps_identity_and_both_bindings(tmp_path):
    io = _inputs(tmp_path)
    profile = plan_configuration(str(tmp_path), io, environ=ENV).files[-1]
    io.write_private_bytes(profile.target.path, profile.payload)
    plan = plan_configuration(str(tmp_path), io, environ=ENV)
    existing = plan.files[-1]
    assert existing.action == 'unchanged'
    result = apply(plan, io)
    assert result.code == 0, result
    existing.target.verify(io)
    journal = io.read_json(result.paths[0])
    assert {link['original_path'] for link in journal['source_bindings']
            if link['target_path'] == existing.target.path} == {s.path for s in profile.sources}


@pytest.mark.parametrize('explicit', [True, False])
def test_locations_and_custom_in_place_profile(tmp_path, monkeypatch, explicit):
    monkeypatch.chdir(tmp_path)
    io = _inputs(tmp_path, name='custom.toml')
    options = {'config': 'conductor.toml' if explicit else None, 'profile': 'custom.toml',
               'environ': {'LLMC_CONFIG': 'unused' if explicit else 'conductor.toml'}}
    plan = plan_configuration('not-selected', io, **options)
    assert [f.action for f in plan.files] == ['replace', 'replace']
    assert apply(plan, io).code == 0
    assert not (tmp_path / 'profile.toml').exists()
    assert all(f.action == 'unchanged' for f in plan_configuration('not-selected', io, **options).files)


def test_version_needs_evidence_or_consistent_explicit_choice(tmp_path):
    io = _inputs(tmp_path, conductor='', profile=AMBIGUOUS)
    before = _tree(tmp_path)
    with pytest.raises(ConfigValidationError, match='--source-version 1.1.4 or 1.1.5'):
        plan_configuration(str(tmp_path), io, environ={})
    legacy = plan_configuration(str(tmp_path), io, source_version='1.1.4', environ={})
    assert {item.source_version for item in legacy.files} == {'1.1.4'}
    assert Path(legacy.files[-1].target.path).name == 'profile.strict.toml'
    plan = plan_configuration(str(tmp_path), io, source_version='1.1.5', environ={})
    assert {item.source_version for item in plan.files} == {'1.1.5'}
    assert _tree(tmp_path) == before


def test_conductor_can_disambiguate_but_cannot_contradict_profile(tmp_path):
    io = _inputs(tmp_path, conductor='[validation]\ncheck_tag_nesting = false', profile=AMBIGUOUS)
    plan = plan_configuration(str(tmp_path), io, environ={})
    assert {f.source_version for f in plan.files} == {'1.1.5'}
    with pytest.raises(ConfigValidationError, match='Incompatible'):
        plan_configuration(str(tmp_path), io, environ={}, source_version='1.1.4')
    io = _inputs(tmp_path, conductor='[heartbeat]\ninterval = 5')
    with pytest.raises(ConfigValidationError, match='Incompatible'):
        plan_configuration(str(tmp_path), io, environ={})


@pytest.mark.parametrize('conductor,profile,version', [
    (CONDUCTOR, PROFILE, '1.1.4'), (CONDUCTOR, PROFILE, '1.2.0'),
    (PROFILE, CONDUCTOR, None), ('schema_version=11', PROFILE, None),
    (CONDUCTOR, 'schema_version=10', None), ('[unknown]', PROFILE, None),
    (CONDUCTOR, PROFILE + 'secret_value = 1', None), (CONDUCTOR, 'bad = ', None),
    (CONDUCTOR, PROFILE.replace('Keep punctuation.', 'Keep {#unknown}.'), None),
    (CONDUCTOR, PROFILE.replace('French', '{ORIGINAL_IS_MASKED}'), None),
])
def test_invalid_selection_cannot_publish(tmp_path, conductor, profile, version):
    io = _inputs(tmp_path, profile=profile, conductor=conductor)
    before = _tree(tmp_path)
    with pytest.raises(ConfigValidationError) as exc:
        plan_configuration(str(tmp_path), io, source_version=version, environ=ENV)
    assert 'secret_value' not in str(exc.value) and ENV['SOURCE_KEY'] not in str(exc.value)
    assert _tree(tmp_path) == before


@pytest.mark.parametrize('name,exception', [('profile.toml', ProgressError), ('context.toml', ConfigValidationError)])
def test_no_partial_conversion(tmp_path, name, exception):
    io = _inputs(tmp_path)
    io.write_text_atomic(str(tmp_path / name), 'conflicting = true')
    before = _tree(tmp_path)
    with pytest.raises(exception):
        plan_configuration(str(tmp_path), io, environ=ENV)
    assert _tree(tmp_path) == before


def test_current_conductor_never_rediscovers_legacy_profile(tmp_path):
    io = _inputs(tmp_path, conductor='schema_version=10')
    before = _tree(tmp_path)
    with pytest.raises(ConfigValidationError, match='--profile'):
        plan_configuration(str(tmp_path), io, environ=ENV)
    assert _tree(tmp_path) == before


def test_missing_released_profile_never_uses_a_destination_as_source(tmp_path):
    io = _inputs(tmp_path, name='profile.toml')
    before = _tree(tmp_path)
    with pytest.raises(ConfigValidationError, match='llm.toml'):
        plan_configuration(str(tmp_path), io, environ=ENV)
    assert _tree(tmp_path) == before


def test_current_context_and_profile_ignore_unselected_history(tmp_path, monkeypatch):
    io = _inputs(tmp_path, conductor='schema_version=10')
    for name in ('profile.toml', 'context.toml'):
        io.write_text_atomic(str(tmp_path / name), 'schema_version=10')
    before = _tree(tmp_path)
    digest = io.file_digest

    def selected_digest(path):
        assert Path(path).name != 'llm.toml'
        return digest(path)

    monkeypatch.setattr(io, 'file_digest', selected_digest)
    plan = plan_configuration(str(tmp_path), io, environ={})
    assert [f.artifact_kind for f in plan.files] == ['conductor', 'profile', 'context']
    result = apply(plan, io)
    assert result.code == 0 and not result.paths
    assert _tree(tmp_path) == before


@pytest.mark.parametrize('name', ['profile.toml', 'context.toml'])
def test_current_selection_validates_all_native_documents(tmp_path, name):
    io = _inputs(tmp_path, conductor='schema_version=10', name='profile.toml', profile='schema_version=10')
    io.write_text_atomic(str(tmp_path / name), 'schema_version=99')
    before = _tree(tmp_path)
    with pytest.raises(ConfigValidationError, match='incompatible'):
        plan_configuration(str(tmp_path), io, environ={})
    assert _tree(tmp_path) == before


@pytest.mark.parametrize('fault', ['wire', 'serialization', 'endpoint', 'directory'])
def test_changed_projection_refuses_plan(tmp_path, monkeypatch, fault):
    io = _inputs(tmp_path)
    before = _tree(tmp_path)
    if fault == 'wire':
        monkeypatch.setattr(migration_config, 'build_model_payload', lambda *_: {})
    elif fault == 'serialization':
        monkeypatch.setattr(toml_render, 'render_document', lambda _: 'schema_version = 10')
    else:
        name = '_profile' if fault == 'endpoint' else '_conductor'
        project = getattr(migration_config, name)

        def changed(*args):
            document = project(*args)
            if fault == 'endpoint':
                document['transform']['api']['endpoint'] = 'https://changed.invalid/v1/chat/completions'
            else:
                document['cache']['dir'] = 'wrong-directory'
            return document

        monkeypatch.setattr(migration_config, name, changed)
    with pytest.raises(ConfigValidationError, match='Cannot prove'):
        plan_configuration(str(tmp_path), io, environ=ENV)
    assert _tree(tmp_path) == before


@pytest.mark.parametrize('change', ['bytes', 'identity', 'during_read'])
def test_snapshot_must_match_planned_proof(tmp_path, monkeypatch, change):
    io = _inputs(tmp_path)
    read = io.read_regular_bytes
    snapshot = migration_plan.read_input_snapshot

    def after_proof(path, reader):
        if change == 'identity' and Path(path).name == 'llm.toml':
            io.write_text_atomic(path, PROFILE)
        return snapshot(path, reader)

    def raced(path):
        if Path(path).name == 'llm.toml':
            if change == 'during_read':
                io.write_text_atomic(path, PROFILE)
            data, identity = read(path)
            return (data + b'\n' if change == 'bytes' else data), identity
        return read(path)

    monkeypatch.setattr(io, 'read_regular_bytes', raced)
    monkeypatch.setattr(migration_plan, 'read_input_snapshot', after_proof)
    with pytest.raises(TargetError if change == 'during_read' else ProgressError, match='external_change'):
        plan_configuration(str(tmp_path), io, environ=ENV)


@pytest.mark.parametrize('name', ['conductor.toml', 'llm.toml', 'profile.toml', 'context.toml'])
def test_coordinator_rechecks_selected_inputs_and_absences(tmp_path, name):
    io = _inputs(tmp_path)
    plan = plan_configuration(str(tmp_path), io, environ=ENV)
    io.write_text_atomic(str(tmp_path / name), 'external = true')
    before = _tree(tmp_path)
    result = apply(plan, io)
    assert result.code == 2 and not result.paths
    assert _tree(tmp_path) == before
