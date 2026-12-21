"""Two-account acceptance probe. Run each step in an isolated, preconfigured directory."""
import argparse
from pathlib import Path

from llm_conductor.constants import EXIT_INTERRUPTED, EXIT_USAGE_ERROR
from llm_conductor.core.access import platform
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
_ORIGINAL = b'shared-original'
_INSTALLED = b'shared-installed'
_REWRITTEN = b'shared-rewritten'


def _expect(path: Path, data: bytes, io: FileOperations) -> None:
    if io.read_regular_bytes(str(path))[0] != data:
        raise RuntimeError(f'Unexpected control file: {path}')


def _read_as_service(folder: Path, phase: str, io: FileOperations) -> None:
    expected = {'pending': _INSTALLED, 'restored': _ORIGINAL, 'rewritten': _REWRITTEN}
    _expect(folder / _SHARED, expected[phase], io)
    protected = folder / _PRIVATE
    if phase == 'restored':
        if protected.exists():
            raise RuntimeError('New file was not removed')
        return
    try:
        io.read_regular_bytes(str(protected), max_retries=1)
    except PermissionError:
        return
    raise RuntimeError('Another account could read a private file')


def main() -> None:
    """Check access across interruption, restoration and ordinary replacement."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('step', choices=['interrupt', 'restore', 'rewrite', 'pending', 'restored', 'rewritten'])
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    folder = args.directory.resolve(strict=True)
    shared, private = folder / _SHARED, folder / _PRIVATE
    io = FileOperations()
    if args.step in ('pending', 'restored', 'rewritten'):
        _read_as_service(folder, args.step, io)
    elif args.step == 'restore':
        recovered = recover(str(folder), io)
        if recovered.code != EXIT_USAGE_ERROR or not recovered.recovered:
            raise RuntimeError(f'Recovery failed: {recovered}')
        _expect(shared, _ORIGINAL, io)
        if private.exists():
            raise RuntimeError('New file survived rollback')
    else:
        _expect(shared, _ORIGINAL, io)
        if args.step == 'interrupt' and set(folder.iterdir()) != {shared}:
            raise RuntimeError('Use a fresh directory containing only the shared control')
        original = platform.capture(str(shared))
        plan = VerifiedMigrationPlan(str(folder), (
            PlannedFile(FileProof.read(str(shared), io), 'profile', 'replace', _INSTALLED),
            PlannedFile(FileProof.read(str(private), io), 'prefix_catalog', 'create', b'account-only'),
        ))

        def stop() -> None:
            if args.step == 'interrupt' and private.exists():
                raise RunInterrupted('SIGINT', forced=True)

        result = apply(plan, io, checkpoint=stop)
        if result.code != (EXIT_INTERRUPTED if args.step == 'interrupt' else 0):
            raise RuntimeError(f'Installation failed: {result}')
        _expect(private, b'account-only', io)
        if args.step == 'rewrite':
            io.write_text_atomic(str(shared), _REWRITTEN.decode())
            io.write_text_atomic(str(private), 'account-only')
        if platform.capture(str(shared)) != original:
            raise RuntimeError('Access changed during publication')
    print(f'{args.step} passed')


if __name__ == '__main__':
    main()
