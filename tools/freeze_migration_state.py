"""Capture accepted-work upgrade evidence by running the pinned released CLI.

Run with --output <new directory>. The worker imports only the archived release,
uses responses for local HTTP interception, and never contacts an endpoint.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

BASELINE = '35626c23a7a058ef97c4509a52548cc8960259c9'
RELEASE_115 = '25fee4473427086391c1b3ac7545373d00e80d9a'
REPO = Path(__file__).resolve().parents[1]
STAMP = 1900000000.0


def capture(root: Path, release: str = '1.1.4', include_reports: bool = False) -> dict:
    """Exercise released CLI work, review and frozen drafts using stub transport."""
    import time
    import uuid

    import responses

    from llm_conductor.cli.main import _dispatch
    from llm_conductor.core.io import FileOperations

    files = FileOperations()
    time.time = lambda: STAMP
    uuid.uuid4 = lambda: uuid.UUID(int=42)
    records = {}
    legacy = release == '1.1.4'
    scenarios = ('style', 'strict', 'mixed', 'frozen', 'openai', 'collapse', 'collapse_conflict', 'complex', 'empty') if legacy else (
        'style', 'strict', 'mixed', 'frozen', 'openai', 'complex', 'empty', 'deferred_undo')
    if not legacy or include_reports:
        scenarios += ('shared_owner',)
    for scenario in scenarios:
        work = root / scenario
        files.create_directory(str(work))
        conductor = 'conductor.toml'
        files.write_text_atomic(str(work / conductor),
            '[cache]\ndir="cache"\nauto_save_interval=1\n[validation]\nenabled=false\n')
        transport = 'openai' if scenario == 'openai' else 'ollama'
        url = 'http://migration.invalid/v1/chat/completions' if transport == 'openai' else 'http://migration.invalid/api/chat'
        selectors = ('style="STYLE {GLOSSARY}{LINGUISTIC_CONTEXT} "\n'
                     'strict="STRICT {GLOSSARY}{LINGUISTIC_CONTEXT} "\n') if legacy else (
                         'user="STRICT {GLOSSARY}{LINGUISTIC_CONTEXT} "\n' if scenario == 'strict'
                          else 'user="STYLE {GLOSSARY}{LINGUISTIC_CONTEXT} "\n')
        reference = 'edit' if legacy else 'user'
        profile = (f'[translation.api]\ntype="{transport}"\nurl="{url}"\nmodel="fixture"\nkey="synthetic"\n'
                   '[translation.prompts]\nsystem="Translate"\n' + selectors +
                   f'[verification.api]\ntype="{transport}"\nurl="{url}"\nmodel="fixture-editor"\nkey="synthetic"\n'
                   f'[verification.prompts]\nsystem="Edit"\n{reference}="VERIFY {{ORIGINAL_TEXT}} "\n'
                   '[preflight]\ncheck_availability=false\n')
        if scenario.startswith('collapse'):
            profile = profile.replace('STRICT ', 'STYLE ')
            for branch in ('style', 'strict'):
                profile += (f'[translation.sampling.{branch}]\ntemperature=0.1\ntop_p=0.9\n'
                            'top_k=40\nrepeat_penalty=1.1\nnum_predict=200\nnum_ctx=2048\n')
        if scenario == 'complex':
            profile = profile.replace('STYLE ', 'STYLE {RESOURCE_KEY} ').replace('STRICT ', 'STRICT {RESOURCE_KEY} ')
        files.write_text_atomic(str(work / 'llm.toml'), profile)
        files.write_json_atomic(str(work / 'one.json'), {'a': 'Hello', 'b': 'Hello', 'blank': '', 'nested': ['World']})
        if scenario == 'complex':
            files.write_json_atomic(str(work / 'one.json'), {'speaker_m': {'line': ' \tGuild <b>{0}</b>\n'}})
            files.write_json_atomic(str(work / 'glossary.json'), {'Guild': 'Гильдия'})
            files.write_text_atomic(str(work / 'context.toml'),
                '[[rules]]\nname="speaker"\nmatch="path"\npattern="speaker_m"\n'
                'slot="gender"\ntext="Use masculine forms."\n')
        manifest = f'result2target={"false" if scenario == "shared_owner" else "true"}\ncache2target=true\n'
        if scenario == 'mixed' or scenario.startswith('collapse'):
            files.write_json_atomic(str(work / 'two.json'), {'a': 'Hello' if scenario.startswith('collapse') else 'Hello strict'})
            if legacy:
                manifest += ('strict=true\n[[targets]]\noriginal="one.json"\nstrict=false\n'
                             '[[targets]]\noriginal="two.json"\n')
            else:
                files.write_text_atomic(str(work / 'strict.toml'), profile.replace('STYLE ', 'STRICT '))
                manifest += ('[[targets]]\noriginal="one.json"\n'
                             '[[targets]]\noriginal="two.json"\nllm_config="strict.toml"\n')
        elif scenario == 'frozen':
            files.write_json_atomic(str(work / 'draft.json'), {'a': 'Черновик', 'b': 'Черновик', 'blank': '', 'nested': ['Мир']})
            manifest += '[[targets]]\noriginal="one.json"\ndraft="draft.json"\n'
        else:
            if legacy:
                manifest += f'strict={"true" if scenario == "strict" else "false"}\n'
            manifest += '[[targets]]\noriginal="one.json"\n'
        files.write_text_atomic(str(work / 'job.toml'), manifest)
        os.environ['LLMC_CONFIG'] = str(work / conductor)
        calls = []

        def reply(request, calls=calls, transport=transport, scenario=scenario):
            payload = json.loads(request.body)
            calls.append(payload)
            text = 'Проверено' if payload['model'] == 'fixture-editor' else 'Перевод'
            if scenario == 'complex':
                text += ''.join(dict.fromkeys(re.findall(r'\[T\d+\]', payload['messages'][-1]['content'])))
            body = ({'choices': [{'message': {'content': text}}]} if transport == 'openai'
                    else {'message': {'content': text}})
            return 200, {'Content-Type': 'application/json'}, json.dumps(body)

        with responses.RequestsMock() as http:
            http.add_callback(responses.POST, url, callback=reply)
            assert _dispatch(['run', '--target', str(work / 'job.toml')]) == 0
            if scenario not in ('frozen', 'collapse'):
                package = work / 'review.json'
                assert _dispatch(['export', '--target', str(work / 'job.toml'), '--package', str(package)]) == 0
                document = files.read_json(str(package))
                # One edit canonically updates both equal-key translation leaves.
                review_stage = 'redacted' if scenario == 'deferred_undo' else 'translated'
                record = next(row for row in document['records']
                              if row['relative_path'] == 'one.json' and row['stage'] == review_stage)
                if scenario == 'deferred_undo':
                    record['answer'] = 'Ручная проверка'
                else:
                    record['answer'] = '' if scenario == 'empty' else record['baseline'].replace('Перевод', 'Ручной перевод')
                files.write_json_atomic(str(package), document)
                assert _dispatch(['import', '--target', str(work / 'job.toml'), '--package', str(package)]) == 0
                assert _dispatch(['run', '--target', str(work / 'job.toml'), '--continue']) == 0
                if scenario == 'deferred_undo':
                    # Preserve a revoked registration without touching its cache.
                    assert _dispatch(['undo-import', '--target', str(work / 'job.toml'), '--no-cache']) == 0
            if not legacy:
                assert _dispatch(['publish', '--target', str(work / 'job.toml')]) == 0
        work_result = work / 'result' / 'job.toml' if scenario == 'shared_owner' else work / 'result'
        db = files.open_sqlite(str(work_result / 'progress.sqlite'), readonly=True)
        try:
            sql = f'PRAGMA user_version={db.execute("PRAGMA user_version").fetchone()[0]};\n' + '\n'.join(db.iterdump())
            tables = {name: db.execute(f'SELECT * FROM "{name}" ORDER BY 1,2').fetchall()
                      for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            db.close()
        normalized = str(work)
        for spelling in (normalized, os.path.normcase(normalized)):
            sql = sql.replace(spelling.replace('\\', '\\\\'), '$WORK').replace(spelling, '$WORK')
        artifacts = {}
        for path in work.rglob('*'):
            if not path.is_file() or 'logs' in path.parts:
                continue
            if path.suffix not in ('.toml', '.json') and (legacy and not include_reports or path.name != '.llmc.target'):
                continue
            if legacy and not include_reports and path.name in ('progress_state.json', 'run_report.json', 'usage.json'):
                continue
            text = files.read_text_with_retry(str(path))
            if (not legacy or include_reports) and path.name in (
                    'progress_state.json', 'publication_report.json', 'run_report.json', 'usage.json'):
                report = json.loads(text)

                def normalize(value, work=work):
                    if isinstance(value, dict):
                        result = {key: normalize(item) for key, item in value.items()}
                        for key in ('created_at', 'updated_at', 'last_progress_at'):
                            if result.get(key) is not None:
                                result[key] = '2030-03-17T17:46:40+00:00'
                        for key in ('elapsed_sec', 'speed_leaves_per_min'):
                            if key in result:
                                result[key] = 0.0
                        return result
                    if isinstance(value, list):
                        return [normalize(item) for item in value]
                    if isinstance(value, str) and os.path.normcase(value).startswith(os.path.normcase(str(work))):
                        return ('$WORK' + value[len(str(work)):]).replace(os.sep, '/')
                    return value

                text = json.dumps(normalize(report), ensure_ascii=False, indent=4) + '\n'
            elif path.name == '.llmc.target':
                if os.path.normcase(text).startswith(os.path.normcase(str(work))):
                    text = ('$WORK' + text[len(str(work)):]).replace(os.sep, '/')
            artifacts[path.relative_to(work).as_posix()] = text
        records[scenario] = {'files': artifacts, 'sql': sql, 'http_count': len(calls),
                             'accepted_count': len(tables['leaf'])}
    return {'baseline_commit': BASELINE if legacy else RELEASE_115, 'timestamp': STAMP, 'scenarios': records}


def capture_recovery(root: Path) -> dict:
    """Capture genuine v1.1.5 coordinator journals and a forced pending install."""
    import time
    import uuid
    from unittest.mock import patch

    import responses

    from llm_conductor.cli.main import _dispatch
    from llm_conductor.core.io import FileOperations
    from llm_conductor.exceptions import RunInterrupted

    files = FileOperations()
    time.time = lambda: STAMP
    uuid.uuid4 = lambda: uuid.UUID(int=42)
    evidence = {}
    for pending in (False, True):
        work = root / ('pending' if pending else 'committed')
        files.create_directory(str(work))
        conductor = work / 'conductor.toml'
        profile = work / 'llm.toml'
        files.write_text_atomic(str(conductor), '[heartbeat]\ninterval=100\ninterval_sec=19\n')
        files.write_text_atomic(str(profile),
                                '[translation.prompts]\nsystem="Ready"\nstyle="STYLE "\nstrict="STRICT "\n'
                                '[verification.prompts]\nsystem="Ready"\nedit="VERIFY "\n')
        os.environ['LLMC_CONFIG'] = str(conductor)
        original_copy = FileOperations.copy_file
        interrupted = False

        def copy_then_stop(self, source, destination, conductor=conductor, original_copy=original_copy):
            nonlocal interrupted
            original_copy(self, source, destination)
            if Path(destination) == conductor and source.endswith('.prepared') and not interrupted:
                interrupted = True
                raise RunInterrupted('SIGINT', forced=True)

        with responses.RequestsMock() as http:
            if pending:
                with patch.object(FileOperations, 'copy_file', copy_then_stop):
                    code = _dispatch(['migrate'])
                assert interrupted and code == 130
            else:
                assert _dispatch(['migrate']) == 0
            assert not http.calls
        journal_path, = work.glob('.conductor-migrations/*/journal.json')

        def normalize(value, work=work):
            if isinstance(value, dict):
                return {key: normalize(item) for key, item in value.items()}
            if isinstance(value, list):
                return [normalize(item) for item in value]
            if isinstance(value, str) and os.path.normcase(value).startswith(os.path.normcase(str(work))):
                return ('$WORK' + value[len(str(work)):]).replace(os.sep, '/')
            return value

        journal = normalize(files.read_json(str(journal_path)))
        # Exact byte snapshots are needed for checksum verification during recovery.
        artifacts = {}
        guards = {}
        for path in work.rglob('*'):
            if path.is_file() and (path.suffix in ('.toml', '.original', '.prepared')):
                artifacts[path.relative_to(work).as_posix()] = path.read_bytes().hex()
            elif path.name.endswith('.migration.json'):
                guards[path.relative_to(work).as_posix()] = normalize(files.read_json(str(path)))
        evidence[work.name] = {'journal_path': journal_path.relative_to(work).as_posix(),
                               'journal': journal, 'bytes': artifacts, 'guards': guards}
    return {'baseline_commit': RELEASE_115, 'recovery': evidence}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--worker', type=Path)
    parser.add_argument('--release', choices=('1.1.4', '1.1.5'), default='1.1.4')
    parser.add_argument('--include-reports', action='store_true', help='Capture historical reports and shared owner for 1.1.4')
    parser.add_argument('--recovery', action='store_true', help='Capture the released 1.1.5 migration coordinator')
    args = parser.parse_args()
    if args.recovery and args.release != '1.1.5':
        parser.error('--recovery requires released 1.1.5')
    if args.worker:
        from llm_conductor.core.io import FileOperations
        evidence = capture_recovery(args.worker) if args.recovery else capture(args.worker, args.release, args.include_reports)
        FileOperations().write_json_atomic(str(args.output), evidence)
        return
    if args.output.exists():
        parser.error('output directory must be new')
    revision = BASELINE if args.release == '1.1.4' else RELEASE_115
    archive = subprocess.run(['git', 'archive', '--format=zip', revision], cwd=REPO, check=True, capture_output=True).stdout
    with tempfile.TemporaryDirectory(prefix='llmc-released-state-') as temporary:
        root = Path(temporary)
        package = root / 'source'
        with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
            zipped.extractall(package)
        env = dict(os.environ, PYTHONPATH=str(package))
        captured = root / 'state.json'
        command = [sys.executable, str(Path(__file__).resolve()), '--worker', str(root / 'work'),
                   '--release', args.release, '--output', str(captured)]
        if args.include_reports:
            command.append('--include-reports')
        if args.recovery:
            command.append('--recovery')
        result = subprocess.run(command, cwd=package, env=env, capture_output=True, check=False)
        if result.returncode:
            sys.stderr.buffer.write(result.stdout[-4000:])
            sys.stderr.buffer.write(result.stderr[-6000:])
            result.check_returncode()
        from llm_conductor.core.io import FileOperations
        files = FileOperations()
        evidence = files.read_json(str(captured))
        evidence['source_sha256'] = hashlib.sha256(archive).hexdigest()
        files.create_directory(str(args.output))
        files.write_json_atomic(str(args.output / 'state.json'), evidence)


if __name__ == '__main__':
    main()
