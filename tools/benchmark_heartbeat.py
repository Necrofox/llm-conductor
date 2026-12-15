"""Compare complete offline resumed CLI runs against a supplied source checkout.

Each worker seeds accepted progress with an in-process HTTP stub, then times
fully resumed invocations with network calls forbidden. The legacy worker
enables interval=1; both workers use the same timer/checkpoint/cache settings.
Results describe this machine and fixture, not a promised speedup.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _worker(source: Path, root: Path, leaves: int, samples: int, legacy: bool) -> dict:
    sys.path.insert(0, str(source))
    import responses

    from llm_conductor.cli import heartbeat
    from llm_conductor.cli.main import _dispatch
    from llm_conductor.core.io import FileOperations, safe_read_file, safe_write_file

    files = FileOperations()
    files.create_directory(str(root))
    source_tree: dict[str, dict[str, str]] = {}
    for index in range(leaves):
        source_tree.setdefault(f'group_{index // 100}', {})[f'line_{index}'] = f'Message {index}'
    source_json = json.dumps(source_tree, ensure_ascii=False, sort_keys=True)
    target, conductor = root / 'input.json', root / 'conductor.toml'
    safe_write_file(str(target), source_json, 'benchmark input', files)
    safe_write_file(str(root / 'llm.toml'),
                    '[translation.api]\nurl="http://127.0.0.1:1/api/chat"\nmodel="offline"\n'
                    '[translation.prompts]\nsystem="Translate English to Russian"\nuser="Translate: "\n'
                    '[preflight]\ncheck_availability=false\n'
                    '[validation]\nallowed_scripts=["latin", "cyrillic"]\n', 'benchmark profile', files)
    os.environ['LLMC_CONFIG'] = str(conductor)

    def configure(seed):
        trigger = f'interval={0 if seed else 1}\n' if legacy else ''
        safe_write_file(str(conductor),
                        '[cache]\nenabled=false\n[resume]\nsave_interval=10\n'
                        f'[heartbeat]\n{trigger}interval_sec={0 if seed else 5}\n',
                        'benchmark conductor', files)

    configure(True)
    arguments = ['run', '--target', str(target), '--stage', 'translate', '--no-cache']
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        with responses.RequestsMock() as http:
            http.add(responses.POST, 'http://127.0.0.1:1/api/chat', json={
                'message': {'content': 'Перевод'}, 'done': True,
                'prompt_eval_count': 1, 'eval_count': 1,
            })
            if _dispatch(arguments) != 0:
                raise RuntimeError('offline seed failed')
            seed_requests = len(http.calls)
        if seed_requests != leaves:
            raise RuntimeError(f'seed accepted {seed_requests} requests, expected {leaves}')
        expected = safe_read_file(str(root / 'result/input.json/translated/input.json'),
                                  'seed translation', files)
        configure(False)
        original = heartbeat.safe_write_file
        writes: list[int] = []

        def measured(*args, **kwargs):
            result = original(*args, **kwargs)
            if result:
                writes.append(len(args[1].encode('utf-8')))
            return result

        heartbeat.safe_write_file = measured
        measured_runs = []
        try:
            for _ in range(samples):
                writes.clear()
                with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
                    started = time.perf_counter()
                    code = _dispatch([*arguments, '--continue'])
                    seconds = time.perf_counter() - started
                    if code or http.calls:
                        raise RuntimeError(f'resume failed or attempted HTTP: exit={code}, requests={len(http.calls)}')
                actual = safe_read_file(str(root / 'result/input.json/translated/input.json'),
                                        'resumed translation', files)
                snapshot = safe_read_file(str(root / 'cache/progress_state.json'), 'terminal heartbeat', files)
                if actual != expected or snapshot['status'] != 'completed' or snapshot['exit_code'] != 0:
                    raise RuntimeError('resumed output or terminal heartbeat changed')
                measured_runs.append({'seconds': seconds, 'heartbeat_writes': len(writes),
                                      'heartbeat_bytes': sum(writes), 'http_requests': 0})
        finally:
            heartbeat.safe_write_file = original
    digest = hashlib.sha256()
    for path in sorted((source / 'llm_conductor').rglob('*.py')):
        if path.name != '_version.py':
            digest.update(path.relative_to(source).as_posix().encode())
            digest.update(safe_read_file(str(path), 'benchmark source', files, as_text=True).encode('utf-8'))
    return {'source': str(source), 'source_digest': digest.hexdigest(),
            'fixture_digest': hashlib.sha256(source_json.encode()).hexdigest(),
            'output_digest': hashlib.sha256(json.dumps(expected, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
            'leaves': leaves, 'resume_save_interval': 10, 'heartbeat_interval_sec': 5,
            'legacy_leaf_interval': 1 if legacy else None, 'cache_enabled': False,
            'samples': measured_runs,
            'median_seconds': statistics.median(run['seconds'] for run in measured_runs)}


def main() -> int:
    """Run isolated before/after workers and write a reproducible local report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--baseline-label', default='supplied checkout')
    parser.add_argument('--leaves', type=int, default=10000)
    parser.add_argument('--samples', type=int, default=3)
    parser.add_argument('--output', type=Path, default=Path('history/heartbeat-benchmark.json'))
    parser.add_argument('--worker', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--work', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--legacy', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.leaves <= 0 or args.samples <= 0:
        parser.error('leaves and samples must be positive')
    if args.worker:
        print(json.dumps(_worker(args.worker.resolve(), args.work, args.leaves, args.samples, args.legacy)))
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from llm_conductor.core.io import FileOperations, safe_write_file

    report = {'baseline_label': args.baseline_label, 'python': platform.python_version(),
              'platform': platform.platform(), 'note': 'Local offline fixture; no fixed speedup guarantee.'}
    with tempfile.TemporaryDirectory(prefix='llmc-heartbeat-benchmark-') as temporary:
        for label, source in [('baseline', args.baseline.resolve()), ('current', Path(__file__).resolve().parents[1])]:
            command = [sys.executable, str(Path(__file__).resolve()), '--baseline', str(args.baseline),
                       '--worker', str(source), '--work', str(Path(temporary) / label),
                       '--leaves', str(args.leaves), '--samples', str(args.samples)]
            if label == 'baseline':
                command.append('--legacy')
            result = subprocess.run(command, cwd=source, capture_output=True, text=True,
                                    encoding='utf-8', check=False)
            if result.returncode:
                raise RuntimeError(f'{label} benchmark failed:\n{result.stderr}')
            report[label] = json.loads(result.stdout)
    for key in ('fixture_digest', 'output_digest'):
        if report['baseline'][key] != report['current'][key]:
            raise RuntimeError(f'workers differ in {key}')
    files = FileOperations()
    files.create_directory(str(args.output.resolve().parent))
    safe_write_file(str(args.output.resolve()), report, 'heartbeat benchmark report', files)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
