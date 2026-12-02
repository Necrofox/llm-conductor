"""Compare real JSON-MVP and SQLite persistence on the same offline fixture.

Pass a checkout of the JSON implementation with --baseline. Each backend runs
in a separate process with its own import path. Both perform a fresh walk and
a fully resumed walk, including durable stage exports. No API, cache, preview,
or validation work is simulated. Results are local maintainer evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


def _os_writes() -> dict[str, int]:
    """Return OS-accounted write requests/bytes, including SQLite journals.

    These are write transfers issued by this process, including cached IO;
    they do not measure physical media writes or SSD wear.
    """
    if sys.platform == 'win32':
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                'reads', 'writes', 'other', 'read_bytes', 'write_bytes', 'other_bytes',
            )]

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.GetProcessIoCounters.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters)]
        kernel.GetProcessIoCounters.restype = wintypes.BOOL
        counters = Counters()
        if not kernel.GetProcessIoCounters(kernel.GetCurrentProcess(), ctypes.byref(counters)):
            raise ctypes.WinError(ctypes.get_last_error())
        return {'os_write_requests': counters.writes, 'os_write_bytes': counters.write_bytes}
    if sys.platform == 'linux':
        from llm_conductor.core.io import FileOperations, safe_read_file

        values = dict(line.split(': ') for line in safe_read_file(
            '/proc/self/io', 'process IO counters', FileOperations(), as_text=True,
        ).splitlines())
        return {'os_write_requests': int(values['syscw']), 'os_write_bytes': int(values['wchar'])}
    raise RuntimeError('OS write counters are supported on Windows and Linux')


def _fixture(count: int) -> tuple[dict, list[tuple[str, str, str, str]]]:
    source: dict[str, dict[str, str]] = {}
    leaves = []
    for index in range(count):
        group, key = f'group_{index // 100:04d}', f'line_{index:05d}'
        text = f'Agent {index}: bring <b>{{0}}</b> tools to sector {index % 100}.'
        source.setdefault(group, {})[key] = text
        path = json.dumps([group, key], separators=(',', ':'))
        request_key = hashlib.md5(f'fixture-profile|{text}'.encode()).hexdigest()
        answer = f'Агент {index}: принеси <b>{{0}}</b> инструментов в сектор {index % 100}.'
        leaves.append((path, request_key, text, answer))
    return source, leaves


def _worker(kind: str, root: Path, count: int, interval: int) -> dict[str, Any]:
    from llm_conductor.core.io import FileOperations
    from llm_conductor.core.resume import (
        StageResumeSession,
        overlay_resume_values,
        source_fingerprint,
    )
    from llm_conductor.interfaces import Logger

    class QuietLogger(Logger):
        def trace(self, message):
            pass

        debug = info = warning = trace

        def error(self, message, include_traceback=False):
            pass

    counters = dict.fromkeys((
        'json_writes', 'json_bytes', 'sqlite_commits', 'sqlite_autocommit_writes', 'sqlite_rollbacks',
    ), 0)
    lock = threading.Lock()

    def trace(statement):
        sql = statement.strip().upper()
        with lock:
            if sql == 'COMMIT':
                counters['sqlite_commits'] += 1
            elif sql == 'ROLLBACK':
                counters['sqlite_rollbacks'] += 1

    class MeasuredConnection(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            before = self.in_transaction
            result = super().execute(sql, parameters)
            if not before and not self.in_transaction and sql.lstrip().upper().startswith(
                ('INSERT ', 'UPDATE ', 'DELETE ', 'CREATE ', 'PRAGMA USER_VERSION =')
            ):
                with lock:
                    counters['sqlite_autocommit_writes'] += 1
            return result

        def executescript(self, sql, /):
            # The schema script contains autocommit CREATE statements only.
            result = super().executescript(sql)
            with lock:
                counters['sqlite_autocommit_writes'] += sum(
                    part.strip().upper().startswith('CREATE ') for part in sql.split(';')
                )
            return result

    connect = sqlite3.connect

    def measured_connect(*args, **kwargs):
        connection = connect(*args, **kwargs, factory=MeasuredConnection)
        connection.set_trace_callback(trace)
        return connection

    sqlite3.connect = measured_connect

    class MeasuredFileOperations(FileOperations):
        def _write_atomic(self, path, encoding, writer, *, sync=True, on_written=None):
            def written(size):
                with lock:
                    counters['json_writes'] += 1
                    counters['json_bytes'] += size
                if on_written is not None:
                    on_written(size)

            return super()._write_atomic(path, encoding, writer, sync=sync, on_written=written)

    def measure(function):
        before = {**counters, **_os_writes()}
        started = time.perf_counter()
        value = function()
        elapsed = time.perf_counter() - started
        after = {**counters, **_os_writes()}
        return value, {'seconds': elapsed, **{key: after[key] - before[key] for key in before}}

    prepared_at = time.perf_counter()
    source, leaves = _fixture(count)
    source_digest = source_fingerprint(source)
    accepted_tree = overlay_resume_values(source, {path: answer for path, _, _, answer in leaves})
    fixture_seconds = time.perf_counter() - prepared_at
    ops, logger = MeasuredFileOperations(), QuietLogger()
    ops.write_json_atomic(str(root / 'fixture.json'), source)
    result = root / 'result'
    result.mkdir()
    stage_path, index_path = str(result / 'translated.json'), str(result / 'resume.json')
    report: dict[str, Any] = {
        'backend': kind, 'leaves': count, 'interval': interval, 'source_digest': source_digest,
        'fixture_seconds': fixture_seconds, 'python': platform.python_version(),
    }
    for resumed in (False, True):
        store = None

        def open_session(resumed=resumed):
            nonlocal store
            common = {
                'source': source, 'stage': 'translated', 'operation': 'translation',
                'relative_path': 'fixture.json', 'run_fingerprint': 'fixture-profile',
                'stage_path': stage_path, 'file_ops': ops, 'logger': logger, 'continue_mode': resumed,
            }
            if kind == 'json':
                from llm_conductor.core.resume import load_resume_index

                prior = load_resume_index(index_path, ops, logger) if resumed else None
                return StageResumeSession(index_path=index_path, prior=prior, flush_interval=interval, **common)
            from llm_conductor.core.progress import ProgressStore

            store = ProgressStore.open(str(result), ops, logger, continue_mode=resumed)
            return StageResumeSession(
                store=store, source_digest=source_digest,
                components_json='{"profile":"fixture-profile"}', save_interval=interval, **common,
            )

        session, startup = measure(open_session)

        def walk(session=session, resumed=resumed):
            for path, request_key, text, answer in leaves:
                if resumed:
                    assert session.lookup(path, request_key) == answer
                if kind == 'json':
                    session.note_accepted(path, request_key, answer)
                else:
                    session.note_accepted(
                        path, request_key, answer, input_text=text,
                        fingerprints={'profile': 'fixture-profile'},
                    )
            assert session.flush(stage_tree=accepted_tree)

        _, persistence = measure(walk)
        _, close = measure(lambda store=store: store.close() if store is not None else None)
        phase = {'startup': startup, 'persistence': persistence, 'close': close}
        phase['total'] = {key: sum(part[key] for part in phase.values()) for key in startup}
        report['resumed' if resumed else 'fresh'] = phase
        assert ops.read_json(stage_path) == accepted_tree
        if kind == 'sqlite':
            connection = ops.open_sqlite(str(result / 'progress.sqlite'), readonly=True)
            try:
                assert connection.execute('SELECT COUNT(*) FROM leaf').fetchone()[0] == count
            finally:
                connection.close()
    report['final_file_bytes'] = sum(path.stat().st_size for path in result.iterdir() if path.is_file())
    return report


def main() -> int:
    """Run isolated workers and save their measured results as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, help='Checkout of the JSON resume implementation')
    parser.add_argument('--baseline-label', help='Revision or other provenance label for the baseline')
    parser.add_argument('--output', type=Path, default=Path('history/progress-benchmark.json'))
    parser.add_argument('--leaves', type=int, default=40000)
    parser.add_argument('--interval', type=int, default=10)
    parser.add_argument('--worker', choices=('json', 'sqlite'), help=argparse.SUPPRESS)
    parser.add_argument('--root', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.leaves < 1 or args.interval < 1:
        parser.error('--leaves and --interval must be positive')
    if args.worker:
        if args.root is None:
            parser.error('--worker requires --root')
        print(json.dumps(_worker(args.worker, args.root, args.leaves, args.interval)))
        return 0
    if args.baseline is None or not (args.baseline / 'llm_conductor/core/resume.py').is_file():
        parser.error('--baseline must name a checkout containing the JSON resume implementation')
    from llm_conductor.core.io import FileOperations, safe_read_file

    ops = FileOperations()
    ops.create_directory(str(args.output.resolve().parent))
    reports = []
    for backend, source in (('json', args.baseline.resolve()), ('sqlite', Path(__file__).resolve().parents[1])):
        with tempfile.TemporaryDirectory(prefix=f'progress-{backend}-') as temporary:
            started = time.perf_counter()
            worker = subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve()), '--worker', backend,
                 '--root', temporary, '--leaves', str(args.leaves), '--interval', str(args.interval)],
                cwd=temporary, env={**os.environ, 'PYTHONPATH': str(source)},
                capture_output=True, text=True, encoding='utf-8', check=False,
            )
            if worker.returncode:
                print(worker.stderr, file=sys.stderr)
                return worker.returncode
            report = json.loads(worker.stdout)
            report['worker_wall_seconds'] = time.perf_counter() - started
            reports.append(report)
            print(f"{backend}: fresh={report['fresh']['total']['seconds']:.3f}s, "
                  f"resumed={report['resumed']['total']['seconds']:.3f}s", flush=True)
    assert reports[0]['source_digest'] == reports[1]['source_digest']
    ops.write_json_atomic(str(args.output), {
        'scope': 'Storage fixture; no HTTP, cache, preview, or validation.',
        'baseline_label': args.baseline_label or 'unspecified',
        'baseline_resume_sha256': hashlib.sha256(safe_read_file(
            str(args.baseline / 'llm_conductor/core/resume.py'),
            'baseline source', ops, as_text=True,
        ).encode('utf-8')).hexdigest(),
        'os': platform.platform(),
        'io_metric': 'OS-accounted write transfers including SQLite journals; not physical device writes',
        'sqlite_transactions': 'Explicit commits plus autocommit schema/DML writes; read and PRAGMA queries excluded',
        'reports': reports,
    })
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
