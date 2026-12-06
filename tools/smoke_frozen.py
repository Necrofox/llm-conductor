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
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

CONDUCTOR_TOML = "conductor.toml"
LLM_TOML = "llm.toml"
EXE_NAME = "llm-conductor.exe"


def _run(argv: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run a command; capture combined stdout/stderr as text."""
    return subprocess.run(
        argv,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _fail(message: str) -> int:
    print(f"SMOKE FAIL: {message}", file=sys.stderr)
    return 1


def _review_smoke(exe: Path, directory: Path) -> int:
    """Exercise v1 preview, migration, import, and undo against a local stub."""
    requests = []

    class ModelStub(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            response = (
                {'choices': [{'message': {'content': 'OLD'}, 'finish_reason': 'stop'}]}
                if self.path.startswith('/v1/') else
                {'message': {'content': 'OLD'}, 'done': True, 'prompt_eval_count': 1, 'eval_count': 1}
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
        f'[translation.api]\nurl="http://127.0.0.1:{server.server_port}/api/chat"\n'
        'model="smoke"\n[preflight]\ncheck_availability=false\n'
        '[translation.prompts]\nsystem="Translate English to Russian"\nuser="Translate: "\n', encoding='utf-8')
    target = directory / 'input.json'
    target.write_text('{"a":"Hello"}', encoding='utf-8')
    package = directory / 'review.json'

    def command(*args):
        result = _run([str(exe), *args], cwd=directory)
        print(f'review smoke {args[0]} exit={result.returncode}')
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)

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
        command('export', '--target', str(target), '--package', str(package))
        document = json.loads(package.read_text(encoding='utf-8'))
        document['records'][0]['answer'] = 'FIXED'
        package.write_text(json.dumps(document), encoding='utf-8')
        before = db.read_bytes()
        command('import', '--target', str(target), '--package', str(package), '--dry-run', '--details')
        if db.read_bytes() != before:
            raise RuntimeError('preview changed the v1 database')
        command('import', '--target', str(target), '--package', str(package))
        if not db.with_name('progress.sqlite.pre-migration').is_file():
            raise RuntimeError('migration did not preserve its backup')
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
