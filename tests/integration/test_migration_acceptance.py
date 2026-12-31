"""Compare the two real CLI previews to publication, including access and input races."""
import logging
import os
import socket
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest

from llm_conductor.cli import migration_cli
from llm_conductor.cli.main import _dispatch_native
from llm_conductor.constants import CACHE_LOCK_FILENAME
from llm_conductor.core import native_migration
from llm_conductor.core.access import platform, require_private
from llm_conductor.core.io import FileOperations
from llm_conductor.core.locking import FileLock

IO = FileOperations()
SECRET = 'acceptance-private-marker'
MODELS = {
    '1.1.4': f"""[translation.prompts]
style = "Normal {SECRET} {{GLOSSARY}}"
strict = "Strict {SECRET} {{GLOSSARY}}"
[verification.prompts]
edit = "Review {{ORIGINAL_TEXT}}{{GLOSSARY}}"
""",
    '1.1.5': f"""[translation.prompts]
system = "Translate."
user = "Translate {SECRET} {{GLOSSARY}}"
[verification.prompts]
system = "Check."
user = "Check {{ORIGINAL_TEXT}}{{GLOSSARY}}"
""",
}


def _setup(root, version):
    config = root / 'conductor.toml'
    IO.write_text_atomic(str(config), '[validation]\nmax_length_slack=41\n')
    api = f'[translation.api]\nkey="{SECRET}-fallback"\nkey_env="LLMC_ACCEPTANCE_KEY"\n'
    IO.write_text_atomic(str(root / 'llm.toml'), api + MODELS[version])
    return ['--config', str(config), 'migrate', '--source-version', version]


def _tree(root):
    return {path.relative_to(root): (IO.read_regular_bytes(str(path)) if path.is_file() else None,
                                     path.stat().st_mtime_ns, platform.capture(str(path)))
            for path in (root, *root.rglob('*'))}


def _forbid(*args, **kwargs):
    pytest.fail('Unexpected file creation, lock, database, log or network access')


def _no_mutation(guard):
    for name in ('create_directory', 'closed_directory', 'write_private_bytes', 'check_publication_access',
                 'write_binary_atomic', 'write_text_atomic', 'write_json_atomic', 'write_guarded_text_atomic',
                 'protected_copy', 'remove_regular', 'create_text_if_absent', 'remove_path'):
        guard.setattr(FileOperations, name, _forbid)
    guard.setattr(FileLock, 'acquire', _forbid)
    guard.setattr(platform, 'create', _forbid)
    guard.setattr(logging.FileHandler, '__init__', _forbid)
    for name in ('mkstemp', 'mkdtemp', 'NamedTemporaryFile', 'TemporaryFile'):
        guard.setattr(tempfile, name, _forbid)
    for name in ('mkdir', 'replace', 'rename', 'unlink'):
        guard.setattr(os, name, _forbid)


@pytest.mark.parametrize('version', MODELS)
@pytest.mark.parametrize('job', [False, True])
def test_preview_contract_and_physical_proofs(tmp_path, monkeypatch, capsys, version, job):
    args = _setup(tmp_path, version)
    IO.write_text_atomic(str(tmp_path / 'context.toml'), '')
    if job:
        source = tmp_path / 'input.json'
        IO.write_text_atomic(str(source), f'{{"value":"{SECRET}-source"}}')
        args.extend(('--job', str(source)))
    before = _tree(tmp_path)
    plans = []
    apply = migration_cli.apply

    def capture(plan, io, *, dry_run, checkpoint):
        plans.append((plan, dry_run))
        return apply(plan, io, dry_run=dry_run, checkpoint=checkpoint)

    monkeypatch.setenv('LLMC_ACCEPTANCE_KEY', SECRET + '-environment')
    monkeypatch.setattr(migration_cli, 'apply', capture)
    monkeypatch.setattr(socket.socket, 'connect', _forbid)
    monkeypatch.setattr('requests.sessions.Session.request', _forbid)
    monkeypatch.setattr('llm_conductor.cli.validators.check_api_availability', _forbid)
    monkeypatch.setattr('llm_conductor.cli.runner.check_api_availability', _forbid)
    monkeypatch.setattr(FileOperations, 'open_sqlite', _forbid)

    def invoke(preview):
        code = _dispatch_native([*args, '--dry-run'] if preview else args)
        out, err = capsys.readouterr()
        assert SECRET not in out + err
        assert code == (2 if job else 0)
        return out, err

    with monkeypatch.context() as guard:
        _no_mutation(guard)
        first = invoke(True)
        assert _tree(tmp_path) == before
        assert invoke(True) == first
        assert _tree(tmp_path) == before
        if job:
            assert invoke(False) == first
            assert _tree(tmp_path) == before
    assert 'unverified' in first[1]
    if not job:
        out, err = invoke(False)
        assert 'committed' in out
        for item in plans[0][0].files:
            effect = f'{item.action} {item.artifact_kind}: {item.target.path}'
            assert f'Planned {effect}' in first[0] and f'Confirmed {effect}' in out
            if item.payload:
                assert IO.read_regular_bytes(item.target.path)[0] == item.payload
                assert (SECRET + '-environment').encode() not in item.payload
        for notice in plans[0][0].notices:
            assert notice in first[1] and notice in err
    plan = plans[0][0]
    assert plans == [(plan, True), (plan, True), (plan, job)]
    assert all(len(item.sources) == 2 for item in plan.files if item.action == 'create')


@pytest.mark.parametrize('change', ['new_default', 'bytes', 'permissions'])
def test_changed_selection_immediately_after_locking(tmp_path, change, monkeypatch, capsys):
    args = _setup(tmp_path, '1.1.5')
    config = tmp_path / 'conductor.toml'
    model = tmp_path / 'llm.toml'
    context = tmp_path / 'context.toml'
    original = model.read_bytes()
    access = platform.capture(str(model))
    hold = native_migration.hold_locks

    @contextmanager
    def intervene(locks):
        with hold(locks) as handles:
            if change == 'new_default':
                IO.write_text_atomic(str(context), '# external context')
            elif change == 'bytes':
                IO.write_text_atomic(str(model), '# external edit')
            elif os.name == 'nt':
                sid = platform.account()
                platform.apply(str(model), dict(access, dacl_sddl=f'D:P(A;;FA;;;{sid})(A;;FR;;;{sid})'))
            else:
                model.chmod(0o640)
            yield handles

    monkeypatch.setattr(native_migration, 'hold_locks', intervene)
    assert _dispatch_native(args) == 2
    out, err = capsys.readouterr()
    assert SECRET not in out + err
    assert 'Confirmed' not in out
    assert (model.read_bytes() == b'# external edit' if change == 'bytes' else model.read_bytes() == original)
    if change == 'new_default':
        assert context.read_bytes() == b'# external context'
    if change == 'permissions':
        assert platform.capture(str(model)) != access
    assert 'schema_version' not in config.read_text(encoding='utf-8')
    assert not (tmp_path / 'profile.toml').exists()
    assert not list(tmp_path.rglob('journal.json'))
    assert not list(tmp_path.rglob('*.migration.json'))


def test_composite_profile_and_staging_are_born_private(tmp_path, monkeypatch):
    args = _setup(tmp_path, '1.1.4')
    config = tmp_path / 'conductor.toml'
    original = platform.capture(str(config))
    create = platform.create
    created = []

    def inspect(path, *, directory=False):
        descriptor = create(path, directory=directory)
        # Inspect before the caller can apply security metadata or write payload bytes.
        require_private(path)
        if not directory:
            assert os.fstat(descriptor).st_size == 0
        created.append((Path(path), directory))
        return descriptor

    monkeypatch.setattr(platform, 'create', inspect)
    assert _dispatch_native(args) == 0
    assert any(directory for _, directory in created)
    assert any(path.suffix == '.tmp' and not directory for path, directory in created)
    assert platform.capture(str(config)) == original
    for name in ('profile.toml', 'profile.strict.toml'):
        require_private(str(tmp_path / name))
    archive = tmp_path / '.conductor-migrations'
    require_private(str(archive))
    for path in archive.rglob('*'):
        if path.name == CACHE_LOCK_FILENAME:
            assert path.stat().st_size == 0
        else:
            require_private(str(path))
