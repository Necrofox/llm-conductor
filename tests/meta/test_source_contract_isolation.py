"""Protect the explicit migration boundary as native code evolves."""
import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / 'llm_conductor'
SOURCE = PACKAGE / 'source_contracts'
SHARED_SYMBOLS = {
    'llm_conductor.core.io': {'safe_read_file'},
    'llm_conductor.core.locking': {'FileLock'},
    'llm_conductor.interfaces': {'FileOperationsProtocol', 'Logger'},
    'llm_conductor.exceptions': {'ConfigValidationError', 'FileOperationError', 'ProgressError', 'TargetError'},
}


def forbidden_imports(tree):
    def source_module(name):
        return name == 'llm_conductor.source_contracts' or name.startswith('llm_conductor.source_contracts.')

    def project_module(name):
        return name == 'llm_conductor' or name.startswith('llm_conductor.')

    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ''
            if node.level or (project_module(module) and not source_module(module)
                  and not {alias.name for alias in node.names} <= SHARED_SYMBOLS.get(module, set())):
                violations.append(ast.unparse(node))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if project_module(alias.name) and not source_module(alias.name):
                    violations.append(ast.unparse(node))
    return violations


def test_historical_readers_do_not_import_native_semantic_modules():
    for path in SOURCE.glob('*.py'):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        assert not forbidden_imports(tree), path


def test_source_import_guard_rejects_module_and_symbol_bypasses():
    forbidden = [
        'from llm_conductor import constants',
        'import llm_conductor.interfaces as native',
        'from llm_conductor.interfaces import RequestIdentityProtocol',
        'from llm_conductor.core.io import *',
        'from .. import constants',
    ]
    for source in forbidden:
        assert forbidden_imports(ast.parse(source)), source
    assert not forbidden_imports(ast.parse(
        'from llm_conductor.interfaces import Logger\n'
        'from llm_conductor.source_contracts import constants_115'))


def test_native_cli_import_does_not_load_historical_readers():
    script = (
        'import sys; import llm_conductor.cli.main; '
        'assert not any(name.startswith("llm_conductor.source_contracts") for name in sys.modules)'
    )
    subprocess.run([sys.executable, '-B', '-c', script], cwd=ROOT, check=True, timeout=30)


def test_native_cli_commands_do_not_load_historical_readers(tmp_path):
    script = r"""
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import responses

from llm_conductor.cli.main import _dispatch
from llm_conductor.core.io import FileOperations

root = Path(sys.argv[1])
source = Path('tests/fixtures/migration/v1_1_5/accepted/state.json')
evidence = json.loads(source.read_text(encoding='utf-8'))
scenario = evidence['scenarios']['style']
io = FileOperations()
for name, content in scenario['files'].items():
    path = root / name
    io.create_directory(str(path.parent))
    io.write_text_atomic(str(path), content.replace('$WORK', root.as_posix()))
db = io.open_sqlite(str(root / 'result' / 'progress.sqlite'))
try:
    db.executescript(scenario['sql'].replace('$WORK', root.as_posix()))
finally:
    db.close()
target = str(root / 'job.toml')
package = str(root / 'fresh-review.json')
preview = str(root / 'requests.jsonl')

def command(args):
    assert _dispatch(args) == 0, args
    assert not any(name.startswith('llm_conductor.source_contracts') for name in sys.modules), args

with patch.dict(os.environ, {'LLMC_CONFIG': str(root / 'conductor.toml')}), \
     patch('time.time', return_value=evidence['timestamp']), responses.RequestsMock() as http:
    command(['check'])
    command(['run', '--target', target, '--continue', '--dry-run', '--preview-output', preview])
    command(['run', '--target', target, '--continue'])
    command(['export', '--target', target, '--package', package])
    review = io.read_json(package)
    review['records'][0]['answer'] = 'Новое исправление ' + review['records'][0]['baseline']
    io.write_json_atomic(package, review)
    command(['import', '--target', target, '--package', package, '--dry-run'])
    command(['import', '--target', target, '--package', package])
    command(['undo-import', '--target', target])
    command(['publish', '--target', target])
    assert not http.calls
"""
    subprocess.run([sys.executable, '-B', '-c', script, str(tmp_path)], cwd=ROOT, check=True, timeout=60)


def test_v10_dispatch_loads_released_readers_only_for_explicit_migration(tmp_path):
    script = r"""
import sys
from pathlib import Path

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.constants import NATIVE_SETUP_MARKERS
from llm_conductor.core.io import FileOperations

root = Path(sys.argv[1])
config = ['--config', str(root / 'conductor.toml')]
profile = str(root / 'profile.toml')
job = ['--job', str(root / 'input.json')]
package = ['--package', str(root / 'package.json')]
io = FileOperations()

def isolated(args, expected):
    assert _dispatch_native([*config, *args]) == expected, args
    assert 'llm_conductor.cli.migration_cli' not in sys.modules, args
    assert not any(name.startswith('llm_conductor.source_contracts') for name in sys.modules), args

isolated(['init'], 0)
text = io.read_text_with_retry(profile)
for marker in NATIVE_SETUP_MARKERS:
    text = text.replace(marker, 'Instructions')
io.write_text_atomic(profile, text)
io.write_text_atomic(job[1], '{"line":"Hello"}')
isolated(['validate'], 0)
isolated(['run', *job, '--dry-run'], 0)
isolated(['export', *job], 1)
isolated(['review', 'export', *job, *package], 1)
isolated(['review', 'import', *job, *package, '--dry-run'], 1)
isolated(['review', 'undo', *job, '--dry-run'], 1)
assert _dispatch_native([*config, 'migrate', '--dry-run']) == 0
assert 'llm_conductor.cli.migration_cli' in sys.modules
assert 'llm_conductor.source_contracts.schema_115' in sys.modules
"""
    subprocess.run([sys.executable, '-B', '-c', script, str(tmp_path)], cwd=ROOT, check=True, timeout=60)
