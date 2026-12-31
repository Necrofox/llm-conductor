"""Real protected configuration histories at the late work conversion boundary."""
import json
import tomllib
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm_conductor.cli import migration_plan
from llm_conductor.cli.migration_history import resolve_job_sources
from llm_conductor.cli.migration_jobs import plan_job
from llm_conductor.cli.migration_plan import plan_configuration, retained_toml
from llm_conductor.cli.native_jobs import JobOptions
from llm_conductor.config import ConfigLogger
from llm_conductor.core import migration_sources
from llm_conductor.core.access import platform
from llm_conductor.core.io import FileOperations
from llm_conductor.core.migration_archive import resolve_source
from llm_conductor.core.migration_journal import artifact_ids
from llm_conductor.core.migration_sources import SourceHistory
from llm_conductor.core.native_migration import apply
from llm_conductor.core.native_migration_types import (
    FileProof,
    PlannedFile,
    VerifiedMigrationPlan,
)
from llm_conductor.exceptions import (
    ConfigValidationError,
    FileOperationError,
    ProgressError,
)
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import NativeGlossary, prepare_native_request
from llm_conductor.migration_prompt import PromptStatus, compile_released_prompt
from llm_conductor.migration_request import compare_prompt_request
from llm_conductor.source_contracts.configuration_115 import (
    ConfigData,
    RuntimeConfigFactory,
)
from llm_conductor.source_contracts.context import KeyPath as ReleasedPath
from llm_conductor.source_contracts.glossary_cache import GlossaryPatternCache
from llm_conductor.source_contracts.request import assemble_leaf_request

IO = FileOperations()
LOG = ConfigLogger.create(log_to_file=False)
SECRET = 'private-source-value'
CONDUCTOR = '[validation]\nmax_length_slack=73\n'
MODEL = f"""[translation.api]
key="{SECRET}"
[translation.prompts]
system="Translate."
user="Old task {{GLOSSARY}}"
[verification.prompts]
system="Review."
user="Check {{ORIGINAL_TEXT}}{{GLOSSARY}}"
"""
LEGACY = """[translation.prompts]
style="Style {GLOSSARY}"
strict="Strict {GLOSSARY}"
[verification.prompts]
edit="Check {ORIGINAL_TEXT}{GLOSSARY}"
"""


def _write(path, text):
    IO.write_text_atomic(str(path), text)


def _tree(root):
    return {p.relative_to(root): IO.read_regular_bytes(str(p)) if p.is_file() else None for p in root.rglob('*')}


def _inputs(root, name='llm.toml', model=MODEL):
    _write(root / 'conductor.toml', CONDUCTOR)
    _write(root / name, model)
    for job in ('one.json', 'two.json'):
        _write(root / job, '{"line":"Hello"}')


def _config(root, name=None, **kwargs):
    return plan_configuration(str(root), IO, environ={}, profile=str(root / name) if name else None, **kwargs)


def _install(plan):
    result = apply(plan, IO)
    assert result.code == 0, result
    path, = result.paths
    return Path(path), IO.read_json(path)


def _first(root, name='llm.toml', model=MODEL):
    _inputs(root, name, model)
    return _install(_config(root, name))


def _late(root, job='one.json', profile=None, **kwargs):
    options = JobOptions(profile=str(root / profile) if profile else None)
    selected = plan_job(str(root), str(root / job), IO, LOG, options=options, environ={})
    return resolve_job_sources(selected, IO, LOG, environ={}, **kwargs)


def _archive(path, journal, original):
    entry, = [a for a in journal['archives'] if a['source_path'] == str(original) and 'source' in a['roles']]
    return path.parent / entry['relative_path']


def test_coordinator_cannot_install_an_unverified_job_projection(tmp_path):
    _inputs(tmp_path, model=MODEL.replace('Check {ORIGINAL_TEXT}{GLOSSARY}', 'Do your best.'))
    before = _tree(tmp_path)
    selected = plan_job(str(tmp_path), str(tmp_path / 'one.json'), IO, LOG, environ={})
    result = apply(selected.configuration, IO)
    assert result.code == 2 and 'Missing work proof' in result.problems[0][1]
    assert _tree(tmp_path) == before


@pytest.mark.parametrize('model', [LEGACY, MODEL], ids=['legacy', 'single'])
def test_late_context_with_an_in_place_profile(tmp_path, model):
    _inputs(tmp_path, 'custom.toml', model)
    original = (tmp_path / 'custom.toml').read_bytes()
    _install(_config(tmp_path, 'custom.toml'))
    _write(tmp_path / 'context.toml', '# late')
    selected = _late(tmp_path, profile='custom.toml')
    entry, = selected.entries
    assert entry.model.data == original and entry.fresh_context == b'# late'
    _install(selected.selection.configuration)
    before = _tree(tmp_path)
    repeat, = _late(tmp_path, profile='custom.toml').entries
    assert repeat.model == entry.model and repeat.context.data == entry.fresh_context
    assert _tree(tmp_path) == before


def test_two_later_operations_reuse_exact_source_objects(tmp_path):
    _inputs(tmp_path)
    _write(tmp_path / 'context.toml', '# source catalog\n')
    raw_model = IO.read_regular_bytes(str(tmp_path / 'llm.toml'))[0]
    raw_context = IO.read_regular_bytes(str(tmp_path / 'context.toml'))[0]
    path, journal = _install(_config(tmp_path))
    origins = {e['source_path']: e for e in journal['archives'] if 'source' in e['roles']}
    assert set(origins) == {str(tmp_path / name) for name in ('llm.toml', 'conductor.toml', 'context.toml')}
    assert origins[str(tmp_path / 'llm.toml')]['roles'] == ['source']
    assert all(b['owner_digest'] is None and b['dependencies'] == [] for b in journal['source_bindings'])
    assert all(not item['path'].endswith('.json') for item in journal['guards'])
    IO.remove_path(str(path.parent / 'recovery'))
    _write(tmp_path / 'llm.toml', 'unselected historical file')
    refs = []
    for name in ('one.json', 'two.json'):
        before = _tree(tmp_path)
        late = _late(tmp_path, name)
        entry, = late.entries
        assert entry.model.data == raw_model
        assert entry.context.data == raw_context
        assert entry.original.input_path == str(tmp_path / name)
        assert SECRET not in repr(late)
        selection = late.selection
        plan = selection.configuration
        dependencies = {ref for item in plan.files for ref in item.proof_dependencies}
        assert dependencies == {late.conductor.reference, entry.model.reference, entry.context.reference}
        assert {ref.operation_id for ref in dependencies} == {journal['operation_id']}
        assert _tree(tmp_path) == before
        # Exercise the coordinator's cross-operation receipt with a real work owner.
        # No accepted progress or cache is simulated by this configuration test.
        layout = selection.job.layout
        owner = PlannedFile(FileProof.read(layout.owner_path, IO), 'work_owner', 'create',
                            json.dumps(layout.owner_document()).encode(), owner_digest=layout.owner_digest)
        combined = replace(plan, files=(*plan.files, owner))
        _, later = _install(combined)
        assert not later['source_bindings']
        assert len(later['prior_archives']) == 3
        assert all(asdict(ref) in later['prior_archives'] for ref in dependencies)
        refs.append(dependencies)
    assert refs[0] == refs[1]


@pytest.mark.parametrize('name', ['llm.toml', 'game.ru.toml'])
def test_both_legacy_branches_keep_one_model_ref(tmp_path, name):
    _first(tmp_path, name, LEGACY)
    stem = 'profile' if name == 'llm.toml' else 'game.ru'
    style = _late(tmp_path, profile=stem + '.toml')
    strict = _late(tmp_path, 'two.json', stem + '.strict.toml')
    assert style.entries[0].model == strict.entries[0].model
    assert style.entries[0].model.path == str(tmp_path / name)
    assert style.entries[0].branch == 'style'
    assert strict.entries[0].branch == 'strict'
    assert strict.conductor.version == '1.1.4'


def test_changed_target_keeps_source_but_fails_wire_equivalence(tmp_path):
    _first(tmp_path)
    path = tmp_path / 'profile.toml'
    _write(path, IO.read_text_with_retry(str(path)).replace('Old task', 'Different task'))
    late = _late(tmp_path)
    entry, = late.entries
    assert entry.model.data == IO.read_regular_bytes(str(tmp_path / 'llm.toml'))[0]
    data = ConfigData.from_toml(retained_toml(entry.model), retained_toml(late.conductor), environ={})
    runtime = RuntimeConfigFactory(data).get_stage_config('translation')
    source = assemble_leaf_request(
        value='Hello', path=ReleasedPath(('line',)), is_verification=False, original_data=None, glossary={},
        runtime_config=runtime, rules=data.processing, context_analyzer=SimpleNamespace(analyze=lambda *_: ()),
        cache_manager=None, config=SimpleNamespace(glossary_patterns_cache=GlossaryPatternCache(), logger=None,
                                                 validation=data.validation, is_debug_mode=False))
    candidate = compile_released_prompt('transform', runtime['system_prompt'], runtime['prompt'])
    stage = entry.active.stages['transform']
    target = prepare_native_request(stage=stage, template=compile_prompt(stage.name, stage.system, stage.user),
                                    relative_path='one.json', path=KeyPath(('line',)), value='Hello', original=None,
                                    context=NativeContext.compile(None), glossary=NativeGlossary.compile({}),
                                    rules=entry.active.content)
    assert compare_prompt_request(candidate, runtime, source, target, None) == (PromptStatus.INCOMPATIBLE, 'user prompt')


def test_second_selected_profile_uses_old_validation_and_chained_proof(tmp_path):
    path, first = _first(tmp_path, 'custom.toml')
    _write(tmp_path / 'llm.toml', MODEL)
    _write(tmp_path / 'conductor.toml', 'schema_version=10\n')
    before = _tree(tmp_path)
    with pytest.raises(ConfigValidationError, match='migrate --profile llm.toml'):
        _config(tmp_path)
    plan = _config(tmp_path, 'llm.toml')
    assert apply(plan, IO, dry_run=True).code == 0 and before == _tree(tmp_path)
    _, second = _install(plan)
    assert IO.read_text_with_retry(str(tmp_path / 'conductor.toml')) == 'schema_version=10\n'
    profile = tomllib.loads(IO.read_text_with_retry(str(tmp_path / 'profile.toml')))
    assert profile['validation']['length']['extra_chars'] == 73
    late = _late(tmp_path)
    assert late.conductor.reference.operation_id == first['operation_id']
    assert late.entries[0].model.reference.operation_id == second['operation_id']
    assert second['prior_archives'] == [asdict(late.conductor.reference)]
    IO.remove_path(str(_archive(path, first, tmp_path / 'conductor.toml')))
    with pytest.raises((ProgressError, FileNotFoundError)):
        resolve_source(str(tmp_path), late.entries[0].model.reference, IO)
    with pytest.raises(ProgressError):
        _late(tmp_path)


def test_restore_deleted_target_preserves_identity_and_unchanged_repeat(tmp_path):
    path, first = _first(tmp_path)
    ref = _late(tmp_path).entries[0].model.reference
    active = tmp_path / 'profile.toml'
    expected = IO.read_regular_bytes(str(active))[0]
    IO.remove_path(str(active))
    with pytest.raises(ConfigValidationError, match='--profile'):
        _config(tmp_path)
    _, second = _install(_config(tmp_path, 'llm.toml'))
    assert not second['source_bindings'] and asdict(ref) in second['prior_archives']
    assert IO.read_regular_bytes(str(active))[0] == expected
    assert _late(tmp_path).entries[0].model.reference == ref
    IO.remove_path(str(_archive(path, first, tmp_path / 'llm.toml')))
    before = _tree(tmp_path)
    result = apply(_config(tmp_path), IO)
    assert result.code == 0 and not result.paths
    with pytest.raises(ProgressError):
        _late(tmp_path)
    assert before == _tree(tmp_path)


@pytest.mark.parametrize('fault', ['missing', 'contents', 'access', 'path', 'version', 'ref', 'role',
                                    'no_contributor', 'not_committed', 'target_digest', 'journal'])
def test_required_evidence_is_fail_closed_and_private(tmp_path, fault):
    path, journal = _first(tmp_path)
    origin = tmp_path / 'llm.toml'
    archive = _archive(path, journal, origin)
    target = str(tmp_path / 'profile.toml')
    bindings = journal['source_bindings']
    model = next(b for b in bindings if b['target_path'] == target and b['original_path'] == str(origin))
    conductor = next(b for b in bindings if b['target_path'] == target and b['original_path'] != str(origin))
    if fault == 'missing':
        IO.remove_path(str(archive))
    elif fault == 'contents':
        _write(archive, MODEL.replace('Old task', 'Bad task'))
    elif fault == 'access':
        platform.apply(str(archive), platform.capture(str(Path(__file__))))
        assert not platform.private(platform.capture(str(archive)))
    elif fault == 'journal':
        IO.remove_path(str(path))
    else:
        if fault == 'path':
            model['original_path'] = str(tmp_path / SECRET)
        elif fault == 'version':
            model['source_version'] = '1.1.4'
        elif fault == 'ref':
            model['source_ref'] = conductor['source_ref']
        elif fault == 'role':
            next(a for a in journal['archives'] if a['source_path'] == str(origin))['roles'] = ['recovery']
        elif fault == 'no_contributor':
            bindings.remove(conductor)
        elif fault == 'not_committed':
            journal['state'] = 'APPLYING'
            journal['commit_receipt']['commit'] = 'not_committed'
        elif fault == 'target_digest':
            model['target_digest'] = '0' * 64
        for effect, identifier in zip(journal['artifacts'], artifact_ids(journal), strict=True):
            effect['artifact_id'] = identifier
        IO.write_json_atomic(str(path), journal)
    before = _tree(tmp_path)
    with pytest.raises((ProgressError, FileOperationError)) as error:
        _late(tmp_path)
    if fault == 'not_committed':
        assert 'recovery required' in str(error.value)
    assert SECRET not in str(error.value) and 'Old task' not in str(error.value)
    assert before == _tree(tmp_path)


def test_two_independent_histories_have_no_time_precedence(tmp_path):
    _first(tmp_path)
    _write(tmp_path / 'conductor.toml', '[validation]\nmax_length_slack=77')
    IO.remove_path(str(tmp_path / 'profile.toml'))
    _install(_config(tmp_path))
    before = _tree(tmp_path)
    with pytest.raises(ProgressError, match='ambiguous retained conductor'):
        _late(tmp_path)
    with pytest.raises(ProgressError, match='ambiguous retained conductor'):
        _config(tmp_path, 'llm.toml', source_version='1.1.5')
    assert _tree(tmp_path) == before


def test_cleanup_does_not_prevent_current_repeat_or_authorize_other_profile(tmp_path):
    path, _ = _first(tmp_path)
    _write(tmp_path / 'other.toml', MODEL)
    IO.remove_path(str(path.parent))
    before = _tree(tmp_path)
    assert apply(_config(tmp_path), IO).code == 0
    for name in ('other.toml', 'llm.toml'):
        with pytest.raises(ProgressError, match='conductor'):
            _config(tmp_path, name, source_version='1.1.5')
    with pytest.raises(ProgressError):
        _late(tmp_path)
    assert before == _tree(tmp_path)


def test_late_conversion_rechecks_dependency_during_apply(tmp_path):
    path, journal = _first(tmp_path, 'custom.toml')
    _write(tmp_path / 'other.toml', MODEL)
    plan = _config(tmp_path, 'other.toml')
    _write(_archive(path, journal, tmp_path / 'conductor.toml'), '# changed')
    before = _tree(tmp_path)
    assert apply(plan, IO, dry_run=True).code != 0
    assert apply(plan, IO).code != 0
    assert before == _tree(tmp_path)


def test_existing_native_profile_cannot_borrow_an_unrelated_history(tmp_path):
    _first(tmp_path)
    _write(tmp_path / 'other.toml', IO.read_text_with_retry(str(tmp_path / 'profile.toml')))
    with pytest.raises(ProgressError, match='retained profile binding'):
        _late(tmp_path, profile='other.toml')
    with pytest.raises(ProgressError, match='release'):
        _late(tmp_path, source_version='1.1.4')
    _write(tmp_path / 'llm.toml', MODEL + '# different bytes, identical settings')
    with pytest.raises(ProgressError, match='differs'):
        _config(tmp_path, 'llm.toml')


def test_restore_legacy_strict_with_context_requires_original_copies(tmp_path):
    _inputs(tmp_path, model=LEGACY)
    _write(tmp_path / 'context.toml', '')
    _, first = _install(_config(tmp_path))
    active = tmp_path / 'profile.toml'
    IO.remove_path(str(active))
    _, repaired = _install(_config(tmp_path, 'llm.toml'))
    assert not repaired['source_bindings']
    assert {r['operation_id'] for r in repaired['prior_archives']} == {first['operation_id']}
    assert len(repaired['prior_archives']) == 3
    assert _late(tmp_path, profile='profile.strict.toml').entries[0].branch == 'strict'


def test_retained_manifest_uses_selected_branches(tmp_path):
    _inputs(tmp_path, model=LEGACY)
    path = tmp_path / 'batch.toml'
    _write(path, "strict=true\n[[targets]]\noriginal='one.json'\nstrict=false\n[[targets]]\noriginal='two.json'")
    initial = plan_job(str(tmp_path), str(path), IO, LOG, environ={})
    _install(initial.configuration)
    result = _late(tmp_path, path.name)
    assert [entry.branch for entry in result.entries] == ['style', 'strict']
    assert result.manifest.path == str(path)
    assert result.entries[0].model is result.entries[1].model
    _write(path, "schema_version=10\n[[jobs]]\ninput='two.json'")
    with pytest.raises(ProgressError, match='manifest selection'):
        _late(tmp_path, path.name)


@pytest.mark.parametrize('nested', [False, True])
def test_still_released_manifest_after_configuration_only_upgrade(tmp_path, nested):
    _first(tmp_path, model=LEGACY)
    root = tmp_path / 'jobs' if nested else tmp_path
    root.mkdir(exist_ok=True)
    for name in ('one.json', 'two.json', 'three.json'):
        _write(root / name, '{"line":"Hello"}')
    path = root / 'late.toml'
    _write(path, """strict=true
[[targets]]
original='one.json'
strict=false
[[targets]]
original='two.json'
[[targets]]
original='three.json'
""")
    before = _tree(tmp_path)
    result = _late(tmp_path, path)
    assert result.manifest is None
    assert [e.branch for e in result.entries] == ['style', 'strict', 'strict']
    assert len({e.model.reference for e in result.entries}) == 1
    plan = result.selection.configuration
    manifest, = [f for f in plan.files if f.artifact_kind == 'manifest']
    assert manifest.action == 'replace' and manifest.source_version == '1.1.4'
    assert manifest.proof_dependencies == (result.conductor.reference, result.entries[0].model.reference)
    assert [Path(e.profile_path) for e in result.selection.job.entries] == [
        tmp_path / 'profile.toml', root / 'profile.strict.toml', root / 'profile.strict.toml']
    assert len([f for f in plan.files if f.action == 'create']) == int(nested)
    assert apply(plan, IO, dry_run=True).code == 0
    assert before == _tree(tmp_path)
    with pytest.raises(ProgressError, match='release'):
        plan_job(str(tmp_path), str(path), IO, LOG, source_version='1.1.5')


def test_manifest_cannot_redirect_to_different_original_with_same_destination(tmp_path):
    _first(tmp_path)
    _write(tmp_path / 'other.toml', "[[targets]]\noriginal='one.json'\nllm_config='profile.toml'")
    with pytest.raises(ProgressError, match='Unproved original'):
        _late(tmp_path, 'other.toml')


def test_explicit_version_cannot_be_lost_between_job_and_work_planning(tmp_path):
    _first(tmp_path)
    job = plan_job(str(tmp_path), str(tmp_path / 'one.json'), IO, LOG, source_version='1.1.4')
    with pytest.raises(ProgressError, match='release'):
        resolve_job_sources(job, IO, LOG, environ={})


def test_archive_only_objects_and_unrelated_histories(tmp_path):
    _first(tmp_path)
    old = tmp_path / 'llm.toml'
    with pytest.raises(ProgressError, match='Incompatible retained'):
        SourceHistory(str(tmp_path), IO).document('profile', str(old))
    terms = tmp_path / 'terms.json'
    _write(terms, '{"item": "translation"}')
    records = tuple(PlannedFile(FileProof.read(str(path), IO), kind, 'archive', source_version='1.1.5')
                    for path, kind in ((old, 'profile'), (terms, 'glossary')))
    before = IO.read_regular_bytes(str(terms))
    path, journal = _install(VerifiedMigrationPlan(str(tmp_path), records))
    assert IO.read_regular_bytes(str(terms)) == before
    assert IO.read_regular_bytes(str(_archive(path, journal, terms)))[0] == before[0]
    assert all(item['receipt']['action'] == 'skip' for item in journal['artifacts'])
    # A different archive object with equal bytes cannot silently replace A's reference.
    with pytest.raises(ProgressError, match='Ambiguous retained profile source'):
        _config(tmp_path, 'llm.toml')
    with pytest.raises(ProgressError, match='ambiguous retained'):
        SourceHistory(str(tmp_path), IO).document('profile', str(old))
    assert _late(tmp_path).entries[0].model.reference.operation_id != journal['operation_id']


def test_released_catalog_can_accompany_a_new_profile(tmp_path):
    _first(tmp_path, 'custom.toml')
    _write(tmp_path / 'other.toml', MODEL)
    _write(tmp_path / 'context.toml', '')
    _, second = _install(_config(tmp_path, 'other.toml'))
    result = _late(tmp_path, profile='other.toml')
    assert result.entries[0].context.reference.operation_id == second['operation_id']
    assert result.conductor.reference.operation_id != second['operation_id']


def test_late_profile_refuses_a_different_release_or_modified_catalog(tmp_path):
    _inputs(tmp_path, 'custom.toml', LEGACY)
    _write(tmp_path / 'context.toml', '')
    _install(_config(tmp_path, 'custom.toml'))
    _write(tmp_path / 'other.toml', MODEL)
    with pytest.raises(ConfigValidationError, match='contradicts'):
        _config(tmp_path, 'other.toml', source_version='1.1.5')
    _write(tmp_path / 'other.toml', LEGACY)
    _write(tmp_path / 'context.toml', 'schema_version=10\ninherited_prefix="different"')
    with pytest.raises(ProgressError, match='Current context differs'):
        _config(tmp_path, 'other.toml')


def test_mismatched_retained_context_version_cannot_supply_a_new_binding(tmp_path):
    _first(tmp_path)
    catalog = tmp_path / 'context.toml'
    _write(catalog, '')
    item = PlannedFile(FileProof.read(str(catalog), IO), 'context', 'replace', b'schema_version=10',
                       source_version='1.1.4')
    _install(VerifiedMigrationPlan(str(tmp_path), (item,)))
    with pytest.raises(ProgressError, match='Incompatible retained context'):
        _late(tmp_path)
    with pytest.raises(ProgressError, match='Incompatible context history'):
        _config(tmp_path, 'llm.toml')


def test_recompiled_profile_must_match_recorded_destination_before_repair(tmp_path):
    _inputs(tmp_path)
    plan = _config(tmp_path)
    files = tuple(replace(f, payload=f.payload.replace(b'Old task', b'New task'))
                  if f.action == 'create' else f for f in plan.files)
    _install(replace(plan, files=files))
    with pytest.raises(ProgressError, match='Cannot prove the released branch'):
        _late(tmp_path)
    IO.remove_path(str(tmp_path / 'profile.toml'))
    with pytest.raises(ProgressError, match='Cannot reproduce'):
        _config(tmp_path, 'llm.toml')


def test_archive_read_is_bound_to_checked_bytes(tmp_path, monkeypatch):
    _first(tmp_path)
    original = migration_sources.read_input_snapshot

    def changed(path, io):
        _write(path, 'sensitive changed bytes')
        return original(path, io)

    monkeypatch.setattr(migration_sources, 'read_input_snapshot', changed)
    with pytest.raises(ProgressError, match='unavailable retained source') as error:
        _late(tmp_path)
    assert 'sensitive' not in str(error.value)


def test_archived_manifest_cannot_be_reassigned_to_another_input(tmp_path):
    _inputs(tmp_path)
    path = tmp_path / 'batch.toml'
    _write(path, "[[targets]]\noriginal='one.json'")
    _install(plan_job(str(tmp_path), str(path), IO, LOG).configuration)
    _write(path, "schema_version=10\n[[jobs]]\ninput='two.json'")
    with pytest.raises(ProgressError, match='manifest binding'):
        _late(tmp_path, path.name)


def test_unrelated_operations_cannot_be_joined_by_target_name(tmp_path):
    _inputs(tmp_path)
    plan = _config(tmp_path)
    # Two independently valid effects point at the same destination. Neither
    # records a complete profile conversion or a dependency on the other.
    config, archived, output = plan.files
    _install(replace(plan, files=(config, replace(output, sources=(config.target,)))))
    target = FileProof.read(output.target.path, IO)
    second = replace(output, target=target, action='replace', sources=(archived.target,))
    _install(VerifiedMigrationPlan(str(tmp_path), (archived, second)))
    with pytest.raises(ProgressError, match='Unproved conductor'):
        _late(tmp_path)


@pytest.mark.parametrize('fault', ['version', 'encoding', 'missing_resources'])
def test_retained_manifest_must_have_compatible_evidence(tmp_path, fault):
    _first(tmp_path)
    path = tmp_path / 'job.toml'
    IO.write_private_bytes(str(path), b'\xff' if fault == 'encoding' else b"[[targets]]\noriginal='one.json'")
    item = PlannedFile(FileProof.read(str(path), IO), 'manifest', 'replace',
                       b"schema_version=10\n[[jobs]]\ninput='one.json'",
                       source_version='1.1.4' if fault == 'version' else '1.1.5')
    _install(VerifiedMigrationPlan(str(tmp_path), (item,)))
    with pytest.raises(ProgressError, match='retained manifest'):
        _late(tmp_path, path.name)


def test_invalid_source_toml_never_echoes_content(tmp_path):
    _inputs(tmp_path)
    path = tmp_path / 'conductor.toml'
    _write(path, f'[{SECRET}')
    item = PlannedFile(FileProof.read(str(path), IO), 'conductor', 'replace', b'schema_version=10',
                       source_version='1.1.5')
    _install(VerifiedMigrationPlan(str(tmp_path), (item,)))
    with pytest.raises(ConfigValidationError, match='Invalid retained') as error:
        _config(tmp_path, 'llm.toml')
    assert SECRET not in str(error.value)


def test_restored_journal_is_not_a_conversion(tmp_path):
    path, journal = _first(tmp_path)
    journal['state'] = 'RESTORED'
    journal['commit_receipt'].update(commit='not_committed', rollback='restored')
    IO.write_json_atomic(str(path), journal)
    with pytest.raises(ProgressError, match='Missing or ambiguous retained conductor'):
        _late(tmp_path)


def test_profile_without_bound_source_role_is_refused(tmp_path):
    _inputs(tmp_path)
    plan = _config(tmp_path)
    config, _, output = plan.files
    _install(VerifiedMigrationPlan(str(tmp_path), (config, output)))
    with pytest.raises(ProgressError, match='retained profile binding'):
        _late(tmp_path)


def test_conflicting_catalog_projections_refuse_late_conversion(tmp_path, monkeypatch):
    _first(tmp_path, 'custom.toml', LEGACY)
    _write(tmp_path / 'other.toml', LEGACY)
    _write(tmp_path / 'context.toml', '')
    convert = migration_plan.convert_branches

    def split(*args):
        profiles = convert(*args)
        profiles['strict'] = replace(profiles['strict'], context=b'schema_version=10')
        return profiles

    before = _tree(tmp_path)
    monkeypatch.setattr(migration_plan, 'convert_branches', split)
    with pytest.raises(ProgressError, match='Conflicting context'):
        _config(tmp_path, 'other.toml')
    assert before == _tree(tmp_path)
