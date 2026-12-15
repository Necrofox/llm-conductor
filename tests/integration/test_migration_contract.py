"""Configuration equivalence, request coverage and mixed-format upgrade policy."""
import copy
import hashlib
import json
import os
import tomllib
from dataclasses import fields, is_dataclass, replace

import pytest
import responses

from llm_conductor.cli.main import _dispatch
from llm_conductor.cli.migrate import UpgradePlanner, render_document
from llm_conductor.config import ConfigData, RuntimeConfigFactory
from llm_conductor.constants import (
    DEFAULT_VALIDATION_VOID_TAGS,
    MIGRATION_SOURCE_VERSION,
)
from llm_conductor.core.api_client import build_model_payload
from llm_conductor.core.io import FileOperations
from llm_conductor.core.migration import _proof, plan_state_migration
from llm_conductor.core.migration_transaction import fingerprint
from llm_conductor.exceptions import FileDurabilityError, ProgressError
from llm_conductor.migration_legacy import (
    convert_legacy_conductor,
    convert_legacy_profile,
    legacy_runtime,
)
from tests.integration.test_state_migration import (
    BASELINE,
    EVIDENCE,
    contents,
    planner,
    restore,
)
from tests.support import RecordingLogger

LEGACY = {'translation': {'prompts': {'style': 'STYLE {GLOSSARY} ', 'strict': 'STRICT {GLOSSARY} '}}}


def fresh(root, *, conductor='', profiles=('legacy',), stage='all'):
    """Prepare selected profiles with no accepted work or response cache."""
    files = FileOperations()
    files.write_text_atomic(str(root / 'conductor.toml'), conductor)
    rows = []
    for index, kind in enumerate(profiles):
        document = LEGACY if kind == 'legacy' else convert_legacy_profile(LEGACY)['style']
        path = 'llm.toml' if index == 0 else f'profile{index}.toml'
        files.write_text_atomic(str(root / path), render_document(document))
        files.write_json_atomic(str(root / f'{index}.json'), {'a': 'Hello <b>{0}</b>'})
        rows.append(f"[[targets]]\noriginal='{index}.json'\nllm_config='{path}'\nstage='{stage}'\n")
    files.write_text_atomic(str(root / 'job.toml'), '\n'.join(rows))
    return str(root / 'job.toml')


@pytest.mark.parametrize('kinds,conductor,seconds,changed', [
    (('legacy',), '', 30, True),
    (('current',), '# Keep defaults and bytes\n', 5, False),
    (('legacy',), '[heartbeat]\ninterval_sec=5\n', 5, False),
    (('legacy', 'current'), '[heartbeat]\ninterval_sec=17\n', 17, False),
    (('current',), '[heartbeat]\ninterval=1\n', 30, True),
    (('current', 'legacy'), '[heartbeat]\ninterval=1\ninterval_sec=0\n', 0, True),
])
def test_conductor_selection_preserves_current_bytes_and_legacy_defaults(tmp_path, kinds, conductor, seconds, changed):
    target = fresh(tmp_path, profiles=kinds, conductor=conductor)
    before = contents(tmp_path)
    plan = planner(tmp_path).plan((target,), no_cache=True)
    assert plan.state.compatible, plan.state.issues
    assert contents(tmp_path) == before
    path = str(tmp_path / 'conductor.toml')
    assert (path in dict(plan.texts)) is changed
    for work in plan.state.selection.works:
        for file in work.files:
            for profile in file.profiles:
                assert profile.config.heartbeat_interval_sec == seconds


@pytest.mark.parametrize('kind,heartbeat,rewrite', [
    ('legacy', 'interval=1', True),
    ('current', 'interval_sec=5', False),
])
def test_upgrade_preserves_explicit_tag_nesting_settings(tmp_path, kind, heartbeat, rewrite):
    target = fresh(
        tmp_path, profiles=(kind,),
        conductor=f'[heartbeat]\n{heartbeat}\n[validation]\ncheck_tag_nesting=true\nvoid_tags=[]\n',
    )
    before = contents(tmp_path)
    plan = planner(tmp_path).plan((target,), no_cache=True)
    path = str(tmp_path / 'conductor.toml')
    assert plan.state.compatible
    assert contents(tmp_path) == before
    if rewrite:
        migrated = tomllib.loads(dict(plan.texts)[path])
        assert migrated['validation']['check_tag_nesting'] is True
        assert migrated['validation']['void_tags'] == []
    else:
        assert (path, 'unchanged') in plan.file_actions


@pytest.mark.parametrize('kinds', [('current', 'legacy'), ('legacy', 'current')])
def test_mixed_omitted_heartbeat_is_ambiguous_before_any_runtime(tmp_path, kinds):
    target = fresh(tmp_path, profiles=kinds)
    before = contents(tmp_path)
    calls = []
    subject = UpgradePlanner(str(tmp_path / 'conductor.toml'), str(tmp_path / 'llm.toml'),
                             lambda *args: calls.append(args), FileOperations(), RecordingLogger())
    with pytest.raises(ProgressError, match='ambiguous heartbeat'):
        subject.plan((target,))
    assert not calls
    assert contents(tmp_path) == before


@pytest.mark.parametrize('kinds', [('current', 'legacy'), ('legacy', 'current'), ('current',)])
def test_source_declaration_resolves_ambiguous_conductor_without_reverting_profiles(tmp_path, kinds):
    target = fresh(tmp_path, profiles=kinds)
    subject = planner(tmp_path)
    subject.source_version = MIGRATION_SOURCE_VERSION
    plan = subject.plan((target,), no_cache=True)
    assert plan.state.compatible
    assert tomllib.loads(dict(plan.texts)[str(tmp_path / 'conductor.toml')])['heartbeat'] == {'interval_sec': 30}
    for index, kind in enumerate(kinds):
        if kind == 'current':
            path = 'llm.toml' if index == 0 else f'profile{index}.toml'
            assert str(tmp_path / path) not in dict(plan.texts)


@pytest.mark.parametrize('kinds', [('legacy',), ('current',), ('current', 'legacy')])
@pytest.mark.parametrize('declared', [False, True])
@pytest.mark.parametrize('seconds', [0, 17])
def test_explicit_heartbeat_reports_legacy_trigger_without_rewriting_conductor(tmp_path, kinds, declared, seconds):
    target = fresh(tmp_path, profiles=kinds, conductor=f'# Preserve bytes\n[heartbeat]\ninterval_sec={seconds}\n')
    before = contents(tmp_path)
    subject = planner(tmp_path)
    if declared:
        subject.source_version = MIGRATION_SOURCE_VERSION
    plan = subject.plan((target,), no_cache=True)
    assert plan.state.compatible, plan.state.issues
    assert contents(tmp_path) == before
    assert (str(tmp_path / 'conductor.toml'), 'unchanged') in plan.file_actions
    assert str(tmp_path / 'conductor.toml') not in dict(plan.texts)
    expected_report = declared or kinds == ('legacy',)
    report = '\n'.join(plan.notices)
    assert ('removed active leaf publication trigger' in report) is expected_report
    assert (f'Heartbeat: interval_sec={seconds}; ' in report) is expected_report
    if expected_report:
        assert ('urgent events only' if seconds == 0 else 'timer and urgent events') in report
    for work in plan.state.selection.works:
        for file in work.files:
            assert all(profile.config.heartbeat_interval_sec == seconds for profile in file.profiles)


@pytest.mark.parametrize('seconds', [0, 17])
def test_explicit_heartbeat_cli_reports_removal_in_preview_and_write(tmp_path, monkeypatch, caplog, seconds):
    target = fresh(tmp_path, conductor=f'# Preserve bytes\n[heartbeat]\ninterval_sec={seconds}\n')
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    conductor = (tmp_path / 'conductor.toml').read_bytes()
    args = ['migrate', '--target', target, '--source-version', MIGRATION_SOURCE_VERSION, '--no-cache']
    with responses.RequestsMock() as http:
        for preview in (True, False):
            caplog.clear()
            assert _dispatch([*args, *(['--dry-run'] if preview else [])]) == 0
            assert 'Heartbeat: removed active leaf publication trigger' in caplog.text
            assert f'Heartbeat: interval_sec={seconds}; ' in caplog.text
            assert (tmp_path / 'conductor.toml').read_bytes() == conductor
            if preview:
                assert contents(tmp_path) == before
        after = contents(tmp_path)
        assert _dispatch(args) == 0
        assert contents(tmp_path) == after
        assert not http.calls


def test_manifest_explicit_false_overrides_inherited_true(tmp_path):
    target = fresh(tmp_path, profiles=('legacy', 'legacy'))
    text = FileOperations().read_text_with_retry(target)
    text = 'strict=true\n' + text.replace("original='1.json'", "original='1.json'\nstrict=false")
    FileOperations().write_text_atomic(target, text)
    plan = planner(tmp_path).plan((target,), no_cache=True)
    assert plan.state.compatible
    entries = tomllib.loads(dict(plan.texts)[target])['targets']
    assert [entry['llm_config'] for entry in entries] == ['llm.strict.toml', 'profile1.toml']
    assert [file.selected_branch for file in plan.state.selection.works[0].files] == ['strict', 'style']


@pytest.mark.parametrize('stage', ['all', 'translate', 'verify'])
def test_fresh_work_reports_selected_scope_and_unavailable_future_inputs(tmp_path, monkeypatch, caplog, stage):
    target = fresh(tmp_path, stage=stage)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    plan = planner(tmp_path).plan((target,), no_cache=True)
    proofs = plan.state.request_proofs
    assert plan.state.compatible
    assert all(proof.scope == 'selected' and proof.branch == 'style' for proof in proofs)
    if stage != 'verify':
        assert [(p.identical, p.different) for p in proofs if p.operation == 'translation'] == [(1, 0)]
    else:
        assert not any(p.operation == 'translation' for p in proofs)
    if stage != 'translate':
        verify = next(p for p in proofs if p.operation == 'verification')
        assert (verify.identical, verify.different, verify.not_checked) == (0, 0, 1)
        assert verify.reasons == ('verification_input_unavailable',)
    else:
        assert not any(p.operation == 'verification' for p in proofs)
    with responses.RequestsMock() as http:
        assert _dispatch(['migrate', '--target', target, '--dry-run', '--no-cache']) == 0
        assert not http.calls
    assert contents(tmp_path) == before
    assert 'Profile proof identical:' in caplog.text
    assert 'Request proof (selected):' in caplog.text
    if stage != 'translate':
        assert 'not checked=1' in caplog.text
    assert 'Migration file replace:' in caplog.text


def test_accepted_and_selected_request_counts_are_separate(tmp_path, monkeypatch):
    restore(tmp_path, 'complex')
    monkeypatch.setattr('time.time', lambda: EVIDENCE['timestamp'])
    plan = planner(tmp_path).plan((str(tmp_path / 'job.toml'),))
    assert plan.state.compatible, plan.state.issues
    assert sum(p.identical for p in plan.state.request_proofs if p.scope == 'accepted') == sum(
        len(db.leaves) for db in plan.state.databases)
    selected = [p for p in plan.state.request_proofs if p.scope == 'selected']
    assert selected and all(p.identical == 1 and p.not_checked == 0 for p in selected)


def test_payload_difference_blocks_even_unaccepted_work_and_reports_no_values(tmp_path, monkeypatch):
    target = fresh(tmp_path)
    plan = planner(tmp_path).plan((target,), no_cache=True)
    work = plan.state.selection.works[0]
    file = work.files[0]
    profile = file.profiles[0]
    new = {op: dict(runtime) for op, runtime in profile.new.items()}
    new['translation']['prompt'] = 'SENSITIVE ALTERED PROMPT '
    changed = replace(profile, new=new)
    file = replace(file, profiles=(changed,))
    selection = replace(plan.state.selection, works=(replace(work, files=(file,)),))
    result = plan_state_migration(selection, FileOperations(), RecordingLogger())
    assert not result.compatible
    assert any(p.different == 1 and p.differences == ('provider_payload.messages',) for p in result.request_proofs)
    assert 'SENSITIVE' not in repr(result.issues) + repr(result.request_proofs)


@pytest.mark.parametrize('fragment', [
    {'translation': 'SENSITIVE'}, {'verification': []},
    {'translation': {'prompts': 'SENSITIVE'}}, {'translation': {'sampling': False}},
    {'translation': {'api': []}},
    {'translation': {'prompts': {'style': 'SENSITIVE', 'user': 'SENSITIVE'}}},
])
def test_invalid_profile_containers_refuse_without_traceback_or_value_disclosure(tmp_path, monkeypatch, caplog, fragment):
    fresh(tmp_path)
    FileOperations().write_text_atomic(str(tmp_path / 'llm.toml'), render_document(fragment))
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--dry-run']) == 2
    assert contents(tmp_path) == before
    assert 'SENSITIVE' not in caplog.text


@pytest.mark.parametrize('key_name', ['FIXTURE_KEY', 'fixture_key'])
def test_command_uses_one_environment_snapshot_for_both_loaders(tmp_path, monkeypatch, key_name):
    fresh(tmp_path)
    doc = copy.deepcopy(LEGACY)
    doc['translation']['api'] = {'type': 'OPENAI', 'key_env': key_name, 'key': 'literal'}
    FileOperations().write_text_atomic(str(tmp_path / 'llm.toml'), render_document(doc))
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    monkeypatch.setenv('FIXTURE_KEY', ' before ')
    expected = os.environ.get(key_name)
    original = ConfigData.from_toml.__func__
    calls = []

    def loading(cls, *args, **kwargs):
        calls.append(kwargs['environ'].get(key_name))
        os.environ['FIXTURE_KEY'] = 'after'
        return original(cls, *args, **kwargs)

    monkeypatch.setattr(ConfigData, 'from_toml', classmethod(loading))
    assert _dispatch(['migrate', '--dry-run']) == 0
    assert calls and set(calls) == {expected}


@pytest.mark.parametrize('selected', [False, True])
@pytest.mark.parametrize('disabled', [False, True])
def test_preview_never_creates_directories_or_writes_through_io(tmp_path, monkeypatch, selected, disabled):
    target = fresh(tmp_path, conductor='[cache]\ndir="response-cache"\n')
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    before_paths = set(tmp_path.rglob('*'))

    def forbidden(*args, **kwargs):
        pytest.fail('A migration preview attempted a filesystem write')

    monkeypatch.setattr(os, 'makedirs', forbidden)
    for method in ('write_text_atomic', 'write_json_atomic', 'write_binary_atomic', 'copy_file', 'create_directory'):
        monkeypatch.setattr(FileOperations, method, forbidden)
    options = ['--target', target] if selected else []
    if disabled:
        options.append('--no-cache')
    assert _dispatch(['migrate', '--dry-run', *options]) == 0
    assert contents(tmp_path) == before
    assert set(tmp_path.rglob('*')) == before_paths


def test_normalization_and_payloads_match_the_additional_released_capture():
    raw = (BASELINE / 'normalization-inputs.json').read_bytes()
    evidence = json.loads((BASELINE / 'normalization-expected.json').read_text(encoding='utf-8'))
    assert evidence['inputs_sha256'] == hashlib.sha256(raw).hexdigest()
    assert evidence['baseline_commit'] == '35626c23a7a058ef97c4509a52548cc8960259c9'
    case = json.loads(raw)['configs']['normalization']
    for branch, converted in convert_legacy_profile(case['llm']).items():
        data = ConfigData.from_toml(converted, {}, environ=case['environ'])
        factory = RuntimeConfigFactory(data)
        for operation in ('translation', 'verification'):
            runtime = legacy_runtime(case['llm'], operation, branch, data.processing, case['environ'])
            reference = evidence['configs']['normalization']['requests'][
                branch if operation == 'translation' else 'verification']
            serialized = dict(runtime, allowed_scripts=list(runtime['allowed_scripts']),
                              processing=dict(zip(('required_content_pattern', 'mask_pattern'), data.processing.identity)))
            assert serialized == reference['runtime']
            assert factory.get_stage_config(operation) == runtime
            assembled = reference['request']
            assert build_model_payload(assembled['masked_text'], dict(runtime, prompt=assembled['request_prompt'])) == reference['payload']


@pytest.mark.parametrize('name', ['omitted', 'init', 'custom_ollama', 'custom_openai'])
def test_nonrequest_configuration_matches_every_frozen_effective_setting(name):
    inputs = json.loads((BASELINE / 'inputs.json').read_text(encoding='utf-8'))
    evidence = json.loads((BASELINE / 'expected.json').read_text(encoding='utf-8'))
    source = inputs['configs'][name]
    llm, conductor = source.get('llm', {}), source.get('conductor', {})
    if source.get('use_init_templates'):
        llm = tomllib.loads(evidence['schemas']['llm.toml']['template'])
        conductor = tomllib.loads(evidence['schemas']['conductor.toml']['template'])
    target = convert_legacy_conductor(conductor)
    expected = evidence['configs'][name]['effective']
    assert target['heartbeat'] == {'interval_sec': expected['heartbeat']['interval_sec']}
    data = ConfigData.from_toml(convert_legacy_profile(llm)['style'], target, environ=source['environ'])
    for key in ('preflight', 'limits', 'resume', 'resilience', 'validation', 'processing',
                'profile_name', 'profile_description', 'log_level', 'log_dir', 'log_retention_days',
                'log_extended_diagnostic', 'cache_enabled', 'cache_dir', 'cache_max_size',
                'cache_expiry_days', 'cache_auto_save_interval', 'glossary_patterns_cache_max_size',
                'value_deduplication_enabled'):
        value = getattr(data, key)
        if is_dataclass(value):
            value = {field.name: getattr(value, field.name) for field in fields(value) if field.init}
        if key == 'validation':
            assert value.pop('check_tag_nesting') is False
            assert value.pop('void_tags') == DEFAULT_VALIDATION_VOID_TAGS
        assert json.loads(json.dumps(value)) == expected[key], key


def test_available_draft_is_fully_checked_without_accepted_state(tmp_path):
    target = fresh(tmp_path, stage='verify')
    files = FileOperations()
    files.write_json_atomic(str(tmp_path / 'draft.json'), {'a': 'Привет <b>{0}</b>'})
    files.write_text_atomic(target, "llm_config='llm.toml'\n[[targets]]\noriginal='0.json'\ndraft='draft.json'\n")
    plan = planner(tmp_path).plan((target,), no_cache=True)
    assert plan.state.compatible
    assert [(p.operation, p.identical, p.not_checked) for p in plan.state.request_proofs] == [('verification', 1, 0)]


def test_verify_only_checks_available_translated_view(tmp_path):
    target = fresh(tmp_path, stage='verify')
    view = tmp_path / 'result' / 'job.toml' / 'translated' / '0.json'
    files = FileOperations()
    files.create_directory(str(view.parent))
    files.write_json_atomic(str(view), {'a': 'Привет <b>{0}</b>'})
    plan = planner(tmp_path).plan((target,), no_cache=True)
    assert plan.state.compatible
    assert [(p.operation, p.identical, p.not_checked) for p in plan.state.request_proofs] == [('verification', 1, 0)]


@pytest.mark.parametrize('bad_input', ['null_source', 'draft_shape'])
def test_invalid_selected_trees_block_all_changes(tmp_path, monkeypatch, bad_input):
    target = fresh(tmp_path)
    files = FileOperations()
    if bad_input == 'null_source':
        files.write_text_atomic(str(tmp_path / '0.json'), 'null')
    else:
        files.write_json_atomic(str(tmp_path / 'draft.json'), {'other': 'text'})
        files.write_text_atomic(target, "llm_config='llm.toml'\n[[targets]]\noriginal='0.json'\ndraft='draft.json'\n")
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--target', target]) == 2
    assert contents(tmp_path) == before


def test_masks_and_boundary_differences_are_reported_as_fields(tmp_path, monkeypatch):
    target = fresh(tmp_path)
    file = planner(tmp_path).plan((target,), no_cache=True).state.selection.works[0].files[0]
    import llm_conductor.core.migration as module
    original = module._request
    calls = 0

    def altered(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = original(*args, **kwargs)
        return replace(result, prefix='SENSITIVE') if calls == 2 else result

    monkeypatch.setattr(module, '_request', altered)
    with pytest.raises(ProgressError, match='masking_or_boundary_whitespace') as caught:
        _proof(file, file.profiles[0], 'translation', 'Hello', None, ['a'])
    assert 'SENSITIVE' not in str(caught.value)


def test_profile_difference_is_reported_and_blocks_write(tmp_path, monkeypatch, caplog):
    target = fresh(tmp_path)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    import llm_conductor.cli.migrate as module
    original = module.legacy_runtime

    def altered(*args, **kwargs):
        result = original(*args, **kwargs)
        return dict(result, api_timeout=result['api_timeout'] + 1)

    monkeypatch.setattr(module, 'legacy_runtime', altered)
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--target', target, '--no-cache']) == 2
    assert contents(tmp_path) == before
    assert 'Profile proof different:' in caplog.text
    assert 'fields: api_timeout' in caplog.text


def test_source_content_rules_are_independent_of_the_converted_profile(tmp_path, monkeypatch, caplog):
    fresh(tmp_path)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    import llm_conductor.cli.migrate as module
    original = module.convert_legacy_profile

    def altered(*args, **kwargs):
        profiles = original(*args, **kwargs)
        for document in profiles.values():
            document['processing']['mask_pattern'] = ''
        return profiles

    monkeypatch.setattr(module, 'convert_legacy_profile', altered)
    before = contents(tmp_path)
    assert _dispatch(['migrate', '--dry-run']) == 2
    assert contents(tmp_path) == before
    assert 'fields: processing' in caplog.text


def test_rendered_profile_is_revalidated_before_authorizing_files(tmp_path, monkeypatch):
    fresh(tmp_path)
    import llm_conductor.cli.migrate as module
    original = module.render_document

    def corrupt(document):
        text = original(document)
        return text + '\ninvalid = true\n' if 'translation' in document else text

    monkeypatch.setattr(module, 'render_document', corrupt)
    before = contents(tmp_path)
    with pytest.raises(ProgressError, match='round trip'):
        planner(tmp_path).plan(())
    assert contents(tmp_path) == before


def test_change_during_proof_prevents_a_stale_successful_preview(tmp_path, monkeypatch):
    target = fresh(tmp_path)
    import llm_conductor.cli.migrate as module
    original = module.plan_state_migration

    def changing(*args, **kwargs):
        result = original(*args, **kwargs)
        FileOperations().write_json_atomic(str(tmp_path / '0.json'), {'a': 'externally changed'})
        return result

    monkeypatch.setattr(module, 'plan_state_migration', changing)
    with pytest.raises(ProgressError, match='changed after planning'):
        planner(tmp_path).plan((target,), no_cache=True)
    assert not (tmp_path / '.conductor-migrations').exists()


def test_post_replace_failure_reports_backup_and_successful_restore(tmp_path, monkeypatch, caplog):
    target = fresh(tmp_path)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    original_bytes = (tmp_path / 'conductor.toml').read_bytes()
    original = FileOperations.copy_file
    fired = False

    def failing(self, source, destination):
        nonlocal fired
        original(self, source, destination)
        if destination == str(tmp_path / 'conductor.toml') and not fired:
            fired = True
            raise FileDurabilityError('SENSITIVE diagnostic value')

    monkeypatch.setattr(FileOperations, 'copy_file', failing)
    assert _dispatch(['migrate', '--target', target, '--no-cache']) == 2
    assert fired
    assert (tmp_path / 'conductor.toml').read_bytes() == original_bytes
    assert 'Migration recovery journal and snapshots:' in caplog.text
    assert 'Restored migration artifact:' in caplog.text
    assert '.original' in caplog.text
    assert 'SENSITIVE' not in caplog.text
    assert list((tmp_path / '.conductor-migrations').glob('*/journal.json'))


def test_dangling_output_link_is_not_treated_as_an_absent_destination(monkeypatch):
    monkeypatch.setattr(os.path, 'lexists', lambda _path: True)
    monkeypatch.setattr(os.path, 'exists', lambda _path: False)
    monkeypatch.setattr(os.path, 'isfile', lambda _path: False)
    with pytest.raises(ProgressError, match='Unsupported migration artifact'):
        fingerprint('dangling.strict.toml', FileOperations())
