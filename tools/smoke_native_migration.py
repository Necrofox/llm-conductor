"""Exercise the internal offline migration route in an isolated frozen executable."""
import io
import os
import sys
import tempfile
import tomllib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.constants import EXIT_SUCCESS, EXIT_USAGE_ERROR
from llm_conductor.core.access import platform, require_private
from llm_conductor.core.io import FileOperations

_KEY = 'synthetic-fallback-key'
_ENV = 'synthetic-environment-key'
_TASK = 'synthetic-private-instruction'
_TEXT = 'synthetic-input-line'
_VERSIONS = {
    '1.1.4': f"""[translation.prompts]
style = "{_TASK} {{GLOSSARY}}"
strict = "Strict {_TASK} {{GLOSSARY}}"
[verification.prompts]
edit = "Compare {{ORIGINAL_TEXT}}{{GLOSSARY}}"
""",
    '1.1.5': f"""[translation.prompts]
system = "Translate."
user = "{_TASK} {{GLOSSARY}}"
[verification.prompts]
system = "Review."
user = "Compare {{ORIGINAL_TEXT}}{{GLOSSARY}}"
""",
}


def _snapshot(root: Path, files: FileOperations) -> dict:
    return {path.relative_to(root): (files.read_regular_bytes(str(path)) if path.is_file() else None,
                                     platform.capture(str(path))) for path in root.rglob('*')}


def _command(args: list[str], expected: int, marker: str) -> str:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = _dispatch_native(args)
    output = stdout.getvalue() + stderr.getvalue()
    if any(value in output for value in (_KEY, _ENV, _TASK, _TEXT)):
        raise RuntimeError('Sensitive migration output')
    if code != expected or marker not in output or stdout.getvalue().count('Migration: ') != 1:
        raise RuntimeError(f'Unexpected migration outcome for {marker}, exit {code}')
    return output


def _exercise(root: Path, version: str) -> None:
    files = FileOperations()
    config, model, job = root / 'conductor.toml', root / 'llm.toml', root / 'input.json'
    files.write_text_atomic(str(config), '[validation]\nmax_length_slack=41\n')
    api = f'[translation.api]\nkey="{_KEY}"\nkey_env="LLMC_SMOKE_KEY"\n'
    files.write_text_atomic(str(model), api + _VERSIONS[version])
    files.write_text_atomic(str(job), f'{{"line":"{_TEXT}"}}')
    args = ['--config', str(config), 'migrate']
    before = _snapshot(root, files)
    preview = [*args, '--source-version', version, '--dry-run']
    first = _command(preview, EXIT_SUCCESS, 'Planned create profile')
    if first != _command(preview, EXIT_SUCCESS, 'Planned create profile'):
        raise RuntimeError('Repeated preview changed')
    for flags in ([], ['--dry-run']):
        _command([*args, '--job', str(job), *flags], EXIT_USAGE_ERROR, 'Work migration is unavailable')
    if _snapshot(root, files) != before:
        raise RuntimeError('Preview or refused job changed the selected files')

    _command([*args, '--source-version', version], EXIT_SUCCESS, 'Migration: committed')
    expected = {'profile.toml', 'profile.strict.toml'} if version == '1.1.4' else {'profile.toml'}
    if {p.name for p in root.glob('profile*.toml')} != expected:
        raise RuntimeError('Wrong profile branch selection')
    for path in (config, *(root / name for name in expected)):
        content, _ = files.read_regular_bytes(str(path))
        if tomllib.loads(content.decode())['schema_version'] != 10 or _ENV.encode() in content:
            raise RuntimeError('Invalid native document or persisted environment key')
        if path != config:
            require_private(str(path))
            if _KEY.encode() not in content or b'LLMC_SMOKE_KEY' not in content:
                raise RuntimeError('Profile lost its credential sources')
    after = _snapshot(root, files)
    _command(args, EXIT_SUCCESS, 'no changes required')
    _command([*args, '--job', str(job)], EXIT_USAGE_ERROR, 'Work migration is unavailable')
    originals = (model.relative_to(root), job.relative_to(root))
    if _snapshot(root, files) != after or any(after[path] != before[path] for path in originals):
        raise RuntimeError('Repeat changed the installed set or original inputs')
    if f'llm_conductor.source_contracts.schema_{version.replace(".", "")}' not in sys.modules:
        raise RuntimeError('Released schema unavailable')
    print(f'Native migration {version} passed')


def smoke() -> None:
    """Check both frozen source readers without changing the public command surface."""
    with patch.dict(os.environ, {'LLMC_SMOKE_KEY': _ENV}):
        for version in _VERSIONS:
            with tempfile.TemporaryDirectory() as directory:
                _exercise(Path(directory), version)


if __name__ == '__main__':
    smoke()
