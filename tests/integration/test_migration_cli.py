"""Exercise the internal migration route with real planning, publication and recovery."""
import json
import os
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.cli.migration_work import (
    PreparedProfile,
    RefusalReason,
    WorkEffects,
    WorkRefusal,
    prepared_profile_path,
)
from llm_conductor.constants import CACHE_LOCK_FILENAME
from llm_conductor.core.access import require_private
from llm_conductor.core.io import FileOperations
from llm_conductor.core.locking import FileLock
from llm_conductor.core.native_migration_types import FileProof, PlannedFile
from llm_conductor.exceptions import (
    FileOperationError,
    LockUnavailableError,
    RunInterrupted,
)
from llm_conductor.toml_render import render_document

IO = FileOperations()
SECRET = 'do-not-print-this'
MODEL = f"""[translation.api]
key = "{SECRET}-key"
[translation.prompts]
style = "{SECRET}-style {{GLOSSARY}}"
strict = "{SECRET}-strict {{GLOSSARY}}"
[verification.prompts]
edit = "Check {{ORIGINAL_TEXT}}{{GLOSSARY}}"
"""
MANIFEST = """[[targets]]
original = "a.json"
[[targets]]
original = "b.json"
strict = true
"""


def _tree(root):
    return {p.relative_to(root): IO.read_regular_bytes(str(p)) if p.is_file() else None for p in root.rglob('*')}


def _write(path, content):
    IO.write_text_atomic(str(path), content)


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / 'jobs'
    folder.mkdir()
    _write(tmp_path / 'conductor.toml', '')
    _write(tmp_path / 'llm.toml', MODEL)
    _write(folder / 'batch.toml', MANIFEST)
    for name in ('a.json', 'b.json', 'solo.json'):
        _write(folder / name, json.dumps({'list': [SECRET]}))
    monkeypatch.chdir(folder)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    monkeypatch.setenv('OPENAI_API_KEY', SECRET + '-env')
    return tmp_path


def _run(*args, planner=None):
    return _dispatch_native(['migrate', *args], work_migration=planner)


def _output(capsys):
    out, err = capsys.readouterr()
    assert SECRET not in out + err
    assert out.count('Migration: ') == 1
    return out, err


def _forbid(*args, **kwargs):
    pytest.fail('Unexpected mutation, database, lock or planner call')


class Planner:
    def __init__(self, callback):
        self.callback = callback
        self.calls = 0

    def plan(self, jobs):
        self.calls += 1
        return self.callback(jobs)


def _effects(request):
    layout = request.selection.job.layout
    owner = PlannedFile(FileProof.read(layout.owner_path, IO), 'work_owner', 'create',
                        json.dumps(layout.owner_document()).encode(), owner_digest=layout.owner_digest)
    return WorkEffects(request, (owner,), locks=layout.lock_paths(include_cache=request.selection.job.conductor.cache_enabled))


def test_configuration_preview_install_repeat(project, capsys, monkeypatch):
    _write(project / 'context.toml', '')
    _write(project / 'unselected.toml', 'invalid!')
    before = _tree(project)
    with monkeypatch.context() as preview:
        preview.setattr(FileLock, 'acquire', _forbid)
        preview.setattr(FileOperations, 'open_sqlite', _forbid)
        assert _run('--dry-run', '--source-version', '1.1.4', planner=Planner(_forbid)) == 0
    out, err = _output(capsys)
    assert 'dry-run' in out and 'Planned create profile' in out and 'unverified' in err
    assert 'accumulated work not checked' in out and _tree(project) == before

    assert _run('--no-cache') == 0
    out, err = _output(capsys)
    assert 'committed' in out and 'Confirmed replace context' in out
    assert 'New private file' in out and 'late migration' in err
    assert 'profile.strict.toml' in out and 'accumulated work not checked' in out
    for name in ('profile.toml', 'profile.strict.toml'):
        require_private(str(project / name))
    assert not (project / 'result').exists()
    assert not list(project.rglob('migration_report.json'))
    installed = _tree(project)
    assert _run() == 0
    out, _ = _output(capsys)
    assert 'no changes required' in out and _tree(project) == installed


@pytest.mark.parametrize('flag', ['--glossary', '--cache-dir', '--work-dir'])
def test_job_only_option_is_not_discovery(project, flag, capsys):
    before = _tree(project)
    assert _run(flag, 'missing') == 2
    assert f'{flag} requires --job' in _output(capsys)[1]
    assert _tree(project) == before


@pytest.mark.parametrize('preview', [True, False])
@pytest.mark.parametrize('selection', [('solo.json',), ('batch.toml',), ('solo.json', 'batch.toml')])
def test_without_work_component_is_read_only(project, preview, selection, monkeypatch, capsys):
    args = [part for name in selection for part in ('--job', name)]
    if preview:
        args.append('--dry-run')
    before = _tree(project)
    monkeypatch.setattr(FileLock, 'acquire', _forbid)
    monkeypatch.setattr(FileOperations, 'open_sqlite', _forbid)
    monkeypatch.setattr(FileOperations, 'closed_directory', _forbid)
    assert _run(*args) == 2
    out, err = _output(capsys)
    assert 'Work migration is unavailable' in err
    assert 'Planned' in out and 'Confirmed' not in out
    assert out.count('Job: ') == len(selection)
    assert _tree(project) == before


@pytest.mark.parametrize('preview', [True, False])
def test_last_invalid_record_precedes_unavailability(project, preview, capsys):
    _write(project / 'jobs/b.json', SECRET)
    before = _tree(project)
    args = ['--job', 'solo.json', '--job', 'batch.toml']
    assert _run(*args, *(['--dry-run'] if preview else [])) == 2
    out, err = _output(capsys)
    assert 'b.json' in err and 'unavailable' not in err
    assert 'committed' not in out and _tree(project) == before


@pytest.mark.parametrize('flag', ['--profile', '--context', '--glossary', '--work-dir', '--cache-dir'])
def test_manifest_conflict_checked_before_first_job(project, capsys, flag):
    before = _tree(project)
    assert _run('--job', 'missing.json', '--job', 'batch.toml', flag, 'where') == 2
    err = _output(capsys)[1]
    assert flag in err and 'manifest' in err
    assert _tree(project) == before


@pytest.mark.parametrize(('args', 'message'), [
    (['--job', 'solo.json', '--job', './solo.json'], 'Duplicate job'),
    (['--job', 'solo.json', '--job', 'b.json', '--work-dir', 'shared'], 'Conflicting work'),
    (['--job', 'solo.json', '--work-dir', 'shared', '--cache-dir', 'shared'], 'overlap'),
    (['--job', 'solo.json', '--work-dir', '../.conductor-migrations/other'], 'archive'),
])
def test_selection_collisions(project, capsys, args, message):
    before = _tree(project)
    assert _run(*args, planner=Planner(_forbid)) == 2
    assert message in _output(capsys)[1]
    assert _tree(project) == before


def test_whole_selection_is_committed_once(project, capsys):
    def verify(jobs):
        first, second = jobs
        assert first.version == second.version == '1.1.4'
        assert first.conductor == b''
        assert first.entries[0].original.input_path == str(project / 'jobs/solo.json')
        assert first.entries[0].model == (project / 'llm.toml').read_bytes()
        assert [item.branch for item in second.entries] == ['style', 'strict']
        assert second.selection.source.targets[-1].strict
        strict = second.entries[-1]
        assert strict.target.relative_path == 'b.json' and strict.target.stage == 'all'
        assert strict.target.profile_path == str(project / 'jobs/profile.strict.toml')
        assert SECRET + '-strict' in strict.active.stages['transform'].user
        assert SECRET not in repr(jobs) + repr(strict)
        return tuple(map(_effects, jobs))

    planner = Planner(verify)
    args = ['--job', 'solo.json', '--job', 'batch.toml']
    before = _tree(project)
    assert _run(*args, '--dry-run', planner=planner) == 0
    assert _tree(project) == before
    _output(capsys)
    assert _run(*args, planner=planner) == 0
    out, err = _output(capsys)
    assert planner.calls == 2 and 'Local profile copy' in err
    assert out.count('Confirmed replace conductor') == 1 and out.count('Confirmed create work_owner') == 2
    assert len(list((project / '.conductor-migrations').glob('*/journal.json'))) == 1
    assert tomllib.loads((project / 'jobs/batch.toml').read_text())['schema_version'] == 10


@pytest.mark.parametrize('case', ['refusal', 'foreign', 'missing', 'extra', 'reordered', 'owner', 'duplicate', 'internal'])
def test_bad_reply_never_installs_configuration(project, case, capsys):
    def reply(jobs):
        first, last = map(_effects, jobs)
        if case == 'refusal':
            return WorkRefusal(jobs[-1], RefusalReason.REQUEST)
        if case == 'foreign':
            return WorkRefusal(replace(jobs[-1]), RefusalReason.OWNER)
        if case == 'missing':
            return (first,)
        if case == 'extra':
            return first, last, last
        if case == 'reordered':
            return last, first
        if case == 'owner':
            return first, replace(last, files=(replace(last.files[0], owner_digest='0' * 64),))
        if case == 'duplicate':
            return first, replace(last, files=last.files * 2)
        raise RuntimeError(SECRET)

    before = _tree(project)
    planner = Planner(reply)
    assert _run('--job', 'solo.json', '--job', 'batch.toml', planner=planner) == (1 if case == 'internal' else 2)
    out, err = _output(capsys)
    if case == 'refusal':
        assert 'batch.toml' in err and 'incompatible request' in err
    assert 'Confirmed' not in out and planner.calls == 1
    assert _tree(project) == before


def test_relative_json_overrides_and_disabled_cache(project, capsys):
    _write(project / 'jobs/custom.toml', MODEL)
    _write(project / 'jobs/local.toml', '')
    _write(project / 'jobs/terms.json', '{}')
    _write(project / 'jobs/not-a-directory', SECRET)

    def verify(jobs):
        request, = jobs
        job = request.selection.job
        entry, = request.entries
        assert entry.paths == (('list', 0),)
        assert Path(entry.original.profile_path) == Path.cwd() / 'custom.toml'
        assert entry.context == b'' and Path(entry.target.context_path) == Path.cwd() / 'local.toml'
        assert Path(entry.target.glossary_path) == Path.cwd() / 'terms.json'
        assert Path(job.layout.work_dir) == Path.cwd() / 'out'
        assert not job.conductor.cache_enabled
        assert len(job.layout.lock_paths(include_cache=False)) == 1
        return (_effects(request),)

    assert _run('--job', 'solo.json', '--profile', 'custom.toml', '--context', 'local.toml', '--glossary', 'terms.json',
                '--work-dir', 'out', '--no-cache', '--cache-dir', 'not-a-directory', planner=Planner(verify)) == 0
    assert 'Cache: disabled' in _output(capsys)[0]
    assert (project / 'jobs/not-a-directory').read_text() == SECRET


def test_late_selection_uses_archived_model_and_current_candidate(project, capsys):
    assert _run() == 0
    _output(capsys)
    path = project / 'profile.toml'
    _write(path, path.read_text().replace(SECRET + '-style', 'new instructions'))

    def verify(jobs):
        request, = jobs
        entry, = request.entries
        assert request.version == '1.1.4' and entry.branch == 'style'
        assert (SECRET + '-style').encode() in entry.model
        assert 'new instructions' in entry.active.stages['transform'].user
        assert any(item.proof_dependencies for item in request.selection.configuration.files)
        return (_effects(request),)

    before = _tree(project)
    assert _run('--job', 'solo.json', '--source-version', '1.1.5', planner=Planner(_forbid)) == 2
    assert 'contradicts' in _output(capsys)[1]
    assert _run('--job', 'solo.json', '--dry-run', planner=Planner(verify)) == 0
    assert 'Prior source' in _output(capsys)[0]
    assert _tree(project) == before


def test_native_only_selection_has_no_released_settings(project, capsys):
    _write(project / 'conductor.toml', 'schema_version=10')
    _write(project / 'profile.toml', 'schema_version=10')

    def verify(jobs):
        request, = jobs
        assert request.version is request.conductor is request.entries[0].model is None
        return (WorkEffects(request, ()),)

    assert _run('--job', 'solo.json', planner=Planner(verify)) == 0
    assert 'no changes required' in _output(capsys)[0]


def _prepared_reply(jobs, case='ok'):
    first = jobs[0]
    effect = _effects(first)
    layout = first.selection.job.layout
    profile = first.entries[-1].target.profile_path
    source = next(item.payload for item in first.selection.configuration.files if item.target.path == profile)
    document = tomllib.loads((source or IO.read_regular_bytes(profile)[0]).decode())
    document['transform']['prompts']['user'] = '{REQUEST_PREFIX}{TEXT}'
    model = render_document(document).encode()
    if case == 'no_marker':
        model = model.replace(b'{REQUEST_PREFIX}', b'')
    if case == 'invalid_profile':
        model = SECRET.encode()
    if case == 'credentials':
        document['transform']['api']['api_key'] = SECRET + '-changed'
        model = render_document(document).encode()
    prepared = PreparedProfile(profile, model)
    if case == 'separate':
        prepared = PreparedProfile(prepared_profile_path(first.selection.job, profile), model, instead_of=profile)
    fixture = Path(__file__).resolve().parents[1] / 'fixtures/contracts/v10/prefix-catalog.json'
    header, binding, prefix = IO.read_json(str(fixture))['catalogs']['base']['records'][:3]
    header['owner_digest'] = '0' * 64 if case == 'wrong_owner' else layout.owner_digest
    binding['relative_path'] = prefix['relative_path'] = first.entries[-1].target.relative_path
    if case == 'wrong_stage':
        binding['stage'] = prefix['stage'] = 'refine'
    prefix['key_path'] = ['list', '0' if case == 'wrong_path' else 0]
    data = ''.join(json.dumps(row) + '\n' for row in (header, binding, prefix)).encode()
    path = os.path.join(layout.work_dir, 'request_prefixes.jsonl')
    catalog = PlannedFile(FileProof.read(path, IO), 'prefix_catalog', 'create', data, owner_digest=layout.owner_digest)
    files = effect.files if case == 'missing' else (*effect.files, catalog)
    return (replace(effect, files=files, prepared=(prepared,)), *map(_effects, jobs[1:]))


@pytest.mark.parametrize('case', [
    'ok', 'shared', 'wrong_path', 'wrong_owner', 'missing', 'no_marker', 'wrong_stage',
    'invalid_profile', 'other_profile', 'existing', 'credentials',
])
def test_prepared_catalog_scoped_to_exact_job_and_addresses(project, case, capsys):
    def verify(jobs):
        return _prepared_reply(jobs, case)

    if case == 'existing':
        from llm_conductor.cli.migration_plan import plan_configuration

        plan = plan_configuration(str(project), IO)
        model = next(f.payload for f in plan.files if Path(f.target.path).name == 'profile.toml')
        IO.write_private_bytes(str(project / 'profile.toml'), model)
    before = _tree(project)
    extra = ['--job', 'a.json'] if case == 'shared' else []
    source = 'batch.toml' if case == 'other_profile' else 'solo.json'
    ok = case in ('ok', 'other_profile')
    assert _run('--job', source, *extra, '--dry-run', planner=Planner(verify)) == (0 if ok else 2)
    out, err = _output(capsys)
    if ok:
        assert 'Planned create prefix_catalog' in out
    elif case == 'shared':
        assert 'shared' in err
    assert _tree(project) == before


def _empty(jobs):
    return tuple(WorkEffects(job, ()) for job in jobs)


@pytest.mark.parametrize('case', ['foreign', 'existing', 'collision', 'shared'])
def test_separate_preparation_preserves_shared_and_existing_files(project, case, capsys):
    def prepare(jobs):
        first, *rest = _prepared_reply(jobs, 'separate')
        prepared, = first.prepared
        if case == 'foreign':
            prepared = replace(prepared, path=str(project / 'other.toml'))
        if case == 'collision':
            prepared = replace(prepared, path=str(project / 'conductor.toml'))
        return (replace(first, prepared=(prepared,)), *rest)

    destination = Path('solo.json.profile.toml.prepared.toml')
    if case == 'existing':
        _write(destination, 'keep me')
    before = _tree(project)
    assert _run('--job', 'solo.json', '--job', 'a.json', planner=Planner(prepare)) == (0 if case == 'shared' else 2)
    out, _ = _output(capsys)
    if case == 'shared':
        assert str(destination.resolve()) in out
        assert '{REQUEST_PREFIX}' in destination.read_text()
        assert '{REQUEST_PREFIX}' not in (project / 'profile.toml').read_text()
        assert _run('--job', 'a.json', planner=Planner(_empty)) == 0
    else:
        assert _tree(project) == before


def test_new_catalog_for_late_json_has_a_verified_source(project):
    assert _run() == 0
    _write('extra.toml', '# selected later')
    args = ['--job', 'solo.json', '--context', 'extra.toml']

    def inspect(jobs):
        item, = jobs[0].entries
        assert item.context == b'# selected later'
        return _empty(jobs)

    assert _run(*args, planner=Planner(inspect)) == 0
    assert tomllib.loads(Path('extra.toml').read_text())['schema_version'] == 10
    assert _run(*args, planner=Planner(inspect)) == 0
    _write('extra.toml', '# another released catalog at the same location')
    before = _tree(project)
    assert _run(*args, planner=Planner(_forbid)) == 2
    assert _tree(project) == before


def test_journal_checks_selection_metadata_even_with_recomputed_ids(project):
    from jsonschema import Draft202012Validator

    from llm_conductor.core.migration_journal import (
        EvidenceError,
        artifact_ids,
        validate,
    )

    assert _run() == 0
    assert _run('--job', 'batch.toml', planner=Planner(_empty)) == 0
    schema = IO.read_json(str(Path(__file__).resolve().parents[2] / 'doc/contracts/managed-v10.schema.json'))
    checked = set()
    for path in project.glob('.conductor-migrations/*/journal.json'):
        doc = IO.read_json(str(path))
        Draft202012Validator(schema).validate(doc)
        for index, record in enumerate(doc['artifacts']):
            altered = IO.read_json(str(path))
            effect = altered['artifacts'][index]
            if 'projection' in record:
                effect['projection']['primary'] = str(project / 'foreign.toml')
                checked.add('copy')
            elif 'manifest_resources' in record:
                effect['manifest_resources'][0]['unexpected'] = SECRET
                checked.add('manifest')
            else:
                continue
            for item, identifier in zip(altered['artifacts'], artifact_ids(altered), strict=True):
                item['artifact_id'] = identifier
            with pytest.raises(EvidenceError):
                validate(str(path), altered)
    assert checked == {'copy', 'manifest'}


@pytest.mark.parametrize('change', ['redirect', 'appear', 'disappear', 'glossary'])
def test_manifest_resources_cannot_be_reselected_from_current_files(project, change, capsys):
    manifest = Path('batch.toml')
    _write(manifest, '[[targets]]\noriginal="a.json"')
    if change in ('redirect', 'disappear'):
        _write(project / 'context.toml', '# original')
    if change == 'redirect':
        _write('other.toml', '# different')
    assert _run('--job', str(manifest), planner=Planner(_empty)) == 0
    if change == 'redirect':
        assert _run('--profile', str(project / 'llm.toml'), '--context', 'other.toml') == 0
        _write(manifest, manifest.read_text() + 'context="other.toml"\n')
    elif change == 'disappear':
        IO.remove_path(str(project / 'context.toml'))
    elif change == 'appear':
        _write('context.toml', 'schema_version=10')
    else:
        _write('glossary.json', '{}')
    capsys.readouterr()
    before = _tree(project)
    assert _run('--job', str(manifest), planner=Planner(_forbid)) == 2
    assert 'Changed manifest binding' in _output(capsys)[1]
    assert _tree(project) == before


@pytest.mark.parametrize('late_context', [True, False])
def test_configuration_then_local_strict_then_reopen(project, late_context):
    if late_context:
        _write('context.toml', '# first selected with the manifest')
    assert _run() == 0

    def inspect(jobs):
        assert [item.branch for item in jobs[0].entries] == ['style', 'strict']
        for item in jobs[0].entries:
            assert item.context == (b'# first selected with the manifest' if late_context else None)
        return _empty(jobs)

    assert _run('--job', 'batch.toml', planner=Planner(inspect)) == 0
    require_private(str(Path('profile.strict.toml').resolve()))
    before = _tree(project)
    assert _run('--job', 'batch.toml', planner=Planner(inspect)) == 0
    assert _tree(project) == before
    assert _run('--job', 'solo.json', '--profile', str(project / 'profile.strict.toml'),
                '--dry-run', planner=Planner(_empty)) == 0


@pytest.mark.parametrize('mode', ['direct', 'separate', 'manifest', 'late_manifest', 'local_manifest'])
def test_prepared_install_reopen_and_owner(project, mode, capsys):
    manifest = mode.endswith('manifest')
    if manifest:
        _write('batch.toml', MANIFEST if mode == 'local_manifest' else '[[targets]]\noriginal="a.json"')
    job = 'batch.toml' if manifest else 'solo.json'
    if mode in ('separate', 'late_manifest', 'local_manifest'):
        assert _run() == 0
    if mode == 'local_manifest':
        assert _run('--job', job, planner=Planner(_empty)) == 0
    profile = project / 'profile.toml'
    original = profile.read_bytes() if profile.exists() else None
    chosen = []

    def prepare(jobs):
        result = _prepared_reply(jobs, 'ok' if mode == 'direct' else 'separate')
        chosen.append(result[0].prepared[0].path)
        return result

    assert _run('--job', job, planner=Planner(prepare)) == 0
    if original is not None:
        assert profile.read_bytes() == original
    if manifest:
        assert tomllib.loads(Path(job).read_text())['jobs'][-1]['profile'] == Path(chosen[0]).name
    require_private(chosen[0])
    before = _tree(project)
    flags = [] if manifest or mode == 'direct' else ['--profile', chosen[0]]
    assert _run('--job', job, *flags, planner=Planner(_empty)) == 0
    capsys.readouterr()
    assert _run('--job', 'b.json', '--profile', chosen[0], planner=Planner(_forbid)) == 2
    assert 'another work' in _output(capsys)[1]
    assert _tree(project) == before


@pytest.mark.parametrize('protocol', ['ollama', 'openai'])
def test_job_prompt_requires_explicit_proof_before_publication(project, protocol, capsys):
    model = f'''[verification.api]
type = "{protocol}"
[translation.prompts]
system = "Translate."
user = "Translate {{GLOSSARY}}"
[verification.prompts]
system = "Review."
user = "Do your best."
'''
    _write(project / 'llm.toml', model)
    args = ['--job', 'solo.json']
    before = _tree(project)
    assert _run() == 3
    assert '--job' in _output(capsys)[1]
    assert _run(*args) == 2
    assert 'unavailable' in _output(capsys)[1]
    assert _run(*args, planner=Planner(_empty)) == 2
    assert 'Missing prompt proof' in _output(capsys)[1]
    assert before == _tree(project)

    def verify(jobs):
        entry, = jobs[0].entries
        assert entry.pending_prompts[0][0] == 'refine'
        return (WorkEffects(jobs[0], (), verified_prompts=((entry.target.profile_path, 'refine'),)),)

    def incomplete(jobs):
        return (*verify(jobs[:1]), WorkEffects(jobs[1], ()))

    _write('a.json', '{"list":["{GLOSSARY}"]}')
    before = _tree(project)
    assert _run(*args, '--job', 'a.json', planner=Planner(incomplete)) == 2
    assert 'Missing prompt proof' in _output(capsys)[1]
    assert _tree(project) == before
    assert _run(*args, planner=Planner(verify)) == 0
    assert _run(*args, planner=Planner(_empty)) == 0


def test_proving_style_only_cannot_publish_a_provisional_strict_sibling(project, capsys):
    _write(project / 'llm.toml', MODEL.replace('Check {ORIGINAL_TEXT}{GLOSSARY}', 'Do your best.'))

    def verify(jobs):
        entry, = jobs[0].entries
        return (WorkEffects(jobs[0], (), verified_prompts=((entry.target.profile_path, 'refine'),)),)

    before = _tree(project)
    assert _run('--job', 'solo.json', planner=Planner(verify)) == 2
    assert 'sibling profile' in _output(capsys)[1]
    assert _tree(project) == before


@pytest.mark.parametrize('late', [True, False])
@pytest.mark.parametrize('prepare', [True, False])
def test_data_dependent_catalog_requires_both_stage_proofs(project, late, prepare, capsys):
    _write(project / 'llm.toml', """[translation.prompts]
system = "Translate."
user = "Intro{LINGUISTIC_CONTEXT}{GLOSSARY}"
[verification.prompts]
system = "Review."
user = "Intro{LINGUISTIC_CONTEXT}{GLOSSARY}{ORIGINAL_TEXT}"
""")
    if late:
        assert _run() == 0
    _write(project / 'context.toml', """[[rules]]
name = "one"
slot = "tone"
match = "path"
pattern = ".*"
text = "Key {RESOURCE_KEY} here"
""")
    args = ['--job', 'solo.json']
    before = _tree(project)
    capsys.readouterr()

    def reply(jobs):
        entry, = jobs[0].entries
        assert {stage for stage, _ in entry.pending_prompts} == {'transform', 'refine'}
        assert b'Key {RESOURCE_KEY} here' in entry.context
        return (WorkEffects(jobs[0], (), verified_prompts=tuple((entry.target.profile_path, s) for s in stages)),)

    for stages in [('transform',), ('refine', 'refine'), ('other',)]:
        assert _run(*args, planner=Planner(reply)) == 2
        assert 'prompt proof' in _output(capsys)[1]
        assert _tree(project) == before
    def accept(jobs):
        entry, = jobs[0].entries
        if prepare:
            effect, = _prepared_reply(jobs, 'separate' if late else 'ok')
            return (replace(effect, verified_prompts=((entry.target.profile_path, 'refine'),)),)
        return reply(jobs)

    stages = ('transform', 'refine')
    assert _run(*args, planner=Planner(accept)) == 0
    if late and prepare:
        args.extend(['--profile', 'solo.json.profile.toml.prepared.toml'])
    assert _run(*args, planner=Planner(_empty)) == 0


@pytest.mark.parametrize('invalid', ['', '{#CONTEXT}{TEXT}', '{ORIGINAL_TEXT}{TEXT}'])
def test_repeat_checks_active_grammar_before_work(project, invalid, capsys):
    assert _run() == 0
    profile = project / 'profile.toml'
    _write(profile, profile.read_text().replace('{TEXT}', invalid))
    before = _tree(project)
    for flags in ([], ['--job', 'solo.json']):
        for mode in ([], ['--dry-run']):
            capsys.readouterr()
            assert _run(*flags, *mode, planner=Planner(_forbid)) == 3
            _output(capsys)
    assert _tree(project) == before


@pytest.mark.parametrize('reverse', [True, False])
def test_batch_version_from_shared_evidence(project, reverse):
    _write(project / 'llm.toml', '')
    _write('batch.toml', '[[targets]]\noriginal="a.json"\nstrict=false')
    names = ['solo.json', 'batch.toml']
    if reverse:
        names.reverse()
    args = ['--job', names[0], '--job', names[1], '--dry-run']
    assert _run(*args, planner=Planner(_empty)) == 0
    assert _run(*args, '--source-version', '1.1.5', planner=Planner(_forbid)) == 3
    _write('batch.toml', '[[targets]]\noriginal="a.json"')
    assert _run(*args, planner=Planner(_forbid)) == 3
    _write('custom.toml', '')
    _write('batch.toml', '[[targets]]\noriginal="a.json"\nstrict=false\nllm_config="custom.toml"')
    assert _run(*args, planner=Planner(_forbid)) == 3


def test_deciding_snapshot_must_survive_batch_planning(project, monkeypatch, capsys):
    from llm_conductor.cli import migration_cli

    discover = migration_cli.batch_versions

    def edit(*args):
        evidence = discover(*args)
        _write(project / 'llm.toml', MODEL + '# newer snapshot')
        return evidence

    with monkeypatch.context() as changed:
        changed.setattr(migration_cli, 'batch_versions', edit)
        assert _run('--job', 'solo.json', '--job', 'batch.toml', planner=Planner(_forbid)) == 2
    assert 'Conflicting configuration snapshots' in _output(capsys)[1]
    assert not (project / '.conductor-migrations').exists()
    assert _run() == 0
    assert _run('--job', 'solo.json', '--job', 'a.json', planner=Planner(_empty)) == 0


@pytest.mark.parametrize(('case', 'code'), [
    ('key', 1), ('invalid', 1), ('stop', 130), ('reason', 1), ('io', 2), ('lock', 7),
])
def test_provider_failure_does_not_escape_or_disclose_values(project, case, code, capsys):
    def fail(jobs):
        if case == 'key':
            raise KeyError(SECRET)
        if case == 'stop':
            raise RunInterrupted('SIGINT')
        if case == 'reason':
            return WorkRefusal(jobs[0], SECRET)
        if case == 'io':
            raise FileOperationError(SECRET)
        if case == 'lock':
            raise LockUnavailableError(jobs[0].selection.job.path)
        return (SECRET,)

    before = _tree(project)
    assert _run('--job', 'solo.json', planner=Planner(fail)) == code
    _output(capsys)
    assert _tree(project) == before


@pytest.mark.parametrize('case', ['lock', 'cache', 'changed', 'stop'])
def test_component_cannot_extend_selection_or_ignore_new_evidence(project, case, capsys):
    def reply(jobs):
        request, = jobs
        effect = _effects(request)
        if case == 'lock':
            return (replace(effect, locks=(str(project / 'alien.lock'),)),)
        if case == 'cache':
            path = request.selection.job.layout.cache_path('transform')
            cache = PlannedFile(FileProof.read(path, IO), 'cache', 'create', b'{}')
            return (replace(effect, files=(cache,)),)
        if case == 'changed':
            _write(project / 'jobs/solo.json', '"external edit"')
            return (effect,)
        raise RunInterrupted('SIGINT')

    before = _tree(project)
    assert _run('--job', 'solo.json', '--no-cache', planner=Planner(reply)) == (130 if case == 'stop' else 2)
    out, _ = _output(capsys)
    assert 'Confirmed' not in out
    if case == 'changed':
        assert (project / 'jobs/solo.json').read_bytes() == b'"external edit"'
        before[Path('jobs/solo.json')] = IO.read_regular_bytes(str(project / 'jobs/solo.json'))
    assert _tree(project) == before


def test_mandatory_write_failure_and_real_busy_lock(project, capsys, monkeypatch):
    def failed(*args, **kwargs):
        raise FileOperationError(SECRET)

    with monkeypatch.context() as failure:
        failure.setattr(FileOperations, 'closed_directory', failed)
        assert _run() == 8
    assert 'IO failed' in _output(capsys)[1]
    with FileLock(str(project / CACHE_LOCK_FILENAME), create=True):
        assert _run() == 7
    assert 'Lock unavailable' in _output(capsys)[1]
    assert not (project / 'profile.toml').exists()


@pytest.mark.parametrize(('phase', 'status'), [
    ('rollback', 'restored after failure'),
    ('cleanup', 'committed with a finalization error'),
    ('unknown', 'commit unknown'),
])
def test_only_confirmed_commit_is_reported_as_success(project, phase, status, monkeypatch, capsys):
    write = FileOperations.write_json_atomic

    def fail(*args, **kwargs):
        raise OSError(SECRET)

    def lose_acknowledgement(self, path, doc, **kwargs):
        if doc['state'] == 'COMMITTED':
            monkeypatch.setattr(FileOperations, 'read_regular_bytes', fail)
            raise OSError(SECRET)
        return write(self, path, doc, **kwargs)

    if phase == 'unknown':
        monkeypatch.setattr(FileOperations, 'write_json_atomic', lose_acknowledgement)
    elif phase == 'rollback':
        monkeypatch.setattr(FileOperations, 'write_private_bytes', fail)
    else:
        monkeypatch.setattr(FileOperations, 'remove_regular', fail)
    assert _run() == 8
    out, _ = _output(capsys)
    assert status in out and 'Confirmed' not in out
    assert 'Migration path:' in out


def test_physical_preflight_precedes_unavailable_message(project, capsys):
    (project / 'alias.toml').hardlink_to(project / 'llm.toml')
    before = _tree(project)
    assert _run('--job', 'solo.json') == 2
    out, err = _output(capsys)
    assert 'llm.toml' in out and 'unavailable' not in err
    assert _tree(project) == before


@pytest.mark.parametrize('change', ['conductor', 'input'])
def test_conflicting_reads_in_distinct_jobs_abort_batch(project, change, monkeypatch, capsys):
    from llm_conductor.cli import migration_cli

    bind = migration_cli.bind_work

    def external_edit(*args):
        job = bind(*args)
        if job.selection.job.path.endswith('a.json'):
            if change == 'conductor':
                _write(project / 'conductor.toml', '# another snapshot\n')
            else:
                _write(project / 'jobs/a.json', '"another value"')
        return job

    monkeypatch.setattr(migration_cli, 'bind_work', external_edit)
    assert _run('--job', 'a.json', '--job', 'batch.toml', planner=Planner(_forbid)) == 2
    assert 'Conflicting' in _output(capsys)[1]
    assert not (project / '.conductor-migrations').exists()


def test_one_shared_cache_plan_and_repeated_manifest_profile(project, capsys):
    _write(project / 'jobs/batch.toml', MANIFEST.replace('strict = true', 'strict = false'))

    def reply(jobs):
        first, second = map(_effects, jobs)
        layout = first.job.selection.job.layout
        cache = PlannedFile(FileProof.read(layout.cache_path('transform'), IO), 'cache', 'create', b'{}')
        assert layout.cache_dir == second.job.selection.job.layout.cache_dir
        assert first.job.entries[0].active is first.job.entries[1].active
        return replace(first, files=(*first.files, cache)), second

    assert _run('--job', 'batch.toml', '--job', 'solo.json', '--dry-run', planner=Planner(reply)) == 0
    assert _output(capsys)[0].count('Planned create cache') == 1


def test_explicit_configuration_path_profile_and_context_are_the_only_selection(project, capsys, monkeypatch):
    monkeypatch.setenv('LLMC_CONFIG', 'wrong.toml')
    _write(project / 'llm.toml', 'invalid!')
    _write(project / 'context.toml', 'invalid!')
    _write(project / 'jobs/selected.toml', MODEL)
    _write(project / 'jobs/context.toml', '')
    args = ['--config', '../conductor.toml', 'migrate', '--profile', 'selected.toml', '--context', 'context.toml']
    assert _dispatch_native(args) == 0
    out, _ = _output(capsys)
    assert 'selected.strict.toml' in out and 'llm.toml' not in out
    assert (project / 'llm.toml').read_text() == 'invalid!'
    assert (project / 'context.toml').read_text() == 'invalid!'
    assert not (project / 'profile.toml').exists()


@pytest.mark.parametrize('resource', ['conductor', 'manifest'])
def test_invalid_native_documents_do_not_echo_fields(project, resource, capsys):
    _write(project / 'conductor.toml', 'schema_version=10')
    path = project / ('conductor.toml' if resource == 'conductor' else 'jobs/batch.toml')
    _write(path, f'schema_version=10\n{SECRET}="private"')
    before = _tree(project)
    assert _run('--job', 'batch.toml') == (3 if resource == 'conductor' else 2)
    assert path.name in _output(capsys)[1]
    assert _tree(project) == before


@pytest.mark.parametrize('kind', ['work_owner', 'cache', 'progress', 'stage_view', 'leaf_sidecar'])
def test_in_scope_directory_is_not_permission_to_replace_other_files(project, capsys, kind):
    def reply(jobs):
        request, = jobs
        layout = request.selection.job.layout
        directory = layout.cache_dir if kind == 'cache' else layout.work_dir
        unrelated = FileProof.read(os.path.join(directory, 'other.json'), IO)
        item = PlannedFile(unrelated, kind, 'create', b'{}', owner_digest=layout.owner_digest)
        return (WorkEffects(request, (item,)),)

    before = _tree(project)
    assert _run('--job', 'solo.json', planner=Planner(reply)) == 2
    assert 'Unselected work or cache destination' in _output(capsys)[1]
    assert _tree(project) == before


def test_recovery_takes_priority_over_new_selection(project, monkeypatch, capsys):
    original = FileOperations.protected_copy

    def abort(self, source, path, *args, **kwargs):
        original(self, source, path, *args, **kwargs)
        if path == str(project / 'conductor.toml'):
            raise RunInterrupted('SIGINT', forced=True)

    with monkeypatch.context() as stop:
        stop.setattr(FileOperations, 'protected_copy', abort)
        assert _run() == 130
    assert 'recovery required' in _output(capsys)[0]
    pending = _tree(project)
    assert _run('--work-dir', 'ignored', '--dry-run') == 2
    assert 'Recovery required' in _output(capsys)[1]
    assert _tree(project) == pending
    assert _run('--job', 'solo.json', planner=Planner(_forbid)) == 2
    out, err = _output(capsys)
    assert 'original files restored' in out and 'Run migrate again' in err
    assert (project / 'conductor.toml').read_bytes() == b''
    assert not (project / 'profile.toml').exists()
    assert _run() == 0
    assert 'committed' in _output(capsys)[0]


def test_single_profile_release_keeps_one_branch_before_and_after_installation(project, capsys):
    path = project / 'llm.toml'
    _write(path, f"""[translation.prompts]
system = "Translate."
user = "{SECRET} {{GLOSSARY}}"
[verification.prompts]
system = "Review."
user = "Check {{ORIGINAL_TEXT}}{{GLOSSARY}}"
""")
    source = path.read_bytes()

    def verify(jobs):
        request, = jobs
        entry, = request.entries
        assert request.version == '1.1.5' and entry.branch == 'style'
        assert entry.model == source and SECRET in entry.active.stages['transform'].user
        return (_effects(request),)

    args = ['--source-version', '1.1.5']
    for installed in (False, True):
        if installed:
            assert _run(*args) == 0
            assert 'profile.strict.toml' not in _output(capsys)[0]
        before = _tree(project)
        assert _run(*args, '--job', 'solo.json', '--dry-run', planner=Planner(verify)) == 0
        out, _ = _output(capsys)
        assert ('Prior source' in out) is installed
        assert _tree(project) == before


def test_contradictory_release_and_missing_active_profile(project, capsys):
    before = _tree(project)
    assert _run('--source-version', '1.1.5') == 3
    assert '--source-version' in _output(capsys)[1]
    assert _tree(project) == before
    assert _run() == 0
    _output(capsys)
    IO.remove_regular(str(project / 'profile.toml'))
    before = _tree(project)
    assert _run() == 3
    assert 'migrate --profile llm.toml' in _output(capsys)[1]
    assert _tree(project) == before
