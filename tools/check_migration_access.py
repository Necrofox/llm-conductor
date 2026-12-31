"""Two-account acceptance probe. Run each step in an isolated, preconfigured directory."""
import argparse
import tomllib
from pathlib import Path

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.constants import EXIT_INTERRUPTED, EXIT_USAGE_ERROR
from llm_conductor.core.access import platform, require_private
from llm_conductor.core.io import FileOperations
from llm_conductor.core.migration_recovery import recover
from llm_conductor.core.native_migration import apply
from llm_conductor.core.native_migration_types import (
    FileProof,
    PlannedFile,
    VerifiedMigrationPlan,
)
from llm_conductor.exceptions import RunInterrupted

_SHARED = 'probe-shared.txt'
_PRIVATE = 'probe-private.jsonl'
_PROFILE = 'probe-combined.toml'
_SETTINGS = 'probe-settings.toml'
_VERSION = '1.1.5'
_ORIGINAL = b'shared-original'
_INSTALLED = b'shared-installed'
_REWRITTEN = b'shared-rewritten'
_CONDUCTOR = 'conductor.toml'
_MODEL = 'llm.toml'
_CUSTOM = 'shared.toml'
_COMPOSITE = 'profile.toml'
_RELEASED = b"""[translation.prompts]
system = "Translate."
user = "Translate {GLOSSARY}"
[verification.prompts]
system = "Review."
user = "Check {ORIGINAL_TEXT}{GLOSSARY}"
"""


def _expect(path: Path, data: bytes, io: FileOperations) -> None:
    if io.read_regular_bytes(str(path))[0] != data:
        raise RuntimeError(f'Unexpected control file: {path}')


def _deny_read(path: Path, io: FileOperations) -> None:
    try:
        io.read_regular_bytes(str(path), max_retries=1)
    except PermissionError:
        return
    raise RuntimeError(f'Another account could read {path.name}')


def _read_as_service(folder: Path, phase: str, io: FileOperations) -> None:
    expected = {'pending': _INSTALLED, 'restored': _ORIGINAL, 'rewritten': _REWRITTEN}
    _expect(folder / _SHARED, expected[phase], io)
    for name in (_PRIVATE, _PROFILE, _SETTINGS):
        protected = folder / name
        if phase == 'restored' and name != _SETTINGS:
            if protected.exists():
                raise RuntimeError('New file was not removed')
            continue
        _deny_read(protected, io)


def _configuration(folder: Path, step: str, io: FileOperations) -> None:
    """Check actual released settings and both sharing decisions with distinct UIDs."""
    config, model, custom, composite = (folder / name for name in (_CONDUCTOR, _MODEL, _CUSTOM, _COMPOSITE))
    if step == 'seed':
        if any(folder.iterdir()):
            raise RuntimeError('Use an empty configuration probe directory')
        io.write_private_bytes(str(config), b'[validation]\nmax_length_slack=37\n')
        for path in (model, custom):
            io.write_private_bytes(str(path), _RELEASED)
        return
    if step in ('read-mixed', 'read-shared'):
        _expect(model, _RELEASED, io)
        if step == 'read-mixed':
            _expect(custom, _RELEASED, io)
            _deny_read(config, io)
            _deny_read(composite, io)
        else:
            for path in (config, custom):
                data, _ = io.read_regular_bytes(str(path))
                if tomllib.loads(data.decode())['schema_version'] != 10:
                    raise RuntimeError(f'Expected a readable migrated document: {path}')
        return

    original = {path: platform.capture(str(path)) for path in (config, model, custom)}
    command = ['--config', str(config), 'migrate', '--source-version', _VERSION]
    selected = [*command, '--profile', str(custom)]
    if step == 'convert-mixed':
        require_private(str(config))
        for flags in (['--dry-run'], []):
            if _dispatch_native([*selected, *flags]) != EXIT_USAGE_ERROR:
                raise RuntimeError('A shared profile could acquire private conductor settings')
        if (folder / '.conductor-migrations').exists():
            raise RuntimeError('Access conflict started an operation')
        _expect(custom, _RELEASED, io)
        selected = command
    if _dispatch_native([*selected, '--dry-run']) or _dispatch_native(selected):
        raise RuntimeError('Compatible configuration was refused')
    if step == 'convert-mixed':
        require_private(str(composite))
    for path, access in original.items():
        if platform.capture(str(path)) != access:
            raise RuntimeError(f'Configuration access changed: {path}')
    journal, = (folder / '.conductor-migrations').glob('*/journal.json')
    require_private(str(journal))
    if io.read_json(str(journal))['state'] != 'COMMITTED':
        raise RuntimeError('Configuration installation was not confirmed')


def main() -> None:
    """Check access across interruption, restoration and ordinary replacement."""
    parser = argparse.ArgumentParser(description=__doc__)
    configuration = ('seed', 'convert-mixed', 'convert-shared', 'read-mixed', 'read-shared')
    parser.add_argument('step', choices=['interrupt', 'restore', 'rewrite', 'pending', 'restored', 'rewritten',
                                         *configuration])
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    folder = args.directory.resolve(strict=True)
    shared, private = folder / _SHARED, folder / _PRIVATE
    profile, settings = folder / _PROFILE, folder / _SETTINGS
    io = FileOperations()
    if args.step in configuration:
        _configuration(folder, args.step, io)
    elif args.step in ('pending', 'restored', 'rewritten'):
        _read_as_service(folder, args.step, io)
    elif args.step == 'restore':
        recovered = recover(str(folder), io)
        if recovered.code != EXIT_USAGE_ERROR or not recovered.recovered:
            raise RuntimeError(f'Recovery failed: {recovered}')
        _expect(shared, _ORIGINAL, io)
        _expect(settings, b'original settings', io)
        if private.exists() or profile.exists():
            raise RuntimeError('New file survived rollback')
    else:
        _expect(shared, _ORIGINAL, io)
        if args.step == 'interrupt' and set(folder.iterdir()) != {shared}:
            raise RuntimeError('Use a fresh directory containing only the shared control')
        if args.step == 'interrupt':
            io.write_text_atomic(str(settings), 'original settings')
        original = platform.capture(str(shared))
        model = FileProof.read(str(shared), io)
        config = FileProof.read(str(settings), io)
        conductor = PlannedFile(config, 'conductor', 'replace', b'new settings', source_version=_VERSION)
        unsafe = PlannedFile(model, 'profile', 'replace', b'combined', sources=(model, config),
                             source_version=_VERSION)
        conflict = VerifiedMigrationPlan(str(folder), (conductor, unsafe))
        if apply(conflict, io, dry_run=True).code != EXIT_USAGE_ERROR:
            raise RuntimeError('Private settings could be published to the service')
        plan = VerifiedMigrationPlan(str(folder), (
            PlannedFile(model, 'profile', 'replace', _INSTALLED, source_version=_VERSION),
            conductor,
            PlannedFile(FileProof.read(str(profile), io), 'profile', 'create', b'combined',
                        sources=(model, config), source_version=_VERSION),
            PlannedFile(FileProof.read(str(private), io), 'prefix_catalog', 'create', b'account-only'),
        ))

        def stop() -> None:
            if args.step == 'interrupt' and private.exists():
                raise RunInterrupted('SIGINT', forced=True)

        result = apply(plan, io, checkpoint=stop)
        if result.code != (EXIT_INTERRUPTED if args.step == 'interrupt' else 0):
            raise RuntimeError(f'Installation failed: {result}')
        _expect(private, b'account-only', io)
        _expect(profile, b'combined', io)
        _expect(settings, b'new settings', io)
        if args.step == 'rewrite':
            io.write_text_atomic(str(shared), _REWRITTEN.decode())
            io.write_text_atomic(str(private), 'account-only')
            io.write_text_atomic(str(profile), 'combined')
        if platform.capture(str(shared)) != original:
            raise RuntimeError('Access changed during publication')
        for protected in (private, profile, settings):
            require_private(str(protected))
    print(f'{args.step} passed')


if __name__ == '__main__':
    main()
