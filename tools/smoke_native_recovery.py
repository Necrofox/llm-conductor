"""Exercise packaged native recovery on disposable inputs, without a public command."""
import os
import tempfile
from pathlib import Path

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.constants import EXIT_INTERRUPTED, EXIT_USAGE_ERROR
from llm_conductor.core.access import platform, require_private
from llm_conductor.core.io import FileOperations
from llm_conductor.core.native_migration import apply
from llm_conductor.core.native_migration_types import (
    FileProof,
    PlannedFile,
    VerifiedMigrationPlan,
)
from llm_conductor.exceptions import RunInterrupted


def smoke() -> None:
    """Require the frozen adapters to recover a real pending installation."""
    io = FileOperations()
    with tempfile.TemporaryDirectory() as folder:
        config = os.path.join(folder, 'conductor.toml')
        io.write_text_atomic(config, 'old')
        original = platform.capture(config)
        artifact = PlannedFile(FileProof.read(config, io), 'conductor', 'replace', b'new',
                               source_version='1.1.5')

        def stop() -> None:
            if io.read_regular_bytes(config)[0] == b'new':
                raise RunInterrupted('SIGINT', forced=True)

        result = apply(VerifiedMigrationPlan(folder, (artifact,)), io, checkpoint=stop)
        if result.code != EXIT_INTERRUPTED or not result.paths:
            raise RuntimeError(f'Expected a pending installation: {result}')
        journal = result.paths[0]
        require_private(journal)
        snapshot = io.read_regular_bytes(journal)
        args = ['--config', config, 'migrate']
        if _dispatch_native([*args, '--dry-run']) != EXIT_USAGE_ERROR or snapshot != io.read_regular_bytes(journal):
            raise RuntimeError('Recovery preview altered the journal')
        if _dispatch_native(args) != EXIT_USAGE_ERROR or io.read_json(journal)['state'] != 'RESTORED':
            raise RuntimeError('Recovery did not restore the original set')
        if io.read_regular_bytes(config)[0] != b'old' or platform.capture(config) != original:
            raise RuntimeError('Original access or contents changed')
        if any(Path(folder).glob('*.migration.json')):
            raise RuntimeError('Restored operation left guards')
        print('Native recovery smoke passed')


if __name__ == '__main__':
    smoke()
