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
REPO = Path(__file__).resolve().parents[1]
STAMP = 1900000000.0


def capture(root: Path) -> dict:
    """Exercise translation, verification, import and frozen drafts in 1.1.4."""
    import time
    import uuid

    import responses

    from llm_conductor.cli.main import _dispatch
    from llm_conductor.core.io import FileOperations

    files = FileOperations()
    time.time = lambda: STAMP
    uuid.uuid4 = lambda: uuid.UUID(int=42)
    records = {}
    for scenario in ('style', 'strict', 'mixed', 'frozen', 'openai', 'collapse', 'collapse_conflict', 'complex', 'empty'):
        work = root / scenario
        files.create_directory(str(work))
        conductor = 'conductor.toml'
        files.write_text_atomic(str(work / conductor),
            '[cache]\ndir="cache"\nauto_save_interval=1\n[validation]\nenabled=false\n')
        transport = 'openai' if scenario == 'openai' else 'ollama'
        url = 'http://migration.invalid/v1/chat/completions' if transport == 'openai' else 'http://migration.invalid/api/chat'
        profile = (f'[translation.api]\ntype="{transport}"\nurl="{url}"\nmodel="fixture"\nkey="synthetic"\n'
                   '[translation.prompts]\nsystem="Translate"\nstyle="STYLE {GLOSSARY}{LINGUISTIC_CONTEXT} "\n'
                   'strict="STRICT {GLOSSARY}{LINGUISTIC_CONTEXT} "\n'
                   f'[verification.api]\ntype="{transport}"\nurl="{url}"\nmodel="fixture-editor"\nkey="synthetic"\n'
                   '[verification.prompts]\nsystem="Edit"\nedit="VERIFY {ORIGINAL_TEXT} "\n'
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
        manifest = 'result2target=true\ncache2target=true\n'
        if scenario == 'mixed' or scenario.startswith('collapse'):
            files.write_json_atomic(str(work / 'two.json'), {'a': 'Hello' if scenario.startswith('collapse') else 'Hello strict'})
            manifest += ('strict=true\n[[targets]]\noriginal="one.json"\nstrict=false\n'
                         '[[targets]]\noriginal="two.json"\n')
        elif scenario == 'frozen':
            files.write_json_atomic(str(work / 'draft.json'), {'a': 'Черновик', 'b': 'Черновик', 'blank': '', 'nested': ['Мир']})
            manifest += '[[targets]]\noriginal="one.json"\ndraft="draft.json"\n'
        else:
            manifest += f'strict={"true" if scenario == "strict" else "false"}\n[[targets]]\noriginal="one.json"\n'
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
                record = next(row for row in document['records']
                              if row['relative_path'] == 'one.json' and row['stage'] == 'translated')
                record['answer'] = '' if scenario == 'empty' else record['baseline'].replace('Перевод', 'Ручной перевод')
                files.write_json_atomic(str(package), document)
                assert _dispatch(['import', '--target', str(work / 'job.toml'), '--package', str(package)]) == 0
                assert _dispatch(['run', '--target', str(work / 'job.toml'), '--continue']) == 0
        db = files.open_sqlite(str(work / 'result' / 'progress.sqlite'), readonly=True)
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
            if (path.is_file() and path.suffix in ('.toml', '.json') and 'logs' not in path.parts
                    and path.name not in ('progress_state.json', 'run_report.json', 'usage.json')):
                artifacts[path.relative_to(work).as_posix()] = files.read_text_with_retry(str(path))
        records[scenario] = {'files': artifacts, 'sql': sql, 'http_count': len(calls),
                             'accepted_count': len(tables['leaf'])}
    return {'baseline_commit': BASELINE, 'timestamp': STAMP, 'scenarios': records}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--worker', type=Path)
    args = parser.parse_args()
    if args.worker:
        from llm_conductor.core.io import FileOperations
        evidence = capture(args.worker)
        FileOperations().write_json_atomic(str(args.output), evidence)
        return
    if args.output.exists():
        parser.error('output directory must be new')
    archive = subprocess.run(['git', 'archive', '--format=zip', BASELINE], cwd=REPO, check=True, capture_output=True).stdout
    with tempfile.TemporaryDirectory(prefix='llmc-released-state-') as temporary:
        root = Path(temporary)
        package = root / 'source'
        with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
            zipped.extractall(package)
        env = dict(os.environ, PYTHONPATH=str(package))
        captured = root / 'state.json'
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--worker', str(root / 'work'),
                                 '--output', str(captured)], cwd=package, env=env, capture_output=True, check=False)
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
