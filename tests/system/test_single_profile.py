"""CLI readiness, removed selectors and stage isolation of the new profile."""
import pytest

from llm_conductor.constants import EXIT_CONFIG_ERROR, EXIT_USAGE_ERROR


@pytest.mark.parametrize('command', ['run', 'export', 'import'])
def test_removed_strict_is_actionable_before_loading_files(command, workspace, model, run_main, capsys):
    args = [command, '--target', 'sample.json', '--strict']
    if command != 'run':
        args += ['--package', 'review.json']
    assert run_main(*args) == EXIT_USAGE_ERROR
    output = capsys.readouterr().err
    assert '--strict was removed' in output and 'migration' in output
    assert not model.requests


@pytest.mark.parametrize('prefix', ['strict=false\n', ''])
def test_manifest_rejects_strict_even_when_false(prefix, workspace, model, run_main, capsys):
    target_field = '' if prefix else 'strict=false\n'
    workspace.write_text('legacy.toml', prefix + '[[targets]]\noriginal="sample.json"\n' + target_field)
    assert run_main('run', '--target', 'legacy.toml') == EXIT_USAGE_ERROR
    captured = capsys.readouterr()
    assert 'migration' in captured.out + captured.err
    assert not model.requests


@pytest.mark.parametrize('preview', [(), ('--dry-run',), ('--dry-run', '--preview-prompts')])
def test_language_setup_is_checked_before_http_and_only_for_selected_stages(
        workspace, model, run_main, preview):
    workspace.write_configs(verification__prompts__system='Use <TARGET_LANGUAGE>.')
    assert run_main('run', '--target', 'sample.json', '--stage', 'translate', *preview) == 0
    model.requests.clear()
    assert run_main('run', '--target', 'sample.json', '--stage', 'all', *preview) == EXIT_CONFIG_ERROR
    assert not model.requests


def test_old_review_package_is_rejected_with_reexport_instructions(workspace, model, run_main, capsys):
    assert run_main('run', '--target', 'sample.json', '--stage', 'translate') == 0
    workspace.write_json('old.json', {'schema_version': 1, 'kind': 'llm-conductor.review', 'records': []})
    model.requests.clear()
    assert run_main('import', '--target', 'sample.json', '--package', 'old.json') == EXIT_USAGE_ERROR
    assert 're-export' in capsys.readouterr().out
    assert not model.requests


@pytest.mark.parametrize('options', [
    (), ('--dry-run',), ('--preview-prompts',),
    ('--dry-run', '--preview-prompts'), ('--dry-run', '--continue'),
])
@pytest.mark.parametrize('preflight', [False, True])
def test_unconfigured_later_manifest_profile_prevents_all_http(workspace, model, run_main, options, preflight):
    workspace.write_configs(preflight__check_availability=preflight)
    profile = (workspace.root / 'llm.toml').read_text(encoding='utf-8')
    workspace.write_text('unconfigured.toml', profile.replace('Translate the text: ', '<SOURCE_LANGUAGE> text: '))
    workspace.write_json('later.json', {'t': 'Later'})
    workspace.write_text('job.toml', 'stage="translate"\n[[targets]]\noriginal="sample.json"\n'
                         '[[targets]]\noriginal="later.json"\nllm_config="unconfigured.toml"\n')
    assert run_main('run', '--target', 'job.toml', *options) == EXIT_CONFIG_ERROR
    assert not model.requests
    assert not (workspace.root / 'result').exists()
