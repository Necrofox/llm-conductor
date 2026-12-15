# -*- coding: utf-8 -*-
"""
Smoke-test a frozen llm-conductor binary before attaching it to a release.

Runs the built exe away from the repo tree so config resolution uses the
directory of the executable (frozen ``resolve_app_dir``), not the source
checkout. Checks:

1. ``--version`` exits 0 and prints the exact expected version;
2. ``init`` writes ``conductor.toml`` and ``llm.toml`` next to the exe;
3. ``check`` succeeds when invoked with a *different* cwd (configs still
   found next to the executable).

Used by ``.github/workflows/release.yml`` after PyInstaller, and locally::

    python tools/smoke_frozen.py dist/llm-conductor.exe --expected-version 1.0.0
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

CONDUCTOR_TOML = "conductor.toml"
LLM_TOML = "llm.toml"
EXE_NAME = "llm-conductor.exe"


def _run(argv: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command; capture combined stdout/stderr as text."""
    return subprocess.run(
        argv,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=env,
    )


def _fail(message: str) -> int:
    print(f"SMOKE FAIL: {message}", file=sys.stderr)
    return 1


def _console_interrupt(process: subprocess.Popen) -> None:
    """Deliver a console Ctrl+C on Windows, or SIGINT on POSIX."""
    if sys.platform != 'win32':
        process.send_signal(signal.SIGINT)
        return
    # A helper attaches only to the hidden smoke console. It ignores its own
    # event and never changes the console or handlers of the invoking shell.
    helper = '''import ctypes
import sys
import time
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.FreeConsole()
for operation, arguments in (
    (k.AttachConsole, (int(sys.argv[1]),)),
    (k.SetConsoleCtrlHandler, (None, True)),
    (k.GenerateConsoleCtrlEvent, (0, 0)),
):
    if not operation(*arguments):
        raise ctypes.WinError(ctypes.get_last_error())
time.sleep(0.1)
k.FreeConsole()
'''
    subprocess.run([sys.executable, '-c', helper, str(process.pid)], check=True, timeout=5)


def _heartbeat_smoke(exe: Path, directory: Path) -> int:
    """Check real frozen threads and console stops against a delayed local stub."""
    from llm_conductor.core.io import FileOperations, safe_read_file, safe_write_file
    from llm_conductor.exceptions import FileOperationError

    files = FileOperations()
    root = directory / 'heartbeat'
    files.create_directory(str(root))
    entered, release = threading.Event(), threading.Event()

    class DelayedModel(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            entered.set()
            if not release.wait(20):
                return
            data = json.dumps({'message': {'content': 'Перевод'}, 'done': True}).encode()
            try:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *_args):
            pass

    server = HTTPServer(('127.0.0.1', 0), DelayedModel)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    safe_write_file(str(root / LLM_TOML),
                    f'[translation.api]\nurl="http://127.0.0.1:{server.server_port}/api/chat"\n'
                    'model="heartbeat-smoke"\n[preflight]\ncheck_availability=false\n'
                    '[translation.prompts]\nsystem="Translate English to Russian"\nuser="Translate: "\n'
                    '[validation]\nallowed_scripts=["latin", "cyrillic"]\n', 'smoke profile', files)
    safe_write_file(str(root / 'input.json'), {'a': 'Hello'}, 'smoke input', files)
    state_path = str(root / 'cache/progress_state.json')

    def snapshot_when(process, predicate):
        deadline = time.monotonic() + 10
        snapshot = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f'frozen run exited before expected heartbeat: {process.returncode}')
            try:
                snapshot = safe_read_file(state_path, 'smoke heartbeat', files)
                if predicate(snapshot):
                    return snapshot
            except FileOperationError:
                pass
            time.sleep(0.05)
        raise RuntimeError(f'timed out waiting for frozen heartbeat; last snapshot: {snapshot}')

    try:
        for seconds, stop in [(0, None), (1, None), (0, 'soft'), (1, 'repeated')]:
            entered.clear()
            release.clear()
            if os.path.exists(state_path):
                files.remove_path(state_path)
            safe_write_file(str(root / CONDUCTOR_TOML),
                            f'[cache]\nenabled=false\n[heartbeat]\ninterval_sec={seconds}\n',
                            'smoke conductor', files)
            env = dict(os.environ, LLMC_CONFIG=str(root / CONDUCTOR_TOML))
            options = {}
            command = [str(exe), 'run', '--target', str(root / 'input.json'), '--stage', 'translate', '--no-cache']
            if sys.platform == 'win32':
                startup = subprocess.STARTUPINFO()
                startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startup.wShowWindow = subprocess.SW_HIDE
                options = {'creationflags': subprocess.CREATE_NEW_CONSOLE, 'startupinfo': startup}
                # The automation host may ignore Ctrl+C. Reset that inherited
                # attribute before spawning the executable in our own console.
                launcher = (
                    'import ctypes,subprocess,sys; k=ctypes.WinDLL("kernel32"); '
                    'k.SetConsoleCtrlHandler(None,False); '
                    'p=subprocess.Popen(sys.argv[1:]); '
                    'k.SetConsoleCtrlHandler(None,True); sys.exit(p.wait())'
                )
                command = [sys.executable, '-c', launcher, *command]
            process = subprocess.Popen(
                command,
                cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding='utf-8', errors='replace', **options,
            )
            try:
                if not entered.wait(10):
                    raise RuntimeError('frozen run did not reach delayed HTTP request')
                first = snapshot_when(process, lambda snap: snap['status'] == 'running')
                if seconds:
                    later = snapshot_when(process, lambda snap, initial=first: snap['updated_at'] != initial['updated_at'])
                    if (later['activity'] != 'waiting_api' or later['progress']['leaves_done'] != 0
                            or later['last_progress_at'] is not None):
                        raise RuntimeError('timer snapshot changed progress or lost waiting activity')
                elif stop is None:
                    time.sleep(1.1)
                    if safe_read_file(state_path, 'event-only heartbeat', files) != first:
                        raise RuntimeError('event-only heartbeat published an ordinary update')
                if stop:
                    _console_interrupt(process)
                    snapshot_when(process, lambda snap: snap['stop'] is not None
                                  and snap['stop']['wait'] == 'current_response')
                    if stop == 'repeated':
                        _console_interrupt(process)
                if stop != 'repeated':
                    release.set()
                stdout, stderr = process.communicate(timeout=15)
                expected = 130 if stop else 0
                if process.returncode != expected:
                    raise RuntimeError(f'heartbeat run exited {process.returncode}, expected {expected}: {stdout}\n{stderr}')
                final = safe_read_file(state_path, 'terminal heartbeat', files)
                if final['status'] != ('interrupted' if stop else 'completed') or final['exit_code'] != expected:
                    raise RuntimeError(f'bad frozen terminal heartbeat: {final}')
                if stop == 'soft':
                    translated = safe_read_file(str(root / 'result/input.json/translated/input.json'),
                                                'stopped accepted translation', files)
                    if translated != {'a': 'Перевод'}:
                        raise RuntimeError('soft stop did not preserve the accepted response')
                print(f'heartbeat smoke seconds={seconds} stop={stop} exit={process.returncode}')
            finally:
                release.set()
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return _fail(f'heartbeat: {exc}')
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
    return 0


def _upgrade_smoke(exe: Path, directory: Path) -> int:
    """Resume released accepted state offline, including journal recovery in the exe."""
    from llm_conductor.constants import MIGRATION_GUARD_SUFFIX
    from llm_conductor.core.io import FileOperations, safe_read_file

    file_ops = FileOperations()
    evidence_path = Path(__file__).resolve().parents[1] / 'tests/fixtures/migration/v1_1_4/accepted/state.json'
    evidence = safe_read_file(str(evidence_path), 'released state fixture', file_ops, critical=True, as_text=False)
    evidence = evidence['scenarios']['style']
    work = directory / 'upgrade'
    for relative, content in evidence['files'].items():
        path = work / relative
        file_ops.create_directory(str(path.parent))
        file_ops.write_text_atomic(str(path), content)
    with closing(file_ops.open_sqlite(str(work / 'result/progress.sqlite'))) as db:
        db.executescript(evidence['sql'].replace('$WORK', work.as_posix()))
        original = db.execute('SELECT relative_path,stage,leaf_path,value,origin,input_kind FROM leaf ORDER BY 1,2,3').fetchall()
    calls = []

    class ProxyStub(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers['Content-Length']))
            body = json.dumps({'message': {'content': 'Unexpected inference'}}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(('127.0.0.1', 0), ProxyStub)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    env = dict(os.environ, LLMC_CONFIG=str(work / CONDUCTOR_TOML), NO_PROXY='',
               HTTP_PROXY=f'http://127.0.0.1:{server.server_port}',
               HTTPS_PROXY=f'http://127.0.0.1:{server.server_port}')

    def command(*args, expected=0):
        result = _run([str(exe), *args], cwd=work, env=env)
        print(f'upgrade smoke {args[0]} exit={result.returncode}')
        if result.returncode != expected:
            raise RuntimeError(result.stdout + result.stderr)
        return result

    target = str(work / 'job.toml')
    try:
        before = (work / 'result/progress.sqlite').read_bytes()
        preview = command('migrate', '--target', target, '--dry-run')
        report = preview.stdout + preview.stderr
        if not all(label in report for label in ('Profile proof identical:', 'Request proof (selected):', 'Migration file ')):
            raise RuntimeError('frozen migration preview omitted its proof or file report')
        if (work / 'result/progress.sqlite').read_bytes() != before:
            raise RuntimeError('frozen migration dry-run changed accepted state')
        command('migrate', '--target', target)
        # Reconstruct the crash boundary after replacements and before COMMITTED.
        journal_path = next((work / '.conductor-migrations').glob('*/journal.json'))
        journal = file_ops.read_json(str(journal_path))
        journal['state'] = 'APPLYING'
        file_ops.write_json_atomic(str(journal_path), journal)
        for path in journal['guards']:
            file_ops.write_json_atomic(path + MIGRATION_GUARD_SUFFIX, {'journal': str(journal_path)})
        command('migrate', '--target', target, expected=2)
        command('migrate', '--target', target)
        command('run', '--target', target, '--dry-run', '--continue')
        command('run', '--target', target, '--continue')
        if calls:
            raise RuntimeError('compatible frozen upgrade performed inference')
        with closing(file_ops.open_sqlite(str(work / 'result/progress.sqlite'))) as db:
            current = db.execute('SELECT relative_path,stage,leaf_path,value,origin,input_kind FROM leaf ORDER BY 1,2,3').fetchall()
            if current != original or db.execute('SELECT COUNT(*) FROM review_journal').fetchone()[0]:
                raise RuntimeError('frozen upgrade lost accepted answers or retained old undo')
        package = str(work / 'new-review.json')
        command('export', '--target', target, '--package', package)
        document = file_ops.read_json(package)
        document['records'][0]['answer'] = 'Новое исправление'
        file_ops.write_json_atomic(package, document)
        command('import', '--target', target, '--package', package)
        command('undo-import', '--target', target)
        command('run', '--target', target, '--continue')
        file_ops.write_text_atomic(str(work / 'legacy.toml'), evidence['files']['llm.toml'])
        file_ops.copy_file(str(work / 'one.json'), str(work / 'two.json'))
        manifest = file_ops.read_text_with_retry(target)
        file_ops.write_text_atomic(target, manifest + '\n[[targets]]\noriginal="two.json"\nllm_config="legacy.toml"\n')
        before_mixed = (work / 'result/progress.sqlite').read_bytes()
        command('migrate', '--target', target, '--dry-run')
        command('migrate', '--target', target)
        if (work / 'result/progress.sqlite').read_bytes() != before_mixed:
            raise RuntimeError('mixed configuration upgrade rewrote current accepted state')
        manifest = tomllib.loads(file_ops.read_text_with_retry(target))
        if len(manifest['targets']) != 2 or manifest['targets'][1]['llm_config'] != 'legacy.toml':
            raise RuntimeError('mixed manifest lost its source/profile bindings')
        command('run', '--target', target, '--dry-run', '--continue')
        command('run', '--target', target, '--continue')
        if calls:
            raise RuntimeError('compatible mixed frozen upgrade performed inference')
    except (OSError, RuntimeError) as exc:
        return _fail(f'upgrade/recovery: {exc}')
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()
    return 0


def _review_smoke(exe: Path, directory: Path) -> int:
    """Exercise review, mixed profiles, and tag validation against a local stub."""
    requests = []
    tag_replies: list[str] = []

    class ModelStub(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(request)
            content = request['messages'][-1]['content']
            answer = tag_replies.pop(0) if tag_replies and '[T0]' in content else 'OLD'
            response = (
                {'choices': [{'message': {'content': answer}, 'finish_reason': 'stop'}]}
                if self.path.startswith('/v1/') else
                {'message': {'content': answer}, 'done': True, 'prompt_eval_count': 1, 'eval_count': 1}
            )
            payload = json.dumps(response).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = HTTPServer(('127.0.0.1', 0), ModelStub)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    (directory / CONDUCTOR_TOML).write_text('[cache]\nenabled=false\n', encoding='utf-8')
    (directory / LLM_TOML).write_text(
        f'[translation.api]\nurl="http://127.0.0.1:{server.server_port}/v1/chat/completions"\n'
        'type="openai"\nkey="stub"\nmodel="smoke"\n[preflight]\ncheck_availability=false\n'
        '[translation.prompts]\nsystem="Translate English to Russian"\nuser="Translate: "\n'
        '[verification.prompts]\nsystem="Verify Russian"\nuser="Verify: "\n', encoding='utf-8')
    target = directory / 'input.json'
    target.write_text('{"a":"Hello"}', encoding='utf-8')
    package = directory / 'review.json'

    def command(*args, expected=0, json_stdout=False, io_encoding=None):
        env = dict(os.environ, PYTHONIOENCODING=io_encoding) if io_encoding else None
        result = _run([str(exe), *args], cwd=directory, env=env)
        print(f'review smoke {args[0]} exit={result.returncode}')
        if result.returncode != expected:
            raise RuntimeError(result.stdout + result.stderr)
        if json_stdout:
            return json.loads(result.stdout)
        return result.stdout + result.stderr

    try:
        command('run', '--target', str(target), '--stage', 'translate', '--no-cache')
        db = directory / 'result/input.json/progress.sqlite'
        # Convert the disposable fixture to the previous, independent v1 layout.
        with closing(sqlite3.connect(db)) as connection, connection:
            triggers = connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
            for (name,) in triggers:
                connection.execute(f'DROP TRIGGER "{name}"')
            tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            for (name,) in tables:
                if name not in {'meta', 'file_stage', 'leaf'}:
                    connection.execute(f'DROP TABLE "{name}"')
            connection.execute('ALTER TABLE leaf DROP COLUMN input_kind')
            connection.execute('PRAGMA user_version=1')
            connection.execute("UPDATE meta SET value='1' WHERE key='schema'")
        exported = ('export', '--target', str(target), '--package', str(package), '--file', target.name)
        request_count = len(requests)
        command(*exported, '--stage', 'redacted')
        if json.loads(package.read_text(encoding='utf-8'))['records'] != []:
            raise RuntimeError('frozen export ignored the empty stage selection')
        command(*exported, '--stage', 'translated')
        document = json.loads(package.read_text(encoding='utf-8'))
        identity = {'relative_path': target.name, 'stage': 'translated', 'leaf_path': ['a']}
        if len(document['records']) != 1 or any(document['records'][0][k] != v for k, v in identity.items()):
            raise RuntimeError('frozen export returned an incorrect review subset')
        document['records'][0]['answer'] = 'FIXED'
        package.write_text(json.dumps(document), encoding='utf-8')
        before = db.read_bytes()
        preview = directory / 'review-preview.json'
        import_args = ('import', '--target', str(target), '--package', str(package))
        report = command(*import_args, '--dry-run', '--json', '--preview-output', str(preview), json_stdout=True)
        if report != json.loads(preview.read_text(encoding='utf-8')) or report['direct_edits'] != [identity]:
            raise RuntimeError('frozen import stdout and file reports must agree on the direct edit')
        rejected = command(*import_args, '--dry-run', '--json', '--preview-output', str(package),
                           expected=2, json_stdout=True)
        if rejected['status'] != 'error' or rejected['error']['exit_code'] != 2:
            raise RuntimeError('frozen import preview omitted the JSON validation error')
        if db.read_bytes() != before or len(requests) != request_count:
            raise RuntimeError('review export or preview changed the v1 database or called the model')
        command('import', '--target', str(target), '--package', str(package))
        if not db.with_name('progress.sqlite.pre-migration').is_file():
            raise RuntimeError('migration did not preserve its backup')
        profile_path = directory / LLM_TOML
        profile_path.write_text(profile_path.read_text(encoding='utf-8').replace('key="stub"', 'key=""'), encoding='utf-8')
        protected = {path: path.read_bytes() for path in (db, db.parent / 'usage.json', db.parent / 'run_report.json')}
        command('migrate', '--target', str(target), '--dry-run')
        command('migrate', '--target', str(target))
        command('publish', '--target', str(target), '--stage', 'translate')
        publication_path = db.parent / 'publication_report.json'
        publication = json.loads(publication_path.read_text(encoding='utf-8'))
        if not publication['complete'] or publication['status'] != 'success':
            raise RuntimeError('frozen complete publication failed')
        details = command('publish', '--target', str(target), '--details', io_encoding='cp1251')
        if 'UnicodeEncodeError' in details or 'accepted_missing' not in details or r'\u2192' not in details:
            raise RuntimeError('frozen publication lost diagnostics under a legacy console encoding')
        publication = json.loads(publication_path.read_text(encoding='utf-8'))
        if publication['complete'] or publication['summary']['fallback_translation'] != 1:
            raise RuntimeError('frozen partial publication lost verification completeness')
        if json.loads((db.parent / 'final/input.json').read_text(encoding='utf-8')) != {'a': 'FIXED'}:
            raise RuntimeError('frozen publication lost imported answer')
        if any(path.read_bytes() != before for path, before in protected.items()) or len(requests) != request_count:
            raise RuntimeError('frozen publication changed progress/usage or called the endpoint')
        published = {path: path.read_bytes() for path in (
            publication_path, db.parent / 'final/input.json',
        )}
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute('DELETE FROM file_stage')
            if not connection.execute('PRAGMA foreign_key_check').fetchall():
                raise RuntimeError('orphaned progress fixture did not retain accepted rows')
        orphaned = db.read_bytes()
        command('publish', '--target', str(target), '--stage', 'translate', expected=2)
        if db.read_bytes() != orphaned or any(path.read_bytes() != before for path, before in published.items()):
            raise RuntimeError('frozen publication changed orphaned progress or its previous publication')
        db.write_bytes(protected[db])

        deep_target = directory / 'deep.json'
        deep_source = '[' * 600 + '"Hello"' + ']' * 600
        deep_target.write_text(deep_source, encoding='utf-8')
        deep_root = directory / 'result/deep.json'
        deep_root.mkdir(parents=True)
        deep_db = deep_root / 'progress.sqlite'
        shutil.copy2(db, deep_db)
        with closing(sqlite3.connect(deep_db)) as connection, connection:
            connection.execute('DELETE FROM leaf')
            connection.execute('DELETE FROM file_stage')
            connection.execute('DELETE FROM review_journal')
        deep_before = deep_db.read_bytes()
        command('publish', '--target', str(deep_target), '--stage', 'translate')
        deep_report = json.loads((deep_root / 'publication_report.json').read_text(encoding='utf-8'))
        deep_output = json.loads((deep_root / 'final/deep.json').read_text(encoding='utf-8'))
        if (not deep_report['complete'] or deep_report['summary']['excluded_subtrees'] != 1
                or json.dumps(deep_output) != json.dumps(json.loads(deep_source))):
            raise RuntimeError('frozen publication did not preserve the excluded deep subtree')
        if deep_db.read_bytes() != deep_before or len(requests) != request_count:
            raise RuntimeError('frozen publication changed accepted progress or called the endpoint')
        command('undo-import', '--target', str(target), '--dry-run', '--details')
        (directory / LLM_TOML).unlink()
        target.unlink()
        command('undo-import', '--target', str(target), '--no-cache')
        with closing(sqlite3.connect(db)) as connection, connection:
            if connection.execute('SELECT value FROM leaf').fetchone() != ('OLD',):
                raise RuntimeError('undo did not restore the accepted answer')
            if connection.execute('SELECT COUNT(*) FROM review_journal').fetchone()[0]:
                raise RuntimeError('undo journal was not consumed')

        # A mixed manifest resolves each profile's two stages and active transports.
        def mixed_profile(translation_type: str, verification_type: str) -> str:
            sections = ['[preflight]\ncheck_availability=false\n']
            for stage, transport in (('translation', translation_type), ('verification', verification_type)):
                route = '/api/chat' if transport == 'ollama' else '/v1/chat/completions'
                sections.append(
                    f'[{stage}.api]\ntype="{transport}"\n'
                    f'url="http://127.0.0.1:{server.server_port}{route}"\nmodel="smoke"\nkey="stub"\n'
                    f'[{stage}.prompts]\nsystem="Local smoke fixture"\nuser="Process: "\n'
                )
            return '\n'.join(sections)

        (directory / 'first-profile.toml').write_text(mixed_profile('ollama', 'openai'), encoding='utf-8')
        (directory / 'second-profile.toml').write_text(mixed_profile('openai', 'ollama'), encoding='utf-8')
        (directory / 'first.json').write_text('{"a":"Hello"}', encoding='utf-8')
        (directory / 'second.json').write_text('{"a":"Goodbye"}', encoding='utf-8')
        manifest = directory / 'mixed.toml'
        manifest.write_text('llm_config="first-profile.toml"\n[[targets]]\noriginal="first.json"\n'
                            '[[targets]]\noriginal="second.json"\nllm_config="second-profile.toml"\n', encoding='utf-8')
        request_start = len(requests)
        command('run', '--target', str(manifest), '--no-cache')
        actual = requests[request_start:]
        if len(actual) != 4:
            raise RuntimeError(f'mixed manifest made {len(actual)} requests instead of four')
        for body in actual:
            if 'options' in body:
                if body['options'].get('num_predict') != 1024 or body['options'].get('top_p') != 0.9:
                    raise RuntimeError('frozen Ollama defaults do not match the profile contract')
            elif body.get('max_tokens') != 1024 or 'top_p' in body or 'frequency_penalty' in body:
                raise RuntimeError('frozen OpenAI defaults do not match the profile contract')
        before_continue = len(requests)
        command('run', '--target', str(manifest), '--continue', '--no-cache')
        if len(requests) != before_continue:
            raise RuntimeError('compatible frozen resume unexpectedly called a model')

        # A previous default-off answer can be loaded but cannot bypass the new check.
        tag_target = directory / 'tags.json'
        tag_target.write_text('{"a":"<i><b>Open {0}</b></i>"}', encoding='utf-8')
        final = directory / 'result/tags.json/final/tags.json'
        args = ('run', '--target', str(tag_target), '--llm-config', 'first-profile.toml',
                '--stage', 'translate', '--no-cache')
        crossed = '[T0][T1]Open [T2][T4][T3]'
        tag_replies.extend([crossed, crossed, '[T0][T1]Open [T2][T3][T4]'])
        command(*args)
        if json.loads(final.read_text(encoding='utf-8'))['a'] != '<i><b>Open {0}</i></b>':
            raise RuntimeError('frozen default-off run did not accept the crossed fixture')
        (directory / CONDUCTOR_TOML).write_text(
            '[validation]\ncheck_tag_nesting=true\nvoid_tags=[]\n'
            '[resilience]\nfail_on_any_error=true\n',
            encoding='utf-8',
        )
        audit = command(*args, '--continue', '--dry-run')
        if 'confirmed 0, resume miss 1' not in audit:
            raise RuntimeError('frozen audit confirmed an invalid previous answer')
        rejected = command(*args, '--continue', expected=5)
        if 'invalid_tag_nesting' not in rejected or not tag_replies:
            raise RuntimeError('frozen validation did not reject the scripted fresh reply')
        command(*args, '--continue')
        if tag_replies or json.loads(final.read_text(encoding='utf-8'))['a'] != '<i><b>Open {0}</b></i>':
            raise RuntimeError('frozen resume did not accept the corrected reply')
        return 0
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        return _fail(f'review/migration: {exc}')
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def smoke(exe: Path, expected_version: str) -> int:
    """
    Copy ``exe`` into a temp directory and run the smoke sequence.

    Args:
        exe: Path to the frozen binary to test.
        expected_version: PEP 440 version to match exactly in ``--version`` output
            (same as ``llm_conductor.__version__`` / the release tag without ``v``).

    Returns:
        Process exit code (0 on success).
    """
    from llm_conductor.core.io import FileOperations, safe_read_file

    if not exe.is_file():
        return _fail(f"exe not found: {exe}")

    with tempfile.TemporaryDirectory(prefix="llmc-smoke-") as tmp:
        smoke_dir = Path(tmp)
        smoke_exe = smoke_dir / EXE_NAME
        shutil.copy2(exe, smoke_exe)

        # 1) --version
        version_proc = _run([str(smoke_exe), "--version"], cwd=smoke_dir)
        version_out = (version_proc.stdout or "") + (version_proc.stderr or "")
        print(f"--version exit={version_proc.returncode} output={version_out!r}")
        if version_proc.returncode != 0:
            return _fail(f"--version exited {version_proc.returncode}")
        if version_out.strip() != f"llm-conductor {expected_version}":
            return _fail(
                f"--version output did not match {expected_version!r}: {version_out!r}"
            )

        # 2) init → templates next to the exe
        init_proc = _run([str(smoke_exe), "init"], cwd=smoke_dir)
        init_out = (init_proc.stdout or "") + (init_proc.stderr or "")
        print(f"init exit={init_proc.returncode} output={init_out!r}")
        if init_proc.returncode != 0:
            return _fail(f"init exited {init_proc.returncode}")
        conductor_path = smoke_dir / CONDUCTOR_TOML
        llm_path = smoke_dir / LLM_TOML
        if not conductor_path.is_file() or not llm_path.is_file():
            return _fail(
                f"init did not write both configs next to the exe "
                f"(have conductor={conductor_path.is_file()}, llm={llm_path.is_file()})"
            )
        template = safe_read_file(str(conductor_path), 'frozen init template', FileOperations(), as_text=True)
        config = tomllib.loads(template)
        if config['heartbeat'] != {'interval_sec': 5}:
            return _fail('init did not generate timer-only heartbeat with default 5 seconds')
        validation = config['validation']
        if validation['check_tag_nesting'] is not False or 'br' not in validation['void_tags']:
            return _fail('init did not generate opt-in paired-tag validation and its default void list')

        # A neutral template is deliberately not ready until languages are configured.
        neutral = _run([str(smoke_exe), "check"], cwd=smoke_dir)
        if neutral.returncode != 3 or "<SOURCE_LANGUAGE>" not in neutral.stderr:
            return _fail(f"unconfigured template was not diagnosed: {neutral.stderr!r}")
        profile = llm_path.read_text(encoding="utf-8")
        llm_path.write_text(profile.replace("<SOURCE_LANGUAGE>", "English").replace("<TARGET_LANGUAGE>", "Russian"), encoding="utf-8")
        legacy = _run([str(smoke_exe), "run", "--target", "missing.json", "--strict"], cwd=smoke_dir)
        if legacy.returncode != 2 or "migration" not in legacy.stderr:
            return _fail("removed --strict did not produce migration diagnostics")

        # 3) check from a foreign cwd — must still resolve configs via sys.executable
        foreign_cwd = smoke_dir / "foreign_cwd"
        foreign_cwd.mkdir()
        check_proc = _run([str(smoke_exe), "check"], cwd=foreign_cwd)
        check_out = (check_proc.stdout or "") + (check_proc.stderr or "")
        print(f"check exit={check_proc.returncode} output={check_out!r}")
        if check_proc.returncode != 0:
            return _fail(
                f"check from foreign cwd exited {check_proc.returncode} "
                f"(frozen resolve_app_dir likely broken): {check_out!r}"
            )
        if _review_smoke(smoke_exe, smoke_dir):
            return 1
        if _upgrade_smoke(smoke_exe, smoke_dir):
            return 1
        if _heartbeat_smoke(smoke_exe, smoke_dir):
            return 1

    print(f"SMOKE OK: {exe.name} version={expected_version}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry: parse args and run smoke."""
    parser = argparse.ArgumentParser(
        description="Smoke-test a frozen llm-conductor.exe before release publish.",
    )
    parser.add_argument(
        "exe",
        type=Path,
        help="Path to llm-conductor.exe (usually dist/llm-conductor.exe)",
    )
    parser.add_argument(
        "--expected-version",
        required=True,
        help="Exact PEP 440 version expected in --version output",
    )
    args = parser.parse_args(argv)
    return smoke(args.exe.resolve(), args.expected_version)


if __name__ == "__main__":
    sys.exit(main())
